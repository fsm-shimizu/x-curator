FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir cryptography

COPY src /app/src
COPY config /app/config

ENV PYTHONPATH=/app/src \
    X_CURATOR_DATA_DIR=/app/data \
    X_CURATOR_CONFIG_DIR=/app/config \
    PYTHONUNBUFFERED=1

EXPOSE 8781

CMD ["python3", "-m", "x_curator", "serve", "--host", "0.0.0.0", "--port", "8781", "--scheduler"]
