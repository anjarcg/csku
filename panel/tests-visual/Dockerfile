# Image harness uji visual panel umkmku.
# Basis playwright/python TIDAK memuat paket Python `playwright` (hanya browser +
# libs sistem; chromium sudah baked-in di /ms-playwright). Jadi kita pasang paket
# `playwright` + pytest, lalu salin aplikasi panel ke /app.
ARG BASE_IMAGE=mcr.microsoft.com/playwright/python:v1.48.0-jammy
FROM ${BASE_IMAGE}

# playwright==1.48.0 cocok dengan chromium-1140 di image ini (JANGAN `playwright install`).
RUN pip install --no-cache-dir playwright==1.48.0 pytest==8.3.3

# Dependensi runtime panel (fastapi/uvicorn/jinja2/httpx/...) agar mode ISOLASI
# bisa menjalankan server salinan (app.main:app) di dalam container.
COPY requirements-panel.txt /tmp/requirements-panel.txt
RUN pip install --no-cache-dir -r /tmp/requirements-panel.txt

# Kode panel (main.py + templates) -> /app. Uvicorn: app.main:app, cwd=/app.
COPY app/ /app/

WORKDIR /opt/harness
ENV PYTHONUNBUFFERED=1
