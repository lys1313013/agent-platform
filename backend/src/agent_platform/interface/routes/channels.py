"""Channel management — tenant member configuration and channel-scoped bindings."""

from __future__ import annotations

import secrets
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.auth.dependencies import CurrentUser
from agent_platform.auth.permissions import (
    audit,
    check_creation,
    is_tenant_admin,
    management_condition,
    require_operational,
)
from agent_platform.channels.access import channel_access
from agent_platform.channels.binding import (
    BindCodeError,
    BindCodeInvalid,
    BindCodeRateLimited,
    consume_bind_code,
)
from agent_platform.channels.registry import get_channel_spec
from agent_platform.core.credentials import encrypt_secret
from agent_platform.db.connection import get_db
from agent_platform.db.models import (
    Agent,
    ChannelBindCode,
    ChannelBinding,
    ChannelConfig,
    ChannelInboxEvent,
    ChannelInboxLease,
    ChannelSessionMapping,
    CronJob,
)

router = APIRouter(prefix="/api/channels", tags=["channels"])

_CHANNEL_LABELS = {"feishu": "飞书", "wecom": "企微", "wecom_bot": "企微机器人", "dingtalk": "钉钉"}


def _channel_label(channel_type: str) -> str:
    return _CHANNEL_LABELS.get(channel_type, channel_type)


def _validate_channel_mode(channel_type: str, mode: str) -> None:
    """Reject a mode the channel type doesn't support (e.g. WeCom is webhook-only)."""
    spec = get_channel_spec(channel_type)
    if mode not in spec.allowed_modes:
        label = _channel_label(channel_type)
        raise HTTPException(
            status_code=400,
            detail=f"{label}渠道仅支持 {'/'.join(spec.allowed_modes)} 连接模式",
        )


async def _verify_channel_credentials(
    channel_type: str, app_id: str, app_secret: str, extra_config: dict
) -> None:
    """Verify credentials through the channel-type spec; 400 on failure."""
    label = _channel_label(channel_type)
    spec = get_channel_spec(channel_type)
    if spec.verify_credentials is None:
        raise HTTPException(status_code=400, detail=f"{label}渠道不支持凭证校验")
    valid = await spec.verify_credentials(app_id, app_secret, extra_config)
    if not valid:
        raise HTTPException(status_code=400, detail=f"{label}凭证无效，请检查凭证配置")


def _validate_wecom_agentid(extra_config: dict) -> int:
    """Return the wecom app AgentID after asserting it's a positive integer.

    A missing / non-numeric / non-positive value is a config error (400), not
    a crash — the spec layer would otherwise ``int()``-raise a ValueError that
    surfaces as a 500.
    """
    agentid = (extra_config or {}).get("agentid")
    if agentid in (None, ""):
        raise HTTPException(status_code=400, detail="企微渠道缺少应用 AgentID")
    try:
        value = int(agentid)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="企微渠道 AgentID 必须为正整数")
    if value <= 0:
        raise HTTPException(status_code=400, detail="企微渠道 AgentID 必须为正整数")
    return value


# ---- Pydantic Schemas ----


class ChannelCreate(BaseModel):
    visibility: str = Field(default="private", pattern="^(private|tenant)$")
    tenant_owned: bool = False
    name: str = Field(..., min_length=1, max_length=128)
    channel_type: str = Field(default="feishu", pattern=r"^(feishu|dingtalk|wecom|wecom_bot)$")
    agent_id: UUID
    app_id: str = Field(..., min_length=1, max_length=128)
    app_secret: str = Field(..., min_length=1)
    encrypt_key: str | None = None
    verification_token: str | None = None
    mode: str = Field(..., pattern=r"^(websocket|webhook)$")
    tool_blacklist: list[str] = Field(default_factory=list)
    enable_streaming: bool = True
    extra_config: dict = Field(default_factory=dict, description="渠道类型特有配置(如企微 agentid)")


class ChannelUpdate(BaseModel):
    visibility: str | None = Field(default=None, pattern="^(private|tenant)$")
    name: str | None = None
    agent_id: UUID | None = None
    app_id: str | None = None
    app_secret: str | None = None
    encrypt_key: str | None = None
    verification_token: str | None = None
    mode: str | None = Field(default=None, pattern=r"^(websocket|webhook)$")
    tool_blacklist: list[str] | None = None
    enable_streaming: bool | None = None
    extra_config: dict | None = None


class ChannelOut(BaseModel):
    visibility: str
    tenant_owned: bool
    bindings_count: int = 0
    jobs_count: int = 0
    id: UUID
    channel_type: str
    name: str
    agent_id: UUID
    app_id: str
    mode: str
    status: str
    channel_key: str
    tool_blacklist: list[str] = []
    enable_streaming: bool = True
    extra_config: dict = {}
    last_error: str | None = None
    created_at: str
    updated_at: str
    webhook_url: str | None = None

    model_config = {"from_attributes": True}


class ChannelOption(BaseModel):
    id: UUID
    channel_type: str
    name: str
    status: str
    is_mine: bool
    tenant_owned: bool
    matches_agent: bool


class ChannelBindingOut(BaseModel):
    channel_id: UUID | None
    id: UUID
    tenant_id: UUID
    external_id: str
    user_id: UUID
    created_at: str
    updated_at: str

    model_config = {"from_attributes": True}


class BindCodeRequest(BaseModel):
    channel_id: UUID
    code: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")


class BindCodeResponse(BaseModel):
    message: str
    channel_id: UUID | None = None
    external_id: str | None = None


class WebhookURLOut(BaseModel):
    webhook_url: str


# ---- Helper ----


def _validate_feishu_webhook_auth(
    channel_type: str, mode: str, verification_token: str | None, encrypt_key: str | None
) -> None:
    if channel_type == "feishu" and mode == "webhook" and not (verification_token or encrypt_key):
        raise HTTPException(status_code=400, detail="飞书 Webhook 必须配置 Verification Token 或 Encrypt Key")


def _channel_to_dict(ch: ChannelConfig) -> dict:
    result = {
        "id": ch.id,
        "visibility": ch.visibility,
        "tenant_owned": ch.tenant_owned,
        "channel_type": ch.channel_type,
        "name": ch.name,
        "agent_id": ch.agent_id,
        "app_id": ch.app_id,
        "mode": ch.mode,
        "status": ch.status,
        "channel_key": ch.channel_key,
        "tool_blacklist": ch.tool_blacklist or [],
        "enable_streaming": ch.enable_streaming,
        "extra_config": {"agentid": ch.extra_config["agentid"]} if ch.channel_type == "wecom" and "agentid" in (ch.extra_config or {}) else {},
        "last_error": "启动失败，请检查渠道凭证和连接配置后重新启用" if ch.last_error else None,
        "created_at": ch.created_at.isoformat() if ch.created_at else "",
        "updated_at": ch.updated_at.isoformat() if ch.updated_at else "",
    }

    if ch.mode == "webhook" and ch.status == "enabled":
        from agent_platform.core.config import settings

        base_url = settings.server.server_url or f"http://localhost:{settings.server.port}"
        result["webhook_url"] = f"{base_url}/api/channels/webhook/{ch.channel_key}"
    return result


def _binding_to_dict(b: ChannelBinding) -> dict:
    return {
        "id": b.id,
        "tenant_id": b.tenant_id,
        "channel_id": b.channel_id,
        "external_id": b.external_id,
        "user_id": b.user_id,
        "created_at": b.created_at.isoformat() if b.created_at else "",
        "updated_at": b.updated_at.isoformat() if b.updated_at else "",
    }


def _sensitive_config_changed(channel: ChannelConfig, req: ChannelUpdate) -> bool:
    """Return whether an update actually changes connection credentials or mode."""
    return any(
        (
            req.app_id is not None and req.app_id != channel.app_id,
            req.app_secret is not None
            and req.app_secret != channel.app_secret,
            req.encrypt_key is not None
            and req.encrypt_key != channel.encrypt_key,
            req.verification_token is not None
            and req.verification_token != channel.verification_token,
            req.mode is not None and req.mode != channel.mode,
            req.extra_config is not None and req.extra_config != (channel.extra_config or {}),
        )
    )


# ---- Channel configuration ----


@router.get("", response_model=list[ChannelOut])
async def list_channels(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    """Return configuration only to personal owners and public channel managers."""
    result = await db.execute(
        select(ChannelConfig,
               select(func.count(ChannelBinding.id)).where(ChannelBinding.channel_id == ChannelConfig.id,
                   ChannelBinding.tenant_id == user.tenant_id).correlate(ChannelConfig).scalar_subquery(),
               select(func.count(CronJob.id)).where(CronJob.channel_id == ChannelConfig.id,
                   CronJob.tenant_id == user.tenant_id).correlate(ChannelConfig).scalar_subquery())
        .where(management_condition(ChannelConfig, user.id, user.tenant_id))
        .order_by(ChannelConfig.created_at.desc())
    )
    return [dict(_channel_to_dict(ch), bindings_count=bindings, jobs_count=jobs)
            for ch, bindings, jobs in result.all()]


@router.get("/available", response_model=list[ChannelOption])
async def available_channels(user: CurrentUser, db: Annotated[AsyncSession, Depends(get_db)],
                             agent_id: UUID | None = None, bound_only: bool = False) -> list[dict]:
    """Minimal binding/notification picker. Never return transport settings or secrets."""
    query = select(ChannelConfig).where(channel_access(user.tenant_id, user.id))
    if bound_only:
        query = query.where(ChannelConfig.status == "enabled", select(ChannelBinding.id).where(
            ChannelBinding.tenant_id == user.tenant_id, ChannelBinding.user_id == user.id,
            ChannelBinding.channel_id == ChannelConfig.id).exists())
    rows = await db.scalars(query.order_by(ChannelConfig.name))
    return [{"id": ch.id, "name": ch.name, "channel_type": ch.channel_type, "status": ch.status,
             "is_mine": not ch.tenant_owned and ch.created_by == user.id, "tenant_owned": ch.tenant_owned,
             "matches_agent": ch.agent_id == agent_id} for ch in rows]


@router.post("", response_model=ChannelOut, status_code=201)
async def create_channel(
    req: ChannelCreate,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Validate, save, and start a new channel by default."""
    conn_mgr = getattr(request.app.state, "channel_connection_manager", None)
    if conn_mgr is None:
        raise HTTPException(status_code=503, detail="渠道管理器未初始化")
    await check_creation(db, user, req.tenant_owned, req.visibility)
    # Only a manager may connect a new external bot to an agent.
    agent_result = await db.execute(
        select(Agent).where(
            Agent.id == req.agent_id,
            management_condition(Agent, user.id, user.tenant_id),
            Agent.is_active,
        )
    )
    if agent_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Agent 不存在或无权限")

    # Validate credentials + mode through the channel-type spec.
    _validate_channel_mode(req.channel_type, req.mode)
    _validate_feishu_webhook_auth(req.channel_type, req.mode, req.verification_token, req.encrypt_key)
    if req.channel_type == "wecom":
        _validate_wecom_agentid(req.extra_config or {})
        if not req.verification_token:
            raise HTTPException(status_code=400, detail="企微渠道必须配置回调 Token")
    await _verify_channel_credentials(
        req.channel_type, req.app_id, req.app_secret, req.extra_config
    )

    channel = ChannelConfig(
        visibility=req.visibility, tenant_owned=req.tenant_owned,
        tenant_id=user.tenant_id,
        channel_type=req.channel_type,
        name=req.name,
        agent_id=req.agent_id,
        app_id=req.app_id,
        app_secret_encrypted=encrypt_secret(req.app_secret) or "",
        encrypt_key_encrypted=encrypt_secret(req.encrypt_key),
        verification_token_encrypted=encrypt_secret(req.verification_token),
        mode=req.mode,
        status="enabled",
        channel_key=secrets.token_urlsafe(32),
        tool_blacklist=req.tool_blacklist,
        enable_streaming=req.enable_streaming,
        extra_config={"agentid": _validate_wecom_agentid(req.extra_config)} if req.channel_type == "wecom" else {},
        created_by=user.id,
    )
    db.add(channel)
    await db.flush()
    audit(db, user.id, user.tenant_id, "channel.create", channel.id, visibility=channel.visibility)
    await db.commit()
    await db.refresh(channel)
    try:
        await conn_mgr.start_channel(channel)
    except Exception:
        # Creation succeeded: return the saved channel with an actionable error
        # rather than encouraging a duplicate submission of the create form.
        channel.status = "error"
        channel.last_error = "启动失败，请检查渠道凭证和连接配置后重新启用"
        await db.commit()
    await db.refresh(channel)
    return _channel_to_dict(channel)


@router.put("/{channel_id}", response_model=ChannelOut)
async def update_channel(
    channel_id: UUID,
    req: ChannelUpdate,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    request: Request,
) -> dict:
    """Update channel configuration. Requires re-enable after mode/credential changes."""
    result = await db.execute(
        select(ChannelConfig).where(
            ChannelConfig.id == channel_id,
            management_condition(ChannelConfig, user.id, user.tenant_id),
        ).with_for_update()
    )
    channel = result.scalar_one_or_none()
    if channel is None:
        raise HTTPException(status_code=404, detail="渠道不存在")

    _validate_feishu_webhook_auth(
        channel.channel_type, req.mode if req.mode is not None else channel.mode,
        req.verification_token if req.verification_token is not None else channel.verification_token,
        req.encrypt_key if req.encrypt_key is not None else channel.encrypt_key,
    )
    sensitive_changed = _sensitive_config_changed(channel, req)

    if req.visibility is not None and req.visibility != channel.visibility:
        if channel.tenant_owned and req.visibility != "tenant":
            raise HTTPException(422, "租户公共渠道不能转为个人私有")
        if req.visibility == "private" and await db.scalar(select(ChannelBinding.id).where(
            ChannelBinding.channel_id == channel_id, ChannelBinding.user_id != user.id).limit(1)):
            raise HTTPException(409, "仍有其他成员绑定此渠道，请先解除绑定")
        channel.visibility = req.visibility
    if req.app_id is not None and req.app_id != channel.app_id and await db.scalar(
        select(ChannelBinding.id).where(ChannelBinding.channel_id == channel_id).limit(1)
    ):
        raise HTTPException(409, "更换应用前请先解除原账号绑定")
    if req.name is not None:
        channel.name = req.name
    if req.agent_id is not None:
        # Verify new agent exists
        agent_result = await db.execute(
            select(Agent).where(
                Agent.id == req.agent_id,
                management_condition(Agent, user.id, user.tenant_id),
                Agent.is_active,
            )
        )
        if agent_result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Agent 不存在或无权限")
        channel.agent_id = req.agent_id
    if req.app_id is not None:
        channel.app_id = req.app_id
    if req.app_secret is not None:
        channel.app_secret_encrypted = encrypt_secret(req.app_secret) or ""
    if req.encrypt_key is not None:
        channel.encrypt_key_encrypted = encrypt_secret(req.encrypt_key)
    if req.verification_token is not None:
        channel.verification_token_encrypted = encrypt_secret(req.verification_token)
    if req.mode is not None:
        channel.mode = req.mode
    if req.extra_config is not None:
        channel.extra_config = ({"agentid": _validate_wecom_agentid(req.extra_config)}
                                if channel.channel_type == "wecom" else {})
    if req.tool_blacklist is not None:
        channel.tool_blacklist = req.tool_blacklist
    if req.enable_streaming is not None:
        channel.enable_streaming = req.enable_streaming

    audit(db, user.id, user.tenant_id, "channel.update", channel_id, fields=sorted(req.model_fields_set))
    # If credentials or mode actually changed while enabled, force re-enable.
    # Merely resubmitting the existing mode must not stop a working channel.
    if sensitive_changed:
        channel.transport_version = uuid4()
        if channel.status == "enabled":
            channel.status = "disabled"

    await db.commit()
    manager = getattr(request.app.state, "channel_connection_manager", None)
    if sensitive_changed and manager is not None:
        await manager.stop_channel(channel_id)
    await db.refresh(channel)
    return _channel_to_dict(channel)


@router.post("/{channel_id}/enable", response_model=dict)
async def enable_channel(
    channel_id: UUID,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Enable a channel and start its transport."""
    result = await db.execute(
        select(ChannelConfig).where(
            ChannelConfig.id == channel_id,
            management_condition(ChannelConfig, user.id, user.tenant_id),
        ).with_for_update()
    )
    channel = result.scalar_one_or_none()
    if channel is None:
        raise HTTPException(status_code=404, detail="渠道不存在")

    require_operational(channel)
    conn_mgr = getattr(request.app.state, "channel_connection_manager", None)
    if conn_mgr is None:
        raise HTTPException(status_code=503, detail="渠道管理器未初始化")

    try:
        _validate_channel_mode(channel.channel_type, channel.mode)
        _validate_feishu_webhook_auth(
            channel.channel_type, channel.mode, channel.verification_token, channel.encrypt_key
        )
        if channel.channel_type == "wecom":
            _validate_wecom_agentid(channel.extra_config or {})
            if not channel.verification_token:
                raise HTTPException(status_code=400, detail="企微渠道必须配置回调 Token")
        await _verify_channel_credentials(
            channel.channel_type,
            channel.app_id,
            channel.app_secret,
            channel.extra_config or {},
        )

        channel.status = "enabled"
        channel.last_error = None
        await conn_mgr.start_channel(channel)
        audit(db, user.id, user.tenant_id, "channel.enable", channel.id)
        await db.commit()
        await db.refresh(channel)

        return _channel_to_dict(channel)
    except HTTPException:
        raise
    except Exception as e:
        channel.status = "error"
        channel.last_error = "启动失败，请检查渠道凭证和连接配置后重新启用"
        await db.commit()
        raise HTTPException(status_code=502, detail=channel.last_error) from e


@router.post("/{channel_id}/disable", response_model=ChannelOut)
async def disable_channel(
    channel_id: UUID,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Disable a channel and release its connection resources."""
    result = await db.execute(
        select(ChannelConfig).where(
            ChannelConfig.id == channel_id,
            management_condition(ChannelConfig, user.id, user.tenant_id),
        ).with_for_update()
    )
    channel = result.scalar_one_or_none()
    if channel is None:
        raise HTTPException(status_code=404, detail="渠道不存在")

    conn_mgr = getattr(request.app.state, "channel_connection_manager", None)
    if conn_mgr:
        await conn_mgr.stop_channel(channel_id)

    channel.status = "disabled"
    audit(db, user.id, user.tenant_id, "channel.disable", channel.id)
    await db.commit()
    await db.refresh(channel)
    return _channel_to_dict(channel)


@router.delete("/{channel_id}", status_code=204)
async def delete_channel(
    channel_id: UUID,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Delete a channel and its bindings, bind codes and session mappings."""
    result = await db.execute(
        select(ChannelConfig).where(
            ChannelConfig.id == channel_id,
            management_condition(ChannelConfig, user.id, user.tenant_id),
        ).with_for_update()
    )
    channel = result.scalar_one_or_none()
    if channel is None:
        raise HTTPException(status_code=404, detail="渠道不存在")

    if await db.scalar(select(CronJob.id).where(CronJob.channel_id == channel_id).limit(1)):
        raise HTTPException(409, "仍有定时任务使用该渠道，请先调整通知设置")
    if await db.scalar(select(ChannelBinding.id).where(ChannelBinding.channel_id == channel_id).limit(1)):
        raise HTTPException(409, "仍有用户绑定该渠道，请先解除绑定")
    audit(db, user.id, user.tenant_id, "channel.delete", channel_id)
    conn_mgr = getattr(request.app.state, "channel_connection_manager", None)
    if conn_mgr:
        await conn_mgr.stop_channel(channel_id)

    await db.execute(delete(ChannelInboxEvent).where(ChannelInboxEvent.channel_id == channel_id))
    await db.execute(delete(ChannelInboxLease).where(ChannelInboxLease.channel_id == channel_id))
    await db.execute(delete(ChannelBinding).where(ChannelBinding.channel_id == channel_id))
    await db.execute(delete(ChannelSessionMapping).where(ChannelSessionMapping.channel_id == channel_id))
    await db.execute(delete(ChannelBindCode).where(ChannelBindCode.channel_id == channel_id))
    await db.execute(delete(ChannelConfig).where(ChannelConfig.id == channel_id))
    await db.commit()


@router.get("/{channel_id}/bindings", response_model=list[ChannelBindingOut])
async def list_channel_bindings(
    channel_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    """Only tenant-owned channels expose their binding list to tenant managers."""
    # Verify channel belongs to tenant
    ch_result = await db.execute(
        select(ChannelConfig).where(
            ChannelConfig.id == channel_id,
            channel_access(user.tenant_id, user.id) | management_condition(ChannelConfig, user.id, user.tenant_id),
        )
    )
    channel = ch_result.scalar_one_or_none()
    if channel is None:
        raise HTTPException(status_code=404, detail="渠道不存在")

    manage_all = channel.tenant_owned and await is_tenant_admin(db, user.id, user.tenant_id)
    result = await db.execute(
        select(ChannelBinding)
        .where(
            ChannelBinding.tenant_id == channel.tenant_id,
            ChannelBinding.channel_id == channel.id,
            *([] if manage_all else [ChannelBinding.user_id == user.id]),
        )
        .order_by(ChannelBinding.created_at.desc())
    )
    return [_binding_to_dict(b) for b in result.scalars().all()]


# ---- User-facing binding endpoints ----

user_router = APIRouter(prefix="/api/channel-bindings", tags=["channel-bindings"])


@user_router.get("", response_model=list[ChannelBindingOut])
async def list_my_bindings(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    """List the current user's channel bindings."""
    result = await db.execute(
        select(ChannelBinding)
        .where(ChannelBinding.user_id == user.id, ChannelBinding.tenant_id == user.tenant_id, ChannelBinding.channel_id.is_not(None))
        .order_by(ChannelBinding.created_at.desc())
    )
    return [_binding_to_dict(b) for b in result.scalars().all()]


@user_router.post("/bind", response_model=BindCodeResponse)
async def bind_with_code(
    req: BindCodeRequest,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Consume a bind code to link a channel identity to the current user.

    The code is only valid within the tenant whose channel issued it.
    """
    channel = await db.scalar(select(ChannelConfig).where(
        ChannelConfig.id == req.channel_id, ChannelConfig.status == "enabled",
        channel_access(user.tenant_id, user.id),
    ).with_for_update(read=True))
    if channel is None:
        raise HTTPException(status_code=404, detail="渠道不存在")
    try:
        await consume_bind_code(db, req.code, user.id, user.tenant_id, req.channel_id)
        audit(db, user.id, user.tenant_id, "channel.bind", req.channel_id)
        await db.commit()
        return {
            "message": "绑定成功。可在定时任务中选择该账号接收通知，对话仍需关联智能体的使用权限。",
            "channel_id": req.channel_id,
            "external_id": None,
        }
    except BindCodeRateLimited as e:
        raise HTTPException(status_code=429, detail=str(e))
    except BindCodeInvalid as e:
        raise HTTPException(status_code=400, detail=str(e))
    except BindCodeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@user_router.delete("/{binding_id}", status_code=204)
async def unbind(
    binding_id: UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Unlink an identity in the current tenant; admins may manage other users."""
    result = await db.execute(
        select(ChannelBinding).where(
            ChannelBinding.id == binding_id,
            ChannelBinding.tenant_id == user.tenant_id,
            (ChannelBinding.user_id == user.id) | ChannelBinding.channel_id.in_(
                select(ChannelConfig.id).where(ChannelConfig.tenant_owned,
                    management_condition(ChannelConfig, user.id, user.tenant_id))
            ),
        ).with_for_update()
    )
    binding = result.scalar_one_or_none()
    if binding is None:
        raise HTTPException(status_code=404, detail="绑定记录不存在")

    from agent_platform.channels.binding import unbind_external

    audit(db, user.id, user.tenant_id, "channel.unbind", binding.id)
    await unbind_external(db, binding.tenant_id, binding.channel_id, binding.external_id)
    await db.commit()
