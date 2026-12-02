"""Ozon Seller API read connector and explicitly gated Guard write adapter.

Seller authorization uses Client-Id and Api-Key headers. The only API endpoints
permitted to the ordinary client are read-only. Credentials
are never logged or returned to the browser. OAuth may be added later without
changing the data or authorization boundaries.
"""
from decimal import Decimal, InvalidOperation
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from .crypto import decrypt_token, encrypt_token
from billing import api_usage


BASE_URL = "https://api-seller.ozon.ru"
ALLOWED_PATHS = frozenset({
    "/v3/product/list", "/v3/product/info/list", "/v5/product/info/prices",
    "/v1/roles", "/v1/product/action/timer/status", "/v2/actions/products",
})
READ_GET_PATHS = frozenset({"/v1/actions"})
GUARD_WRITE_PATHS = frozenset({"/v1/product/import/prices",
    "/v1/product/action/timer/update", "/v2/actions/products/deactivate"})
GUARD_REQUIRED_METHODS = GUARD_WRITE_PATHS | READ_GET_PATHS | {
    "/v1/product/action/timer/status", "/v2/actions/products", "/v5/product/info/prices",
}
MAX_PRODUCTS = 100000
PAGE_LIMIT = 500
PRICE_BATCH = 200


class OzonAPIError(Exception):
    def __init__(self, message, *, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def seal_ozon_credentials(client_id, api_key):
    """Reuse NoSale Fernet key; keep both Ozon credentials inside ciphertext."""
    return encrypt_token(json.dumps(
        {"client_id": client_id, "api_key": api_key}, separators=(",", ":")
    ))


def open_ozon_credentials(ciphertext):
    try:
        values = json.loads(decrypt_token(ciphertext))
        client_id = values["client_id"]
        key = values["api_key"]
        if not isinstance(client_id, str) or not client_id.isdecimal():
            raise ValueError("Invalid Ozon credentials")
        if not isinstance(key, str) or not 16 <= len(key) <= 4096:
            raise ValueError("Invalid Ozon credentials")
        return client_id, key
    except (ValueError, KeyError, TypeError) as exc:
        raise OzonAPIError("Ключ Ozon недоступен. Переподключите магазин.") from exc


def amount(value):
    if value in ("", None):
        return None
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result > 999999999999:
            return None
        return result.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError):
        return None


class OzonClient:
    def __init__(self, client_id, api_key):
        if not isinstance(client_id, str) or not client_id.isdecimal():
            raise ValueError("Invalid Ozon Client ID")
        if not isinstance(api_key, str) or not 16 <= len(api_key) <= 4096:
            raise ValueError("Invalid Ozon API key")
        self.client_id = client_id
        self._api_key = api_key
        self._api_scope = None

    def _post(self, path, body):
        if path not in ALLOWED_PATHS:
            raise OzonAPIError("Ozon method is not approved for read-only access")
        return self._transport(path, body, "POST")

    def _get(self, path):
        if path not in READ_GET_PATHS:
            raise OzonAPIError("Ozon method is not approved for read-only access")
        return self._transport(path, None, "GET")

    @sensitive_variables()
    def _transport(self, path, body, method):
        if not getattr(settings, "SAAS_OZON_NETWORK_ENABLED", False):
            raise OzonAPIError("Подключение Ozon временно отключено.")
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else None
        request = Request(BASE_URL + path, data=encoded, method=method, headers={
            "Client-Id": self.client_id,
            "Api-Key": self._api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        try:
            with api_usage.attempt("ozon", method, BASE_URL, path, body, scope=self._api_scope) as receipt:
                # No redirects or OS proxy environment: seller keys never leave Ozon.
                with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=25) as response:
                    receipt.response(response.status)
                    if response.status != 200:
                        raise OzonAPIError("Ошибка ответа Ozon", status=response.status)
                    data = response.read(3_000_001)
                if len(data) > 3_000_000:
                    raise OzonAPIError("Слишком большой ответ Ozon.")
                try:
                    obj = json.loads(data)
                    if not isinstance(obj, dict):
                        raise ValueError("Non-object response")
                except (ValueError, UnicodeDecodeError) as exc:
                    raise OzonAPIError("Некорректный ответ Ozon.") from exc
                receipt.decoded(obj, business_error=bool(obj.get("error")))
                return obj
        except api_usage.UsageUnavailable:
            raise OzonAPIError("Не удалось зарегистрировать запрос Ozon.") from None
        except HTTPError as exc:
            after = exc.headers.get("Retry-After")
            retry = int(after) if after and after.isdecimal() else None
            if exc.code in (401, 403):
                reason = "Ozon отклонил API-ключ или его права."
            elif exc.code == 429:
                reason = "Ozon ограничил частоту запросов (429)."
            else:
                reason = "Ozon Seller API недоступен (HTTP %s)." % exc.code
            raise OzonAPIError(reason, status=exc.code, retry_after=retry) from exc
        except (URLError, OSError, TimeoutError) as exc:
            raise OzonAPIError("Не удалось связаться с Ozon Seller API.") from exc

    def guard_permissions(self):
        data = self._post("/v1/roles", {})
        if not isinstance(data, dict):
            return frozenset()
        roles = data.get("roles")
        expiry = data.get("expires_at")
        try:
            expires = parse_datetime(expiry) if isinstance(expiry, str) else None
        except ValueError:
            expires = None
        if not isinstance(roles, list) or not expires or timezone.is_naive(expires) or expires <= timezone.now():
            return frozenset()
        methods = set()
        for role in roles:
            if isinstance(role, dict) and isinstance(role.get("methods"), list):
                methods.update(m for m in role["methods"] if isinstance(m, str))
        return frozenset(methods)

    def supports_guard(self):
        return GUARD_REQUIRED_METHODS <= self.guard_permissions()

    def timer_status(self, ids):
        data = self._post("/v1/product/action/timer/status", {"product_ids": [str(i) for i in ids]})
        rows = data.get("statuses")
        if not isinstance(rows, list):
            raise OzonAPIError("Ozon не вернул статус защиты минимальных цен.")
        out = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                pk = int(row.get("product_id"))
                exp = parse_datetime(row["expired_at"]) if row.get("expired_at") else None
            except (TypeError, ValueError):
                continue
            if pk not in ids or not isinstance(row.get("min_price_for_auto_actions_enabled"), bool):
                continue
            if exp and timezone.is_naive(exp):
                continue
            out[pk] = (row["min_price_for_auto_actions_enabled"], exp)
        return out

    def voucher_actions(self):
        rows = self._get("/v1/actions").get("result")
        if not isinstance(rows, list):
            raise OzonAPIError("Ozon не вернул список акций.")
        # Only the explicit supported promotion class; no activation endpoint.
        return [r for r in rows if isinstance(r, dict)
                and r.get("is_voucher_action") is True
                and r.get("is_participating") is True
                and not r.get("freeze_date")]

    def action_products(self, action_id, max_pages=5):
        cursor, seen, products = "", set(), []
        for _ in range(max_pages):
            data = self._post("/v2/actions/products", {"action_id": action_id, "limit": 100, "last_id": cursor})
            rows = data.get("products")
            if not isinstance(rows, list):
                raise OzonAPIError("Ozon не вернул участников акции.")
            products.extend(r for r in rows if isinstance(r, dict))
            new = data.get("last_id") or ""
            if not new:
                return products
            if not isinstance(new, str) or new in seen or len(new) > 512:
                raise OzonAPIError("Некорректная пагинация участников акции Ozon.")
            seen.add(new)
            cursor = new
        # A partial page must never be treated as evidence of absent membership.
        return products

    def _list_page(self, cursor="", limit=PAGE_LIMIT):
        response = self._post("/v3/product/list", {
            "filter": {"visibility": "ALL"}, "last_id": cursor, "limit": limit,
        })
        result = response.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("items"), list):
            raise OzonAPIError("Ozon изменил формат списка товаров.")
        return result

    def validate(self):
        # A single read request confirms the Client-Id/Api-Key pair, even for an empty shop.
        return self._list_page(limit=1)

    def products(self):
        """Read a complete list; never treat truncated pagination as complete."""
        cursor, seen, items, ids = "", set(), [], set()
        pages = 0
        while True:
            pages += 1
            if pages > 1000:
                raise OzonAPIError("Слишком много страниц каталога Ozon.")
            result = self._list_page(cursor)
            batch = result["items"]
            if not batch:
                return items
            for obj in batch:
                if not isinstance(obj, dict):
                    raise OzonAPIError("Ozon вернул некорректную карточку.")
                try:
                    product_id = int(obj["product_id"])
                except (ValueError, TypeError, KeyError) as exc:
                    raise OzonAPIError("Ozon вернул товар без идентификатора.") from exc
                if product_id <= 0:
                    raise OzonAPIError("Некорректный ID товара Ozon.")
                if product_id not in ids:
                    ids.add(product_id)
                    items.append({
                        "product_id": product_id,
                        "offer_id": str(obj.get("offer_id") or "")[:255],
                        "archived": bool(obj.get("archived")),
                    })
                if len(items) > MAX_PRODUCTS:
                    raise OzonAPIError("Каталог Ozon превышает лимит синхронизации.")
            next_cursor = result.get("last_id") or ""
            if not next_cursor or len(batch) < PAGE_LIMIT:
                # A nonempty next cursor on a short final page is allowed,
                # but must be followed to avoid missing items.
                if not next_cursor:
                    return items
            if not isinstance(next_cursor, str) or len(next_cursor) > 512 or next_cursor in seen:
                raise OzonAPIError("Некорректная пагинация Ozon.")
            seen.add(next_cursor)
            cursor = next_cursor

    def prices(self, ids):
        found = {}
        for start in range(0, len(ids), PRICE_BATCH):
            group = ids[start:start + PRICE_BATCH]
            cursor, seen = "", set()
            while True:
                request = {
                    "filter": {"product_id": group, "visibility": "ALL"},
                    "limit": 1000,
                }
                if cursor:
                    request["cursor"] = cursor
                data = self._post("/v5/product/info/prices", request)
                batch = data.get("items")
                if not isinstance(batch, list):
                    raise OzonAPIError("Ozon изменил формат ответа по ценам.")
                for item in batch:
                    if not isinstance(item, dict):
                        continue
                    try:
                        pk = int(item.get("product_id"))
                    except (ValueError, TypeError):
                        continue
                    if pk not in group:
                        continue
                    price = item.get("price")
                    if not isinstance(price, dict):
                        price = {}
                    found[pk] = {
                        "seller_price": amount(price.get("price")),
                        "marketing_price": amount(price.get("marketing_seller_price")),
                        "min_price": amount(price.get("min_price")),
                        "old_price": amount(price.get("old_price")),
                        "currency": str(price.get("currency_code") or "RUB")[:3],
                    }
                new_cursor = data.get("cursor") or ""
                if not new_cursor:
                    break
                if not isinstance(new_cursor, str) or len(new_cursor) > 512 or new_cursor in seen:
                    raise OzonAPIError("Некорректная пагинация цен Ozon.")
                seen.add(new_cursor)
                cursor = new_cursor
        return found

    def details(self, ids):
        found = {}
        for start in range(0, len(ids), 500):
            data = self._post("/v3/product/info/list", {"product_id": ids[start:start + 500]})
            items = data.get("items")
            if not isinstance(items, list):
                raise OzonAPIError("Ozon изменил формат карточек.")
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    pk = int(item.get("id") or item.get("product_id"))
                except (ValueError, TypeError):
                    continue
                if pk not in ids:
                    continue
                images = item.get("images") or []
                pic = item.get("primary_image") or (images[0] if isinstance(images, list) and images else "")
                if isinstance(pic, list):
                    pic = next((v for v in pic if isinstance(v, str) and v.startswith("https://")), "")
                if not isinstance(pic, str) or not pic.startswith("https://"):
                    pic = next((v for v in images if isinstance(v, str) and v.startswith("https://")), "")
                found[pk] = {"title": str(item.get("name") or "")[:500], "image": pic[:200]}
        return found

class OzonGuardClient(OzonClient):
    """Used only by the seller-authorized worker; ordinary _post stays read-only.

    Every mutation rechecks the live gate, the claimed seller operation and
    the exact methods returned by /v1/roles. There is deliberately no method
    for adding goods to promotions or lowering a price.
    """
    def __init__(self, client_id, api_key, authorize):
        super().__init__(client_id, api_key)
        self._authorize = authorize
        self._methods = frozenset()

    def verify_permissions(self):
        self._methods = self.guard_permissions()
        return GUARD_REQUIRED_METHODS <= self._methods

    def _guard_post(self, path, payload):
        if path not in GUARD_WRITE_PATHS or not GUARD_REQUIRED_METHODS <= self._methods:
            raise OzonAPIError("Недостаточно проверенных прав для защиты Ozon.")
        if not self._authorize():
            raise OzonAPIError("Запись Ozon не разрешена.")
        return self._transport(path, payload, "POST")

    def update_guard_prices(self, rows):
        data = self._guard_post("/v1/product/import/prices", {"prices": rows})
        result = data.get("result")
        if not isinstance(result, list):
            raise OzonAPIError("Ozon не подтвердил обработку цен.")
        ids = {int(r["product_id"]) for r in rows}
        accepted = set()
        for row in result:
            if not isinstance(row, dict):
                continue
            try:
                pk = int(row.get("product_id"))
            except (TypeError, ValueError):
                continue
            if pk in ids and row.get("updated") is True and not row.get("errors"):
                accepted.add(pk)
        return accepted

    def renew_guard_timers(self, ids):
        self._guard_post("/v1/product/action/timer/update", {"product_ids": [str(i) for i in ids]})

    def deactivate_guard_voucher(self, action_id, ids):
        data = self._guard_post("/v2/actions/products/deactivate",
                                {"action_id": action_id, "product_ids": [str(i) for i in ids]})
        rows = data.get("product_ids")
        if not isinstance(rows, list):
            raise OzonAPIError("Ozon не подтвердил исключение из промокода.")
        return {int(i) for i in rows if str(i).isdigit() and int(i) in ids}
