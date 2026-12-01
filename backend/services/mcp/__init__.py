"""
Pacote do servidor MCP (Model Context Protocol) da Bússola Astrológica.
"""
from services.mcp.auth import hash_mcp_token, require_mcp_auth
from services.mcp.rate_limit import (
    get_category_limit_per_min,
    get_client_ip,
    get_global_limit_per_min,
    mcp_rate_limiter,
)
from services.mcp.registry import (
    MCP_PROTOCOL_VERSION,
    MCP_SERVER_NAME,
    MCP_SERVER_VERSION,
    McpRateLimitExceeded,
    call_mcp_tool,
    handle_mcp_request,
    list_mcp_tools,
    list_mcp_tools_with_category,
)

__all__ = [
    "MCP_PROTOCOL_VERSION",
    "MCP_SERVER_NAME",
    "MCP_SERVER_VERSION",
    "McpRateLimitExceeded",
    "call_mcp_tool",
    "get_category_limit_per_min",
    "get_client_ip",
    "get_global_limit_per_min",
    "handle_mcp_request",
    "hash_mcp_token",
    "list_mcp_tools",
    "list_mcp_tools_with_category",
    "mcp_rate_limiter",
    "require_mcp_auth",
]
