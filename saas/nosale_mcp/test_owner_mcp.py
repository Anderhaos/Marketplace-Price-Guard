"""Owner MCP: isolated identity, explicit grants, safe aggregate tools."""
import asyncio
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import AccessGrant, MarketplaceAPIAttempt
from guard.email_pin import SESSION_OWNER_VERIFIED, TRUSTED_DEVICE_COOKIE
from guard.models import GuardAccount, GuardEvent, OwnerMCPGrant, OwnerMCPAudit, OwnerTrustedDevice, Product
from .auth import issue_store_token, verify_store_token
from .owner_auth import MAX_CALLS, RESOURCE, SCOPE, TOOLS, OwnerAccessDenied, verify
from .owner_tools import invoke, REGISTRY


@override_settings(NOSALE_OWNER_MCP_READY=True, SAAS_PIN_AUTH_ENABLED=True,
    REQUIRE_EMAIL_VERIFICATION=True, SAAS_ACCESS_ENFORCED=True, SAAS_WB_NETWORK_ENABLED=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    })
class OwnerMCPTests(TestCase):
    def setUp(self):
        self.owner=User.objects.create_superuser("owner-mcp@example.test","owner-mcp@example.test","test-pass-123")
        self.seller=User.objects.create_user("seller-mcp@example.test",password="test-pass-123")
        self.account=GuardAccount.objects.create(user=self.seller,name="PRIVATE SELLER NAME",token_ciphertext="PRIVATE TOKEN")
        Product.objects.create(account=self.account,nm_id=987654321,title="PRIVATE PRODUCT",price=12345)
        GuardEvent.objects.create(account=self.account,kind="price_changed",message="PRIVATE EVENT",details={"secret":"PRIVATE DATA"})
        AccessGrant.objects.create(user=self.seller,source="admin",source_ref="owner-mcp-boundary",
            plan="standard",starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        self.client.force_login(self.owner)
        self.url=reverse("nosale_owner_mcp")

    def fresh(self,seconds=0):
        session=self.client.session
        now=timezone.now()
        session[SESSION_OWNER_VERIFIED]={"user_id":self.owner.pk,
            "verified_at":(now-timedelta(seconds=seconds)).timestamp(),
            "valid_until":(now+timedelta(minutes=20)).timestamp()}
        session.save()

    def issue(self):
        self.fresh()
        response=self.client.post(self.url,{"action":"issue"})
        self.assertEqual(response.status_code,200)
        self.assertIn("no-store",response["Cache-Control"])
        token=response.context["token"]
        self.assertTrue(token.startswith("nso1_"))
        self.assertContains(response,token)
        return token

    def test_owner_requires_fresh_email_and_no_seller_access(self):
        self.assertNotEqual(self.client.post(self.url,{"action":"issue"}).status_code,200)
        self.fresh(seconds=301)
        self.assertEqual(self.client.post(self.url,{"action":"issue"}).status_code,403)
        self.assertFalse(OwnerMCPGrant.objects.exists())
        seller_client=Client()
        seller_client.force_login(self.seller)
        self.assertEqual(seller_client.get(self.url).status_code,403)
        self.assertEqual(seller_client.post(self.url,{"action":"issue"}).status_code,403)
        self.assertEqual(seller_client.get("/admin/code/?mcp=1").status_code,403)
        self.assertFalse(OwnerMCPGrant.objects.exists())

    def test_email_stepup_on_trusted_session_and_one_time_display(self):
        self.fresh(seconds=500)
        with patch("guard.email_pin.secrets.randbelow",return_value=42):
            self.assertEqual(self.client.get("/admin/code/?mcp=1").status_code,200)
        response=self.client.post("/admin/code/?mcp=1",{"code":"0042","remember_device":"yes"})
        self.assertRedirects(response,self.url,fetch_redirect_response=False)
        self.assertFalse(OwnerTrustedDevice.objects.exists())
        self.assertIn("verified_at",self.client.session[SESSION_OWNER_VERIFIED])
        response=self.client.post(self.url,{"action":"issue"})
        self.assertEqual(response.status_code,200)
        token=response.context["token"]
        self.assertIsNotNone(verify(token))
        grant=OwnerMCPGrant.objects.get()
        self.assertNotEqual(grant.token_digest,token)
        self.assertEqual(len(grant.token_digest),64)
        self.assertLessEqual(grant.expires_at-timezone.now(),timedelta(minutes=10))
        self.assertNotContains(self.client.get(self.url),token)
        self.assertFalse(verify(token+"extra"))

    def test_remembered_browser_is_not_fresh_email_verification(self):
        with patch("guard.email_pin.secrets.randbelow",return_value=42):
            self.assertEqual(self.client.get("/admin/code/").status_code,200)
        response=self.client.post("/admin/code/",{"code":"0042","remember_device":"yes"})
        self.assertIn(TRUSTED_DEVICE_COOKIE,response.cookies)
        self.assertEqual(OwnerTrustedDevice.objects.count(),1)
        self.fresh(seconds=301)
        self.assertEqual(self.client.post(self.url,{"action":"issue"}).status_code,403)
        self.assertFalse(OwnerMCPGrant.objects.exists())

    def test_cross_audience_and_seller_grant_independence(self):
        token=self.issue()
        seller_token=issue_store_token(self.seller,self.account)
        self.assertIsNone(verify(seller_token))
        self.assertIsNone(verify_store_token(token))
        self.assertIsNotNone(verify(token)) # owner has no subscription
        self.assertEqual(verify(token)["owner_id"],self.owner.pk)
        with self.assertRaises(PermissionError):
            invoke(token,"wb_products")
        with self.assertRaises(PermissionError):
            invoke(seller_token,"owner_system_status")
        self.assertEqual(OwnerMCPGrant.objects.get().calls,0)

    def test_rotation_revocation_logout(self):
        first=self.issue()
        second=self.issue()
        self.assertIsNone(verify(first))
        self.assertIsNotNone(verify(second))
        self.assertEqual(self.client.post(self.url,{"action":"revoke"}).status_code,302)
        self.assertIsNone(verify(second))
        third=self.issue()
        self.client.post(reverse("logout"))
        self.assertIsNone(verify(third))
        self.assertEqual(OwnerMCPAudit.objects.filter(action="rotate").count(),1)
        self.assertEqual(OwnerMCPAudit.objects.filter(action="revoke").count(),1)
        self.assertEqual(OwnerMCPAudit.objects.filter(action="issue").count(),3)

    def test_password_role_and_session_revocation(self):
        token=self.issue()
        User.objects.filter(pk=self.owner.pk).update(is_staff=False)
        self.assertIsNone(verify(token))
        User.objects.filter(pk=self.owner.pk).update(is_staff=True)
        self.assertIsNotNone(verify(token))
        self.owner.set_password("different-password")
        self.owner.save(update_fields=["password"])
        self.assertIsNone(verify(token))

    def test_expiry_call_limit_and_fence(self):
        token=self.issue()
        OwnerMCPGrant.objects.update(calls=MAX_CALLS-1)
        self.assertTrue(invoke(token,"owner_system_status")["database_responding"])
        self.assertIsNone(verify(token))
        with self.assertRaises(OwnerAccessDenied):
            invoke(token,"owner_system_status")
        token=self.issue()
        OwnerMCPGrant.objects.filter(revoked_at__isnull=True).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.assertIsNone(verify(token))
        token=self.issue()
        with self.settings(NOSALE_OWNER_MCP_READY=False):
            self.assertIsNone(verify(token))
            self.assertEqual(self.client.get(self.url).status_code,404)
        with self.settings(SAAS_PIN_AUTH_ENABLED=False):
            self.assertIsNone(verify(token))

    def test_csrf_required_for_issuance_and_revocation(self):
        strict=Client(enforce_csrf_checks=True)
        strict.force_login(self.owner)
        for action in ("issue","revoke"):
            self.assertEqual(strict.post(self.url,{"action":action}).status_code,403)
        self.assertFalse(OwnerMCPGrant.objects.exists())

    def test_registry_returns_only_local_bounded_aggregate_data(self):
        token=self.issue()
        MarketplaceAPIAttempt.objects.create(request_id=uuid4(),started_at=timezone.now(),
            marketplace="wb",method="GET",endpoint="PRIVATE ENDPOINT",
            customer_id=self.seller.pk,store_id=self.account.pk,status=200,
            signed=True,units=42)
        before=Product.objects.get(account=self.account).price
        self.assertEqual(set(REGISTRY),set(TOOLS))
        with patch("guard.wb.urlopen",side_effect=AssertionError("WB network forbidden")), patch(
                "guard.ai_gateway.build_opener",side_effect=AssertionError("AI network forbidden")):
            outputs={name:invoke(token,name) for name in sorted(TOOLS)}
        combined=str(outputs)
        self.assertNotIn("PRIVATE",combined)
        self.assertNotIn(self.seller.email or self.seller.username,combined)
        self.assertNotIn("987654321",combined)
        self.assertTrue(outputs["owner_system_status"]["database_responding"])
        self.assertEqual(outputs["owner_event_summary"]["counts"]["price_changed"],1)
        self.assertEqual(outputs["owner_api_economy"]["known_units"],42)
        self.assertEqual(outputs["owner_api_economy"]["signed_2xx"],1)
        self.assertIn("package_liability_rub",outputs["owner_api_economy"])
        self.assertFalse(outputs["owner_api_economy"]["economics_truncated"])
        self.assertFalse(outputs["owner_api_economy"]["provider_spend_verified"])
        self.assertFalse(outputs["owner_release_readiness"]["public_go"])
        self.assertEqual(Product.objects.get(account=self.account).price,before)
        self.assertEqual(OwnerMCPAudit.objects.filter(action__in=TOOLS,outcome="success").count(),len(TOOLS))

    def test_registry_and_verifier_separate_from_seller_server(self):
        from .owner_server import mcp,OwnerTokenVerifier
        from .server import StoreTokenVerifier
        token=self.issue()
        # Verify SDK wrapping without opening a production listener or sharing
        # Django TestCase's transaction with an async worker thread.
        principal=verify(token)
        self.assertIsNotNone(principal)
        async def inline(fn, verifier, raw):
            from .owner_server import _db
            self.assertIs(fn, _db)
            self.assertIs(verifier, verify)
            return principal if raw == token else None
        with patch("nosale_mcp.owner_server.asyncio.to_thread",side_effect=inline):
            access=asyncio.run(OwnerTokenVerifier().verify_token(token))
            denied=asyncio.run(OwnerTokenVerifier().verify_token("invalid"))
        self.assertIsNone(denied)
        self.assertEqual(access.resource,RESOURCE)
        self.assertEqual(access.scopes,[SCOPE])
        self.assertEqual(access.claims["owner_id"],self.owner.pk)
        self.assertIsNone(asyncio.run(StoreTokenVerifier().verify_token(token)))
        names=set(mcp._tool_manager._tools) if hasattr(mcp,"_tool_manager") else set()
        if names:
            self.assertEqual(names,set(TOOLS)|{"owner_propose_notification_policy"})
