import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase,override_settings
from django.urls import reverse
from django.utils import timezone
from .smart_readiness import smart_report,METHODS
from .models import MarketplaceAPIAttempt,OwnerTariffOffer,OwnerAPIBudgetPolicy,MarketplacePriceRevision,MarketplacePriceSelection
from guard.models import SmartCardEditReceipt

class SmartReadinessTests(TestCase):
    def test_no_go_no_mutation_and_no_network(self):
        with patch("guard.wb.WBClient") as wb,patch("guard.smart_replies.urlopen") as net:
            report=smart_report()
        wb.assert_not_called();net.assert_not_called()
        self.assertFalse(report["public_go"])
        self.assertEqual(len(report["methods"]),len(METHODS))
        self.assertTrue(all(m["classification"]=="unknown" for m in report["methods"]))
        self.assertFalse(OwnerAPIBudgetPolicy.objects.exists())
        self.assertFalse(any(x["verified_locally"] for x in report["external_evidence"]))
        self.assertEqual(len({(m["method"],m["endpoint"]) for m in report["methods"]}),len(METHODS))

    def test_observations_distinguish_verb_signature_scope_and_time(self):
        now=timezone.now()
        endpoint="feedbacks-api:/api/v1/questions"
        common={"marketplace":"wb","endpoint":endpoint,"status":200,"outcome":"ok","signed":True,
                "customer_id":1,"store_id":1,"provider_store_key":"a"*64,"classification":"unknown"}
        for method,extra in (("GET",{}),("GET",{"signed":False}),("GET",{"store_id":None}),
            ("GET",{"provider_store_key":""}),("GET",{"outcome":"business_error"}),("PATCH",{}),
            ("GET",{"started_at":now-timedelta(days=31)}),("GET",{"started_at":now+timedelta(seconds=1)})):
            MarketplaceAPIAttempt.objects.create(request_id=uuid4(),**({"started_at":now,"method":method}|common|extra))
        report=smart_report(now=now)
        rows={m["method"]:m for m in report["methods"] if m["endpoint"]==endpoint}
        self.assertEqual(rows["GET"]["attempts"],5)
        self.assertEqual(rows["GET"]["signed_ok"],1)
        self.assertEqual(rows["PATCH"]["signed_ok"],1)
        self.assertEqual(rows["PATCH"]["mode"],"write")
        self.assertEqual(rows["GET"]["unknown"],5)
        self.assertFalse(report["public_go"])

    def test_orphaned_receipts_and_command_scope(self):
        SmartCardEditReceipt.objects.create(identity="b"*64,nm_id=123,state="unknown",encrypted_plan="private")
        report=smart_report()
        self.assertEqual(next(x for x in report["holds"] if x["kind"]=="cards")["orphaned"],1)
        self.assertFalse(next(x for x in report["checks"] if x["id"]=="unresolved")["ok"])
        self.assertNotIn("private",json.dumps(report))
        out=StringIO()
        call_command("nosale_release_check","--scope","smart","--json",stdout=out)
        self.assertFalse(json.loads(out.getvalue())["public_go"])
        with self.assertRaises(CommandError):
            call_command("nosale_release_check","--scope","smart","--require-public-go",stdout=StringIO())

    @override_settings(STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
        "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
    def test_owner_only_tab(self):
        U=get_user_model()
        url=reverse("nosale_owner_section",kwargs={"section":"economics"})+"?tab=smart"
        seller=U.objects.create_user(username="seller@local.invalid")
        self.client.force_login(seller)
        self.assertIn(self.client.get(url).status_code,(302,403))
        staff=U.objects.create_user(username="staff@local.invalid",is_staff=True)
        self.client.force_login(staff)
        self.assertIn(self.client.get(url).status_code,(302,403))
        owner=U.objects.create_superuser(username="owner@local.invalid",password="test")
        self.client.force_login(owner)
        # Existing owner step-up may redirect; test the actual controller too.
        from django.test import RequestFactory
        from .api_price_console import price_catalog
        req=RequestFactory().get(url);req.user=owner
        from django.contrib.messages.storage.fallback import FallbackStorage
        req.session={};req._messages=FallbackStorage(req)
        resp=price_catalog(req)
        self.assertContains(resp,"Smart: приёмка")
        self.assertContains(resp,"NO-GO")
        self.assertNotContains(resp,"private")


    def test_selected_revision_same_classification_and_post_denied(self):
        revision=MarketplacePriceRevision.objects.create(marketplace="wb",source_sha256="b"*64,
            effective_date=timezone.localdate(),rules=[
                {"method":"GET","path":"/api/v1/question","basis":"call","selector":"",
                 "package":"fixture","size":100,"price_kopecks":50}])
        MarketplacePriceSelection.objects.create(marketplace="wb",revision=revision)
        report=smart_report()
        rows={(m["method"],m["endpoint"]):m for m in report["methods"]}
        self.assertEqual(rows["GET","feedbacks-api:/api/v1/question"]["classification"],"paid")
        self.assertEqual(rows["GET","feedbacks-api:/api/v1/question"]["package_price_kopecks"],50)
        self.assertEqual(rows["GET","feedbacks-api:/api/v1/feedback"]["classification"],"unknown")
        self.assertFalse(report["public_go"])
        self.assertEqual(report["price_revision"],"b"*64)
        from django.test import RequestFactory
        from .api_price_console import price_catalog
        req=RequestFactory().post("/?tab=smart",{"_panel":"deactivate-price"})
        req.user=get_user_model().objects.create_superuser(username="owner2@local.invalid",password="test")
        self.assertEqual(price_catalog(req).status_code,400)
        self.assertTrue(MarketplacePriceSelection.objects.filter(revision=revision).exists())
