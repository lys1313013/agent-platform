FROM node:26.15.1-bookworm-slim AS node-runtime

FROM python:3.13-slim-trixie

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers
WORKDIR /app

COPY requirements.txt .
# TigerVNC supplies the display, Noto CJK covers CJK text, and capture uses RFB instead of video recording.
# Replace Playwright's bundled Node before its first use, in the same layer as pip install.
RUN --mount=type=bind,from=node-runtime,source=/usr/local/bin/node,target=/tmp/driver-node \
    apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        ca-certificates fonts-noto-cjk libatomic1 openbox tigervnc-scraping-server \
        tigervnc-standalone-server x11-utils xauth \
    && pip install --no-cache-dir --no-compile --require-hashes -r requirements.txt \
    && driver="$(python -c 'from pathlib import Path; import playwright; print(Path(playwright.__file__).parent / "driver" / "node")')" \
    && test -x "$driver" && install -m 0755 /tmp/driver-node "$driver" \
    && test "$("$driver" --version)" = "v26.15.1" \
    && python -m playwright install --with-deps --no-shell chromium \
    && apt-get purge -y --auto-remove xvfb fonts-ipafont-gothic fonts-wqy-zenhei \
    && find "$PLAYWRIGHT_BROWSERS_PATH" -mindepth 1 -maxdepth 1 -type d -name "ffmpeg-*" -exec rm -rf {} + \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 browser \
    && useradd --uid 10001 --gid browser --create-home browser \
    && chmod -R a+rx /opt/pw-browsers

COPY node/app.py node/egress.py node/identity.py node/profile_store.py ./
COPY worker/browser.py worker/worker.py worker/release_input.py worker/entrypoint.sh \
    worker/openbox-rc.xml worker/chromium-seccomp.json ./
COPY worker/chromium-policy.json /etc/chromium/policies/managed/agent-platform.json
COPY worker/chromium-policy.json /etc/opt/chrome/policies/managed/agent-platform.json
COPY worker/chromium-policy.json /etc/opt/chrome_for_testing/policies/managed/agent-platform.json

USER 10001:10001
CMD ["python", "/app/app.py"]
