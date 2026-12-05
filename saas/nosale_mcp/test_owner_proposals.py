from datetime import timedelta
from uuid import uuid4
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import OwnerOperationsSettings
from guard.email_pin import SESSION_OWNER_VERIFIED
from guard.models import OwnerMCPGrant, OwnerMCPProposal, OwnerMCPAudit
from .owner_auth import OwnerAccessDenied, verify
from .owner_proposals import propose, ProposalInvalid, LABELS


@override_settings(NOSALE_OWNER_MCP_READY=True,NOSALE_OWNER_MCP_ACTIONS_READY=True,
    SAAS_PIN_AUTH_ENABLED=True,REQUIRE_EMAIL_VERIFICATION=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class OwnerProposalTests(TestCase):
    def setUp(self):
        self.owner=User.objects.create_superuser("ops-owner@example.test","ops-owner@example.test","test-password")
        self.other=User.objects.create_superuser("ops-other@example.test","ops-other@example.test","test-password")
        self.seller=User.objects.create_user("ops-seller@example.test",password="test-password")
        self.policy,_=OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={
            "push_delivery_enabled":True,"instant_events_enabled":True,"daily_digests_enabled":True})
        self.client.force_login(self.owner)
        self.url=reverse("nosale_owner_mcp")
        self.fresh(self.client,self.owner)

    def fresh(self,client,user,age=0):
        session=client.session
        now=timezone.now()
        session[SESSION_OWNER_VERIFIED]={"user_id":user.pk,
            "verified_at":(now-timedelta(seconds=age)).timestamp(),
            "valid_until":(now+timedelta(minutes=20)).timestamp()}
        session.save()

    def issue(self,scope=True):
        response=self.client.post(self.url,{"action":"issue","allow_proposals":"1" if scope else "0"})
        self.assertEqual(response.status_code,200)
        return response.context["token"]

    def current(self):
        self.policy.refresh_from_db()
        return self.policy.push_delivery_enabled

    def make(self,token=None,setting="push_delivery_enabled",value=False,key=None):
        return propose(token or self.issue(),setting,value,key or str(uuid4()))

    def approve(self,p,client=None,confirmed="1"):
        return (client or self.client).post(self.url,{"action":"approve","confirmed":confirmed,"proposal_id":p["id"]})

    def test_scope_and_strict_input(self):
        token=self.issue(False)
        self.assertFalse(verify(token)["allow_proposals"])
        with self.assertRaises(OwnerAccessDenied):
            self.make(token)
        token=self.issue()
        self.assertTrue(verify(token)["allow_proposals"])
        for setting,value,key in [("guard_checks_enabled",False,str(uuid4())),("push_delivery_enabled","false",str(uuid4())),
                ("push_delivery_enabled",0,str(uuid4())),("push_delivery_enabled",False,"invalid")]:
            with self.assertRaises(ProposalInvalid):
                propose(token,setting,value,key)
        self.assertFalse(OwnerMCPProposal.objects.exists())
        self.assertTrue(self.current())

    def test_pending_confirm_replay_and_single_field(self):
        token=self.issue()
        key=str(uuid4())
        p=self.make(token,key=key)
        self.assertEqual(p,self.make(token,key=key))
        with self.assertRaises(ProposalInvalid):
            self.make(token,setting="daily_digests_enabled",key=key)
        with self.assertRaises(ProposalInvalid):
            self.make(token)
        self.assertEqual(OwnerMCPProposal.objects.count(),1)
        self.assertTrue(self.current())
        self.assertContains(self.client.get(self.url),"Ожидает подтверждения")
        self.assertEqual(self.approve(p,confirmed="0").status_code,403)
        self.assertTrue(self.current())
        self.assertEqual(self.approve(p).status_code,302)
        self.assertFalse(self.current())
        self.assertTrue(self.policy.daily_digests_enabled)
        self.assertTrue(self.policy.instant_events_enabled)
        self.assertEqual(OwnerMCPProposal.objects.get().status,"applied")
        self.assertEqual(self.approve(p).status_code,302)
        self.assertEqual(OwnerMCPAudit.objects.filter(action="owner_proposal_applied").count(),1)
        self.assertEqual(LogEntry.objects.filter(user=self.owner,change_message__contains="Owner MCP:").count(),1)
        p2=self.make(token,value=True)
        self.assertEqual(self.approve(p2).status_code,302)
        self.assertTrue(self.current())

    def test_stale_policy_revision(self):
        p=self.make()
        self.policy.daily_digests_enabled=False
        self.policy.save()
        self.assertEqual(self.approve(p).status_code,302)
        self.assertTrue(self.current())
        self.assertEqual(OwnerMCPProposal.objects.get().status,"stale")

    def test_revocation_rotation_expiry_and_cancel(self):
        token=self.issue()
        p=self.make(token)
        self.issue()  # rotates old grant
        self.assertEqual(self.approve(p).status_code,403)
        self.assertTrue(self.current())
        self.assertEqual(self.client.post(self.url,{"action":"cancel","proposal_id":p["id"]}).status_code,302)
        self.assertEqual(OwnerMCPProposal.objects.get(pk=p["id"]).status,"cancelled")
        p=self.make()
        OwnerMCPProposal.objects.filter(pk=p["id"]).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.approve(p).status_code,403)
        self.assertTrue(self.current())

    def test_cross_owner_other_session_seller_csrf_and_freshness(self):
        p=self.make()
        for user in (self.other,self.seller,self.owner):
            c=Client()
            c.force_login(user)
            self.fresh(c,user)
            self.assertEqual(self.approve(p,client=c).status_code,403)
        strict=Client(enforce_csrf_checks=True)
        strict.cookies=self.client.cookies.copy()
        self.assertEqual(self.approve(p,client=strict).status_code,403)
        self.fresh(self.client,self.owner,age=301)
        self.assertEqual(self.approve(p).status_code,403)
        self.assertTrue(self.current())

    def test_separate_gate_and_no_provider_call(self):
        token=self.issue()
        p=self.make(token)
        with self.settings(NOSALE_OWNER_MCP_ACTIONS_READY=False):
            self.assertFalse(verify(token)["allow_proposals"])
            with self.assertRaises(OwnerAccessDenied):
                self.make(token,setting="daily_digests_enabled")
            self.assertEqual(self.approve(p).status_code,403)
            self.assertEqual(self.client.post(self.url,{"action":"issue","allow_proposals":"1"}).status_code,403)
        self.assertTrue(self.current())
        with patch("guard.wb.urlopen",side_effect=AssertionError("No network")),patch(
                "guard.ai_gateway.build_opener",side_effect=AssertionError("No AI")):
            self.assertEqual(self.approve(p).status_code,302)
        self.assertFalse(self.current())
