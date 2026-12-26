FROM python:3.13-slim
WORKDIR /code
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY alembic.ini .
COPY alembic ./alembic
RUN useradd -m appuser
USER appuser
CMD ["fastapi", "run", "app/main.py", "--port", "8000"]