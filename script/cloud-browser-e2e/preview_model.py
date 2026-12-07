"""Loopback-only Chat Completions demo for reading a title after browser handoff."""

import argparse
import json
import re
import secrets
from http.server import ThreadingHTTPServer
from string import punctuation
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from fixture import Handler


PROMPT = re.compile(
    r"云浏览器预览[，,]\s*请打开\s+(https?://[^\s，。]+)\s*[，,]\s*"
    r"(?:等我交还后告诉我当前页标题|我来接管)[。]?"
)
HANDOFF_PREFIX = "用户已交还同一云浏览器。"
MARKDOWN_ESCAPES = str.maketrans({char: "\\" + char for char in punctuation})


def preview_request(body):
    tools = {tool.get("function", {}).get("name") for tool in body.get("tools") or []}
    if "cloud_browser_open" not in tools and "cloud_browser_observe" not in tools:
        return None
    messages = body.get("messages", [])
    resumed = False
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        content = message.get("content")
        if message.get("role") != "user":
            continue
        if not isinstance(content, str):
            return None
        if content.startswith("[平台时间上下文]\n"):
            continue
        if content.startswith(HANDOFF_PREFIX):
            resumed = True
            continue
        match = PROMPT.fullmatch(content.strip())
        if not match:
            return None
        url = match[1]
        try:
            target = urlsplit(url)
            if (not target.hostname or target.username is not None or target.password is not None
                    or len(url) > 4096 or "\\" in url):
                return None
            port = target.port
            if port == 0:
                return None
        except ValueError:
            return None
        return url, messages[index + 1:], resumed, tools
    return None


def decide(preview):
    url, messages, resumed, tools = preview
    calls = {
        call["function"]["name"]: call["id"]
        for message in messages if message.get("role") == "assistant"
        for call in message.get("tool_calls") or []
    }

    def tool(operation, args):
        name = f"cloud_browser_{operation}"
        if name not in tools:
            return f"演示缺少工具 {name}。", None
        return None, {
            "index": 0, "id": f"call_preview_{secrets.token_hex(8)}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }

    if resumed:
        call_id = calls.get("cloud_browser_observe")
        if not call_id:
            return tool("observe", {"mode": "sync"})
        for message in messages:
            if message.get("role") != "tool" or message.get("tool_call_id") != call_id:
                continue
            try:
                result = json.loads(message.get("content") or "")
            except (TypeError, ValueError):
                break
            if isinstance(result, dict) and result.get("observation_handle"):
                title = result.get("title")
                if isinstance(title, str):
                    # Render opaque page text without interpreting HTML or Markdown.
                    if not title.strip():
                        return "当前页没有标题。", None
                    escaped = " ".join(title.split()).translate(MARKDOWN_ESCAPES)
                    return f"当前页标题是「{escaped}」。", None
            break
        return "未能从当前页面的观察结果读取标题。", None

    for operation, args in (("open", {}), ("navigate", {"url": url})):
        call_id = calls.get(f"cloud_browser_{operation}")
        if not call_id:
            return tool(operation, args)
        result = next(
            (m.get("content") for m in messages
             if m.get("role") == "tool" and m.get("tool_call_id") == call_id),
            None,
        )
        if not isinstance(result, str) or result.startswith("Error:"):
            return "云浏览器未能打开指定页面。", None
    if "cloud_browser_request_help" not in calls:
        return tool("request_help", {"reason": "other"})
    return "等待你交还浏览器。", None


class PreviewHandler(Handler):
    upstream = "http://127.0.0.1:18178/v1/chat/completions"

    def do_GET(self):
        if self.path == "/health":
            return self.json({"ok": True})
        self.send(404)

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send(404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2_000_000:
                self.close_connection = True
                return self.send(413)
            data = self.rfile.read(length)
            body = json.loads(data)
        except (ValueError, UnicodeError):
            return self.send(400)
        if not isinstance(body, dict):
            return self.send(400)
        preview = preview_request(body)
        if preview:
            return self.completion(body, decision=decide(preview))

        request = Request(self.upstream, data=data, headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=90) as response:
                self.send(response.status, response.read(), response.headers.get_content_type())
        except HTTPError as error:
            with error:
                self.send(error.code, error.read(), error.headers.get_content_type())
        except (URLError, TimeoutError):
            self.json({"error": {"message": "Demo model upstream unavailable"}}, 502)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18179)
    parser.add_argument("--upstream-port", type=int, default=18178)
    args = parser.parse_args()
    PreviewHandler.upstream = f"http://127.0.0.1:{args.upstream_port}/v1/chat/completions"
    with ThreadingHTTPServer(("127.0.0.1", args.port), PreviewHandler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
