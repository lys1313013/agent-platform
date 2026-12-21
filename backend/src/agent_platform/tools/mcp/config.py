"""Build the runtime configuration from a persisted MCP server."""

from agent_platform.core.credentials import decrypt_tool_secret
from agent_platform.db.models import MCPServer


def server_config(server: MCPServer) -> dict:
    """Build config dict from MCPServer model for MCPManager."""
    return {
        "name": server.name,
        "transport_type": server.transport_type,
        "url": server.url,
        "headers": {
            key: decrypt_tool_secret(str(value)) for key, value in (server.headers or {}).items()
        },
        "tenant_id": server.tenant_id,
        "created_by": server.created_by,
        "visibility": server.visibility,
        "tenant_owned": server.tenant_owned,
        "public_only": True,
        "tool_prefix": server.tool_prefix,
        "timeout": server.timeout,
    }
