"""Execution capabilities are installed by the Web run producer, never by a tool."""
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class BrowserRunContext:
    run_id: UUID
    grant_id: UUID
    user_id: UUID


browser_run: ContextVar[BrowserRunContext | None] = ContextVar("browser_run", default=None)
# Also set for later turns containing private browser history.
private_browser_history: ContextVar[bool] = ContextVar("private_browser_history", default=False)


def is_private_browser_run() -> bool:
    return private_browser_history.get() or browser_run.get() is not None or cloud_browser_run.get() is not None


@dataclass(frozen=True)
class CloudBrowserRunContext:
    run_id: UUID
    browser_id: UUID
    chat_session_id: UUID
    user_id: UUID
    tenant_id: UUID
    agent_id: UUID


cloud_browser_run: ContextVar[CloudBrowserRunContext | None] = ContextVar("cloud_browser_run", default=None)


BROWSER_TOOL_NAMES = frozenset(
    f"{mode}_browser_{operation}"
    for mode in ("local", "cloud")
    for operation in ("open", "navigate", "observe", "interact", "screenshot", "tabs", "request_help", "close")
)


def is_private_browser_tool(name: str) -> bool:
    return name in BROWSER_TOOL_NAMES


class BrowserHandoff(Exception):
    """Terminate the browser run before executing the rest of the tool batch."""

    def __init__(self, tool_call_id: str, tool_name: str = "cloud_browser_request_help", *,
                 needs_review: bool = False) -> None:
        self.tool_call_id = tool_call_id
        self.tool_name = tool_name
        self.needs_review = needs_review
        super().__init__("browser_handoff")
