"""Owner-attested package reconciliation; synthetic receipts only."""
from datetime import datetime, time, timedelta
from uuid import uuid4

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import MarketplaceAPIAttempt, WBPackageReconciliation
from .wb_reconciliation import (
    MOSCOW, ReconciliationForm, capture_reconciliation, local_package_summary, moscow_day,
)


@override_settings(SAAS_PIN_AUTH_ENABLED=False, STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class PackageReconciliationTests(TestCase):
    def setUp(self):
        self.today = moscow_day()
        self.start = self.today-timedelta(days=3)
        self.end = self.today-timedelta(days=1)
        self.owner = User.objects.create_superuser("reconcile-owner", password="test")
        self.staff = User.objects.create_user("reconcile-staff", password="test", is_staff=True)
        self.url = reverse("nosale_owner_section", args=["economics"])

    def receipt(self, day, units, **kwargs):
        values = dict(request_id=uuid4(), started_at=datetime.combine(day, time(12), tzinfo=MOSCOW),
            marketplace="wb", signed=True, method="GET", endpoint="synthetic",
            package="calendar", package_size=10, package_price_kopecks=45,
            classification="paid", status=200, outcome="ok", units=units,
            customer_id=101, store_id=201)
        values.update(kwargs)
        return MarketplaceAPIAttempt.objects.create(**values)

    def form(self, **kwargs):
        values = dict(package="calendar", start_date=self.start.isoformat(),
                      end_date=self.end.isoformat(), provider_units=8,
                      provider_charge_kopecks=0, confirm_provider="on")
        values.update(kwargs)
        return ReconciliationForm(values)

    def test_signed_shared_pool_and_explicit_zero_charge(self):
        self.receipt(self.start-timedelta(days=1), 8)
        self.receipt(self.start, 2, customer_id=102, store_id=202)
        self.receipt(self.end, 6, customer_id=103, store_id=203)
        self.receipt(self.end, 99, signed=False)
        self.receipt(self.end, 99, marketplace="ozon")
        self.receipt(self.end, 99, package="other")
        self.receipt(self.end, 0, status=429, outcome="http_error")
        form = self.form()
        self.assertTrue(form.is_valid(), form.errors)
        item, created = capture_reconciliation(form.cleaned_data)
        self.assertTrue(created)
        s = item.local_summary
        self.assertEqual((s["local_units"], s["modeled_openings"], s["modeled_charge_kopecks"],
                          s["modeled_remaining"]), (8,1,45,4))
        self.assertEqual((s["units_delta"],s["charge_delta_kopecks"]),(0,-45))
        self.assertEqual(s["attempts"],3)

    def test_revision_and_expiry_replay_preserves_open_capacity(self):
        self.receipt(self.start-timedelta(days=30), 8)
        self.receipt(self.start, 1, package_size=20, package_price_kopecks=90)
        self.receipt(self.end, 19, package_size=10, package_price_kopecks=45)
        s=local_package_summary("calendar",self.start,self.end)
        self.assertEqual((s["modeled_openings"],s["modeled_charge_kopecks"],s["modeled_remaining"]),(1,90,0))

    def test_unknown_units_or_unclassified_signed_request_suppresses_delta(self):
        self.receipt(self.start, 2)
        self.receipt(self.end, None, status=None, outcome="pending")
        self.receipt(self.end, None, classification="unknown", package="")
        s=local_package_summary("calendar",self.start,self.end)
        self.assertEqual(s["known_units"],2)
        self.assertEqual(s["unknown"],2)
        self.assertIsNone(s["local_units"])
        self.assertIsNone(s["modeled_charge_kopecks"])

    def test_warmup_unknown_only_suppresses_cost(self):
        self.receipt(self.start-timedelta(days=1),None,status=None,outcome="pending")
        self.receipt(self.start,2)
        s=local_package_summary("calendar",self.start,self.end)
        self.assertEqual(s["local_units"],2)
        self.assertEqual(s["unknown_warmup"],1)
        self.assertIsNone(s["modeled_remaining"])

    def test_no_observations_and_truncated_sample_are_not_zero(self):
        s=local_package_summary("calendar",self.start,self.end)
        self.assertIsNone(s["local_units"])
        self.receipt(self.start,2)
        self.receipt(self.end,2)
        s=local_package_summary("calendar",self.start,self.end,limit=1)
        self.assertTrue(s["truncated"])
        self.assertEqual(s["known_units"],2)
        self.assertIsNone(s["local_units"])

    def test_repeated_values_do_not_rewrite_snapshot_corrections_are_new(self):
        self.receipt(self.start,2)
        f=self.form()
        self.assertTrue(f.is_valid(),f.errors)
        a,_=capture_reconciliation(f.cleaned_data)
        self.receipt(self.end,3)
        b,created=capture_reconciliation(f.cleaned_data)
        self.assertFalse(created)
        self.assertEqual(a.pk,b.pk)
        self.assertEqual(b.local_summary["local_units"],2)
        f=self.form(provider_units=5)
        self.assertTrue(f.is_valid(),f.errors)
        c,created=capture_reconciliation(f.cleaned_data)
        self.assertTrue(created)
        self.assertEqual(c.local_summary["local_units"],5)
        self.assertEqual(WBPackageReconciliation.objects.count(),2)

    def test_form_validates_closed_dates_numbers_and_confirmation(self):
        for kwargs in (
            {"end_date":self.today.isoformat()},
            {"start_date":(self.end-timedelta(days=30)).isoformat()},
            {"start_date":(self.today-timedelta(days=61)).isoformat()},
            {"provider_units":"","provider_charge_kopecks":""},
            {"provider_units":-1},
            {"package":"../secret"},
            {"confirm_provider":""},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.form(**kwargs).is_valid())
        self.assertTrue(self.form(provider_units="",provider_charge_kopecks=0).is_valid())

    def test_owner_ui_and_idempotent_audit_staff_denied(self):
        self.receipt(self.start,2)
        data=dict(_panel="reconcile-wb-package",package="calendar",
                  start_date=self.start.isoformat(),end_date=self.end.isoformat(),
                  provider_units=2,provider_charge_kopecks=0,confirm_provider="on")
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(self.url,data).status_code,403)
        self.assertFalse(WBPackageReconciliation.objects.exists())
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.url,data).status_code,302)
        self.assertEqual(self.client.post(self.url,data).status_code,302)
        self.assertEqual(WBPackageReconciliation.objects.count(),1)
        item=WBPackageReconciliation.objects.get()
        self.assertEqual(LogEntry.objects.filter(object_id=str(item.pk),
            change_message="Сверка пакета: показатели перенесены владельцем").count(),1)
        self.assertContains(self.client.get(self.url, {"tab": "reconcile"}),"Сверка общих пакетов WB")
        self.assertContains(self.client.get(self.url, {"tab": "reconcile"}),"локально: 2")
