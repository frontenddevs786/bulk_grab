FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    BULK_GRAB_SERVER_MODE=1

# ffmpeg: joins video + audio and makes MP3 files
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-server.txt .
RUN pip install -r requirements-server.txt

COPY . .

# ONE worker with many threads: link preparation and the live status live in memory, so it must be one
# process. Every file being sent to a browser holds one thread while it streams, hence 32 threads.
# Railway gives the port in $PORT.
CMD ["sh", "-c", "gunicorn app:app --bind 0.0.0.0:${PORT:-8080} --worker-class gthread --workers 1 --threads 32 --timeout 120 --access-logfile -"]
