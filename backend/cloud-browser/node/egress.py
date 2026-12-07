"""An HTTP forward proxy with pinned, public-only TCP connections."""

import asyncio
import ipaddress
import os
import re
import socket
from urllib.parse import urlsplit

HEADER_LIMIT = 32 * 1024
BODY_LIMIT = 32 * 1024 * 1024
PUBLIC_PORTS = {80, 443}
TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
DENIED = tuple(
    ipaddress.ip_network(value.strip())
    for value in os.environ.get("CLOUD_BROWSER_DENY_CIDRS", "").split(",")
    if value.strip()
)
# Avoid IPv6 transition/NAT64 addresses even on hosts with a native IPv6 egress.
TRANSITION = tuple(
    ipaddress.ip_network(value)
    for value in ("168.63.129.16/32", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")
)


def parse_dns_servers(value: str) -> list[str]:
    if not value.strip():
        return []
    servers = []
    for item in value.split(","):
        try:
            address = ipaddress.ip_address(item.strip())
            if "%" in item or address.is_unspecified or address.is_multicast or address.is_loopback:
                raise ValueError
        except ValueError as exc:
            raise ValueError(
                "CLOUD_BROWSER_EGRESS_DNS must contain comma-separated DNS server IP addresses"
            ) from exc
        servers.append(str(address))
    return servers


def allowed(value: str) -> bool:
    address = ipaddress.ip_address(value)
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and getattr(address, "ipv4_mapped", None) is None
        and not any(address in network for network in (*TRANSITION, *DENIED))
    )


async def dial(host: str, port: int):
    if port not in PUBLIC_PORTS or not host or "%" in host:
        raise ValueError("forbidden destination")
    loop = asyncio.get_running_loop()
    addresses = await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP), 5
    )
    if not addresses or any(not allowed(sockaddr[0]) for _, _, _, _, sockaddr in addresses):
        raise ValueError("forbidden destination")
    for family, typ, proto, _, sockaddr in addresses:
        sock = socket.socket(family, typ, proto)
        sock.setblocking(False)
        try:
            await asyncio.wait_for(loop.sock_connect(sock, sockaddr), 4)
            if not allowed(sock.getpeername()[0]):
                raise ValueError("forbidden peer")
            return await asyncio.open_connection(sock=sock)
        except OSError:
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise OSError("unreachable destination")


def destination(target: bytes, connect: bool):
    value = target.decode("ascii")
    url = urlsplit("//" + value if connect else value)
    if (
        url.username is not None
        or url.password is not None
        or url.fragment
        or not url.hostname
        or (connect and (url.path or url.query or url.port != 443))
        or (not connect and (url.scheme not in {"http", "ws"} or url.port not in {None, 80}))
    ):
        raise ValueError("invalid destination")
    return url


async def pump(source, target):
    while data := await asyncio.wait_for(source.read(65536), 300):
        target.write(data)
        await asyncio.wait_for(target.drain(), 30)


async def relay(left_reader, left_writer, right_reader, right_writer):
    tasks = {
        asyncio.create_task(pump(left_reader, right_writer)),
        asyncio.create_task(pump(right_reader, left_writer)),
    }
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def handle(reader, writer):
    remote = None
    sent = False
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
        if len(head) > HEADER_LIMIT:
            raise ValueError("headers too large")
        start, *lines = head[:-4].split(b"\r\n")
        method, target, version = start.split(b" ")
        if not TOKEN.fullmatch(method) or version not in {b"HTTP/1.0", b"HTTP/1.1"}:
            raise ValueError("invalid request")
        tunnel = method == b"CONNECT"
        url = destination(target, tunnel)
        headers = {}
        for line in lines:
            key, value = line.split(b":", 1)
            key = key.lower()
            if not TOKEN.fullmatch(key) or any((c < 32 and c != 9) or c == 127 for c in value):
                raise ValueError("invalid header")
            value = value.strip()
            if key in headers:
                if key in (b"content-length", b"transfer-encoding", b"host", b"upgrade"):
                    raise ValueError("ambiguous header")
                headers[key] += b", " + value
            else:
                headers[key] = value
        if b"transfer-encoding" in headers or b"expect" in headers:
            raise ValueError("unsupported request framing")
        length_value = headers.get(b"content-length", b"0")
        if not length_value.isdigit() or len(length_value) > 9:
            raise ValueError("invalid content length")
        length = int(length_value)
        if length > BODY_LIMIT or (tunnel and length):
            raise ValueError("invalid body length")
        upstream, remote = await asyncio.wait_for(dial(url.hostname, url.port or 80), 15)
        if tunnel:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            sent = True
            # Chromium uses TLS for HTTPS/WSS CONNECT. Do not carry plaintext protocols.
            record = await asyncio.wait_for(reader.readexactly(5), 10)
            if record[:2] != b"\x16\x03" or not (0 < int.from_bytes(record[3:], "big") <= 18432):
                return
            remote.write(record)
            await relay(reader, writer, upstream, remote)
            return
        path = (url.path or "/") + ("?" + url.query if url.query else "")
        websocket = method == b"GET" and headers.get(b"upgrade", b"").lower() == b"websocket"
        connection = {item.strip().lower() for item in headers.get(b"connection", b"").split(b",")}
        excluded = {
            b"connection",
            b"proxy-connection",
            b"proxy-authorization",
            b"proxy-authenticate",
            b"host",
            b"upgrade",
            b"te",
            b"trailer",
            b"keep-alive",
            b"content-length",
        } | connection
        remote.write(method + b" " + path.encode("ascii") + b" HTTP/1.1\r\n")
        remote.write(b"Host: " + url.netloc.encode("ascii") + b"\r\n")
        if websocket:
            remote.write(b"Connection: Upgrade\r\nUpgrade: websocket\r\n")
        else:
            remote.write(b"Connection: close\r\n")
        if b"content-length" in headers:
            remote.write(b"Content-Length: " + length_value + b"\r\n")
        for key, value in headers.items():
            if key not in excluded:
                remote.write(key + b": " + value + b"\r\n")
        remote.write(b"\r\n")
        await remote.drain()
        while length:
            chunk = await asyncio.wait_for(reader.readexactly(min(length, 65536)), 30)
            remote.write(chunk)
            await remote.drain()
            length -= len(chunk)
        sent = True
        if websocket:
            # No client bytes beyond the request until the upstream confirms Upgrade.
            response = await asyncio.wait_for(upstream.readuntil(b"\r\n\r\n"), 30)
            writer.write(response)
            await writer.drain()
            if response.split(b"\r\n", 1)[0].split(b" ")[1:2] == [b"101"]:
                await relay(reader, writer, upstream, remote)
                return
        await pump(upstream, writer)
    except (
        OSError,
        ValueError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        TimeoutError,
    ):
        if not sent:
            writer.write(
                b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            )
    finally:
        if remote is not None:
            remote.close()
        writer.close()


async def main():
    import fcntl
    import struct

    subnet = ipaddress.ip_network(os.environ["CLOUD_BROWSER_PROXY_BIND_SUBNET"])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            try:
                query = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", name.encode()))
            except OSError:
                continue
            internal_ip = socket.inet_ntoa(query[20:24])
            if ipaddress.ip_address(internal_ip) in subnet:
                break
        else:
            raise RuntimeError("Internal proxy interface missing")
    server = await asyncio.start_server(handle, internal_ip, 8080, limit=HEADER_LIMIT)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
