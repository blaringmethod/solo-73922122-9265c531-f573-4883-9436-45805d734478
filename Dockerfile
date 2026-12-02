FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DB_PATH=/data/packing.db

WORKDIR /app

# Install dependencies first so the image layer is cached across code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Application code (matching core + pairing workflow + packing verification).
COPY app ./app

# SQLite database lives on a mounted volume so box records survive restarts.
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# Single worker: the Store/PackingStore serialize writes in-process with
# BEGIN IMMEDIATE; the compose healthcheck probes /health.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
