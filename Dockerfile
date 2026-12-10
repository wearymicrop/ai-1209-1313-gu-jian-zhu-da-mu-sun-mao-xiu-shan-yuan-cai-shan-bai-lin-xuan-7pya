FROM python:3.11-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

COPY src /app/src
COPY data /app/data
COPY tests /app/tests
COPY pyproject.toml requirements.txt /app/

EXPOSE 8000
CMD ["python", "-m", "timber_select.cli", "serve", "--host", "0.0.0.0", "--port", "8000"]
