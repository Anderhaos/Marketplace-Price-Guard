"""500WB search adapter and shared, opt-in market observations. Never writes to WB."""
import json
import unicodedata
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from statistics import median, quantiles
from urllib.request import Request
from urllib.error import HTTPError, URLError

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from billing.access import has_plan_capability
from billing.models import AccessGrant
from .crypto import decrypt_token
from .models import MarketPriceSettings, MarketPriceQuery, MarketPriceWatch
from .wb import urlopen

URL = "https://500wb.wbcon.ru/api/v1/search"
GEO = "Москва, Центр"
LIMIT = 100
FRESH = timedelta(hours=24)


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split()) if isinstance(value, str) else ""


def query_for(product):
    # Do not transmit vendor codes, descriptions, credentials or arbitrary seller-supplied URLs.
    value = normalize(product.title)
    return value if 3 <= len(value) <= 200 else ""


def enabled(user):
    return (not user.is_superuser and user.is_active
            and has_plan_capability(user.pk, "discount_guard")
            and MarketPriceSettings.objects.filter(pk=1, enabled=True, licence_confirmed=True).exclude(encrypted_key="").exists())


def price(value):
    if isinstance(value, bool):
        return None
    try:
        n = Decimal(str(value))
        if not n.is_finite() or not 0 < n <= 100000000 or n != n.quantize(Decimal("0.01")):
            return None
        return n
    except (InvalidOperation, ValueError, TypeError):
        return None


def positive_id(value):
    return type(value) is int and 0 < value < 2**63


def parse_response(raw, query):
    if (not isinstance(raw, dict) or raw.get("plan") != "paid"
            or normalize(raw.get("query")) != query or raw.get("geo") != GEO
            or not isinstance(raw.get("products"), list) or len(raw["products"]) > LIMIT
            or raw.get("count") != len(raw["products"])):
        raise ValueError("unexpected provider response")
    result = {}
    duplicates = set()
    for row in raw["products"]:
        if not isinstance(row, dict):
            continue
        nm, supplier = row.get("id"), row.get("supplier_id")
        name, brand, value = normalize(row.get("name")), normalize(row.get("brand")), price(row.get("price"))
        if not (positive_id(nm) and positive_id(supplier) and name and brand
                and len(name) <= 500 and len(brand) <= 200 and value is not None):
            continue
        item = {"id": nm, "supplier": supplier, "name": name, "brand": brand, "price": str(value)}
        if nm in result and result[nm] != item:
            duplicates.add(nm)
        result[nm] = item
    return [row for nm, row in result.items() if nm not in duplicates]


@sensitive_variables("key", "req")
def fetch(query, key):
    body = json.dumps({"query": query, "geo": GEO, "include_ads": True, "limit": LIMIT}, ensure_ascii=False).encode()
    req = Request(URL, data=body, method="POST",
                  headers={"Content-Type": "application/json", "token": key})
    with urlopen(req, timeout=15) as response:
        payload = response.read(2*1024*1024+1)
        if response.status != 200 or len(payload) > 2*1024*1024:
            raise ValueError("invalid response")
    return parse_response(json.loads(payload, parse_float=Decimal), query)


def assess(search, product, now=None):
    now = now or timezone.now()
    if not search or search.query != query_for(product) or not search.observed_at or not timedelta(0) <= now-search.observed_at <= FRESH:
        return None
    own = next((r for r in search.rows if r["id"] == product.nm_id), None)
    if not own:
        return None
    sellers = {}
    for row in search.rows:
        if (row["supplier"] != own["supplier"] and row["brand"] == own["brand"] and row["name"] == own["name"]):
            sellers.setdefault(row["supplier"], []).append(Decimal(row["price"]))
    if len(sellers) < 3:
        return None
    # One median per seller; no seller may dominate by duplicate listings.
    values = sorted(median(v) for v in sellers.values())
    low, _, high = quantiles(values, n=4, method="inclusive")
    low, high = (v.quantize(Decimal("0.01")) for v in (low, high))
    current = Decimal(own["price"])
    state = "below" if current < low else "above" if current > high else "within"
    return {"low": low, "high": high, "median": median(values).quantize(Decimal("0.01")),
            "current": current, "count": len(values), "state": state,
            "delta": (low-current if state == "below" else current-high if state == "above" else Decimal(0)),
            "observed_at": search.observed_at}


def watch(product):
    query = query_for(product)
    if not query:
        return None
    with transaction.atomic():
        search, _ = MarketPriceQuery.objects.get_or_create(query=query)
        MarketPriceWatch.objects.update_or_create(product=product, defaults={"search": search, "requested_at": timezone.now()})
    return search


@sensitive_variables("cipher", "cfg")
def run_due(*, now=None):
    """One bounded attempt; reserve before network. A lost attempt still consumes quota.
    Run in the independent market-data worker, never in the protection loop.
    """
    now = now or timezone.now()
    with transaction.atomic():
        cfg = MarketPriceSettings.objects.select_for_update().filter(pk=1).first()
        if not cfg or not cfg.ready or (cfg.next_request_at and cfg.next_request_at > now):
            return False
        day = timezone.localdate(now)
        used = cfg.quota_used if cfg.quota_day == day else 0
        if used >= min(2880, cfg.daily_limit):
            return False
        grants = AccessGrant.objects.filter(user_id=OuterRef("product__account__user_id"),
                    starts_at__lte=now, ends_at__gt=now, revoked_at__isnull=True)
        watches = MarketPriceWatch.objects.filter(search_id=OuterRef("pk"), product__active=True,
                    product__account__marketplace="wb", product__account__user__is_active=True, product__account__user__is_superuser=False).annotate(allowed=Exists(grants)).filter(allowed=True)
        search = MarketPriceQuery.objects.filter(due_at__lte=now).annotate(wanted=Exists(watches)).filter(wanted=True).order_by("due_at", "pk").first()
        if not search:
            return False
        if not any(query_for(w.product) == search.query and has_plan_capability(w.product.account.user_id, "discount_guard")
                   for w in MarketPriceWatch.objects.filter(search=search, product__active=True, product__account__marketplace="wb", product__account__user__is_active=True, product__account__user__is_superuser=False).select_related("product__account")):
            search.due_at = now+FRESH
            search.save(update_fields=["due_at"])
            return False
        cipher = cfg.encrypted_key
        cfg.quota_day, cfg.quota_used = day, used+1
        # The request timeout is 15s; reserve 60s before network even if the worker dies.
        cfg.next_request_at = now+timedelta(seconds=60)
        cfg.save(update_fields=["quota_day", "quota_used", "next_request_at"])
        search.due_at = now+timedelta(hours=1)
        search.status = "refreshing"
        search.save(update_fields=["due_at", "status"])
    retry = 3600
    try:
        rows = fetch(search.query, decrypt_token(cipher))
        status = "ok"
    except HTTPError as exc:
        status = "rate_limited" if exc.code == 429 else "provider_error"
        rows = None
        try:
            retry = min(86400, max(3600, int((exc.headers or {}).get("Retry-After", "3600"))))
        except (ValueError, TypeError):
            retry = 3600
    except (URLError, OSError, ValueError, TypeError):
        rows, status = None, "provider_error"
    finished = timezone.now()
    with transaction.atomic():
        cfg = MarketPriceSettings.objects.select_for_update().get(pk=1)
        cfg.next_request_at = max(cfg.next_request_at or finished, finished+timedelta(seconds=30))
        cfg.last_status = status
        if status == "rate_limited":
            cfg.next_request_at = max(cfg.next_request_at, finished+timedelta(seconds=retry))
        cfg.save(update_fields=["next_request_at", "last_status"])
        if cfg.ready and cfg.encrypted_key == cipher:
            search.status = status
            search.due_at = finished+(FRESH if status == "ok" else timedelta(hours=1))
            if rows is not None:
                search.rows, search.observed_at = rows, finished
            search.save(update_fields=["status", "due_at", "rows", "observed_at"])
    return True


def attach_assessments(products):
    """Bounded single query for a catalogue page; no traffic on render."""
    products = list(products)
    watches = {w.product_id: w.search for w in MarketPriceWatch.objects.filter(product_id__in=[p.pk for p in products]).select_related("search")}
    now = timezone.now()
    for product in products:
        product.market_assessment = assess(watches.get(product.pk), product, now)
    return products
