"""Actual owner MCP protocol via the same v2 SDK as NoSale Smart."""
import asyncio
from datetime import timedelta
from uuid import uuid4

import httpx2
from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.transport_security import TransportSecuritySettings

from billing.models import OwnerOperationsSettings
from guard.email_pin import SESSION_OWNER_VERIFIED
from guard.models import OwnerMCPProposal
from .owner_auth import RESOURCE, TOOLS


@override_settings(NOSALE_OWNER_MCP_READY=True, NOSALE_OWNER_MCP_ACTIONS_READY=True,
    SAAS_PIN_AUTH_ENABLED=True, REQUIRE_EMAIL_VERIFICATION=True,
    SAAS_WB_NETWORK_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class OwnerProtocolTests(TransactionTestCase):
    def test_real_http_scope_proposal_and_revocation(self):
        from .owner_server import mcp
        owner=User.objects.create_superuser("protocol-owner@example.test","protocol-owner@example.test","test-password")
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"push_delivery_enabled":True})
        self.client.force_login(owner)
        session=self.client.session
        now=timezone.now()
        session[SESSION_OWNER_VERIFIED]={"user_id":owner.pk,"verified_at":now.timestamp(),
            "valid_until":(now+timedelta(minutes=20)).timestamp()}
        session.save()
        url=reverse("nosale_owner_mcp")

        def issue(scope):
            response=self.client.post(url,{"action":"issue","allow_proposals":"1" if scope else "0"})
            self.assertEqual(response.status_code,200)
            return response.context["token"]

        def approve():
            proposal=OwnerMCPProposal.objects.get()
            self.assertTrue(OwnerOperationsSettings.objects.get(pk=1).push_delivery_enabled)
            self.assertEqual(self.client.post(url,{"action":"approve","confirmed":"1","proposal_id":str(proposal.pk)}).status_code,302)
            self.assertFalse(OwnerOperationsSettings.objects.get(pk=1).push_delivery_enabled)

        def revoke():
            self.assertEqual(self.client.post(url,{"action":"revoke"}).status_code,302)

        app=mcp.streamable_http_app(stateless_http=True,json_response=True,max_request_body_size=16384,
            transport_security=TransportSecuritySettings(
                allowed_hosts=["127.0.0.1:8100"],allowed_origins=[]))

        async def db_call(fn, *args):
            # asyncio.run uses a separate thread-sensitive executor. Django's
            # main-thread teardown cannot close connections owned by that thread.
            def wrapped():
                try:
                    return fn(*args)
                finally:
                    connections.close_all()
            return await sync_to_async(wrapped, thread_sensitive=True)()

        async def run():
            async def denied(token):
                # Authentication precedes JSON-RPC validation; never log raw bearer.
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                    base_url="http://127.0.0.1:8100",headers={"Authorization":"Bearer "+token}) as http:
                    response=await http.post("/mcp",json={"jsonrpc":"2.0","id":1,"method":"tools/list"})
                    self.assertEqual(response.status_code,401)

            async def call(token, name, args):
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                    headers={"Authorization":"Bearer "+token},follow_redirects=False,trust_env=False) as http:
                    async with Client(streamable_http_client(RESOURCE,http_client=http)) as client:
                        return await client.call_tool(name,args)

            async with app.router.lifespan_context(app):
                await denied("invalid")
                read_only=await db_call(issue, False)
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                    headers={"Authorization":"Bearer "+read_only},follow_redirects=False,trust_env=False) as http:
                    async with Client(streamable_http_client(RESOURCE,http_client=http)) as client:
                        result=await client.list_tools()
                        rows=result.tools if hasattr(result,"tools") else result
                        self.assertEqual({t.name for t in rows},set(TOOLS)|{"owner_propose_notification_policy"})
                args={"setting":"push_delivery_enabled","enabled":False,"request_id":str(uuid4())}
                blocked=await call(read_only,"owner_propose_notification_policy",args)
                self.assertTrue(blocked.is_error)
                self.assertFalse(await db_call(OwnerMCPProposal.objects.exists))
                token=await db_call(issue, True)
                await denied(read_only)
                diag=await call(token,"owner_system_status",{})
                self.assertFalse(diag.is_error)
                runtime=await call(token,"owner_runtime_evidence",{})
                self.assertFalse(runtime.is_error)
                proposed=await call(token,"owner_propose_notification_policy",args)
                self.assertFalse(proposed.is_error)
                await db_call(approve)
                await db_call(revoke)
                await denied(token)
        asyncio.run(run())
        # PostgreSQL must have no other sessions on this disposable test DB.
        # Detect leaks here, before Django attempts to drop the database.
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_stat_activity "
                               "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                               "AND backend_type = 'client backend'")
                count = cursor.fetchone()[0]
            self.assertEqual(count, 0, "Owner protocol leaked a PostgreSQL connection")

