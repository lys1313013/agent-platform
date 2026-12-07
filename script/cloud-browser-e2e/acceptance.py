"""Seed a disposable platform and check the browser scenario's evidence."""

import argparse
import json
import os
from datetime import UTC, datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID


MODEL = "cloud-browser-e2e"
AGENT = "Cloud Browser Acceptance"
TOOLS = [f"cloud_browser_{name}" for name in (
    "open", "navigate", "observe", "request_help", "interact", "close",
)]


def request(base, path, data=None, method=None, token=None, *, event_stream=False):
    headers = {"Accept": "text/event-stream" if event_stream else "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        data = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = Request(base + path, data, headers, method=method)
    try:
        with urlopen(req, timeout=10) as response:
            if event_stream:
                return response.read(2_000_001).decode()
            return json.load(response)
    except HTTPError as error:
        raise SystemExit(f"{req.method} {path} failed with HTTP {error.code}") from None


def platform_token(args):
    auth = request(args.backend, "/api/auth/login", {
        "username_or_email": os.environ["CLOUD_BROWSER_PLATFORM_USER"],
        "password": os.environ["CLOUD_BROWSER_PLATFORM_PASSWORD"],
    })
    return auth["access_token"]


def seed(args):
    token = platform_token(args)
    prefix = "/api/admin/models"
    providers = request(args.backend, prefix + "/providers", token=token)
    provider = next((item for item in providers if item["name"] == AGENT), None)
    if provider is None:
        provider = request(args.backend, prefix + "/providers", {
            "name": AGENT, "provider_type": "openai",
            "base_url": args.fixture + "/v1", "api_key": "synthetic-acceptance-key",
        }, token=token)
    if provider["base_url"] != args.fixture + "/v1" or provider["provider_type"] != "openai":
        raise SystemExit("Existing acceptance provider has a different configuration")

    models = request(args.backend, prefix, token=token)
    model = next((item for item in models
                  if item["model_name"] == MODEL and item["provider_id"] == provider["id"]), None)
    if model is None:
        model = request(args.backend, prefix, {
            "provider_id": provider["id"], "name": AGENT, "model_name": MODEL,
        }, token=token)

    prefix = "/api/admin/agents"
    agents = request(args.backend, prefix, token=token)
    agent = next((item for item in agents if item["name"] == AGENT), None)
    config = {
        "name": AGENT, "model_id": model["id"], "enabled_tools": TOOLS,
        "enable_memory_extraction": False, "enable_auto_title": False,
        "enable_retry": False, "max_iterations": 8, "visibility": "private",
    }
    if agent is None:
        agent = request(args.backend, prefix, config, token=token)
    else:
        agent = request(args.backend, f"{prefix}/{agent['id']}", config, "PUT", token)
    print(json.dumps({"agent_id": agent["id"], "agent_name": AGENT}, ensure_ascii=False))


def inspect_replay(args, token, run_id, status, credentials, differences):
    raw = request(args.backend, f"/api/chat/runs/{run_id}/events?after=0",
                  token=token, event_stream=True)
    if len(raw) >= 2_000_001:
        differences.append(f"ChatRun {run_id} replay exceeds the audit limit")
        return 0
    events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
    if any(credential in raw or credential in json.dumps(events, ensure_ascii=False)
           for credential in credentials):
        differences.append(f"Synthetic credentials appear in ChatRun {run_id} replay")
    if not events or events[-1].get("type") != "run_status" or events[-1].get("status") != status:
        differences.append(f"ChatRun {run_id} replay did not complete with {status}")
    persisted = [event["sequence"] for event in events if event.get("replay")]
    if not persisted or persisted != list(range(1, events[-1].get("last_sequence", 0) + 1)):
        differences.append(f"ChatRun {run_id} replay is missing durable events")
    return len(persisted)


def verify(args):
    audit = request(args.fixture, "/audit")
    is_handoff = args.command in {"checkpoint", "checkpoint-control"}
    is_restore = args.command == "verify-restored"
    is_manual = args.command == "checkpoint-manual"
    expected = {
        "logins": 0 if is_handoff else 1, "actions": 0 if is_handoff else 1,
        "credential_leaks": 0, "failed_logins": 0, "call_open": 1, "call_navigate": 1,
        "call_observe": 1, "call_request_help": 0, "login_page_loads": 1,
        "call_interact": 0 if is_handoff else 1,
        "fresh_observations_used": 0 if is_handoff else 1,
    }
    expected.update({
        "restored_account_loads": int(is_restore), "restore_auth_failures": 0,
        "login-frame_timeout": 0, "action-frame_timeout": 0,
        "ticket_leaks": 0,
    })
    if is_manual:
        expected = {key: 0 for key in expected}
    expected["manual_page_loads"] = 1
    if args.gated and not is_manual:
        expected.update({"login-frame_waiting": 1, "login-frame_confirmed": 1})
        if not is_handoff:
            expected.update({"action-frame_waiting": 1, "action-frame_confirmed": 1})
    differences = [
        f"{key} expected {value}, got {audit.get(key, 0)}"
        for key, value in expected.items() if audit.get(key, 0) != value
    ]
    if not is_manual and not audit.get("model_requests"):
        differences.append("No model requests observed")
    token = platform_token(args)
    run = request(args.backend, f"/api/chat/sessions/{args.session_id}/run", token=token)
    browser = request(args.backend, f"/api/cloud-browser/chats/{args.session_id}/session", token=token)
    status = run.get("status") if run else None
    expected_status = "browser_handoff" if is_handoff else None if is_manual or is_restore else "completed"
    if status != expected_status:
        differences.append(f"Latest ChatRun expected {expected_status}, got {status}")
    expected_control = "human" if args.command == "checkpoint-control" else "waiting_user"
    if not browser:
        differences.append("Chat session has no cloud browser record")
    elif is_handoff and (browser.get("control") != expected_control or not browser.get("handoff_id")):
        differences.append(f"Cloud browser is not in {expected_control} at the original handoff")
    elif is_handoff and browser.get("reason") != "login":
        differences.append("The platform did not persist a login handoff")
    elif not is_handoff and not is_restore and not is_manual and (not run or browser.get("continuation_run_id") != run.get("id")):
        differences.append("Cloud browser handoff is not linked to latest ChatRun")
    if browser and browser.get("origins") != ["*"]:
        differences.append("Cloud browser session did not default to public website access")
    if (is_manual or is_restore) and browser and (
        (is_restore and browser["id"] == str(args.browser_id))
        or browser.get("handoff_id")
        or not browser.get("standalone")
        or browser.get("status") != "ready"
        or browser.get("control") != "human"
    ):
        differences.append("Expected a standalone browser under manual control, with a new ID for restoration")
    if browser and not is_handoff and not is_restore and not is_manual:
        if browser["id"] != str(args.browser_id):
            differences.append("Continuation did not retain the original browser instance")
        allowed = set(browser["allowed_actions"])
        if args.command == "verify":
            if browser["status"] != "preview" or allowed != {"view", "stop"}:
                differences.append("Completed continuation did not retain a read-only browser preview")
            remaining = datetime.fromisoformat(browser["expires_at"]) - datetime.now(UTC)
            if not 0 < remaining.total_seconds() <= 900:
                differences.append("Preview expiry is outside the 15-minute result window")
        elif browser["status"] != "closed" or browser["reason"] != "user_stopped" or allowed:
            differences.append("Manually stopped browser still has active status or actions")
        if args.command == "verify-closed" and browser.get("profile_snapshot_status") != "saved":
            differences.append("Closing the original browser did not save its persistent profile")
    replayed = {}
    if not is_handoff and not is_restore and not is_manual:
        detail = request(args.backend, f"/api/sessions/{args.session_id}", token=token)
        if not any(message.get("role") == "assistant" and "CLOUD_BROWSER_E2E_PASSED" in
                   (message.get("content") or "") for message in detail["messages"]):
            differences.append("The final acceptance response is absent from durable history")
        if not detail.get("browser_private"):
            differences.append("Chat was not persisted as browser-private")
        credentials = (
            os.environ["CLOUD_BROWSER_FIXTURE_USER"],
            os.environ["CLOUD_BROWSER_FIXTURE_PASSWORD"],
        )
        history = json.dumps(detail["messages"], ensure_ascii=False)
        if any(credential in history for credential in credentials):
            differences.append("Synthetic credentials appear in persisted private chat messages")
        if run and status == "completed":
            if str(args.source_run_id) == run["id"]:
                differences.append("Original ChatRun and continuation have the same ID")
            else:
                replayed["handoff"] = inspect_replay(
                    args, token, args.source_run_id, "browser_handoff", credentials, differences,
                )
                replayed["continuation"] = inspect_replay(
                    args, token, run["id"], "completed", credentials, differences,
                )
    print(json.dumps({"run": run.get("id") if run else None, "status": status,
                      "browser_status": browser.get("status") if browser else None,
                      "browser_control": browser.get("control") if browser else None,
                      "browser_id": browser.get("id") if browser else None,
                      "handoff_id": browser.get("handoff_id") if browser else None,
                      "handoff_reason": browser.get("reason") if browser else None,
                      "control_epoch": browser.get("control_epoch") if browser else None,
                      "profile_snapshot_status": browser.get("profile_snapshot_status") if browser else None,
                      "audit": audit, "replayed_events": replayed}, ensure_ascii=False, sort_keys=True))
    if differences:
        raise SystemExit("\n".join(differences))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=[
        "seed", "checkpoint-manual", "checkpoint", "checkpoint-control", "verify", "verify-closed", "verify-restored",
    ])
    parser.add_argument("--backend", default="http://127.0.0.1:18100")
    parser.add_argument("--fixture", default="http://127.0.0.1:18178")
    parser.add_argument("--session-id", type=UUID)
    parser.add_argument("--source-run-id", type=UUID)
    parser.add_argument("--browser-id", type=UUID)
    parser.add_argument("--gated", action="store_true")
    args = parser.parse_args()
    for address in (args.backend, args.fixture):
        url = urlsplit(address)
        if url.scheme != "http" or url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            parser.error("Use loopback addresses published by the disposable stack")
    # Administrative writes require an explicit opt-in for a disposable database.
    if args.command == "seed":
        if os.getenv("CLOUD_BROWSER_E2E_DISPOSABLE_STACK") != "1":
            parser.error("Set CLOUD_BROWSER_E2E_DISPOSABLE_STACK=1 for the disposable stack")
        request(args.fixture, "/health")
        seed(args)
    else:
        if not args.session_id:
            parser.error("--session-id is required")
        if args.command in {"verify", "verify-closed", "verify-restored"}:
            if not args.browser_id or (args.command != "verify-restored" and not args.source_run_id):
                parser.error("Pass the original --browser-id, and --source-run-id for initial-run audits")
            if not all(os.getenv(key) for key in (
                "CLOUD_BROWSER_FIXTURE_USER", "CLOUD_BROWSER_FIXTURE_PASSWORD",
            )):
                parser.error("Set both fixture credential environment variables for leak auditing")
        verify(args)


if __name__ == "__main__":
    main()
