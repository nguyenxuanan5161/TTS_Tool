FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Ho_Chi_Minh \
    VBEE_HOST=0.0.0.0 \
    VBEE_PORT=5055 \
    VBEE_OPEN_BROWSER=false

WORKDIR /app

# Install ffmpeg (for audio merging & watermark removal) and curl (for healthcheck)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p data output temp logs

EXPOSE 5055

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:5055/health || exit 1

# Must run with 1 worker + multiple threads because TTSQueueService worker & SSE subscribers live in-process
CMD ["gunicorn", "--bind", "0.0.0.0:5055", "--workers", "1", "--threads", "8", "--timeout", "180", "--graceful-timeout", "30", "--access-logfile", "-", "--error-logfile", "-", "wsgi:app"]
