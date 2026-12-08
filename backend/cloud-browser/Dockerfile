FROM python:3.13-slim-trixie

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers
WORKDIR /app

COPY requirements.txt .
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        ca-certificates fonts-noto-cjk openbox tigervnc-scraping-server \
        tigervnc-standalone-server x11-utils xauth \
    && pip install --no-cache-dir --require-hashes -r requirements.txt \
    && python -m playwright install --with-deps --no-shell chromium \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 browser \
    && useradd --uid 10001 --gid browser --create-home browser \
    && chmod -R a+rx /opt/pw-browsers

COPY node/app.py node/egress.py node/profile_store.py ./
COPY worker/browser.py worker/worker.py worker/release_input.py worker/entrypoint.sh \
    worker/openbox-rc.xml worker/chromium-seccomp.json ./
COPY worker/chromium-policy.json /etc/chromium/policies/managed/aio.json
COPY worker/chromium-policy.json /etc/opt/chrome/policies/managed/aio.json
COPY worker/chromium-policy.json /etc/opt/chrome_for_testing/policies/managed/aio.json

USER 10001:10001
CMD ["python", "/app/app.py"]
