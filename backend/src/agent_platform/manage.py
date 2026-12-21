"""Management CLI — administrative commands for the platform.

Usage:
    python -m agent_platform.manage set-admin <username> --tenant-id <uuid>
    python -m agent_platform.manage list-users
"""

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.memberships import set_member_role
from agent_platform.auth.permissions import audit, can_manage, is_tenant_admin, platform_role
from agent_platform.db.connection import close_db, get_session_factory
from agent_platform.db.models import Agent, Hook, User
from agent_platform.hooks import dispatcher
from agent_platform.hooks.manager import HookDef, authorized_hooks


async def _get_session() -> AsyncSession:
    factory = get_session_factory()
    return factory()


async def change_admin(username: str, tenant_id: UUID, *, grant: bool) -> None:
    from fastapi import HTTPException

    try:
        async with get_session_factory()() as db:
            uid = await db.scalar(select(User.id).where(User.username == username))
            if uid is None:
                sys.exit("用户不存在")
            await set_member_role(db, tenant_id, uid, "admin" if grant else "member", None)
            await db.commit()
            print(f"已更新租户 {tenant_id} 中 {username} 的角色")
    except HTTPException as exc:
        sys.exit(str(exc.detail))
    finally:
        await close_db()


async def bootstrap_superadmin(db: AsyncSession, username: str, reason: str) -> None:
    """Explicit offline recovery for an installation with no active platform operator."""
    if not reason.strip():
        raise ValueError("请提供恢复授权的原因")
    await db.execute(text("SELECT pg_advisory_xact_lock(721347001)"))
    if await db.scalar(select(User.id).where(User.role == "superadmin", User.is_active).limit(1)):
        raise ValueError("已有有效超级管理员，请使用平台账号管理")
    user = await db.scalar(select(User).where(User.username == username, User.is_active).with_for_update())
    if not user:
        raise ValueError("找不到有效账号")
    audit(db, None, None, "platform.bootstrap", user.id, before=user.role, after="superadmin",
          reason=reason.strip(), source="cli")
    user.role = "superadmin"
    await db.flush()


async def recover_platform(username: str, reason: str) -> None:
    try:
        async with get_session_factory()() as db:
            await bootstrap_superadmin(db, username, reason)
            await db.commit()
        print(f"已恢复 {username} 的平台管理权限，租户角色保持不变")
    except ValueError as exc:
        sys.exit(str(exc))
    finally:
        await close_db()


async def list_users() -> None:
    """List all users with their roles."""
    session = await _get_session()
    try:
        result = await session.execute(
            select(User).order_by(User.created_at)
        )
        users = result.scalars().all()
        if not users:
            print("数据库中暂无用户。")
            return

        print(f"{'用户名':<20} {'邮箱':<30} {'平台身份':<10} {'状态':<8}")
        print("-" * 70)
        for u in users:
            status = "活跃" if u.is_active else "禁用"
            print(f"{u.username:<20} {u.email:<30} {platform_role(u):<10} {status:<8}")
    except Exception as e:
        print(f"操作失败：{e}")
        sys.exit(1)
    finally:
        await session.close()
        await close_db()


async def hook_list() -> None:
    """列出全部 Hook 配置。"""
    session = await _get_session()
    try:
        result = await session.execute(select(Hook).order_by(Hook.created_at))
        hooks = result.scalars().all()
        if not hooks:
            print("无 Hook 配置。")
            return
        print(f"{'ID':<36} {'名称':<24} {'事件':<14} {'作用域':<8} {'动作':<16} {'启用'}")
        print("-" * 110)
        for h in hooks:
            print(
                f"{h.id!s:<36} {h.name[:24]:<24} {h.event:<14} {h.scope:<8} "
                f"{h.action_type:<16} {'是' if h.is_enabled else '否'}"
            )
    except Exception as e:
        print(f"操作失败：{e}")
        sys.exit(1)
    finally:
        await session.close()
        await close_db()


async def hook_create(
    *,
    user: str,
    event: str,
    scope: str,
    tenant_id: UUID | None,
    action: str,
    url: str | None,
    command: str | None,
    name: str | None,
    agent_id: str | None,
    secret: str | None,
    sign: bool,
) -> None:
    """创建一个 Hook 配置（归属给定用户，global 仅限超级管理员）。"""
    session = await _get_session()
    try:
        owner = (
            await session.execute(select(User).where(User.username == user))
        ).scalar_one_or_none()
        if not owner:
            print(f"错误：用户 '{user}' 不存在。")
            sys.exit(1)
        if not owner.is_active or (scope == "global" and owner.role != "superadmin"):
            print("错误：需要活跃账号，global 作用域仅允许超级管理员。")
            sys.exit(1)

        if (scope == "agent") != bool(agent_id):
            sys.exit("仅 agent 作用域需要 --agent-id")
        if scope == "global" and tenant_id is not None:
            sys.exit("global 作用域不接受 --tenant-id")
        if scope != "global":
            from agent_platform.core.execution_scope import require_execution_user

            if tenant_id is None:
                sys.exit("请通过 --tenant-id 指定 Hook 所属租户")
            await require_execution_user(session, owner.id, tenant_id)
            admin = await is_tenant_admin(session, owner.id, tenant_id)
            if scope == "tenant" and not admin:
                sys.exit("需要租户管理员权限")
            if scope == "agent":
                agent = await session.get(Agent, UUID(agent_id)) if agent_id else None
                if not agent or not can_manage(agent, owner.id, tenant_id, admin):
                    sys.exit("需要智能体管理权限")
        if action == "webhook":
            if not url:
                print("错误：webhook 动作需提供 --url。")
                sys.exit(1)
            config = {"url": url, "headers": {}, "sign": sign}
            if secret:
                config["secret"] = secret
        elif action == "sandbox_command":
            if not command:
                print("错误：sandbox_command 动作需提供 --command。")
                sys.exit(1)
            config = {"command": command}
        else:
            print(f"错误：未知动作类型 '{action}'（webhook / sandbox_command）。")
            sys.exit(1)

        hook = Hook(
            tenant_id=tenant_id,
            created_by=owner.id,
            name=name or f"{event}-{action}",
            scope=scope,
            agent_id=UUID(agent_id) if agent_id else None,
            event=event,
            action_type=action,
            config=config,
        )
        session.add(hook)
        await session.commit()
        print(f"已创建 Hook：{hook.id}（{hook.name}，事件 {hook.event}，作用域 {hook.scope}）")
    except Exception as e:
        await session.rollback()
        print(f"操作失败：{e}")
        sys.exit(1)
    finally:
        await session.close()
        await close_db()


async def hook_delete(hook_id: str) -> None:
    """删除一个 Hook 配置。"""
    session = await _get_session()
    try:
        hook = (
            await session.execute(select(Hook).where(Hook.id == UUID(hook_id)))
        ).scalar_one_or_none()
        if not hook:
            print(f"错误：Hook 不存在：{hook_id}")
            sys.exit(1)
        await session.delete(hook)
        await session.commit()
        print(f"已删除 Hook：{hook_id}（{hook.name}）")
    except Exception as e:
        await session.rollback()
        print(f"操作失败：{e}")
        sys.exit(1)
    finally:
        await session.close()
        await close_db()


async def hook_test(hook_id: str) -> None:
    """用样例负载直接触发一次 Hook 动作，验证配置。"""
    session = await _get_session()
    try:
        hook = (
            await session.execute(authorized_hooks().where(Hook.id == UUID(hook_id)))
        ).scalar_one_or_none()
        if not hook:
            print(f"错误：Hook 不存在、已停用或创建者已失去权限：{hook_id}")
            sys.exit(1)
        def_row = HookDef.from_row(hook)
        payload = {
            "event": hook.event,
            "event_id": str(uuid4()),
            "timestamp": datetime.now(UTC).isoformat(),
            "trace_id": None,
            "session_id": None,
            "user_id": str(hook.created_by),
            "tenant_id": str(hook.tenant_id) if hook.tenant_id else None,
            "agent_id": str(hook.agent_id) if hook.agent_id else None,
            "model": "test",
            "hook": {"id": str(hook.id), "name": hook.name, "scope": hook.scope},
            "data": {"test": True},
        }
        result = await dispatcher.execute(def_row, payload)
        print(f"状态: {result.status}")
        print(f"耗时: {result.duration_ms} ms")
        if result.http_status is not None:
            print(f"HTTP: {result.http_status}")
        if result.exit_code is not None:
            print(f"退出码: {result.exit_code}")
        if result.error:
            print(f"错误: {result.error}")
        if result.response_preview:
            print(f"响应: {result.response_preview[:200]}")
    except Exception as e:
        print(f"操作失败：{e}")
        sys.exit(1)
    finally:
        await session.close()
        await close_db()


async def encrypt_tool_credentials(apply: bool) -> None:
    """Verify and optionally convert legacy remote HTTP and search credentials."""
    from agent_platform.core.credentials import (
        decrypt_fields,
        decrypt_tool_secret,
        encrypt_fields,
        encrypt_secret,
    )
    from agent_platform.db.models import RemoteTool, SystemConfig
    from agent_platform.tools.web.config import DB_KEY_PREFIX, SECRET_FIELDS

    counts = {"remote": 0, "web": 0}
    try:
        async with get_session_factory()() as db, db.begin():
            tools = select(RemoteTool).order_by(RemoteTool.id)
            keys = select(SystemConfig).where(
                SystemConfig.key.in_([DB_KEY_PREFIX + field for field in SECRET_FIELDS])
            ).order_by(SystemConfig.key)
            if apply:
                tools = tools.with_for_update()
                keys = keys.with_for_update()
            for tool in (await db.scalars(tools)).all():
                changed = False
                for field in ("headers", "auth_config"):
                    original = getattr(tool, field)
                    plain = decrypt_fields(original)
                    converted = encrypt_fields(original)
                    if decrypt_fields(converted) != plain:
                        raise RuntimeError("Remote tool credential verification failed")
                    if converted != original:
                        changed = True
                        if apply:
                            setattr(tool, field, converted)
                counts["remote"] += int(changed)
            for row in (await db.scalars(keys)).all():
                plain = decrypt_tool_secret(row.value)
                converted = encrypt_secret(row.value)
                if decrypt_tool_secret(converted) != plain:
                    raise RuntimeError("Web credential verification failed")
                if converted != row.value:
                    counts["web"] += 1
                    if apply:
                        row.value = converted
    finally:
        await close_db()
    print(f"{'已转换' if apply else '待转换'}远程工具 {counts['remote']} 条，Web 密钥 {counts['web']} 条。")


def main():
    parser = argparse.ArgumentParser(
        prog="agent-manage",
        description="Agent Platform 平台管理工具",
    )
    subparsers = parser.add_subparsers(dest="command", help="可用命令")

    sp = subparsers.add_parser("bootstrap-superadmin", help="仅当没有有效超级管理员时恢复平台管理")
    sp.add_argument("username", help="已获授权的有效用户名")
    sp.add_argument("--reason", required=True, help="授权依据或变更单号")

    # set-admin
    sp = subparsers.add_parser("set-admin", help="将用户设置为管理员")
    sp.add_argument("username", help="用户名")
    sp.add_argument("--tenant-id", required=True, type=UUID)

    # remove-admin
    sp = subparsers.add_parser("remove-admin", help="移除用户的管理员权限")
    sp.add_argument("username", help="用户名")
    sp.add_argument("--tenant-id", required=True, type=UUID)

    # list-users
    subparsers.add_parser("list-users", help="列出所有用户及其角色")

    sp = subparsers.add_parser("encrypt-tool-credentials", help="检查并加密历史远程工具和搜索密钥")
    sp.add_argument("--apply", action="store_true", help="提交转换，默认只读检查")

    # hook
    sp = subparsers.add_parser("hook", help="Hook 配置管理")
    hook_sub = sp.add_subparsers(dest="hook_command", help="可用子命令")

    hook_sub.add_parser("list", help="列出 Hook 配置")
    sp_create = hook_sub.add_parser("create", help="创建 Hook")
    sp_create.add_argument("--user", required=True, help="归属用户名")
    sp_create.add_argument("--tenant-id", type=UUID, help="tenant 和 agent 作用域必须指定租户")
    sp_create.add_argument("--event", required=True, help="事件名，如 PostToolUse")
    sp_create.add_argument("--scope", required=True, choices=["global", "tenant", "agent"], help="作用域")
    sp_create.add_argument("--action", required=True, choices=["webhook", "sandbox_command"], help="动作类型")
    sp_create.add_argument("--url", help="webhook URL")
    sp_create.add_argument("--command", help="sandbox_command 命令")
    sp_create.add_argument("--name", help="名称（默认 event-action）")
    sp_create.add_argument("--agent-id", help="scope=agent 时的目标智能体 ID")
    sp_create.add_argument("--secret", help="webhook 签名密钥")
    sp_create.add_argument("--sign", action="store_true", help="启用 HMAC 签名")
    sp_delete = hook_sub.add_parser("delete", help="删除 Hook")
    sp_delete.add_argument("hook_id", help="Hook ID")
    sp_test = hook_sub.add_parser("test", help="测试触发 Hook 动作")
    sp_test.add_argument("hook_id", help="Hook ID")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    match args.command:
        case "bootstrap-superadmin":
            asyncio.run(recover_platform(args.username, args.reason))
        case "set-admin":
            asyncio.run(change_admin(args.username, args.tenant_id, grant=True))
        case "remove-admin":
            asyncio.run(change_admin(args.username, args.tenant_id, grant=False))
        case "list-users":
            asyncio.run(list_users())
        case "encrypt-tool-credentials":
            asyncio.run(encrypt_tool_credentials(args.apply))
        case "hook":
            if not args.hook_command:
                sp.print_help()
                sys.exit(1)
            match args.hook_command:
                case "list":
                    asyncio.run(hook_list())
                case "create":
                    asyncio.run(hook_create(
                        user=args.user,
                        event=args.event,
                        scope=args.scope,
                        tenant_id=args.tenant_id,
                        action=args.action,
                        url=args.url,
                        command=args.command,
                        name=args.name,
                        agent_id=args.agent_id,
                        secret=args.secret,
                        sign=args.sign,
                    ))
                case "delete":
                    asyncio.run(hook_delete(args.hook_id))
                case "test":
                    asyncio.run(hook_test(args.hook_id))


if __name__ == "__main__":
    main()
