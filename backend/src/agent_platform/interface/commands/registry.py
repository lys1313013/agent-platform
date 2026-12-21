"""Slash command registry — process-wide singleton + @command decorator."""

from __future__ import annotations

from typing import Any

from agent_platform.auth.permissions import is_tenant_admin

from .models import Command


async def _allowed(db, user: Any, tenant_id, permission: str) -> bool:
    if permission == "user":
        return True
    if permission == "admin" and db is not None:
        return await is_tenant_admin(db, user.id, tenant_id)
    return False


class CommandRegistry:
    def __init__(self) -> None:
        # name/alias -> Command (aliases point to the same Command object).
        self._commands: dict[str, Command] = {}

    def register(self, cmd: Command) -> None:
        self._commands[cmd.name] = cmd
        for alias in cmd.aliases:
            self._commands[alias] = cmd

    def get(self, name: str) -> Command | None:
        return self._commands.get(name)

    def all(self) -> list[Command]:
        """Deduplicated list of unique commands (aliases share an object)."""
        return list({id(c): c for c in self._commands.values()}.values())

    async def list_for(self, db, user: Any, tenant_id) -> list[Command]:
        admin = await _allowed(db, user, tenant_id, "admin")
        return [c for c in self.all() if not c.hidden and (c.permission == "user" or (admin and c.permission == "admin"))]


registry = CommandRegistry()


def command(
    name: str,
    *,
    group: str = "通用",
    desc: str = "",
    usage: str | None = None,
    aliases: list[str] | None = None,
    args: list | None = None,
    permission: str = "user",
    hidden: bool = False,
):
    """Register an async handler function as a slash command.

    The decorated function receives a ``CommandContext`` and returns a
    ``CommandResult``. Importing the handler module triggers registration.
    """

    def deco(fn):
        cmd = Command(
            name=name,
            handler=fn,
            group=group,
            desc=desc,
            usage=usage,
            aliases=list(aliases or []),
            args=list(args or []),
            permission=permission,
            hidden=hidden,
        )
        registry.register(cmd)
        return fn

    return deco
