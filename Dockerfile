# Downloadivo - High-Performance Universal Media Downloader
# Render.com / Cloud Docker Image
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HEADLESS=1 \
    PORT=10000 \
    DOWNLOAD_DIR=/tmp/downloads \
    EPHEMERAL_STORAGE=1

# Install system dependencies: FFmpeg + curl + ca-certificates
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Bundle Deno 2.x JS runtime for zero-latency yt-dlp YouTube EJS solving
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

# Install Python requirements
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

# Copy source code, web UI, and slim assets
COPY main.py index.html onboarding.html Downloadivo_v6.2.0.apk /app/
COPY assets /app/assets

# Create download cache directory
RUN mkdir -p /tmp/downloads

EXPOSE 10000

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1 --proxy-headers"]
