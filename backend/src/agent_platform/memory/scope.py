"""Memory belongs to the intersection of a user, a tenant and an optional agent."""

from uuid import UUID

from agent_platform.core.execution_scope import ExecutionAccessError, execution_tenant_id


def memory_tenant(requested: UUID | None = None) -> UUID:
    """Use the verified execution or management scope, never a mutable UI fallback."""
    tenant_id = execution_tenant_id()
    if tenant_id and requested and requested != tenant_id:
        raise ExecutionAccessError("记忆所属租户与当前操作不一致")
    if tenant_id is None:
        if requested is None:
            raise ExecutionAccessError("缺少记忆所属租户")
        return requested
    return tenant_id


def same_tenant(states: dict) -> bool:
    tenant = str(memory_tenant())
    return all(state.get("tenant_id") == tenant for state in states.values())
