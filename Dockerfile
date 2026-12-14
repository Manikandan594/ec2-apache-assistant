
FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir \
    'boto3>=1.40,<2' \
    'streamlit>=1.40,<2' \
    'python-dotenv>=1,<2' \
    && useradd --create-home appuser

COPY --chown=appuser:appuser agent.py .env /app/

RUN chmod 600 /app/.env

USER appuser

EXPOSE 8501

CMD ["python", "-c", "import os; from dotenv import load_dotenv; load_dotenv('/app/.env', interpolate=False); os.execvp('streamlit', ['streamlit', 'run', '/app/agent.py', '--server.address=0.0.0.0', '--server.port=' + os.getenv('PORT', '8501'), '--server.headless=true'])"]

