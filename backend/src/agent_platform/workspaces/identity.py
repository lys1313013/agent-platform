"""Keep the sandbox identifier stable per tenant and account."""

from uuid import NAMESPACE_URL, UUID, uuid5


def sandbox_owner(user_id: UUID | str, tenant_id: UUID) -> str:
    return str(uuid5(NAMESPACE_URL, f"aio-agent-platform/sandbox/{tenant_id}/{user_id}"))
