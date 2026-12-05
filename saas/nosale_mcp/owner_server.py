"""Separate owner-only MCP, optional loopback service; never mounted on seller MCP."""
import asyncio
import os
from typing import Literal

os.environ.setdefault("DJANGO_SETTINGS_MODULE","portal.settings")
import django
django.setup()

from django.db import close_old_connections, connections
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, StrictBool
from .owner_auth import RESOURCE, SCOPE, PROPOSAL_SCOPE, verify
from .owner_tools import invoke
from .owner_proposals import propose


def _db(fn,*args):
    close_old_connections()
    try:
        return fn(*args)
    finally:
        connections.close_all()


class OwnerTokenVerifier(TokenVerifier):
    async def verify_token(self, token: str) -> AccessToken | None:
        principal=await asyncio.to_thread(_db,verify,token)
        if principal is None:
            return None
        return AccessToken(token=token,client_id="nosale-owner",subject=str(principal["owner_id"]),
            scopes=[SCOPE] + ([PROPOSAL_SCOPE] if principal.get("allow_proposals") else []),
            resource=RESOURCE,claims=principal)


mcp=MCPServer("NoSale Owner MCP",version="0.1.0",
    instructions="Private owner diagnostics and optional notification-policy proposals. Only the owner web UI can approve changes. No seller trade, secrets, shell, SQL or external requests.",
    token_verifier=OwnerTokenVerifier(),
    auth=AuthSettings(issuer_url=AnyHttpUrl("https://nosale.pro/"),
        resource_server_url=AnyHttpUrl(RESOURCE),required_scopes=[SCOPE],validate_token_resource=True))


async def _call(name):
    token=get_access_token()
    if token is None or SCOPE not in token.scopes:
        raise PermissionError("Owner authorization required")
    return await asyncio.to_thread(_db,invoke,token.token,name)


@mcp.tool()
async def owner_system_status() -> dict:
    """Local configuration and database status, not external provider or worker liveness."""
    return await _call("owner_system_status")


@mcp.tool()
async def owner_queue_status() -> dict:
    """Aggregate queues and unresolved write/rate holds, no seller data."""
    return await _call("owner_queue_status")


@mcp.tool()
async def owner_api_economy() -> dict:
    """Recent bounded request sample and configured budget; not actual provider billing."""
    return await _call("owner_api_economy")


@mcp.tool()
async def owner_billing_status() -> dict:
    """Tariff configuration and aggregate payment status, no bank calls."""
    return await _call("owner_billing_status")


@mcp.tool()
async def owner_release_readiness() -> dict:
    """Read-only release checks, never an authorization to deploy."""
    return await _call("owner_release_readiness")


@mcp.tool()
async def owner_event_summary() -> dict:
    """Counts of recent events, never raw messages or personal data."""
    return await _call("owner_event_summary")


@mcp.tool()
async def owner_runtime_evidence() -> dict:
    """Last sanitized host observation: Docker health, backup compare and image IDs.
    Missing/stale evidence is unavailable; not a decrypted restore or release approval."""
    return await _call("owner_runtime_evidence")


@mcp.tool()
async def owner_propose_notification_policy(
    setting: Literal["push_delivery_enabled", "daily_digests_enabled", "instant_events_enabled"],
    enabled: StrictBool,
    request_id: str,
) -> dict:
    """Prepare a five-minute proposal, never apply it. Use a unique UUID4 request ID.
    Owner must verify the old/new state and explicitly approve in the web panel."""
    token = get_access_token()
    if token is None or PROPOSAL_SCOPE not in token.scopes:
        raise PermissionError("Owner proposal scope required")
    return await asyncio.to_thread(_db, propose, token.token, setting, enabled, request_id)


if __name__=="__main__":
    mcp.run(transport="streamable-http",host="0.0.0.0",port=8100,stateless_http=True,json_response=True,
        max_request_body_size=16384,transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:8100","localhost:8100","owner-mcp:8100"],allowed_origins=[]))
