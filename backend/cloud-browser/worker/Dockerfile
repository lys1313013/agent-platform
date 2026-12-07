FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers DISPLAY=:0 HOME=/home/browser
WORKDIR /app
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends \
        tigervnc-standalone-server tigervnc-scraping-server openbox x11-utils xauth fonts-noto-cjk \
    && pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 browser && useradd --uid 10001 --gid browser --create-home browser \
    && mkdir -p /etc/chromium/policies/managed /etc/opt/chrome/policies/managed \
    && chmod -R a+rx /opt/pw-browsers
COPY chromium-policy.json /etc/chromium/policies/managed/aio.json
COPY chromium-policy.json /etc/opt/chrome/policies/managed/aio.json
COPY chromium-policy.json /etc/opt/chrome_for_testing/policies/managed/aio.json
COPY worker.py browser.py release_input.py entrypoint.sh openbox-rc.xml ./
USER 10001:10001
EXPOSE 8765
ENTRYPOINT ["/bin/sh", "/app/entrypoint.sh"]
