# syntax=docker/dockerfile:1
# ONNX-only образ: без torch (~300 МБ вместо ~2.5 ГБ).
# Веса не запекаются в образ, а монтируются или скачиваются на этапе сборки.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MODEL_ONNX=/models/model.onnx

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt && pip install --no-cache-dir rembg

COPY model.py net.py predictor.py app.py ./

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=5 \
    CMD curl -fsS http://localhost:8000/healthz || exit 1

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
