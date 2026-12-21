"""Validate public destinations before registering user-defined HTTP services."""

from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from agent_platform.tools.web.ssrf import assert_public_url


async def validate_connection_url(url: str) -> None:
    try:
        target = httpx.URL(url)
        authority = urlsplit(url).netloc
        if (
            target.userinfo
            or not target.host
            or "{" in authority
            or "}" in authority
            or "\\" in url
            or target.scheme not in {"http", "https"}
        ):
            raise ValueError("invalid origin")
        await assert_public_url(str(target))
    except (ValueError, httpx.InvalidURL) as exc:
        raise HTTPException(422, "请使用固定的公网 HTTP(S) 地址，凭证请填写到认证配置中") from exc
