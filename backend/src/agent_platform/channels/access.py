"""Channel configuration, directory visibility and delivery have distinct permissions."""

from uuid import UUID

from sqlalchemy import and_, or_, select

from agent_platform.auth.permissions import visible_filter
from agent_platform.core.execution_scope import ExecutionAccessError
from agent_platform.db.models import ChannelBinding, ChannelConfig, Tenant, TenantMembership, User


def channel_access(tenant_id: UUID, user_id: UUID):
    bound = (
        select(ChannelBinding.id)
        .where(
            ChannelBinding.channel_id == ChannelConfig.id,
            ChannelBinding.tenant_id == tenant_id,
            ChannelBinding.user_id == user_id,
        )
        .correlate(ChannelConfig)
        .exists()
    )
    return or_(
        visible_filter(ChannelConfig, user_id, tenant_id),
        and_(ChannelConfig.tenant_id == tenant_id, ChannelConfig.visibility == "legacy", bound),
    )


async def notification_binding(
    db,
    tenant_id: UUID,
    user_id: UUID,
    channel_id: UUID,
    binding_id: UUID | None = None,
    *,
    lock: bool = False,
) -> ChannelBinding:
    """Only the recipient can select a delivery identity. Do not silently rebind."""
    query = (
        select(ChannelBinding)
        .join(ChannelConfig, ChannelConfig.id == ChannelBinding.channel_id)
        .join(Tenant, Tenant.id == ChannelConfig.tenant_id)
        .join(
            TenantMembership,
            and_(
                TenantMembership.tenant_id == Tenant.id,
                TenantMembership.user_id == ChannelBinding.user_id,
            ),
        )
        .join(User, User.id == TenantMembership.user_id)
        .where(
            ChannelBinding.tenant_id == tenant_id,
            ChannelBinding.user_id == user_id,
            ChannelConfig.id == channel_id,
            ChannelConfig.status == "enabled",
            Tenant.is_active,
            User.is_active,
            channel_access(tenant_id, user_id),
        )
    )
    if binding_id:
        query = query.where(ChannelBinding.id == binding_id)
    if lock:
        query = query.with_for_update(read=True, of=[ChannelConfig, ChannelBinding])
    rows = (await db.scalars(query.limit(2).execution_options(populate_existing=True))).all()
    if not rows:
        raise ExecutionAccessError("通知渠道不可用或尚未绑定本人账号，请重新选择")
    if len(rows) != 1:
        raise ExecutionAccessError("该渠道有多个绑定，请明确选择接收账号")
    return rows[0]
