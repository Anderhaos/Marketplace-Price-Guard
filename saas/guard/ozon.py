"""Read-only Ozon Seller API connector. No price/action writes, ever.

Seller authorization uses Client-Id and Api-Key headers. The only API endpoints
permitted here are product list, product details and product prices. Credentials
are never logged or returned to the browser. OAuth may be added later without
changing the data or authorization boundaries.
"""
from decimal import Decimal, InvalidOperation
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

from django.conf import settings

from .crypto import decrypt_token, encrypt_token


BASE_URL = "https://api-seller.ozon.ru"
ALLOWED_PATHS = frozenset({
    "/v3/product/list", "/v3/product/info/list", "/v5/product/info/prices",
})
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

    def _post(self, path, body):
        if path not in ALLOWED_PATHS:
            raise OzonAPIError("Ozon method is not approved for read-only access")
        if not getattr(settings, "SAAS_OZON_NETWORK_ENABLED", False):
            raise OzonAPIError("Подключение Ozon временно отключено.")
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        request = Request(BASE_URL + path, data=encoded, method="POST", headers={
            "Client-Id": self.client_id,
            "Api-Key": self._api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        try:
            # No redirects or OS proxy environment: seller keys never leave Ozon.
            with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=25) as response:
                if response.status != 200:
                    raise OzonAPIError("Ошибка ответа Ozon", status=response.status)
                data = response.read(3_000_001)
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
        if len(data) > 3_000_000:
            raise OzonAPIError("Слишком большой ответ Ozon.")
        try:
            obj = json.loads(data)
            if not isinstance(obj, dict):
                raise ValueError("Non-object response")
            return obj
        except (ValueError, UnicodeDecodeError) as exc:
            raise OzonAPIError("Некорректный ответ Ozon.") from exc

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
