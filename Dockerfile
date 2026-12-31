FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

# FFmpeg لدمج الصوت والفيديو + شهادات HTTPS
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py index.html sw.js shortcut.html manifest.json apple-touch-icon.png icon-192.png icon-512.png favicon.png ./

# مستخدم غير root
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /tmp/nazzilha \
    && chown -R appuser:appuser /app /tmp/nazzilha
USER appuser
ENV DOWNLOAD_TMP_DIR=/tmp/nazzilha

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/api/health', timeout=4)"

# يحترم $PORT (Render يمرّره تلقائيًا)
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
