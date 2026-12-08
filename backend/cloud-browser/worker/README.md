# Cloud browser session worker

Build from the repository root.

```sh
docker build -t agent-platform-browser:local backend/cloud-browser
```

The browser node starts the worker and the egress proxy from its running image ID. Each worker belongs to one browser session and runs as UID/GID 10001 with Chromium's user-namespace sandbox enabled. The node supplies the seccomp profile (from [Playwright](https://github.com/microsoft/playwright/blob/main/utils/docker/seccomp_profile.json)), a private network with no direct public egress, an HTTP(S) egress proxy, a token, and temporary writable mounts for `/tmp` and `/home/browser`. The worker accepts a list of explicit HTTP(S) origins, or `["*"]` for all destinations allowed by egress. An empty list allows no website. Do not publish worker port 8765 or the loopback VNC sockets. This image cannot substitute for a network egress boundary.

The worker starts in epoch 1, in agent mode. All requests use the node-generated `Authorization: Bearer ...`. `POST /control` accepts a target epoch, exactly one ahead of the current epoch, or an idempotent retry of the already active epoch/mode. Only agent mode accepts agent commands and view streams. Human mode accepts a single writable stream per epoch, and paused mode accepts neither. A move to agent mode fails if the active tab cannot be determined or if the page still shows a sensitive form. Agent operations do not expose raw JavaScript evaluation.

A managed profile requires `CLOUD_BROWSER_MANAGED_PROFILE=1` and `CLOUD_BROWSER_PROFILE_DIR` under a node-controlled temporary mount. The node streams a validated tar to `POST /restore-profile?epoch=1` before `POST /start-browser`. `POST /quiesce` closes Chromium cleanly and prevents commands and streams from resuming, so the node can collect it using `GET /export-profile?epoch=N`. Supply the current epoch in both requests.

Run isolated ownership tests in this directory.

```sh
uv run --no-project --with-requirements ../requirements.txt python -m unittest test_worker -v
```
