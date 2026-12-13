"""LOCAL-ONLY synthetic WB first-run server for actual headless-browser acceptance.

This module is not installed in the production web entrypoint. Run only in an
ephemeral Docker container with isolated SQLite + --network internal.
"""
import os
import sys
import time
import base64
import json
import threading
from unittest.mock import patch

if __name__ != "__main__" or os.environ.get("NOSALE_SYNTHETIC_BROWSER_E2E") != "1":
    raise SystemExit("Synthetic browser fixture requires explicit opt-in")

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "portal.settings")
import django
django.setup()

from django.conf import settings
from django.core.management import call_command
from billing.models import AccessGrant, OwnerTariffOffer
from guard.models import GuardAccount, Product, PromotionSnapshot, OzonProduct, WBManualPriceEdit, WBQuarantineSnapshot
from push.models import PushMessage
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from django.urls import path, clear_url_caches
from django.utils import timezone
from datetime import timedelta
from guard.stores import selected_store
import portal.urls
from guard.monitor import run_due_checks
from guard.wb import WBApiError

if not (
    settings.DEBUG and settings.SAAS_PIN_AUTH_ENABLED
    and settings.SAAS_WB_NETWORK_ENABLED and settings.SAAS_WB_READ_ONLY
    and settings.SAAS_ACCESS_ENFORCED
    and not settings.TOCHKA_BILLING_ENABLED
    and not settings.NOSALE_WB_FINANCE_ENABLED
    and settings.EMAIL_BACKEND == "django.core.mail.backends.locmem.EmailBackend"
    and settings.DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3"
):
    raise SystemExit("Unsafe E2E settings; refusing to run")

# Deny outbound access even on Docker bridge networking; a synthetic test
# server may connect only to loopback addresses for its own HTTP requests.
import socket
_original_connect = socket.socket.connect
def _fixture_connect(sock, address):
    host = address[0] if isinstance(address, tuple) and address else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise OSError("Synthetic NoSale browser fixture forbids outbound connections")
    return _original_connect(sock, address)
socket.socket.connect = _fixture_connect

settings.DATABASES["default"]["NAME"] = "/tmp/nosale-e2e-seller.sqlite3"
call_command("migrate", interactive=False, verbosity=0)

# Isolated test identity, authenticated through the real owner PIN + email flow.
from django.contrib.auth import get_user_model
fixture_owner = get_user_model().objects.create_superuser(
    username="economics-owner@example.test",email="economics-owner@example.test",
    password="7316",
)
# Display a real read-only refund page in the isolated test database.
from billing.models import SubscriptionPayment
SubscriptionPayment.objects.create(user=fixture_owner, provider="tochka",
    amount_kopeks=59900,status="paid",operation_id="synthetic-owner-layout-only")




# Synthetic official-format catalogue; no live provider data or calls.
from billing.test_api_pricing import workbook
from billing.api_pricing import parse_wb_price_list
from billing.models import MarketplacePriceRevision
parsed_price = parse_wb_price_list(workbook())
MarketplacePriceRevision.objects.create(marketplace="wb", source_sha256=parsed_price.digest,
    effective_date=parsed_price.effective_date, rules=parsed_price.rules)


class SyntheticWBClient:
    def __init__(self, token):
        self.token = token

    def validate_token(self, probe_prices=True):
        return None

    def get_product_cards(self):
        # The extra JWT payload field exists ONLY in synthetic browser data.
        raw = self.token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        if data.get("nosale_e2e_scenario") == "429":
            raise WBApiError("synthetic fixture cooldown", 429, retry_after=3600)
        return [
            {"nmID": 79001, "title": "Browser fixture item A",
             "photos": [{"big": "https://example.test/synthetic-a.jpg"}]},
            {"nmID": 79002, "title": "Browser fixture item B", "photos": []},
        ]

    def get_products(self):
        return [
            {"nmID": 79001, "vendorCode": "BROWSER-01", "discount": 25,
             "currencyIsoCode4217":"RUB","editableSizePrice":False,"clubDiscount":5,
             "sizes": [{"sizeID":7900101,"price": 1200, "discountedPrice": 900,"clubDiscountedPrice":855}]},
            {"nmID": 79002, "vendorCode": "BROWSER-02", "discount": 10,
             "currencyIsoCode4217":"RUB","editableSizePrice":False,"clubDiscount":0,
             "sizes": [{"sizeID":7900201,"price": 850, "discountedPrice": 765,"clubDiscountedPrice":765}]},
        ]

    def get_product_page(self, offset=0):
        if offset != 0:
            raise AssertionError("Unexpected synthetic price continuation")
        return self.get_products(), None

    def get_product_card_page(self, cursor=None):
        if cursor:
            raise AssertionError("Unexpected synthetic card continuation")
        return self.get_product_cards(), None

    def submit_discounts(self, values):
        raise AssertionError("E2E browser fixture must NEVER submit WB discounts")

    def get_upload_state(self, upload_id):
        raise AssertionError("E2E fixture must not reconcile WB writes")


@login_required
@require_POST
def seed_promotion_snapshot(request):
    """Isolated test-only seller fixture; never registered in production URLs."""
    account = selected_store(request)
    own = list(Product.objects.filter(account=account, active=True))
    if len(own) != 2 or account.marketplace != "wb":
        return JsonResponse({"error": "synthetic catalog not ready"}, status=409)
    now = timezone.now()
    PromotionSnapshot.objects.update_or_create(account=account, defaults={
        "promotions": [
            {
                "id": 711, "name": "Синтетическая автоакция WB", "type": "auto",
                "starts_at": (now-timedelta(days=1)).isoformat(),
                "ends_at": (now+timedelta(days=8)).isoformat(),
                "seller_counts": {"inPromoActionTotal": 1, "inPromoActionLeftovers": 1,
                                  "exceptionProductsCount": 0,
                                  "description": "Подтверждённые условия синтетической акции",
                                  "advantages": ["Плашка WB", "Баннер WB"],
                                  "ranging": [{"condition": "productsInPromotion",
                                               "participation_rate": 20, "boost": 7}]},
                "participation": None, "risk": "unknown", "funding": "unknown",
            },
            {
                "id": 712, "name": "Синтетическая обычная акция WB", "type": "regular",
                "starts_at": (now+timedelta(days=1)).isoformat(),
                "ends_at": (now+timedelta(days=6)).isoformat(),
                "seller_counts": {"inPromoActionTotal": 1},
                "participation": {
                    "inspected": 1, "matched_count": 1, "matched_decreases": 1,
                    "matched": [{
                        "nm_id": 79001, "title": "Browser fixture item A", "vendor_code": "BROWSER-01",
                        "current": "900.00", "planned": "750.00", "decrease": True,
                        "current_discount": 25, "allowed_discount": 13,
                    }],
                },
                "risk": "price_drop", "funding": "unknown",
            },
            {
                "id": 713, "name": "Синтетическая акция без подтверждения", "type": "auto",
                "starts_at": (now+timedelta(days=3)).isoformat(),
                "ends_at": (now+timedelta(days=9)).isoformat(),
                "participation": None, "seller_counts": None,
                "risk": "unknown", "funding": "unknown",
            },
            *[
                {
                    "id": campaign_id,
                    "name": f"Синтетическая автоакция {campaign_id}",
                    "type": "regular" if campaign_id == 714 else "auto",
                    "starts_at": (now-timedelta(days=1)).isoformat(),
                    "ends_at": (now+timedelta(days=6)).isoformat(),
                    "seller_counts": {"inPromoActionTotal": 0, "notInPromoActionTotal": 2,
                                      "notInPromoActionLeftovers": 1, "exceptionProductsCount": 0},
                    "participation": None, "risk": "unknown", "funding": "unknown",
                    "candidates": {
                        "matched": [{"nm_id": 79002, "title": "Browser fixture item B",
                                     "current": "800.00", "planned": "700.00",
                                     "decrease": True}],
                        "matched_count": 1, "possibly_incomplete": False,
                    } if campaign_id == 714 else None,
                }
                for campaign_id in (714, 715, 716)
            ],
        ],
        "partial": True,
        "fetched_at": now,
        "next_refresh_at": now+timedelta(minutes=65),
    })
    for index in range(6):
        PushMessage.objects.get_or_create(
            user=account.user, kind="digest",
            title=f"Synthetic seller report {index + 1}",
            defaults={"body": f"Read-only confirmed fixture report {index + 1}.",
                      "created_at": now},
        )
    return JsonResponse({"ok": True, "campaigns": 6, "reports": 6})


@login_required
@require_POST
def expire_trial_for_paywall(request):
    """Only synthetic browser acceptance: never registered on production URLs."""
    request.session.pop("synthetic_checkout_enabled", None)
    trial = AccessGrant.objects.filter(user=request.user, source="trial").first()
    if trial is None:
        return JsonResponse({"error": "No trial grant"}, status=409)
    trial.ends_at = timezone.now() - timedelta(minutes=1)
    trial.save(update_fields=["ends_at"])
    OwnerTariffOffer.objects.update_or_create(
        slug="standard", defaults={"name": "Standard", "price_kopeks": 59900, "enabled": False},
    )
    OwnerTariffOffer.objects.update_or_create(
        slug="smart", defaults={"name": "Smart", "price_kopeks": 99000, "enabled": False},
    )
    return JsonResponse({"ok": True})


@login_required
@require_POST
def activate_synthetic_trial(request):
    """Test-only: exercise production setup with a scoped writable flag.

    The real browser fixture always boots READ_ONLY and blocks every external
    socket. This scoped override exists only for the explicit activation POST;
    no WB adapter method is invoked by that view.
    """
    from django.test import override_settings
    from guard.onboarding_setup import render_or_process_setup
    from guard.views import _account_can_write, _scheduled_wb_due
    account = selected_store(request)
    if request.POST.get("action") != "start_trial":
        return JsonResponse({"error": "invalid activation"}, status=400)
    with override_settings(SAAS_WB_READ_ONLY=False):
        response = render_or_process_setup(
            request, account, _account_can_write(account), _scheduled_wb_due
        )
    if response.status_code != 302:
        return JsonResponse({"error": "setup rejected"}, status=409)
    count = AccessGrant.objects.filter(user=request.user, source="trial").count()
    return JsonResponse({"ok": count == 1, "grants": count})


@login_required
@require_POST
def seed_ozon(request):
    wb = selected_store(request)
    if wb.marketplace != "wb":
        return JsonResponse({"error": "WB fixture expected"}, status=409)
    account = GuardAccount.objects.create(user=request.user, marketplace="ozon",
        name="Synthetic Ozon", token_ciphertext="synthetic-only",
        initial_sync_completed_at=timezone.now(), default_allowed_discount=13, enabled=False)
    for i, price in [(1, 900), (2, 765)]:
        OzonProduct.objects.create(account=account, product_id=90000+i, offer_id=f"OZ-{i}",
            title=f"Ozon fixture item {i}", seller_price=1200 if i==1 else 850,
            marketing_price=price, min_price=0, old_price=0, currency="RUB", active=True)
    return JsonResponse({"wb": wb.pk, "ozon": account.pk})


# Test-only acquiring activation: all external sockets remain forbidden.
@login_required
@require_POST
def enable_synthetic_checkout(request):
    OwnerTariffOffer.objects.update_or_create(slug="standard", defaults={
        "name": "Standard", "price_kopeks": 59900, "enabled": True,
    })
    request.session["synthetic_checkout_enabled"] = True
    return JsonResponse({"ok": True})


def synthetic_checkout_view(view):
    def wrapped(request):
        if not request.session.get("synthetic_checkout_enabled"):
            return view(request)
        from django.test import override_settings
        with override_settings(TOCHKA_BILLING_ENABLED=True), patch(
            "billing.service.create_tochka_link",
            side_effect=lambda payment: (
                "https://merch.securepaytb.ru/order/nosale-synthetic-browser",
                f"synthetic-checkout-{payment.pk}",
            ),
        ):
            return view(request)
    return wrapped


@login_required
@require_POST
def synthetic_price_editor_mode(request):
    """Only browser UI fixture: no WB calls; preserve worker's due time."""
    account=selected_store(request)
    if account.marketplace != "wb":
        return JsonResponse({"error":"WB required"},status=409)
    if request.POST.get("enabled") == "1":
        request.session["synthetic_price_editor"] = True
        request.session["synthetic_price_due"] = account.next_check_at.isoformat()
        GuardAccount.objects.filter(pk=account.pk).update(next_check_at=timezone.now()+timedelta(hours=3))
    else:
        if WBManualPriceEdit.objects.filter(account=account,state__in=("queued","ready","sending","submitted","conflict")).exists():
            return JsonResponse({"error":"Cancel fixture operation first"},status=409)
        from django.utils.dateparse import parse_datetime
        prior=parse_datetime(request.session.pop("synthetic_price_due", ""))
        if prior:
            GuardAccount.objects.filter(pk=account.pk).update(next_check_at=prior)
        WBQuarantineSnapshot.objects.filter(account=account).delete()
        PromotionSnapshot.objects.filter(account=account,promotions__0__id=799).delete()
        request.session.pop("synthetic_price_editor",None)
    return JsonResponse({"ok":True})


def synthetic_price_editor_view(view):
    def wrapped(request):
        if not request.session.get("synthetic_price_editor"):
            return view(request)
        from django.test import override_settings
        from unittest.mock import patch
        with override_settings(SAAS_WB_READ_ONLY=False),patch(
                "guard.wb_promotion_edits.wb_rate_gate.signed_profile_ready",return_value=True):
            return view(request)
    return wrapped


@login_required
@require_POST
def synthetic_price_conflict(request):
    """Trigger the real comparison with synthetic observations only."""
    from django.test import override_settings
    from guard.manual_price_edits import process_manual
    from guard.crypto import decrypt_token
    from guard.wb_price_floor import snapshot_price_facts
    account=selected_store(request)
    if not request.session.get("synthetic_price_editor") or account.marketplace!="wb":
        return JsonResponse({"error":"fixture mode required"},status=409)
    if request.POST.get("promotion")=="1":
        now=timezone.now()
        product=Product.objects.get(account=account,nm_id=79002)
        PromotionSnapshot.objects.update_or_create(account=account,defaults={"fetched_at":now,"completed_at":now,
            "refresh_requested":False,"partial":False,"promotions":[{
                "id":799,"type":"regular","name":"Synthetic active sale","starts_at":(now-timedelta(days=1)).isoformat(),
                "ends_at":(now+timedelta(days=1)).isoformat(),"candidates_checked_at":now.isoformat(),
                "candidates":{"matched":[{"nm_id":product.nm_id,"current":str(product.discounted_price),
                    "planned":str(product.discounted_price),"currency":"RUB","wb_discount":product.current_discount,"plan_discount":product.current_discount}]}}]})
        return JsonResponse({"ok":True})
    if request.POST.get("quarantine")=="1":
        from guard.wb_quarantine import digest,_normalize
        row={"nmID":79001,"sizeID":None,"currencyIsoCode4217":"RUB",
             "oldPrice":1200,"newPrice":100,"oldDiscount":25,"newDiscount":25}
        WBQuarantineSnapshot.objects.update_or_create(account=account,defaults={"credential_digest":digest(account),
            "rows":_normalize([row]),"fetched_at":timezone.now(),"requested_at":None})
        return JsonResponse({"ok":True})
    if request.POST.get("sizes")=="1":
        item={"nmID":79002,"currencyIsoCode4217":"RUB","editableSizePrice":True,
              "discount":10,"clubDiscount":0,"sizes":[
                  {"sizeID":7900201,"techSizeName":"M","price":850,"discountedPrice":765},
                  {"sizeID":7900202,"techSizeName":"L","price":950,"discountedPrice":855}]}
        Product.objects.filter(account=account,nm_id=79002).update(wb_price_facts=snapshot_price_facts(item))
        return JsonResponse({"ok":True})
    if request.POST.get("restore")=="1":
        if WBManualPriceEdit.objects.filter(account=account,state__in=("queued","ready","sending","submitted","conflict")).exists():
            return JsonResponse({"error":"resolve fixture first"},status=409)
        for item in SyntheticWBClient(decrypt_token(account.token_ciphertext)).get_products():
            Product.objects.filter(account=account,nm_id=item["nmID"]).update(price=item["sizes"][0]["price"],
                current_discount=item["discount"],discounted_price=item["sizes"][0]["discountedPrice"],
                wb_price_facts=snapshot_price_facts(item))
        return JsonResponse({"ok":True})
    job=WBManualPriceEdit.objects.filter(account=account,state="queued").first()
    if not job:
        return JsonResponse({"error":"queued fixture required"},status=409)
    from unittest.mock import Mock
    client=Mock()
    client.get_products_by_ids.side_effect=lambda ids:[{"nmID":nm,"currencyIsoCode4217":"RUB",
        "editableSizePrice":False,"discount":12,"sizes":[{"price":1600,"discountedPrice":1408}]} for nm in ids]
    with override_settings(SAAS_WB_READ_ONLY=False):
        process_manual(account,client,token=decrypt_token(account.token_ciphertext))
    client.submit_price_changes.assert_not_called()
    job.refresh_from_db()
    return JsonResponse({"ok":job.state=="conflict","count":len(job.conflicts["items"]) if job.conflicts else 0})


from guard.price_edit_views import price_edit
from guard.promotions_views import promotion_audit
from portal.public_views import home_or_dashboard
@login_required
@require_POST
def synthetic_standard_tiers(request):
    from billing.models import StandardTierOffer
    enabled=request.POST.get("enabled")=="1"
    for tier,cap,amount in [("s",100,None),("m",1000,129000),("l",10000,399000)]:
        StandardTierOffer.objects.update_or_create(tier=tier,defaults={"max_products":cap,"price_kopeks":amount,"published":enabled})
    return JsonResponse({"ok":True})

portal.urls.urlpatterns.insert(0,path("__e2e/standard-tiers/",synthetic_standard_tiers))

@login_required
@require_POST
def synthetic_priority_allocation(request):
    from guard.models import WBPriorityAllocation, Product
    account=selected_store(request)
    if account.marketplace!="wb":
        return JsonResponse({"error":"WB required"},status=409)
    ref="browser-priority-"+str(account.pk)
    if request.POST.get("enabled")=="1":
        request.session["priority_prior_interval"]=account.interval_minutes
        grant,_=AccessGrant.objects.update_or_create(source_ref=ref,defaults={"user":request.user,
            "source":"payment","plan":"standard","ends_at":timezone.now()+timedelta(days=30)})
        GuardAccount.objects.filter(pk=account.pk).update(interval_minutes=60)
        WBPriorityAllocation.objects.update_or_create(account=account,defaults={"grant":grant,
            "enabled":True,"provider_identity":account.external_store_identity,"max_products":2,
            "min_minutes":1,"monthly_surcharge_kopecks":10000,"approval_ref":"synthetic"})
    else:
        WBPriorityAllocation.objects.filter(account=account).delete()
        AccessGrant.objects.filter(source_ref=ref,user=request.user).delete()
        Product.objects.filter(account=account).update(priority_interval_minutes=None)
        prior=request.session.pop("priority_prior_interval",60)
        GuardAccount.objects.filter(pk=account.pk).update(interval_minutes=prior)
    return JsonResponse({"ok":True})

portal.urls.urlpatterns.insert(0,path("__e2e/priority-allocation/",synthetic_priority_allocation))

@login_required
@require_POST
def synthetic_price_freshness(request):
    from guard.models import Product
    account=selected_store(request)
    if account.marketplace!="wb":
        return JsonResponse({"error":"WB fixture expected"},status=409)
    now=timezone.now()
    rows=Product.objects.filter(account=account,active=True)
    rows.update(checked_at=now)
    if request.POST.get("stale")=="1":
        rows.filter(nm_id=79002).update(checked_at=now-timedelta(days=2))
    return JsonResponse({"ok":True})

portal.urls.urlpatterns.insert(0,path("__e2e/price-freshness/",synthetic_price_freshness))

portal.urls.urlpatterns.insert(0,path("__e2e/price-conflict/",synthetic_price_conflict))
portal.urls.urlpatterns.insert(0,path("",synthetic_price_editor_view(home_or_dashboard),name="dashboard"))
portal.urls.urlpatterns.insert(0,path("products/price-edit/",synthetic_price_editor_view(price_edit),name="wb_price_edit"))
portal.urls.urlpatterns.insert(0,path("promotions/",synthetic_price_editor_view(promotion_audit),name="promotion_audit"))
portal.urls.urlpatterns.insert(0,path("__e2e/price-editor/",synthetic_price_editor_mode))

from billing import views as billing_views
portal.urls.urlpatterns.insert(0, path("billing/", synthetic_checkout_view(billing_views.subscription), name="subscription"))
portal.urls.urlpatterns.insert(0, path("billing/checkout/", synthetic_checkout_view(billing_views.checkout), name="billing_checkout"))
portal.urls.urlpatterns.insert(0, path("billing/return/", synthetic_checkout_view(billing_views.payment_return), name="billing_return"))
portal.urls.urlpatterns.insert(0, path("__e2e/enable-checkout/", enable_synthetic_checkout))

# Read-only browser fixture for the actual Smart UI.
@login_required
@require_POST
def synthetic_smart_mode(request):
    from billing.models import OwnerAISettings, OwnerMCPSettings, OwnerMCPAdapter
    from guard.models import SmartActionProposal
    account = selected_store(request)
    trial = AccessGrant.objects.filter(user=request.user, source="trial").first()
    if not trial or account.marketplace != "wb":
        return JsonResponse({"error": "WB trial required"}, status=409)
    if request.POST.get("enabled") == "1":
        trial.plan = "smart"
        trial.save(update_fields=["plan"])
        OwnerTariffOffer.objects.filter(slug="smart").update(features=None)
        OwnerAISettings.objects.update_or_create(pk=1, defaults={
            "ai_enabled": True, "gateway_model_id": "synthetic/chat", "monthly_budget_kopeks": 500,
            "smart_questions_per_day": 5, "smart_reserve_kopeks": 100, "ai_platform_cost_cap_confirmed": True})
        OwnerMCPSettings.objects.update_or_create(pk=1, defaults={"enabled": True, "wb_enabled": True, "wb_products_enabled": True})
        OwnerMCPAdapter.objects.update_or_create(slug="wb", defaults={"enabled": True})
        Product.objects.filter(account=account, nm_id=79001).update(checked_at=timezone.now())
        # Extra isolated ordinary campaign for the economics UI. Do not
        # change existing products or the other calendar fixtures.
        now=timezone.now()
        snapshot,_=PromotionSnapshot.objects.get_or_create(account=account)
        snapshot.promotions=[row for row in snapshot.promotions if row.get("id")!=798]+[{
            "id":798,"type":"regular","name":"Сценарная акция E2E",
            "starts_at":(now-timedelta(days=1)).isoformat(),"ends_at":(now+timedelta(days=1)).isoformat(),
            "candidates_checked_at":now.isoformat(),
            "candidates":{"mode":"eligible","matched_count":1,"possibly_incomplete":False,
                "matched":[{"nm_id":79002,"current":"800.00","planned":"700.00","currency":"RUB",
                    "wb_discount":10,"plan_discount":20}]}}]
        from guard.wb_price_floor import snapshot_price_facts
        Product.objects.update_or_create(account=account,nm_id=79003,defaults={
            "title":"Smart promo test","price":1000,"discounted_price":900,"current_discount":10,
            "currency":"RUB","active":True,"allowed_discount_override":25,"price_floor_rub":750,
            "checked_at":now,"wb_price_facts":snapshot_price_facts({"nmID":79003,"discount":10,
                "currencyIsoCode4217":"RUB","editableSizePrice":False,
                "sizes":[{"sizeID":7900301,"price":1000,"discountedPrice":900}]})})
        snapshot.promotions=[row for row in snapshot.promotions if row.get("id")!=797]+[{
            "id":797,"type":"regular","name":"Подходящая акция E2E",
            "starts_at":(now-timedelta(days=1)).isoformat(),"ends_at":(now+timedelta(days=1)).isoformat(),
            "candidates_checked_at":now.isoformat(),
            "candidates":{"mode":"eligible","matched_count":1,"possibly_incomplete":False,
                "matched":[{"nm_id":79003,"current":"900.00","planned":"800.00","currency":"RUB",
                    "wb_discount":10,"plan_discount":20}]}}]
        snapshot.fetched_at=now
        snapshot.completed_at=now
        snapshot.partial=False
        snapshot.refresh_requested=False
        snapshot.scan_state={}
        snapshot.locked_until=None
        snapshot.last_error=""
        snapshot.save(update_fields=["promotions","fetched_at","completed_at","partial","refresh_requested",
            "scan_state","locked_until","last_error"])
        # Isolated financial period UI only; real HTTP admission and cursor
        # semantics are tested separately against synthetic provider responses.
        from guard.models import FinanceSnapshot
        from guard.crypto import encrypt_token
        from guard.finance_period import MODE,normalize_period_page
        from zoneinfo import ZoneInfo
        day=now.astimezone(ZoneInfo("Europe/Moscow")).date()-timedelta(days=1)
        FinanceSnapshot.objects.update_or_create(account=account,defaults={
            "encrypted_finance_token":encrypt_token("synthetic-fixture-only"),"consented_at":now,
            "token_hint":"базовый · Финансы","mode":MODE,
            "period_identity":account.external_store_identity,
            "period_start":day-timedelta(days=6),"period_end":day,
            "detail_fetched_at":now,"detail_partial":False,
            "detail_rows":normalize_period_page([{"reportId":700,"rrdId":1,"nmId":79002,
                "currency":"RUB","docTypeName":"Продажа","sellerOperName":"Продажа","quantity":1,
                "retailAmount":"800","retailPriceWithDisc":"800","forPay":"650","commissionPercent":12,
                "rrDate":day.isoformat(),"deliveryService":"0","paidStorage":"0"},
                {"reportId":700,"rrdId":2,"nmId":79002,"currency":"RUB","docTypeName":"",
                "sellerOperName":"Доставка","quantity":0,"deliveryService":"50","rrDate":day.isoformat()}])})
        request.session["synthetic_smart_ui"] = True
        from guard.models import SmartAnalyticsSnapshot
        from guard.smart_analytics import periods,normalize_funnel,normalize_search,normalize_history
        analytics_period=periods(now)
        stats=lambda period,orders: {"period":period,"openCount":100,"cartCount":30,"orderCount":orders,
            "buyoutCount":8,"cancelCount":2,"orderSum":10000,"buyoutSum":8000,
            "conversions":{"addToCartPercent":30,"cartToOrderPercent":33,"buyoutPercent":80}}
        analytics_rows=normalize_funnel({"data":{"currency":"RUB","products":[{"product":{"nmId":79003},
            "statistic":{"selected":stats(analytics_period["selected"],10),"past":stats(analytics_period["past"],12)}}]}},
            [79003],analytics_period)
        SmartAnalyticsSnapshot.objects.update_or_create(account=account,defaults={
            "identity":account.external_store_identity,"encrypted_token":encrypt_token("synthetic-analytics-only"),
            "consented_at":now,"cohort":[79003],"rows":analytics_rows,"period":analytics_period,
            "offset":1,"complete":True,"fetched_at":now,
            "history":{"nm_id":79003,"period":analytics_period,"fetched_at":now.isoformat(),
                "rows":normalize_history([{"product":{"nmId":79003},"history":[
                    {"date":analytics_period["selected"]["end"],"orderCount":3,"buyoutCount":2}]}],
                    79003,analytics_period["selected"])},
            "search":{"nm_id":79003,"period":analytics_period,"fetched_at":now.isoformat(),
                "rows":normalize_search({"data":{"items":[{"nmId":79003,"text":"тестовый запрос",
                    "avgPosition":{"current":5},"openCard":{"current":10},"orders":{"current":2}}]}},79003)}})

        from guard.models import SmartContentSnapshot
        from guard.smart_content import normalize_card,normalize_messages,pack
        from guard.smart_content import card_preview,reply_preview
        content_report={"nm_id":79003,"fetched_at":now.isoformat(),"card":normalize_card([{
            "nmID":79003,"subjectID":7,"updatedAt":now.isoformat(),"title":"Карточка E2E",
            "description":"Описание E2E","characteristics":[{"id":11,"name":"Материал","value":["хлопок"]}]}],79003)}
        content_report["draft"]=card_preview(content_report,"description","Новое описание E2E","Проверенный материал: хлопок")
        SmartContentSnapshot.objects.update_or_create(account=account,kind="content",defaults={
            "identity":account.external_store_identity,"encrypted_token":encrypt_token("synthetic-content-only"),
            "consented_at":now,"encrypted_reports":pack({"card":content_report})})
        questions_report={"nm_id":79003,"fetched_at":now.isoformat(),"offset":0,"answered":False,"has_next":False,
            "rows":normalize_messages({"error":False,"data":{"questions":[{"id":"question-e2e","text":"Вопрос E2E",
                "state":"suppliersPortalSynch","answer":None,"createdDate":now.isoformat(),
                "productDetails":{"nmId":79003}}]}},"questions",79003,False)}
        questions_report["draft"]=reply_preview(questions_report,0,"Локальный ответ E2E")
        feedback_report={"nm_id":79003,"fetched_at":now.isoformat(),"offset":0,"answered":True,"has_next":False,
            "rows":normalize_messages({"error":False,"data":{"feedbacks":[{"id":"feedback-e2e","text":"Отзыв E2E",
                "state":"wbRu","answer":{"text":"Спасибо","state":"wbRu"},"productValuation":5,
                "createdDate":now.isoformat(),"productDetails":{"nmId":79003}}]}},"feedbacks",79003,True)}
        SmartContentSnapshot.objects.update_or_create(account=account,kind="feedback",defaults={
            "identity":account.external_store_identity,"encrypted_token":encrypt_token("synthetic-feedback-only"),
            "consented_at":now,"encrypted_reports":pack({"questions":questions_report,"feedbacks":feedback_report})})

        # Seed display-only reply receipt; browser fixture never sends a write.
        from guard.models import SmartReplyReceipt
        from guard.smart_replies import ACTION as REPLY_ACTION,digest
        from uuid import uuid4
        data={"kind":"questions","nm":79003,"id":"question-e2e","text":"Ответ на проверке E2E","before":"0"*64}
        proposal=SmartActionProposal.objects.create(pk=uuid4(),account=account,request_id=uuid4(),
            action=REPLY_ACTION,arguments={},rows=[{"digest":digest(data)}],
            preview_token=encrypt_token(__import__("json").dumps(data,ensure_ascii=False)),
            consent_revision=uuid4(),policy_revision=now,observed_at=now,
            expires_at=now+timedelta(minutes=10),approved_at=now)
        SmartReplyReceipt.objects.create(proposal=proposal,identity=account.external_store_identity,
            target_hash=digest(["questions","question-e2e"]),state="moderation",sent_at=now)

        from guard.models import SmartCardEditReceipt
        from guard.smart_card_edits import ACTION as CARD_ACTION
        card_edit={"nm":79003,"subject":7,"version":now.isoformat(),"field":"title",
            "before":"Карточка E2E","after":"Новое название E2E","facts":"Проверенный материал"}
        card_proposal=SmartActionProposal.objects.create(pk=uuid4(),account=account,request_id=uuid4(),
            action=CARD_ACTION,arguments={},rows=[{"digest":digest(card_edit)}],
            preview_token=encrypt_token(__import__("json").dumps(card_edit,ensure_ascii=False)),
            consent_revision=uuid4(),policy_revision=now,observed_at=now,
            expires_at=now+timedelta(minutes=10),approved_at=now)
        SmartCardEditReceipt.objects.create(proposal=card_proposal,identity=account.external_store_identity,
            nm_id=79003,state="submitted",sent_at=now)

        from guard.models import SmartFulfillmentSnapshot
        from guard.smart_fulfillment import normalize_stock,normalize_warehouses,normalize_supplies
        source=SmartAnalyticsSnapshot.objects.get(account=account)
        fulfillment_report={"nm_id":79003,"fetched_at":now.isoformat(),"day_period":analytics_period["selected"],"partial":False}
        stock_rows=normalize_stock({"data":{"items":[{"nmID":79003,"isDeleted":False,"metrics":{
            "stockCount":3,"availability":"deficient","avgStockTurnover":{"days":2,"hours":5}}}]}},79003)
        warehouse_rows=normalize_warehouses({"data":{"items":[{"nmId":79003,"chrtId":7900301,
            "warehouseId":507,"warehouseName":"Склад E2E","quantity":3}]}},79003)
        SmartFulfillmentSnapshot.objects.update_or_create(account=account,kind="analytics",defaults={
            "identity":account.external_store_identity,"analytics_source":source,"consented_at":now,
            "reports":{"stock_wb":{**fulfillment_report,"rows":stock_rows},
                "warehouses":{**fulfillment_report,"rows":warehouse_rows},
                "orders":{**fulfillment_report,"partial":True,"sample_count":1,"snapshot_time":now.isoformat(),
                    "rows":[{"scheme":"Склад WB","status":"Выкуп","count":1}]}}})
        SmartFulfillmentSnapshot.objects.update_or_create(account=account,kind="supplies",defaults={
            "identity":account.external_store_identity,"encrypted_token":encrypt_token("synthetic-supply-only"),
            "consented_at":now,"reports":{"supplies":{**fulfillment_report,"nm_id":None,
                "rows":normalize_supplies([{"supplyID":70101,"statusID":2}])}}})

        from guard.models import SmartAdvertisingSnapshot
        from guard.smart_ads import normalize_catalog,normalize_stats,normalize_budget
        campaigns,_=normalize_catalog({"adverts":[{"advertId":701,"status":9,"currency":"RUB",
            "settings":{"name":"Реклама E2E","paymentType":"cpm"},"nms":[{"nmId":79003,
                "bids":[{"type":"search","value":65000}]}]}],"next":""})
        stats=normalize_stats({"rows":[{"advertId":701,"nmId":79003,"date":day.isoformat(),
            "placement":"search","conversionType":"direct","currency":"RUB","sum":100,"sumPrice":500,
            "orders":1,"views":200,"clicks":10}]},701,(day-timedelta(days=6)).isoformat(),day.isoformat())
        SmartAdvertisingSnapshot.objects.update_or_create(account=account,defaults={
            "identity":account.external_store_identity,"encrypted_token":encrypt_token("synthetic-ads-only"),
            "consented_at":now,"campaigns":campaigns,"complete":True,"fetched_at":now,
            "stats":{"campaign":701,"start":(day-timedelta(days=6)).isoformat(),"end":day.isoformat(),
                "rows":stats,"fetched_at":now.isoformat()},
            "budget":{"campaign":701,**normalize_budget({"adverts":[{"advertId":701,"currency":"RUB","total":6000}]},701),
                "fetched_at":now.isoformat()}})
    else:
        if WBManualPriceEdit.objects.filter(account=account, pk__in=SmartActionProposal.objects.filter(account=account).values("pk")).exists():
            return JsonResponse({"error": "unexpected Smart queue in read-only fixture"}, status=409)
        trial.plan = "standard"
        trial.save(update_fields=["plan"])
        OwnerAISettings.objects.filter(pk=1).update(ai_enabled=False, gateway_model_id="",
            monthly_budget_kopeks=0, ai_platform_cost_cap_confirmed=False, smart_questions_per_day=2)
        snapshot=PromotionSnapshot.objects.filter(account=account).first()
        if snapshot:
            snapshot.promotions=[row for row in snapshot.promotions if row.get("id") not in (797,798)]
            snapshot.save(update_fields=["promotions"])
        from guard.models import ProductEconomics
        ProductEconomics.objects.filter(product__account=account).delete()
        Product.objects.filter(account=account,nm_id=79003).delete()
        from guard.models import FinanceSnapshot
        FinanceSnapshot.objects.filter(account=account,mode="base_period").delete()
        from guard.models import SmartAdvertisingSnapshot
        SmartAdvertisingSnapshot.objects.filter(account=account).delete()
        from guard.models import SmartAnalyticsSnapshot
        SmartAnalyticsSnapshot.objects.filter(account=account).delete()
        from guard.models import SmartFulfillmentSnapshot
        SmartFulfillmentSnapshot.objects.filter(account=account).delete()
        from guard.models import SmartContentSnapshot
        SmartContentSnapshot.objects.filter(account=account).delete()
        request.session.pop("synthetic_smart_ui", None)
    return JsonResponse({"ok": True})


def synthetic_smart_view(request):
    from django.test import override_settings
    from guard.smart_chat_views import smart_chat
    if not request.session.get("synthetic_smart_ui"):
        return smart_chat(request)
    selection = {"name": "wb_price_discount", "arguments": {"nm_ids": [79001], "price": 123456, "discount": 0}}
    with override_settings(NOSALE_SMART_CHAT_READY=True, NOSALE_SMART_ACTION_PROPOSALS_READY=True,
            NOSALE_SMART_VOICE_READY=True,NOSALE_STT_COST_CAP_CONFIRMED=True,
            NOSALE_STT_URL="https://example.test/v1/audio/transcriptions",NOSALE_STT_TOKEN="s"*32,
            NOSALE_STT_RESERVE_KOPEKS=10), patch(
            "guard.smart_chat.is_gateway_configured", return_value=True), patch(
            "guard.smart_chat.is_verified_tool_model", return_value=True), patch(
            "guard.smart_chat.gateway_choose_tool", return_value=(selection, None, {})), patch(
            "guard.manual_price_edits.can_edit", return_value=True), patch(
            "guard.manual_price_edits.wb_write_journal.has_hold", return_value=False):
        if request.method == "POST" and request.POST.get("action") == "confirm":
            return JsonResponse({"error": "browser fixture never queues a provider write"}, status=409)
        return smart_chat(request)


def synthetic_voice_view(request):
    from django.test import override_settings
    from guard.smart_voice_views import transcribe
    if not request.session.get("synthetic_smart_ui"):
        return transcribe(request)
    with override_settings(NOSALE_SMART_CHAT_READY=True,NOSALE_SMART_ACTION_PROPOSALS_READY=True,
            NOSALE_SMART_VOICE_READY=True,NOSALE_STT_COST_CAP_CONFIRMED=True,
            NOSALE_STT_URL="https://example.test/v1/audio/transcriptions",NOSALE_STT_TOKEN="s"*32,
            NOSALE_STT_RESERVE_KOPEKS=10), patch("guard.smart_voice._provider",
                return_value="WB 79001 цена 123456 рублей скидка ноль процентов"):
        return transcribe(request)


def synthetic_economics_view(request,promotion_id):
    from django.test import override_settings
    from guard.promo_economics_views import promo_economics
    active=bool(request.session.get("synthetic_smart_ui"))
    if active and request.method=="POST" and request.POST.get("action")=="confirm_promo":
        return JsonResponse({"error":"browser fixture never queues a provider write"},status=409)
    with override_settings(NOSALE_SMART_PROMO_ECONOMICS_READY=active,
            NOSALE_SMART_PROMO_ACTION_READY=active,NOSALE_SMART_ACTION_PROPOSALS_READY=active,
            NOSALE_WB_FINANCE_ENABLED=active,NOSALE_WB_FINANCE_PERIOD_READY=active), patch(
            "guard.smart_promo_actions.profile_available",return_value=active), patch(
            "guard.wb_promotion_edits.profile_available",return_value=active), patch(
            "guard.manual_price_edits.wb_write_journal.has_hold",return_value=False):
        return promo_economics(request,promotion_id)


def synthetic_finance_view(request):
    from django.test import override_settings
    from guard.finance_views import finance_audit
    if not request.session.get("synthetic_smart_ui"):
        return finance_audit(request)
    if request.method=="POST" and request.POST.get("action")!="revoke":
        return JsonResponse({"error":"browser fixture never requests WB Finance"},status=409)
    with override_settings(NOSALE_WB_FINANCE_ENABLED=True,NOSALE_WB_FINANCE_PERIOD_READY=True):
        return finance_audit(request)


def synthetic_ads_view(request):
    from django.test import override_settings
    from guard.smart_ads_views import screen
    if not request.session.get("synthetic_smart_ui"):
        return screen(request)
    if request.method=="POST" and request.POST.get("action") not in ("revoke","pause_prepare","pause_cancel"):
        return JsonResponse({"error":"browser fixture never requests advertising API"},status=409)
    with override_settings(NOSALE_SMART_ADS_READY=True,NOSALE_SMART_ADS_PAUSE_READY=True,
            NOSALE_SMART_ACTION_PROPOSALS_READY=True,SAAS_WB_READ_ONLY=False), patch(
            "guard.smart_ad_pause._token",return_value="synthetic-browser-only"):
        return screen(request)


def synthetic_analytics_view(request):
    from django.test import override_settings
    from guard.smart_analytics_views import screen
    if not request.session.get("synthetic_smart_ui"):
        return screen(request)
    if request.method=="POST" and request.POST.get("action")!="revoke":
        return JsonResponse({"error":"browser fixture never requests Analytics API"},status=409)
    with override_settings(NOSALE_SMART_ANALYTICS_READY=True):
        return screen(request)


def synthetic_fulfillment_view(request):
    from django.test import override_settings
    from guard.smart_fulfillment_views import screen
    if not request.session.get("synthetic_smart_ui"):
        return screen(request)
    if request.method=="POST" and request.POST.get("action") not in ("revoke_analytics","revoke_supplies"):
        return JsonResponse({"error":"browser fixture never requests fulfillment API"},status=409)
    with override_settings(NOSALE_SMART_FULFILLMENT_READY=True,NOSALE_SMART_ANALYTICS_READY=True):
        return screen(request)


def synthetic_content_view(request):
    from django.test import override_settings
    from guard.smart_content_views import screen
    if not request.session.get("synthetic_smart_ui"):
        return screen(request)
    if request.method=="POST" and request.POST.get("action") not in ("revoke_content","revoke_feedback"):
        return JsonResponse({"error":"browser fixture never requests content API"},status=409)
    with override_settings(NOSALE_SMART_CONTENT_READY=True):
        return screen(request)


portal.urls.urlpatterns.insert(0,path("smart/content/",synthetic_content_view,name="smart_content"))
portal.urls.urlpatterns.insert(0,path("smart/fulfillment/",synthetic_fulfillment_view,name="smart_fulfillment"))
portal.urls.urlpatterns.insert(0,path("smart/analytics/",synthetic_analytics_view,name="smart_analytics"))
portal.urls.urlpatterns.insert(0,path("smart/ads/",synthetic_ads_view,name="smart_ads"))
portal.urls.urlpatterns.insert(0,path("finance/",synthetic_finance_view,name="finance_audit"))
portal.urls.urlpatterns.insert(0,path("promotions/<int:promotion_id>/economics/",synthetic_economics_view,name="promo_economics"))
portal.urls.urlpatterns.insert(0,path("smart/voice/",synthetic_voice_view,name="smart_voice"))
portal.urls.urlpatterns.insert(0, path("smart/", synthetic_smart_view, name="smart_chat"))
portal.urls.urlpatterns.insert(0, path("__e2e/smart-mode/", synthetic_smart_mode))

# Test-only route exists solely in this ephemeral, no-egress fixture process.
portal.urls.urlpatterns.insert(0, path("__e2e/seed-ozon/", seed_ozon))
portal.urls.urlpatterns.insert(0, path("__e2e/activate-trial/", activate_synthetic_trial))
portal.urls.urlpatterns.insert(0, path("__e2e/seed-promotions/", seed_promotion_snapshot))
portal.urls.urlpatterns.insert(0, path("__e2e/expire-trial/", expire_trial_for_paywall))
clear_url_caches()


def serve():
    host = "0.0.0.0" if os.environ.get("NOSALE_E2E_DOCKER_BRIDGE") == "1" else "127.0.0.1"
    call_command("runserver", host + ":8941", use_reloader=False, verbosity=0)


with patch("guard.integrations.WBClient", SyntheticWBClient), patch(
    "guard.monitor.WBClient", SyntheticWBClient
), patch("guard.email_pin.secrets.randbelow", return_value=7):
    print("NOSALE_E2E_FIXTURE_READY http://0.0.0.0:8941", flush=True)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    while True:
        try:
            count = run_due_checks()
            if count:
                print("NOSALE_E2E_SYNTHETIC_SYNC processed=" + str(count),
                      "stores=" + str(GuardAccount.objects.count()),
                      "products=" + str(Product.objects.count()),
                      "trial_grants=" + str(AccessGrant.objects.filter(source="trial").count()),
                      flush=True)
        except Exception as error:
            print("NOSALE_E2E_WORKER_FAILURE type=" + type(error).__name__, file=sys.stderr, flush=True)
            raise
        time.sleep(1)
