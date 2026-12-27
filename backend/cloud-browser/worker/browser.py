"""Structured operations against one real Chromium and its current active page."""

import asyncio
import base64
import os
import re
import tempfile
import time
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.async_api import (
    BrowserContext,
    CDPSession,
    ElementHandle,
    Page,
    Route,
    async_playwright,
)


class BrowserError(Exception):
    def __init__(self, code: str, status: int = 409):
        self.code = code
        self.status = status


def origin(value: str) -> str:
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            raise ValueError
        if any(ord(c) <= 32 or c == "\\" for c in value):
            raise ValueError
        host = parts.hostname.encode("idna").decode("ascii").lower()
        if ":" in host:
            host = "[" + host + "]"
        port = parts.port
        default = 80 if parts.scheme == "http" else 443
        return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")
    except (ValueError, UnicodeError):
        raise BrowserError("invalid_url", 422) from None


def observation_url(url: str) -> str:
    """Query strings and fragments may contain login tokens."""
    if url == "about:blank":
        return url
    return (origin(url) + urlsplit(url).path)[:1024]


SNAPSHOT_JS = r"""() => {
    const interactive = 'a[href],button,input:not([type=hidden]),select,textarea,[role=button],[role=link],'
        + '[role=checkbox],[role=radio],[role=tab],[role=combobox],[role=option],[contenteditable=true]';
    const privateText = 'input,textarea,select,option,[contenteditable],script,style,template,[hidden],[aria-hidden=true]';
    const visible = e => {
        const style = getComputedStyle(e);
        return style.visibility === 'visible' && style.display !== 'none' && e.getClientRects().length > 0
            && !e.closest('[hidden],[inert],[aria-hidden=true]');
    };
    const simplify = (text, max) => String(text || '').slice(0, max * 4).replace(/\s+/g, ' ').trim().slice(0,max);
    const nodes = [];
    const elements = [];
    const parts = [];
    if (document.body) {
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
        let n, count = 0, chars = 0;
        while ((n = walker.nextNode()) && ++count <= 12000) {
            if (n.nodeType === Node.ELEMENT_NODE) {
                if (nodes.length >= 120 || !n.matches(interactive) || !visible(n)) continue;
                const tag = n.localName;
                const role = n.getAttribute('role') || ({a:'link',button:'button',input:'input',
                    textarea:'textbox',select:'combobox'}[tag] || 'textbox');
                const label = n.assignedSlot?.getAttribute('aria-label') || n.getAttribute('aria-label')
                    || n.getAttribute('placeholder') || n.labels?.[0]?.textContent
                    || (n.matches(privateText) ? '' : n.textContent);
                nodes.push(n);
                elements.push({role:simplify(role,40),name:simplify(label,160)});
                continue;
            }
            if (chars >= 10000 || !n.parentElement || n.parentElement.closest(privateText)
                || !visible(n.parentElement)) continue;
            const part = simplify(n.nodeValue, 10000 - chars);
            if (part) {parts.push(part); chars += part.length + 1;}
        }
    }
    return {nodes, elements, text: parts.join('\n').slice(0,10000)};
}"""

SENSITIVE_JS = r"""() => {
    const sensitive = 'input[type=password], input[autocomplete=username], input[autocomplete*=password],'
        + 'input[autocomplete=one-time-code], input[autocomplete^=cc-], input[name*=captcha i],'
        + 'input[id*=captcha i], iframe[src*=captcha i], iframe[title*=captcha i]';
    const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
    for (const node of document.querySelectorAll(sensitive)) if (visible(node)) return true;
    const sensitiveLabel = /password|passcode|one.time.code|security.code|verification.code|captcha|(?:^|\W)otp(?:\W|$)|card.number|card.security|cvv|cvc|密码|验证码|银行卡号/iu;
    for (const input of document.querySelectorAll('input,textarea,[contenteditable]')) {
        if (visible(input) && sensitiveLabel.test([
            input.getAttribute('aria-label'), input.getAttribute('placeholder'), input.getAttribute('name'),
            input.getAttribute('id'), input.labels?.[0]?.textContent?.slice(0,500)
        ].join(' '))) return true;
    }
    return false;
}"""

KEYS = re.compile(
    r"(?:(?:Alt|Control|Meta|Shift)\+){0,2}"
    r"(?:Enter|Tab|Escape|Space|Arrow(?:Up|Down|Left|Right)|Backspace|Delete|Home|End|PageUp|PageDown|[a-zA-Z0-9])\Z"
)


@dataclass
class Observation:
    handle: str
    expires_at: float
    page: Page
    url: str
    refs: dict[str, ElementHandle]


class Browser:
    def __init__(self, proxy: str, origins: list[str]):
        if urlsplit(proxy).scheme != "http" or not urlsplit(proxy).hostname:
            raise ValueError("The managed HTTP egress proxy is required")
        self.proxy = proxy
        self.origins = {"*"} if origins == ["*"] else {origin(item) for item in origins}
        self.context: BrowserContext
        self.connected = False
        self.active: Page | None = None
        self.pages: dict[Page, str] = {}
        self.focus_sessions: dict[Page, CDPSession] = {}
        self.observation: Observation | None = None

    async def start(self, stack):
        directory = os.getenv("CLOUD_BROWSER_PROFILE_DIR")
        if directory is None:
            directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="agent-platform-chromium-"))
        playwright = await stack.enter_async_context(async_playwright())
        self.context = await playwright.chromium.launch_persistent_context(
            directory,
            headless=False,
            chromium_sandbox=True,
            no_viewport=True,
            accept_downloads=False,
            service_workers="block",
            proxy={"server": self.proxy, "bypass": "<-loopback>"},
            args=[
                "--start-maximized", "--no-first-run", "--disable-quic",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--disable-features=AutofillServerCommunication,PasswordManagerOnboarding",
                "--password-store=basic",
            ],
            env={k: v for k, v in os.environ.items() if not k.startswith("CLOUD_BROWSER_")},
        )
        self.connected = True
        self.context.on("close", lambda *_: setattr(self, "connected", False))
        stack.push_async_callback(self.context.close)
        self.context.set_default_timeout(5000)
        await self.context.route("**/*", self.route)
        self.context.on("page", self.track)
        for page in self.context.pages:
            self.track(page)
        if not self.context.pages:
            await self.context.new_page()

    def allowed(self, url):
        try:
            normalized = origin(url)
            return "*" in self.origins or normalized in self.origins
        except BrowserError:
            return False

    async def route(self, route: Route):
        request = route.request
        if request.is_navigation_request():
            # Initial popups may not yet have a frame. Treat them as top-level.
            try:
                top_level = request.frame.parent_frame is None
            except Exception:
                top_level = True
            if top_level and not self.allowed(request.url):
                await route.abort("blockedbyclient")
                return
        await route.continue_()

    def track(self, page: Page):
        self.pages[page] = str(uuid4())
        self.active = page
        def forget(*_):
            self.pages.pop(page, None)
            self.focus_sessions.pop(page, None)

        page.on("close", forget)

    async def discard(self):
        observation, self.observation = self.observation, None
        if observation:
            await asyncio.gather(*(ref.dispose() for ref in observation.refs.values()), return_exceptions=True)

    async def current(self, *, require_focus=False) -> Page:
        pages = self.context.pages
        visible = []
        focused = []
        for candidate in reversed(pages):
            try:
                if candidate not in self.focus_sessions:
                    # Playwright otherwise emulates focus for every tab. Keep the auxiliary
                    # session attached so Chromium can report the actual human foreground.
                    session = await self.context.new_cdp_session(candidate)
                    await session.send("Emulation.setFocusEmulationEnabled", {"enabled": False})
                    self.focus_sessions[candidate] = session
                hidden, has_focus = await candidate.evaluate("() => [document.hidden, document.hasFocus()]")
                if not hidden:
                    visible.append(candidate)
                    if has_focus:
                        focused.append(candidate)
            except Exception:
                if not candidate.is_closed():
                    raise
        if len(focused) == 1:
            self.active = focused[0]
        elif len(visible) == 1:
            self.active = visible[0]
        elif require_focus:
            raise BrowserError("foreground_ambiguous")
        if self.active is None or self.active.is_closed():
            self.active = pages[-1] if pages else await self.context.new_page()
        return self.active

    async def safe(self, page: Page):
        if page.url != "about:blank" and not self.allowed(page.url):
            raise BrowserError("origin_not_allowed", 403)
        for frame in page.frames:
            try:
                if await frame.evaluate(SENSITIVE_JS):
                    raise BrowserError("human_required", 403)
            except Exception:
                if not frame.is_detached():
                    raise

    async def resume_safe(self):
        page = await self.current(require_focus=True)
        await self.safe(page)

    async def describe(self, page: Page):
        return {"tab_id": self.pages[page], "url": observation_url(page.url), "title": (await page.title())[:300]}

    async def observe(self, page: Page, mode: str):
        await self.discard()
        if mode == "wait":
            await page.wait_for_load_state("domcontentloaded")
        await self.safe(page)
        page_url = page.url
        snapshot = await page.evaluate_handle(SNAPSHOT_JS)
        refs: dict[str, ElementHandle] = {}
        retain = False
        try:
            items = await snapshot.get_property("nodes")
            properties = await items.get_properties()
            await items.dispose()
            for index, handle in properties.items():
                if (element := handle.as_element()) is not None:
                    refs[f"e{int(index) + 1}"] = element
                else:
                    await handle.dispose()
            elements_handle = await snapshot.get_property("elements")
            text_handle = await snapshot.get_property("text")
            try:
                elements = await elements_handle.json_value()
                text = await text_handle.json_value()
            finally:
                await elements_handle.dispose()
                await text_handle.dispose()
            await self.safe(page)
            if page.url != page_url:
                raise BrowserError("observation_expired")
            handle = str(uuid4())
            result = {
                **await self.describe(page),
                "observation_handle": handle,
                "text": text,
                "elements": [{"ref": f"e{i + 1}", **entry} for i, entry in enumerate(elements)],
            }
            self.observation = Observation(handle, time.monotonic() + 45, page, page.url, refs)
            retain = True
            return result
        finally:
            await snapshot.dispose()
            if not retain:
                await asyncio.gather(*(ref.dispose() for ref in refs.values()), return_exceptions=True)

    async def interact(self, page: Page, data: dict):
        await self.safe(page)
        obs = self.observation
        if (
            not obs or obs.handle != data["observation_handle"] or obs.expires_at <= time.monotonic()
            or obs.page != page or obs.url != page.url
        ):
            await self.discard()
            raise BrowserError("observation_expired")
        action, value = data["action"], data["value"]
        ref = data["ref"]
        element = obs.refs.get(ref)
        if (ref is not None and element is None) or (action in {"click", "fill", "select"} and element is None):
            raise BrowserError("invalid_ref", 422)
        if data["purpose"] != "ordinary":
            raise BrowserError("human_required", 403)
        if action == "press" and KEYS.fullmatch(value) is None:
            raise BrowserError("unsupported_key", 422)
        try:
            if element is not None and not await element.evaluate("(node) => node.isConnected"):
                raise BrowserError("observation_expired")
            match action:
                case "click":
                    await element.click()
                case "fill":
                    await element.fill(value)
                case "select":
                    await element.select_option(label=value)
                case "scroll":
                    await page.mouse.wheel(0, data["delta_y"])
                case "press":
                    if element is None:
                        await page.keyboard.press(value)
                    else:
                        await element.press(value)
        finally:
            await self.discard()
        return {"status": "completed", "tab_id": self.pages.get(page)}

    async def command(self, operation: str, data: dict):
        page = await self.current()
        match operation:
            case "navigate":
                url = data["url"]
                origin(url)  # Fail early on non-HTTP URLs or browser-specific URL ambiguity.
                if not self.allowed(url):
                    raise BrowserError("origin_not_allowed", 403)
                await self.discard()
                await page.goto(url, wait_until="domcontentloaded", timeout=10000)
                if not self.allowed(page.url):
                    raise BrowserError("origin_not_allowed", 403)
                return {"status": "completed", "tab_id": self.pages.get(page)}
            case "open":
                return {"tab_id": self.pages[page], "status": "ready"}
            case "observe":
                return await self.observe(page, data["mode"])
            case "interact":
                return await self.interact(page, data)
            case "tabs":
                if target := data["tab_id"]:
                    target_page = next((p for p, tab_id in self.pages.items() if tab_id == target), None)
                    if not target_page:
                        raise BrowserError("tab_not_found", 404)
                    await self.discard()
                    await target_page.bring_to_front()
                    self.active = target_page
                    return {"tab_id": target, "status": "active"}
                tabs = []
                for candidate, key in list(self.pages.items())[:32]:
                    tab = {"tab_id": key, "active": candidate == page}
                    try:
                        await self.safe(candidate)
                        tab.update(await self.describe(candidate))
                    except BrowserError:
                        tab["restricted"] = True
                    tabs.append(tab)
                return {"tabs": tabs}
            case "screenshot":
                await self.safe(page)
                mask = [
                    frame.locator("input,textarea,select,[contenteditable]")
                    for frame in page.frames
                ]
                shot = await page.screenshot(type="jpeg", quality=60, mask=mask, timeout=5000)
                await self.safe(page)
                if len(shot) > 1_500_000:
                    raise BrowserError("image_too_large", 413)
                return {"image_base64": base64.b64encode(shot).decode(), "mime_type": "image/jpeg"}
        raise BrowserError("unsupported_operation", 422)
