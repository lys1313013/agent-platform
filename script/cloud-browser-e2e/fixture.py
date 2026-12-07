"""Isolated synthetic login site and OpenAI Chat Completions fixture."""

import argparse
import html
import json
import os
import re
import secrets
import threading
from collections import Counter
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


MODEL = "cloud-browser-e2e"
MARKER = "CLOUD_BROWSER_E2E"
GATED_MARKER = "CLOUD_BROWSER_E2E_GATED"
DONE = "CLOUD_BROWSER_E2E_PASSED"
BUTTON = "Record one action"
LOCK = threading.Lock()
GATES = {name: threading.Event() for name in ("login-frame", "action-frame")}
ACCOUNTS = set()
EVENTS = Counter()
STATE = {}
TARGET_ORIGIN = ""


def items(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from items(child)
    elif isinstance(value, list):
        for child in value:
            yield from items(child)
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except ValueError:
            return
        yield from items(parsed)


def observation(messages):
    for message in reversed(messages):
        if message["role"] not in {"tool", "system", "user"}:
            continue
        content = message.get("content")
        if isinstance(content, str):
            # Internal continuation notes may wrap the observation in prose.
            matches = [match.start() for match in re.finditer(r"\{", content)]
            for start in matches:
                try:
                    value, _ = json.JSONDecoder().raw_decode(content[start:])
                except ValueError:
                    continue
                found = observation_in(value)
                if found:
                    return found
        found = observation_in(content)
        if found:
            return found
    return None


def observation_in(value):
    for item in items(value):
        handle = item.get("observation_handle")
        if not handle or urlsplit(item.get("url", "")).path != "/signed-in":
            continue
        for element in items(item):
            if element.get("ref") and BUTTON in json.dumps(element, ensure_ascii=False):
                return handle, element["ref"]
        # Worker snapshots may contain an accessibility tree represented as text.
        for line in json.dumps(item, ensure_ascii=False).replace("\\n", "\n").splitlines():
            if BUTTON in line:
                match = re.search(r"\bref(?:=|:\s*)[\"']?([\w:-]+)", line)
                if match:
                    return handle, match[1]
    return None


def wait_for_viewer(payload, gate):
    if GATED_MARKER not in payload:
        return True
    with LOCK:
        EVENTS[f"{gate}_waiting"] += 1
    if GATES[gate].wait(timeout=40):
        return True
    with LOCK:
        EVENTS[f"{gate}_timeout"] += 1
    return False


def decide(body):
    messages = body.get("messages", [])
    # Inspect every request, including auxiliary title or summary requests. Report
    # only aggregate counts, so credentials never enter fixture logs.
    payload = json.dumps(body, ensure_ascii=False)
    with LOCK:
        EVENTS["model_requests"] += 1
        credential_leak = any(secret in payload for secret in STATE.values())
        ticket_leak = any(ticket in payload for ticket in ACCOUNTS)
        if credential_leak or ticket_leak:
            EVENTS["credential_leaks"] += int(credential_leak)
            EVENTS["ticket_leaks"] += int(ticket_leak)
            return "Credential exposure detected", None
    tools = {
        tool.get("function", {}).get("name") for tool in body.get("tools") or []
    }
    if MARKER not in payload or "cloud_browser_open" not in tools:
        return "Cloud browser acceptance", None
    calls = set()
    for message in messages:
        for call in message.get("tool_calls") or []:
            calls.add(call["function"]["name"])

    def tool(name, args):
        full_name = f"cloud_browser_{name}"
        if full_name not in tools:
            return f"Acceptance failed: unavailable tool {full_name}", None
        with LOCK:
            EVENTS[f"call_{name}"] += 1
        return None, {
            "index": 0, "id": f"call_e2e_{name}_{secrets.token_hex(4)}",
            "type": "function", "function": {"name": full_name, "arguments": json.dumps(args)},
        }

    if "cloud_browser_interact" in calls:
        with LOCK:
            count = EVENTS["actions"]
        if count != 1:
            return "Acceptance failed: expected exactly one site action", None
        if not wait_for_viewer(payload, "action-frame"):
            return "Acceptance failed: read-only action frame was not confirmed", None
        return DONE, None
    fresh = observation(messages)
    if fresh:
        with LOCK:
            EVENTS["fresh_observations_used"] += 1
        handle, ref = fresh
        return tool("interact", {
            "observation_handle": handle, "action": "click", "ref": ref,
            "purpose": "ordinary",
        })
    if "cloud_browser_open" not in calls:
        return tool("open", {})
    if "cloud_browser_navigate" not in calls:
        return tool("navigate", {"url": TARGET_ORIGIN + "/login"})
    if "cloud_browser_observe" not in calls:
        if not wait_for_viewer(payload, "login-frame"):
            return "Acceptance failed: read-only login frame was not confirmed", None
        return tool("observe", {"mode": "sync"})
    return "Acceptance failed: expected a login handoff or a fresh signed-in observation", None


def page(title, content):
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title>
<style>
body {{ font: 20px system-ui; background: #eef4f7; color: #102f42; padding: 3rem; }}
main {{ background: white; max-width: 34rem; padding: 2rem; border-radius: 12px; }}
label {{ display: block; margin-top: 1rem; }}
input, button {{ font: inherit; margin-top: .4rem; padding: .5rem; }}
button {{ display: block; background: #126e63; color: white; border: 0; border-radius: 6px; margin-top: 1.5rem; }}
</style><main><h1>{title}</h1>{content}</main></html>""".encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send(self, status, content=b"", content_type="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(content)

    def json(self, data, status=200):
        self.send(status, json.dumps(data).encode())

    def authenticated(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        ticket = cookie.get("fixture_session")
        with LOCK:
            return bool(ticket and ticket.value in ACCOUNTS)

    def html(self, title, content, status=200):
        self.send(status, page(title, content), "text/html; charset=utf-8")

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            return self.json({"ok": True, "target_origin": TARGET_ORIGIN})
        if path == "/audit":
            with LOCK:
                report = dict(EVENTS)
            return self.json(report)
        if path == "/v1/models":
            return self.json({"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        if path == "/manual-checkpoint":
            with LOCK:
                EVENTS["manual_page_loads"] += 1
            return self.html("Synthetic manual browser ready", "<p>Manual navigation before sending a chat message.</p>")
        if path == "/login":
            with LOCK:
                EVENTS["login_page_loads"] += 1
            return self.html("Synthetic sign in", """
<form action="/login" method="post" autocomplete="off">
<label for="account">Test account</label><input id="account" name="account" type="text" required>
<label for="password">Test password</label><input id="password" name="password" type="password" required>
<button type="submit">Sign in</button></form>""")
        if path == "/signed-in":
            restoring = parse_qs(urlsplit(self.path).query).get("profile_recovery") == ["1"]
            if not self.authenticated():
                if restoring:
                    with LOCK:
                        EVENTS["restore_auth_failures"] += 1
                return self.html("Synthetic sign in required", '<a href="/login">Sign in</a>', 401)
            title = "Synthetic account signed in"
            if restoring:
                with LOCK:
                    EVENTS["restored_account_loads"] += 1
                title = "Synthetic account restored"
            return self.html(title, f"""
<form action="/record" method="post"><button type="submit">{BUTTON}</button></form>""")
        self.send(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length > 2_000_000:
            return self.send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        raw = self.rfile.read(length)
        path = urlsplit(self.path).path
        if path.startswith("/viewer-checkpoints/"):
            gate = path.removeprefix("/viewer-checkpoints/")
            with LOCK:
                waiting = gate in GATES and EVENTS[f"{gate}_waiting"] == 1
                if waiting and not GATES[gate].is_set() and not EVENTS[f"{gate}_timeout"]:
                    EVENTS[f"{gate}_confirmed"] += 1
                    GATES[gate].set()
                    confirmed = True
                else:
                    confirmed = False
            return self.json({"confirmed": confirmed}, 200 if confirmed else 409)
        if path == "/login":
            form = parse_qs(raw.decode())
            if (
                form.get("account") != [STATE["username"]]
                or form.get("password") != [STATE["password"]]
            ):
                with LOCK:
                    EVENTS["failed_logins"] += 1
                return self.html("Sign in failed", '<a href="/login">Try again</a>', 403)
            with LOCK:
                token = secrets.token_urlsafe(24)
                ACCOUNTS.add(token)
                EVENTS["logins"] += 1
            return self.send(303, headers={
                "Location": "/signed-in",
                "Set-Cookie": f"fixture_session={token}; Path=/; Max-Age=1800; HttpOnly; SameSite=Strict",
            })
        if path == "/record" and self.authenticated():
            with LOCK:
                EVENTS["actions"] += 1
                count = EVENTS["actions"]
            return self.html("Synthetic action recorded", f"<p>Recorded actions: {html.escape(str(count))}</p>")
        if path == "/v1/chat/completions":
            return self.completion(json.loads(raw))
        self.send(HTTPStatus.NOT_FOUND)

    def completion(self, body, *, decision=None):
        content, call = decide(body) if decision is None else decision
        identity = {
            "id": "chatcmpl-e2e", "model": MODEL, "created": 1,
        }
        if not body.get("stream"):
            message = {"role": "assistant", "content": content}
            if call:
                message["tool_calls"] = [{key: value for key, value in call.items() if key != "index"}]
            return self.json({
                **identity, "object": "chat.completion",
                "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if call else "stop"}],
            })
        deltas = [
            ({"role": "assistant"}, None),
            ({"tool_calls": [call]} if call else {"content": content}, None),
            ({}, "tool_calls" if call else "stop"),
        ]
        chunks = [
            "data: " + json.dumps({
                **identity, "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
            }) + "\n\n"
            for delta, reason in deltas
        ]
        self.send(200, ("".join(chunks) + "data: [DONE]\n\n").encode(), "text/event-stream")


def main():
    global TARGET_ORIGIN
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18178)
    parser.add_argument("--target-origin", required=True)
    args = parser.parse_args()
    TARGET_ORIGIN = args.target_origin.rstrip("/")
    STATE.update(
        username=os.environ["CLOUD_BROWSER_FIXTURE_USER"],
        password=os.environ["CLOUD_BROWSER_FIXTURE_PASSWORD"],
    )
    if len(set(STATE.values())) != 2 or any(
        not re.fullmatch(r"[A-Za-z0-9-]{12,}", value) for value in STATE.values()
    ):
        parser.error("Use distinct synthetic credentials with at least twelve ASCII letters, digits or hyphens")
    with ThreadingHTTPServer((args.listen, args.port), Handler) as server:
        print(f"Fixture listening on {args.listen}:{args.port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
