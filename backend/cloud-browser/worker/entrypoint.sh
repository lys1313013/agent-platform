#!/bin/sh
set -eu
umask 077
: "${CLOUD_BROWSER_WORKER_TOKEN:?Missing worker token}"
: "${CLOUD_BROWSER_PROXY:?Missing managed browser egress proxy}"
export HOME=/home/browser DISPLAY=:0
export XAUTHORITY="$HOME/.Xauthority"
touch "$XAUTHORITY"
xauth add "$DISPLAY" MIT-MAGIC-COOKIE-1 "$(python -c 'import secrets; print(secrets.token_hex(16))')"
# TigerVNC requires an RFB endpoint while initializing the X display.
# Bind a private Unix socket and remove its path before starting Chromium.
display_socket=/tmp/agent-platform-display.rfb
Xtigervnc "$DISPLAY" -auth "$XAUTHORITY" -geometry 1280x800 -depth 24 -nolisten tcp \
    -rfbport -1 -rfbunixpath "$display_socket" -SecurityTypes None \
    -AcceptKeyEvents=0 -AcceptPointerEvents=0 -AcceptSetDesktopSize=0 -AcceptCutText=0 -SendCutText=0 &
display_pid=$!
for i in $(seq 1 100); do
    if [ -S "$display_socket" ] && xdpyinfo >/dev/null 2>&1; then break; fi
    kill -0 "$display_pid"
    sleep 0.1
done
xdpyinfo >/dev/null
rm "$display_socket"
openbox --config-file /app/openbox-rc.xml &
X0tigervnc -display "$DISPLAY" -localhost -rfbport 5901 -SecurityTypes None \
    -AcceptKeyEvents=0 -AcceptPointerEvents=0 -AcceptSetDesktopSize=0 -AcceptCutText=0 -SendCutText=0 \
    -AlwaysShared -FrameRate 20 &
exec uvicorn worker:app --host 0.0.0.0 --port 8765 --no-access-log --ws-max-size 131072
