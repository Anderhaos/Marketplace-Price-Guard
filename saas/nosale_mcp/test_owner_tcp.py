"""Real TCP transport regression on a disposable loopback socket and test DB."""
import asyncio
import socket
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import httpx2
import uvicorn
from django.contrib.auth.models import User
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from guard.email_pin import SESSION_OWNER_VERIFIED
from .owner_auth import TOOLS


class OwnerStartupTests(SimpleTestCase):
    @override_settings(NOSALE_OWNER_MCP_READY=False)
    def test_disabled_startup_does_not_bind(self):
        from .owner_server import main
        with patch("uvicorn.run") as run:
            with self.assertRaisesRegex(SystemExit,"disabled"):
                main()
            run.assert_not_called()


@override_settings(NOSALE_OWNER_MCP_READY=True, NOSALE_OWNER_MCP_ACTIONS_READY=False,
    SAAS_PIN_AUTH_ENABLED=True, REQUIRE_EMAIL_VERIFICATION=True,
    SAAS_WB_NETWORK_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class OwnerTCPTests(TransactionTestCase):
    def test_private_tcp_sdk_and_transport_rejection(self):
        from .owner_server import create_owner_app
        owner=User.objects.create_superuser("tcp-owner@example.test","tcp-owner@example.test","test-password")
        self.client.force_login(owner)
        session=self.client.session
        now=timezone.now()
        session[SESSION_OWNER_VERIFIED]={"user_id":owner.pk,"verified_at":now.timestamp(),
            "valid_until":(now+timedelta(minutes=20)).timestamp()}
        session.save()
        url=reverse("nosale_owner_mcp")

        def issue():
            response=self.client.post(url,{"action":"issue"})
            self.assertEqual(response.status_code,200)
            return response.context["token"]

        token=issue()
        # Real ephemeral loopback TCP; reserve the socket before starting the
        # server, so parallel CI jobs never fight for port 8100. Host header
        # deliberately represents the production tunnel endpoint, unchanged.
        listener=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        listener.bind(("127.0.0.1",0))
        port=listener.getsockname()[1]
        endpoint=f"http://127.0.0.1:{port}/mcp"
        server=uvicorn.Server(uvicorn.Config(create_owner_app(),host="127.0.0.1",
            port=port,proxy_headers=False,access_log=False,log_level="warning",
            lifespan="on",timeout_keep_alive=5,timeout_graceful_shutdown=5))
        errors=[]
        def serve():
            try:
                server.run(sockets=[listener])
            except BaseException as exc:
                errors.append(type(exc).__name__)
        thread=threading.Thread(target=serve,name="nosale-owner-tcp-test",daemon=True)
        thread.start()
        try:
            deadline=time.monotonic()+10
            while not server.started and thread.is_alive() and time.monotonic()<deadline:
                time.sleep(.025)
            self.assertTrue(server.started,"Owner TCP startup failed: "+str(errors))

            async def rpc(raw, host="127.0.0.1:8100", origin=None):
                headers={"Host":host,"Accept":"application/json, text/event-stream"}
                if raw is not None:
                    headers["Authorization"]="Bearer "+raw
                if origin is not None:
                    headers["Origin"]=origin
                async with httpx2.AsyncClient(headers=headers,trust_env=False,
                        follow_redirects=False,timeout=5) as http:
                    response=await http.post(endpoint,json={"jsonrpc":"2.0","id":1,"method":"tools/list"})
                    return response.status_code

            async def sdk(raw):
                async with httpx2.AsyncClient(headers={"Host":"127.0.0.1:8100","Authorization":"Bearer "+raw},
                        trust_env=False,follow_redirects=False,timeout=10) as http:
                    async with Client(streamable_http_client(endpoint,http_client=http)) as client:
                        result=await client.list_tools()
                        rows=result.tools if hasattr(result,"tools") else result
                        self.assertEqual({row.name for row in rows},set(TOOLS)|{"owner_propose_notification_policy"})
                        for name in ("owner_system_status","owner_runtime_evidence"):
                            result=await client.call_tool(name,{})
                            self.assertFalse(result.is_error)
                        result=await client.call_tool("owner_propose_notification_policy",
                            {"setting":"push_delivery_enabled","enabled":False,
                             "request_id":"b5334327-de6d-4c45-978a-d4b7f9617f8e"})
                        self.assertTrue(result.is_error)

            self.assertEqual(asyncio.run(rpc(None)),401)
            self.assertEqual(asyncio.run(rpc("invalid")),401)
            self.assertEqual(asyncio.run(rpc(token,host="evil.example:8100")),403)
            self.assertEqual(asyncio.run(rpc(token,host="owner-mcp:8100")),403)
            self.assertEqual(asyncio.run(rpc(token,origin="https://evil.example")),403)
            self.assertEqual(asyncio.run(rpc(token,origin="null")),403)
            self.assertEqual(asyncio.run(rpc(token,origin="http://127.0.0.1:8100")),403)
            asyncio.run(sdk(token))
            replacement=issue()
            self.assertEqual(asyncio.run(rpc(token)),401)
            asyncio.run(sdk(replacement))
            self.assertEqual(self.client.post(url,{"action":"revoke"}).status_code,302)
            self.assertEqual(asyncio.run(rpc(replacement)),401)
        finally:
            server.should_exit=True
            thread.join(timeout=10)
            listener.close()
        self.assertFalse(thread.is_alive(),"Owner test listener failed to shut down")
        self.assertEqual(errors,[])
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as check:
            check.settimeout(1)
            self.assertNotEqual(check.connect_ex(("127.0.0.1",port)),0)
        if connection.vendor=="postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                               "AND pid<>pg_backend_pid() AND backend_type='client backend'")
                self.assertEqual(cursor.fetchone()[0],0,"TCP server leaked a test DB connection")
