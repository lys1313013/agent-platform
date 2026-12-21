"""Channel binding — external-user resolution, bind-code lifecycle.

Bindings are scoped by tenant and channel. External identities never carry
over to another channel.

Flow overview:
  1. External user sends first message → ``resolve_external_user`` finds no
     live binding → the pipeline replies with a bind-code guide.
  2. User sends ``/bind`` → ``issue_bind_code`` writes a 6-digit code valid
     for 10 minutes. Rate-limited to 3 per minute per external_id.
  3. Web user submits the code via ``consume_bind_code``. The code is only
     valid within the channel's tenant. On success a binding is created.
"""

from __future__ import annotations

import random
import string
from datetime import UTC, datetime, timedelta
from uuid import UUID

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.db.models import (
    ChannelBindCode,
    ChannelBinding,
    User,
)

logger = structlog.get_logger()

BIND_CODE_TTL_MINUTES = 10
BIND_CODE_RATE_LIMIT_PER_MINUTE = 3


def _generate_code() -> str:
    return "".join(random.choices(string.digits, k=6))


async def resolve_external_user(
    db: AsyncSession,
    tenant_id: UUID,
    channel_id: UUID,
    external_id: str,
) -> UUID | None:
    """Return the bound platform user_id for an external user within a channel.

    Never creates a ``User`` row. Returns ``None`` when the external user has
    no live binding — the pipeline then guides them through the bind-code
    flow.
    """
    result = await db.execute(
        select(ChannelBinding).where(
            ChannelBinding.tenant_id == tenant_id,
            ChannelBinding.channel_id == channel_id,
            ChannelBinding.external_id == external_id,
        ).with_for_update(read=True)
    )
    binding = result.scalar_one_or_none()
    if binding is None:
        return None
    user = await db.scalar(select(User).where(User.id == binding.user_id))
    if user is None or not user.is_active:
        return None
    return binding.user_id


async def issue_bind_code(
    db: AsyncSession,
    channel_id: UUID,
    external_id: str,
    tenant_id: UUID,
) -> tuple[str, datetime]:
    """Generate a 6-digit bind code for this external user.

    Raises RateLimitError if they've requested more than the allowed count in
    the past minute.
    """
    now = datetime.now(UTC)
    window_start = now - timedelta(minutes=1)
    result = await db.execute(
        select(ChannelBindCode).where(
            ChannelBindCode.channel_id == channel_id,
            ChannelBindCode.external_id == external_id,
            ChannelBindCode.created_at >= window_start,
        )
    )
    recent = result.scalars().all()
    if len(recent) >= BIND_CODE_RATE_LIMIT_PER_MINUTE:
        raise BindCodeRateLimited("绑定码请求过于频繁，请稍后再试")

    # Invalidate any prior unused codes for this user (one active code at a time).
    from sqlalchemy import update as sql_update
    await db.execute(
        sql_update(ChannelBindCode)
        .where(
            ChannelBindCode.channel_id == channel_id,
            ChannelBindCode.external_id == external_id,
            ChannelBindCode.used_at.is_(None),
        )
        .values(used_at=now)  # mark as consumed to prevent reuse
    )

    code = _generate_code()
    expires_at = now + timedelta(minutes=BIND_CODE_TTL_MINUTES)
    record = ChannelBindCode(
        code=code,
        tenant_id=tenant_id,
        channel_id=channel_id,
        external_id=external_id,
        expires_at=expires_at,
    )
    db.add(record)
    await db.flush()
    return code, expires_at


async def consume_bind_code(
    db: AsyncSession,
    code: str,
    real_user_id: UUID,
    real_tenant_id: UUID,
    channel_id: UUID,
) -> None:
    """Consume a bind code and link the external user to ``real_user_id``.

    The code is only valid within the tenant whose channel issued it —
    cross-tenant consumption is rejected. Creates a ``ChannelBinding``
    (scoped to the channel) on success. Raises BindCodeInvalid on any failure
    (expired / already used / unknown code / tenant mismatch / already bound).
    """
    now = datetime.now(UTC)
    result = await db.execute(
        select(ChannelBindCode).where(
            ChannelBindCode.code == code,
            ChannelBindCode.used_at.is_(None),
            ChannelBindCode.channel_id == channel_id,
        ).with_for_update()
    )
    record = result.scalar_one_or_none()
    if record is None:
        raise BindCodeInvalid("绑定码不存在或已被使用")
    if record.expires_at < now:
        raise BindCodeInvalid("绑定码已过期")
    if record.tenant_id != real_tenant_id:
        raise BindCodeInvalid("该绑定码属于其他租户，请切换到对应租户后再绑定")

    # Locate the binding row for this external user (channel-scoped).
    binding = await db.scalar(
        select(ChannelBinding).where(
            ChannelBinding.tenant_id == record.tenant_id,
            ChannelBinding.channel_id == channel_id,
            ChannelBinding.external_id == record.external_id,
        )
    )

    if binding is not None:
        if binding.user_id == real_user_id:
            raise BindCodeInvalid("该渠道已绑定到当前账号")
        raise BindCodeInvalid("该渠道已绑定到其他账号，请先在 Web 端解绑")

    db.add(
        ChannelBinding(
            tenant_id=record.tenant_id,
            channel_id=channel_id,
            external_id=record.external_id,
            user_id=real_user_id,
        )
    )

    record.used_by = real_user_id
    record.used_at = now
    await db.flush()

    logger.info(
        "bind_code_consumed",
        tenant_id=str(record.tenant_id),
        channel_id=str(record.channel_id),
        external_id=str(record.external_id),
        real_user_id=str(real_user_id),
    )


async def unbind_external(
    db: AsyncSession,
    tenant_id: UUID,
    channel_id: UUID,
    external_id: str,
) -> None:
    """Remove the binding for an external user. The linked platform account
    is unlinked but kept.
    """
    result = await db.execute(
        select(ChannelBinding).where(
            ChannelBinding.tenant_id == tenant_id,
            ChannelBinding.channel_id == channel_id,
            ChannelBinding.external_id == external_id,
        ).with_for_update()
    )
    binding = result.scalar_one_or_none()
    if binding is None:
        return

    from agent_platform.db.models import ChannelSessionMapping, CronJob

    # A task created before explicit recipients must not target another identity after unlink.
    await db.execute(update(CronJob).where(
        CronJob.tenant_id == tenant_id, CronJob.user_id == binding.user_id,
        CronJob.channel_id == channel_id, CronJob.channel_binding_id.is_(None),
    ).values(channel_binding_id=binding.id))
    await db.execute(
        update(ChannelSessionMapping).where(
            ChannelSessionMapping.channel_id == channel_id,
            ChannelSessionMapping.external_id == external_id,
            ChannelSessionMapping.is_active.is_(True),
        ).values(is_active=False)
    )
    from sqlalchemy import delete as sql_delete
    await db.execute(sql_delete(ChannelBinding).where(ChannelBinding.id == binding.id))
    await db.flush()


# --- Exceptions ---


class BindCodeError(Exception):
    """Base error for bind-code operations."""


class BindCodeRateLimited(BindCodeError):
    pass


class BindCodeInvalid(BindCodeError):
    pass
