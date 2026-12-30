FROM python:3.12-slim-bookworm

LABEL description="FB Studio — Low-RAM Playwright Facebook Page & Account Automation Web UI for Heroku Container Stack"

ARG DEBIAN_FRONTEND=noninteractive

ENV HOME=/tmp \
    TMPDIR=/tmp \
    FB_DATA_DIR=/tmp/fb_data \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOST=0.0.0.0 \
    PORT=8800 \
    LOW_RAM=1 \
    CHROME_JS_MAX_MB=256 \
    CHROME_RENDERER_LIMIT=1 \
    MALLOC_ARENA_MAX=2 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LC_ALL=C.UTF-8 \
    LANG=C.UTF-8 \
    TZ=Asia/Dhaka

WORKDIR /app

COPY requirements.txt ./
RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates tzdata libatomic1 fonts-lohit-beng-bengali && \
    pip install --no-cache-dir -r requirements.txt && \
    python -m playwright install chromium --with-deps && \
    chmod -R a+rX /ms-playwright && \
    rm -rf /var/lib/apt/lists/* /root/.cache /tmp/*

COPY fb.py fb_core.py fb_browser.py fb_ui.py fb_storage.py ui.html config.json cookies.example.json README.md ./

RUN useradd -m -u 10001 -s /bin/bash appuser && \
    mkdir -p /tmp/fb_data && \
    chmod 1777 /tmp/fb_data && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8800

HEALTHCHECK --interval=30s --timeout=8s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", 8800)}/health', timeout=5)" || exit 1

CMD ["python", "fb_ui.py"]
