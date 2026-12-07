import importlib.util
from pathlib import Path

import pytest

from agent_platform.cloud_browser.runtime import CloudBrowserRuntimeError, get_runtime

PROXY_PATH = Path(__file__).resolve().parents[1] / "cloud-browser" / "node" / "egress.py"
_spec = importlib.util.spec_from_file_location("cloud_browser_egress", PROXY_PATH)
assert _spec is not None and _spec.loader is not None
egress = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(egress)


@pytest.mark.parametrize(
    "ip",
    [
        "0.0.0.0",
        "10.0.0.1",
        "100.64.0.1",
        "127.0.0.1",
        "168.63.129.16",
        "169.254.169.254",
        "172.16.0.1",
        "192.168.0.1",
        "192.0.2.1",
        "198.18.0.42",
        "224.0.0.1",
        "::1",
        "::ffff:8.8.8.8",
        "fc00::1",
        "fe80::1",
        "ff01::1",
        "64:ff9b::a9fe:a9fe",
        "2002:a9fe:a9fe::1",
    ],
)
def test_proxy_denies_nonpublic_destinations(ip):
    assert not egress.allowed(ip)


@pytest.mark.parametrize("ip", ["1.1.1.1", "2606:4700:4700::1111"])
def test_proxy_allows_public_destinations(ip):
    assert egress.allowed(ip)


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ("", []),
        ("1.1.1.1", ["1.1.1.1"]),
        ("10.0.0.53, 2606:4700:4700::1111", ["10.0.0.53", "2606:4700:4700::1111"]),
    ],
)
def test_proxy_parses_optional_dns_servers(setting, expected):
    assert egress.parse_dns_servers(setting) == expected


@pytest.mark.parametrize(
    "setting",
    [
        "dns.example.com",
        "1.1.1.1:53",
        "1.1.1.1,",
        "10.0.0.0/8",
        "fe80::1%eth0",
        "0.0.0.0",
        "127.0.0.11",
        "224.0.0.1",
    ],
)
def test_proxy_rejects_invalid_dns_settings(setting):
    with pytest.raises(ValueError, match="CLOUD_BROWSER_EGRESS_DNS"):
        egress.parse_dns_servers(setting)


@pytest.mark.parametrize(
    ("target", "connect"),
    [
        (b"http://example.com:81/", False),
        (b"http://example.com:443/", False),
        (b"http://name:password@example.com/", False),
        (b"file://example.com/etc/passwd", False),
        (b"example.com:8080", True),
        (b"example.com:443/path", True),
    ],
)
def test_proxy_rejects_unsupported_targets(target, connect):
    with pytest.raises(ValueError):
        egress.destination(target, connect)


@pytest.mark.asyncio
async def test_proxy_rejects_mixed_dns_answers_before_dial(monkeypatch):
    async def resolve(*args, **kwargs):
        return [(None, None, None, "", ("1.1.1.1", 443)), (None, None, None, "", ("10.0.0.1", 443))]

    monkeypatch.setattr(egress.asyncio.get_running_loop(), "getaddrinfo", resolve)
    with pytest.raises(ValueError, match="forbidden destination"):
        await egress.dial("example.com", 443)


@pytest.mark.asyncio
async def test_runtime_is_opt_in_and_misconfiguration_fails_closed(monkeypatch):
    monkeypatch.delenv("CLOUD_BROWSER_ENABLED", raising=False)
    monkeypatch.delenv("CLOUD_BROWSER_NODE_URL", raising=False)
    monkeypatch.delenv("CLOUD_BROWSER_NODE_TOKEN", raising=False)
    with pytest.raises(CloudBrowserRuntimeError, match="cloud_browser_disabled"):
        await get_runtime().stop("63854cba-3c9a-4ab6-b498-51aa7b7df86b")
    monkeypatch.setenv("CLOUD_BROWSER_ENABLED", "true")
    with pytest.raises(CloudBrowserRuntimeError, match="cloud_browser_node_not_configured"):
        await get_runtime().stop("63854cba-3c9a-4ab6-b498-51aa7b7df86b")


@pytest.mark.asyncio
async def test_implicit_public_scope_is_rejected_before_node_request(monkeypatch):
    monkeypatch.setenv("CLOUD_BROWSER_ENABLED", "true")
    monkeypatch.delenv("CLOUD_BROWSER_NODE_URL", raising=False)
    monkeypatch.delenv("CLOUD_BROWSER_NODE_TOKEN", raising=False)
    runtime = get_runtime()
    session_id = "63854cba-3c9a-4ab6-b498-51aa7b7df86b"
    for origins in ([], ["*", "https://example.com"]):
        with pytest.raises(CloudBrowserRuntimeError, match="cloud_browser_invalid_origins"):
            await runtime.ensure(session_id, 1, origins)
    with pytest.raises(CloudBrowserRuntimeError, match="cloud_browser_node_not_configured"):
        await runtime.ensure(session_id, 1, ["*"])
