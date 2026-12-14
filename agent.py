
import hmac
import os
import re
import time

import boto3
import streamlit as st

from botocore.config import Config
from botocore.exceptions import ClientError
from dotenv import load_dotenv


# ==================================================
# 1. CONFIGURATION AND LOGIN
# ==================================================

load_dotenv(
    os.path.join(os.path.dirname(__file__), ".env"),
    interpolate=False
)

st.set_page_config(
    page_title="EC2 & Apache Assistant",
    page_icon="☁️"
)

st.title("☁️ EC2 & Apache Assistant")

password = os.getenv("CHAT_PASSWORD", "")

if len(password) < 8 or password.startswith("REPLACE_"):
    st.error("Set CHAT_PASSWORD to at least 8 characters.")
    st.stop()

if not st.session_state.get("authenticated", False):

    with st.form("login"):
        entered = st.text_input(
            "Chat password",
            type="password"
        )

        if st.form_submit_button("Open chat"):

            if hmac.compare_digest(entered, password):
                st.session_state.authenticated = True
                st.rerun()

            else:
                st.error("Incorrect password.")

    st.stop()


# ==================================================
# 2. ENVIRONMENT VARIABLES
# ==================================================

IDS = [
    i.strip()
    for i in os.getenv("INSTANCE_IDS", "").split(",")
    if i.strip()
]

SERVICE = os.getenv("APACHE_SERVICE", "httpd")
REGION = os.getenv("WEB_REGION", "ap-south-1")
TARGET_GROUP_ARN = os.getenv("TARGET_GROUP_ARN", "")

if (
    len(IDS) != 2
    or len(set(IDS)) != 2
    or not all(
        re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", i)
        for i in IDS
    )
    or SERVICE not in ("httpd", "apache2")
):
    st.error(
        "Configure two valid instance IDs "
        "and httpd or apache2."
    )
    st.stop()


# ==================================================
# 3. AWS CLIENT CONFIGURATION
# ==================================================

cfg = Config(
    connect_timeout=5,
    read_timeout=45,
    retries={"max_attempts": 2}
)


def client(service, region):
    return boto3.client(
        service,
        region_name=region,
        config=cfg
    )


ec2 = client("ec2", REGION)
ssm = client("ssm", REGION)
alb = client("elbv2", REGION)


# ==================================================
# 4. INSTANCE NAMES AND TAGS
# ==================================================

names = {
    instance_id: f"Web-Server-{number}"
    for number, instance_id in enumerate(IDS, 1)
}

tags = {}

try:
    response = ec2.describe_instances(
        InstanceIds=IDS
    )

    for reservation in response["Reservations"]:

        for instance in reservation["Instances"]:

            instance_id = instance["InstanceId"]

            tags[instance_id] = {
                tag["Key"]: tag["Value"]
                for tag in instance.get("Tags", [])
            }

            names[instance_id] = (
                tags[instance_id].get("Name")
                or names[instance_id]
            )

except Exception as e:
    st.warning(
        f"Unable to load server names/tags: {e}"
    )


# ==================================================
# 5. EC2 STATUS
# ==================================================

def state(instance_id):

    response = ec2.describe_instances(
        InstanceIds=[instance_id]
    )

    return (
        response["Reservations"][0]
        ["Instances"][0]["State"]["Name"]
    )


# ==================================================
# 6. SSM CONNECTION CHECK
# ==================================================

def online(instance_id):

    response = ssm.describe_instance_information(
        Filters=[
            {
                "Key": "InstanceIds",
                "Values": [instance_id]
            }
        ]
    )

    return any(
        instance["PingStatus"] == "Online"
        for instance in response["InstanceInformationList"]
    )


# ==================================================
# 7. EXECUTE COMMAND THROUGH SSM
# ==================================================

def shell(instance_id, script):

    if instance_id not in IDS:
        raise ValueError(
            "Instance outside configured scope."
        )

    response = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        TimeoutSeconds=60,
        Parameters={
            "commands": [script],
            "executionTimeout": ["45"]
        }
    )

    command_id = response["Command"]["CommandId"]

    for _ in range(50):

        try:
            result = ssm.get_command_invocation(
                CommandId=command_id,
                InstanceId=instance_id
            )

            status = result["Status"]

            if status == "Success":
                return result["StandardOutputContent"].strip()

            if status not in (
                "Pending",
                "InProgress",
                "Delayed",
                "Cancelling"
            ):
                raise RuntimeError(
                    f"SSM {status}: "
                    f"{result.get('StandardErrorContent', '')[:300]}"
                )

        except ClientError as e:

            if (
                e.response["Error"]["Code"]
                != "InvocationDoesNotExist"
            ):
                raise

        time.sleep(2)

    raise TimeoutError(
        f"SSM result unknown ({command_id}); "
        "check Systems Manager before retrying."
    )


# ==================================================
# 8. APACHE STATUS
# ==================================================

def apache(instance_id):

    output = shell(
        instance_id,
        (
            f"systemctl show {SERVICE} "
            "--property=LoadState "
            "--property=ActiveState"
        )
    )

    return dict(
        line.split("=", 1)
        for line in output.splitlines()
        if "=" in line
    )


# ==================================================
# 9. CHECK SERVER STATUS
# ==================================================

def inspect(targets):

    lines = []
    actions = []

    for instance_id in targets:

        try:

            current_state = state(instance_id)

            lines.append(
                f"**{names[instance_id]}** "
                f"— EC2: **{current_state}**"
            )

            if current_state == "stopped":

                lines.append(
                    "Apache: unavailable while EC2 is stopped."
                )

                actions.append(
                    (instance_id, "EC2")
                )

            elif current_state == "running" and online(instance_id):

                apache_status = apache(instance_id)

                active_state = apache_status.get(
                    "ActiveState", "unknown"
                )

                load_state = apache_status.get(
                    "LoadState", "unknown"
                )

                lines.append(
                    f"Apache: **{active_state}**; "
                    f"unit: **{load_state}**."
                )

                if (
                    load_state == "loaded"
                    and active_state in ("inactive", "failed")
                ):
                    actions.append(
                        (instance_id, "Apache")
                    )

            else:

                lines.append(
                    "Apache: unknown; EC2 must be running "
                    "and Systems Manager Online."
                )

        except Exception as e:

            lines.append(
                f"{names[instance_id]}: check failed — {e}"
            )

    # ALB HEALTH CHECK

    if TARGET_GROUP_ARN:

        try:

            response = alb.describe_target_health(
                TargetGroupArn=TARGET_GROUP_ARN
            )

            for target in response["TargetHealthDescriptions"]:

                target_id = target["Target"]["Id"]

                if target_id in targets:

                    health = target["TargetHealth"]["State"]

                    lines.append(
                        f"ALB {names[target_id]}: **{health}**."
                    )

        except Exception as e:

            lines.append(
                f"ALB check failed: {e}"
            )

    # APPROVAL REQUEST

    if actions:

        instance_id, action = actions[0]

        st.session_state.pending = (
            instance_id,
            action,
            time.time() + 300
        )

        lines.append(
            f"Would you like me to start {action} "
            f"on **{names[instance_id]}**? "
            "Your approval is valid for five minutes "
            "and covers this action only."
        )

    return "\n\n".join(lines)


# ==================================================
# 10. APPROVED RECOVERY ACTION
# ==================================================

def recover(pending):

    if not pending:
        raise ValueError("No pending approval.")

    instance_id, action, expires = pending

    if (
        instance_id not in IDS
        or time.time() > expires
    ):
        raise ValueError(
            "Approval expired or target outside scope. "
            "Check again."
        )

    current_state = state(instance_id)

    # START EC2

    if action == "EC2":

        if current_state == "stopped":

            ec2.start_instances(
                InstanceIds=[instance_id]
            )

            ec2.get_waiter("instance_running").wait(
                InstanceIds=[instance_id],
                WaiterConfig={
                    "Delay": 5,
                    "MaxAttempts": 48
                }
            )

        elif current_state != "running":

            raise RuntimeError(
                f"EC2 is {current_state}; check again."
            )

        # WAIT FOR SSM

        for _ in range(24):

            if online(instance_id):
                break

            time.sleep(5)

        return (
            f"{names[instance_id]} is running. "
            "Apache will be checked separately."
        )

    # START APACHE

    if (
        action != "Apache"
        or current_state != "running"
        or not online(instance_id)
    ):
        raise ValueError(
            "Apache recovery requires running EC2 "
            "and Systems Manager Online."
        )

    apache_status = apache(instance_id)

    if apache_status.get("LoadState") != "loaded":

        raise ValueError(
            "Apache unit is unavailable."
        )

    if apache_status.get("ActiveState") == "active":

        return (
            "Apache is already active; "
            "no start command sent."
        )

    if apache_status.get("ActiveState") not in (
        "inactive",
        "failed"
    ):
        raise ValueError(
            "Apache state changed; check again."
        )

    shell(
        instance_id,
        (
            f"systemctl start {SERVICE} && "
            f"systemctl is-active {SERVICE}"
        )
    )

    return (
        f"Apache on {names[instance_id]} "
        "reports active after starting."
    )


# ==================================================
# 11. CHATBOT KEYWORD RULES
# ==================================================

HELP = (
    "Please specify a server name, "
    "or ask me to check both servers. "
    "I will ask before starting anything."
)

SCOPE = (
    "This is not under my scope. "
    "Please reach the AWS account administrator."
)


def parse(text):

    text = text.lower()[:2000]

    # BLOCK UNSUPPORTED OPERATIONS

    if re.search(
        r"\b(stop|terminate|delete|remove|reboot|shutdown|create)\b",
        text
    ):
        return "out_of_scope", []

    if text.strip() in ("", "hi", "hello", "help"):

        return "help", []

    # INSTANCE ID CHECK

    ids = re.findall(
        r"\bi-[0-9a-f]{8,17}\b",
        text
    )

    if any(instance_id not in IDS for instance_id in ids):

        return "out_of_scope", []

    # SERVER NUMBER CHECK

    numbers = []

    pattern = (
        r"\b(?:web|server)(?:[\s#-]*server)?"
        r"[\s#-]*(\d+(?:\s*(?:and|&|,)\s*\d+)*)\b"
    )

    for match in re.finditer(pattern, text):

        numbers += [
            int(number)
            for number in re.findall(
                r"\d+",
                match.group(1)
            )
        ]

    if any(number not in (1, 2) for number in numbers):

        return "out_of_scope", []

    picked = (
        ids
        + [IDS[number - 1] for number in numbers]
        + [
            instance_id
            for instance_id in IDS
            if names[instance_id].lower() in text
        ]
    )

    # CHECK REQUEST

    if not picked and not re.search(
        r"\b(check|status|health|healthy|ec2|instances?|"
        r"servers?|apache|httpd|website|alb|start|"
        r"restart|recover|down|running)\b",
        text
    ):
        return "out_of_scope", []

    return (
        "check",
        list(dict.fromkeys(picked)) or IDS
    )


# ==================================================
# 12. PROCESS USER REQUEST
# ==================================================

def request(text):

    intent, targets = parse(text)

    if intent == "check":

        return inspect(targets)

    if intent == "help":

        return HELP

    return SCOPE


# ==================================================
# 13. CHAT HISTORY AND SIDEBAR
# ==================================================

st.session_state.setdefault("messages", [])
st.session_state.setdefault("pending", None)

with st.sidebar:

    st.header("Server Information")

    for instance_id in IDS:

        st.subheader(names[instance_id])

        st.write(
            {
                key: value
                for key, value in tags.get(
                    instance_id, {}
                ).items()
                if key != "Name"
            }
            or "No additional tags"
        )

    if st.button("Clear chat / cancel approval"):

        st.session_state.messages = []
        st.session_state.pending = None

        st.rerun()


# DISPLAY CHAT HISTORY

for role, content in st.session_state.messages:

    st.chat_message(role).markdown(content)


# ==================================================
# 14. CHAT INPUT AND APPROVAL
# ==================================================

if text := st.chat_input(
    "Ask about your servers or Apache service"
):

    st.session_state.messages.append(
        ("user", text)
    )

    with st.chat_message("user"):

        st.markdown(text)

    with st.chat_message("assistant"):

        with st.spinner("Checking AWS..."):

            pending = st.session_state.pending

            # CONSUME APPROVAL BEFORE EXECUTION

            st.session_state.pending = None

            try:

                if text.strip().lower() == "approved":

                    if pending:

                        answer = (
                            recover(pending)
                            + "\n\n"
                            + inspect(IDS)
                        )

                    else:

                        answer = (
                            "No pending approval. "
                            "Please ask me to check again."
                        )

                elif text.strip().lower() == "cancel":

                    answer = "Pending recovery cancelled."

                else:

                    answer = request(text)

            except Exception as e:

                st.session_state.pending = None

                answer = (
                    f"Request could not be completed: {e}\n\n"
                    "Please check the status again before retrying."
                )

            st.markdown(answer)

    st.session_state.messages.append(
        ("assistant", answer)
    )

