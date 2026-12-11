import base64
import binascii
import json
import time
from datetime import datetime, timezone as dt_timezone
from django.utils import timezone
from django.conf import settings
from django.views.decorators.debug import sensitive_variables
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from uuid import uuid4
from billing import api_usage, wb_service_secret, wb_rate_gate, api_budget, wb_write_journal


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urlopen(request, timeout):
    return build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout)


TOKEN_SCOPE_NAMES = (
    (1, "Контент"),
    (2, "Аналитика"),
    (3, "Цены и скидки"),
    (4, "Маркетплейс"),
    (5, "Статистика"),
    (6, "Продвижение"),
    (7, "Вопросы и отзывы"),
    (9, "Чат с покупателями"),
    (10, "Поставки"),
    (11, "Возвраты"),
    (12, "Документы"),
    (13, "Финансы"),
    (16, "Пользователи"),
)


def get_token_type(token):
    """Read the non-secret JWT token class without returning token contents."""
    try:
        encoded_payload = token.split(".")[1]
        encoded_payload += "=" * (-len(encoded_payload) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded_payload).decode("utf-8"))
        return {1: "base", 2: "test", 3: "personal", 4: "service"}.get(int(payload["acc"]))
    except (IndexError, KeyError, TypeError, ValueError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError):
        return None


def get_token_permissions(token):
    """Return non-secret WB JWT permissions suitable for displaying in the UI."""
    try:
        encoded_payload = token.split(".")[1]
        encoded_payload += "=" * (-len(encoded_payload) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded_payload).decode("utf-8"))
        scopes = int(payload["s"])
    except (IndexError, KeyError, TypeError, ValueError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError):
        return None

    token_type = get_token_type(token)
    return {
        "token_type": token_type,
        "token_type_label": {"base": "Базовый", "test": "Тестовый", "personal": "Персональный", "service": "Сервисный"}.get(token_type, "Неизвестный"),
        "categories": [name for bit, name in TOKEN_SCOPE_NAMES if scopes & (1 << bit)],
        "access": "Только чтение" if scopes & (1 << 30) else "Чтение и запись",
    }


def get_token_expiry(token):
    """Local JWT expiration claim only, not a signature/validity proof."""
    try:
        part = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(part+"="*(-len(part)%4)))
        exp = data.get("exp")
        if type(exp) is not int or exp <= 0:
            return None
        return datetime.fromtimestamp(exp,tz=dt_timezone.utc)
    except (ValueError,TypeError,IndexError,AttributeError,OverflowError,OSError,binascii.Error):
        return None


class WBApiError(Exception):
    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class WBTokenExpired(WBApiError):
    def __init__(self):
        super().__init__("Срок действия API-токена WB истёк. Замените ключ.",401)


class WBBudgetDeferred(WBApiError):
    """Owner economic policy stopped this request before network."""
    pass


class WBProtectionBudgetDeferred(WBBudgetDeferred):
    """Additional work denied before network; protection may continue."""
    pass


class WBWriteUncertain(WBApiError):
    """The provider write is not safely known; never automatically resend it."""


class WBLocalRateDeferred(WBApiError):
    """No upstream call was sent for this local deferral."""
    def __init__(self, retry_after):
        super().__init__("Ожидаем разрешённого локального интервала WB.", 429, retry_after)


class WBClient:
    BASE_URL = "https://discounts-prices-api.wildberries.ru"
    CONTENT_BASE_URL = "https://content-api.wildberries.ru"

    def __init__(self, token):
        if not token:
            raise ValueError("WB token is empty")
        self.token = token
        self._last_request = 0.0
        self._api_scope = None

    def _request(self, method, path, params=None, body=None, *, request_id=None):
        if request_id is not None:
            return self._request_to(self.BASE_URL, method, path, params, body, request_id=request_id)
        return self._request_to(self.BASE_URL, method, path, params, body)

    @sensitive_variables()
    def _request_to(self, base_url, method, path, params=None, body=None, *, request_id=None, require_signed=False):
        # Global egress kill switch: every WB endpoint, including initial
        # token validation and read-only Content API POST, must fail closed.
        if not settings.SAAS_WB_NETWORK_ENABLED:
            raise WBApiError("Запросы к Wildberries отключены в этой среде.")
        expiry = get_token_expiry(self.token)
        if expiry is not None and expiry <= timezone.now():
            raise WBTokenExpired()
        # Defense in depth for preview: allow GET and the WB content *read*
        # endpoint (which happens to use POST). Never allow discount uploads
        # or any other write-oriented request, regardless of UI state.
        if settings.SAAS_WB_READ_ONLY:
            safe_get = method == "GET"
            safe_cards_read = (
                method == "POST" and base_url == self.CONTENT_BASE_URL
                and path == "/content/v2/get/cards/list"
            )
            safe_selected_prices = (method == "POST" and base_url == self.BASE_URL
                                    and path == "/api/v2/list/goods/filter")
            if not (safe_get or safe_cards_read or safe_selected_prices):
                raise WBApiError("Изменение цен Wildberries запрещено в тестовом режиме.")
        # Advertising GET includes write methods (start/pause/delete); only its
        # separate closed read adapter may use this origin.
        if base_url in ("https://advert-api.wildberries.ru","https://seller-analytics-api.wildberries.ru","https://supplies-api.wildberries.ru","https://feedbacks-api.wildberries.ru"):
            raise WBApiError("Этот API требует отдельного безопасного адаптера.")
        if base_url==self.CONTENT_BASE_URL and (path in ("/content/v2/cards/update","/content/v2/cards/error/list")
                or path.startswith("/content/v2/object/charcs/")):
            raise WBApiError("Этот метод требует отдельного безопасного адаптера.")
        if base_url not in api_usage.WB_BASES or not path.startswith("/") or path.startswith("//") or "?" in path or "#" in path:
            raise WBApiError("Недопустимый адрес WB API.")
        url = base_url + path
        if params:
            url += "?" + urlencode(params)
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        request_id = request_id or uuid4()
        from .wb_price_edits import PRICE_WRITE_PATHS,PROMO_PATH
        is_promotion = base_url == self.PROMOTIONS_BASE_URL and method=="POST" and path==PROMO_PATH
        is_write = is_promotion or (base_url == self.BASE_URL and method == "POST" and path in PRICE_WRITE_PATHS)
        if path==PROMO_PATH and not is_promotion:
            raise WBApiError("Недопустимый метод загрузки акции WB.")
        for attempt in range(1 if is_write else 4):
            elapsed = time.monotonic() - self._last_request
            # Listings have a distinct, documented 750ms interval. One
            # second local spacing allows durable cross-client admission.
            pacing = 1.0 if base_url == self.CONTENT_BASE_URL else 0.7
            if elapsed < pacing:
                time.sleep(pacing - elapsed)
            try:
                secret_headers = wb_service_secret.header_for(base_url, self.token, scope=self._api_scope)
            except wb_service_secret.SecretUnavailable:
                raise WBApiError("Настройки регистрации WB недоступны или токен не принадлежит сервису.") from None
            if require_signed and (not secret_headers.get("X-Client-Secret")
                    or not settings.SAAS_WB_SHARED_PRICE_GATE_READY):
                raise WBApiError("Подписанный доступ и общий лимит WB не подтверждены.")
            request = Request(url, data=payload, method=method, headers={
                "Authorization": self.token, "Content-Type": "application/json", **secret_headers,
            })
            reservation = None
            if settings.SAAS_WB_SHARED_PRICE_GATE_READY:
                try:
                    reservation = wb_rate_gate.reserve(
                        get_token_type(self.token), base_url, method, path,
                        api_usage.current_scope(self._api_scope),
                        signed=bool(secret_headers),
                        **({"require_accelerated":True} if require_signed and base_url==self.BASE_URL
                           and method=="POST" and path=="/api/v2/list/goods/filter" else {}),
                    )
                except wb_rate_gate.RateDeferred as error:
                    raise WBLocalRateDeferred(error.retry_after) from None
                except wb_rate_gate.RateGateUnavailable:
                    raise WBApiError("Не удалось подтвердить интервал запросов WB.") from None
            journal = None
            if is_write:
                try:
                    journal = wb_write_journal.begin(
                        api_usage.current_scope(self._api_scope), request_id, body, path=path,
                    )
                except wb_write_journal.JournalBlocked as error:
                    self._rate_unsent(reservation)
                    raise WBWriteUncertain(str(error)) from None
            self._last_request = time.monotonic()
            network_started = False
            response_seen = False
            try:
                with api_usage.attempt("wb", method, base_url, path, body,
                                       scope=self._api_scope, request_id=request_id,
                                       signed=bool(secret_headers), params=params) as receipt:
                    network_started = True
                    with urlopen(request, timeout=25) as response:
                        response_seen = True
                        receipt.response(getattr(response, "status", None), headers=getattr(response, "headers", None))
                        # Rate headers are meaningful even if the body is
                        # invalid JSON or a business error. Preserve them first.
                        try:
                            wb_rate_gate.observe(reservation, receipt.status, getattr(response, "headers", None))
                        except wb_rate_gate.RateGateUnavailable:
                            # Preserve the provider response, including a known
                            # upload ID. Never retry because of telemetry.
                            wb_rate_gate.logger.error("wb_rate_cooldown_observation_failed")
                        if require_signed:
                            data = response.read(2*1024*1024+1)
                            if len(data)>2*1024*1024:
                                raise WBApiError("Ответ WB превышает предел.")
                            result = json.loads(data)
                        else:
                            result = json.load(response)
                        receipt.decoded(result, business_error=not isinstance(result, dict) or bool(result.get("error")))
                        if is_write:
                            data = result.get("data") if isinstance(result, dict) else None
                            upload_id = data.get("uploadID" if is_promotion else "id") if isinstance(data, dict) else None
                            if (not isinstance(result, dict) or result.get("error") or
                                    (journal is not None and receipt.status not in (200, 208))):
                                raise wb_write_journal.JournalBlocked(wb_write_journal.HOLD_MESSAGE)
                            wb_write_journal.accepted(journal, upload_id)
            except api_budget.BudgetDenied as error:
                self._rate_unsent(reservation)
                self._release_unsent_write(journal)
                if isinstance(error,api_budget.ProtectionBudgetDenied):
                    raise WBProtectionBudgetDeferred(str(error)) from None
                raise WBBudgetDeferred(str(error)) from None
            except api_usage.UsageUnavailable:
                self._rate_unsent(reservation)
                self._release_unsent_write(journal)
                raise WBApiError("Не удалось подтвердить учёт или бюджет запроса WB.") from None
            except wb_write_journal.JournalBlocked as error:
                raise WBWriteUncertain(str(error)) from None
            except (ValueError, UnicodeDecodeError):
                if not response_seen:
                    self._rate_no_response(reservation, network_started)
                if is_write:
                    raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE) from None
                raise WBApiError("Некорректный ответ WB API.") from None
            except HTTPError as error:
                # A 5xx, unexpected 4xx or lost response may follow acceptance.
                # Never resend an ambiguous trading operation.
                # Finish the observation before releasing a rejected write
                # intent; even a journal failure must not discard rate headers.
                observation_failed = False
                if not response_seen:
                    response_seen = True
                    try:
                        wb_rate_gate.observe(reservation, error.code, error.headers)
                    except wb_rate_gate.RateGateUnavailable:
                        observation_failed = True
                if is_write and error.code in wb_write_journal.DEFINITE_REJECTIONS:
                    self._release_unsent_write(journal)
                if observation_failed:
                    if is_write and error.code not in wb_write_journal.DEFINITE_REJECTIONS:
                        raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE, error.code) from None
                    raise WBApiError("Не удалось сохранить паузу WB.", error.code) from None
                if is_write and error.code not in wb_write_journal.DEFINITE_REJECTIONS:
                    raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE, error.code) from None
                headers = error.headers or {}
                retry_after = headers.get("X-Ratelimit-Retry") or headers.get("Retry-After")
                try:
                    retry_after = int(retry_after) if retry_after else None
                except ValueError:
                    retry_after = None
                if error.code == 429:
                    raise WBApiError(f"WB HTTP 429 at {method} {path}", error.code, retry_after) from error
                if error.code in {500, 502, 503, 504} and attempt < 3:
                    time.sleep(min(2 ** attempt * 2, 12))
                    continue
                raise WBApiError(f"WB HTTP {error.code} at {method} {path}", error.code, retry_after) from None
            except URLError as error:
                if not response_seen:
                    self._rate_no_response(reservation, network_started)
                if is_write:
                    raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE) from None
                if attempt < 3:
                    time.sleep(min(2 ** attempt * 2, 12))
                    continue
                raise WBApiError("WB connection error") from None
            except Exception:
                if not response_seen:
                    self._rate_no_response(reservation, network_started)
                if is_write:
                    raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE) from None
                raise
            if not isinstance(result, dict):
                raise WBApiError("WB returned an unexpected response")
            if result.get("error"):
                raise WBApiError("WB API returned a business error")
            return result
        raise WBApiError("WB request retry limit reached")

    @staticmethod
    def _rate_unsent(reservation):
        try:
            wb_rate_gate.cancel_unsent(reservation)
        except wb_rate_gate.RateGateUnavailable:
            # The durable fence remains closed; never send to compensate.
            wb_rate_gate.logger.error("wb_rate_unsent_release_failed")

    @staticmethod
    def _rate_no_response(reservation, network_started):
        if not network_started:
            WBClient._rate_unsent(reservation)
            return
        try:
            wb_rate_gate.observe(reservation, None, None)
        except wb_rate_gate.RateGateUnavailable:
            wb_rate_gate.logger.error("wb_rate_unknown_response_persist_failed")

    @staticmethod
    def _release_unsent_write(journal):
        try:
            wb_write_journal.rejected(journal)
        except wb_write_journal.JournalBlocked as error:
            raise WBWriteUncertain(str(error)) from None

    PROMOTIONS_BASE_URL = "https://dp-calendar-api.wildberries.ru"

    def get_promotions_calendar(self, start, end, *, limit=40, offset=0):
        """One page only; caller must label a full page as potentially partial.

        GET is safe in read-only preview and never changes seller prices.
        """
        return self._request_to(self.PROMOTIONS_BASE_URL, "GET",
                                "/api/v1/calendar/promotions", params={
            "startDateTime": start, "endDateTime": end, "allPromo": "true",
            "limit": max(1, min(1000, int(limit))), "offset": max(0,int(offset)),
        })

    def get_promotion_details(self, promotion_ids):
        """Read-only seller-specific aggregated campaign facts, 1..100 IDs per call."""
        ids = [int(value) for value in promotion_ids]
        if not 1 <= len(ids) <= 100 or len(ids) != len(set(ids)) or any(value < 1 for value in ids):
            raise ValueError("Expected 1 to 100 distinct positive campaign IDs")
        # A list of tuples produces repeated promotionIDs keys, not a comma
        # string or an encoded Python array; required by the official WB API.
        return self._request_to(
            self.PROMOTIONS_BASE_URL, "GET", "/api/v1/calendar/promotions/details",
            params=[("promotionIDs", value) for value in ids],
        )

    def get_promotion_participants(self, promotion_id, *, limit=100, in_action=True, offset=0):
        """Participating goods in an ordinary promotion (not auto-promos)."""
        return self._request_to(self.PROMOTIONS_BASE_URL, "GET",
                                "/api/v1/calendar/promotions/nomenclatures", params={
            "promotionID": int(promotion_id), "inAction": "true" if in_action else "false",
            "limit": max(1, min(1000, int(limit))), "offset": max(0,int(offset)),
        })

    def get_product_card_page(self,cursor=None,*,nm_id=None):
        """One bounded page; return a validated continuation or None."""
        cursor = cursor or {}
        if cursor and (set(cursor)!={"updatedAt","nmID"} or
                not isinstance(cursor["updatedAt"],str) or not cursor["updatedAt"] or
                type(cursor["nmID"]) is not int or cursor["nmID"] <= 0):
            raise WBApiError("WB card cursor invalid")
        filters={"withPhoto":-1}
        if nm_id is not None:
            if type(nm_id) is not int or not 0<nm_id<2**63:
                raise ValueError("Invalid WB article")
            filters["textSearch"]=str(nm_id)
        body={"settings":{"cursor":{"limit":100,**cursor},"filter":filters,"sort":{"ascending":True}}}
        if nm_id is None:
            result=self._request_to(self.CONTENT_BASE_URL,"POST","/content/v2/get/cards/list",body=body)
        else:
            result=self._request_to(self.CONTENT_BASE_URL,"POST","/content/v2/get/cards/list",body=body,require_signed=True)
        if isinstance(result.get("cards"),list):
            page = result["cards"]
            next_cursor = result.get("cursor") or {}
        else:
            data=result.get("data",{})
            page=data.get("cards") if isinstance(data,dict) else None
            next_cursor=data.get("cursor") if isinstance(data,dict) else {}
        if (not isinstance(page,list) or len(page)>100 or not isinstance(next_cursor,dict)
                or any(not isinstance(item,dict) for item in page)):
            raise WBApiError("WB product cards are missing or invalid")
        total=next_cursor.get("total")
        if total is not None and (type(total) is not int or total!=len(page)):
            raise WBApiError("WB returned an inconsistent card page")
        ids=[item.get("nmID") for item in page]
        if any(type(nm) is not int or not 0<nm<2**63 for nm in ids) or len(set(ids))!=len(ids):
            raise WBApiError("WB returned invalid or duplicate cards")
        stamp,nm_id=next_cursor.get("updatedAt"),next_cursor.get("nmID")
        valid_cursor=isinstance(stamp,str) and bool(stamp) and type(nm_id) is int and nm_id>0
        following={"updatedAt":stamp,"nmID":nm_id}
        if page and valid_cursor and following==cursor:
            raise WBApiError("WB repeated a card cursor")
        if len(page)<100:
            return page,None
        if not valid_cursor:
            raise WBApiError("WB returned an incomplete card cursor")
        return page,following

    def get_product_cards(self):
        cards,cursor,seen_ids,seen_cursors=[],{},set(),set()
        # Legacy/service-token path still publishes only a completed read.
        for _ in range(1001):
            page,following=self.get_product_card_page(cursor)
            ids={item["nmID"] for item in page}
            if ids & seen_ids or len(cards)+len(page)>100000:
                raise WBApiError("WB card pagination changed during traversal")
            cards.extend(page)
            seen_ids.update(ids)
            if following is None:
                return cards
            key=(following["updatedAt"],following["nmID"])
            if key in seen_cursors:
                raise WBApiError("WB repeated a card cursor")
            seen_cursors.add(key)
            cursor=following
        raise WBApiError("WB card pagination safety bound exceeded")

    def validate_token(self, *, probe_prices=True):
        # The price listing endpoint is severely rate-limited for basic tokens.
        # Verify auth with /ping, then leave the first price read for the worker.
        self._request("GET", "/ping")
        if probe_prices:
            self._request("GET", "/api/v2/list/goods/filter", {"limit": 1, "offset": 0})

    def get_product_page(self, offset=0):
        """One bounded page; scheduler can persist continuation separately."""
        if type(offset) is not int or offset < 0 or offset > 100000:
            raise WBApiError("WB price pagination safety bound exceeded")
        result = self._request("GET", "/api/v2/list/goods/filter", {"limit": 1000, "offset": offset})
        data = result.get("data")
        page = data.get("listGoods") if isinstance(data, dict) else None
        if not isinstance(page, list) or len(page) > 1000 or any(not isinstance(item, dict) for item in page):
            raise WBApiError("WB product list is missing or invalid")
        return page, (offset + 1000 if len(page) == 1000 else None)

    def get_products(self):
        products = []
        offset = 0
        while True:
            page, continuation = self.get_product_page(offset)
            if not page:
                return products
            products.extend(page)
            # If a page is shorter than the requested batch, there is no
            # next page. An unnecessary extra call can exhaust the basic
            # token's shared four-requests-per-hour price API allowance.
            if continuation is None:
                return products
            offset = continuation

    def get_products_by_ids(self, ids, *, require_signed=False):
        """Documented bounded read of selected seller articles, not a write."""
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 1000 or
                any(type(nm) is not int or not 1 <= nm < 2**63 for nm in ids) or
                len(set(ids)) != len(ids)):
            raise ValueError("Invalid WB article selection")
        if require_signed:
            result=self._request_to(self.BASE_URL,"POST","/api/v2/list/goods/filter",body={"nmList":ids},require_signed=True)
        else:
            result = self._request("POST", "/api/v2/list/goods/filter", body={"nmList": ids})
        data = result.get("data")
        rows = data.get("listGoods") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) > len(ids) or any(not isinstance(row, dict) for row in rows):
            raise WBApiError("WB не подтвердил данные выбранных товаров.")
        return rows

    def get_quarantine_page(self, offset=0):
        """One official quarantine page; never claim an incomplete list is empty."""
        if type(offset) is not int or not 0 <= offset < 100000:
            raise WBApiError("WB quarantine pagination safety bound exceeded")
        result=self._request("GET","/api/v2/quarantine/goods",{"limit":1000,"offset":offset})
        data=result.get("data") if isinstance(result,dict) and result.get("error") is not True else None
        rows=data.get("quarantineGoods") if isinstance(data,dict) else None
        if not isinstance(rows,list) or len(rows)>1000 or any(not isinstance(row,dict) for row in rows):
            raise WBApiError("Некорректная страница карантина WB.")
        return rows,offset+1000 if len(rows)==1000 else None

    def get_size_prices(self, nm_id):
        """One selected article's complete size page, fail closed at bound."""
        if type(nm_id) is not int or not 1 <= nm_id < 2**63:
            raise ValueError("Invalid WB article")
        result=self._request("GET","/api/v2/list/goods/size/nm",{"nmID":nm_id,"limit":1000,"offset":0})
        data=result.get("data")
        rows=data.get("listGoods") if isinstance(data,dict) else None
        if not isinstance(rows,list) or not 1 <= len(rows) < 1000 or any(not isinstance(row,dict) for row in rows):
            raise WBApiError("WB не подтвердил полный список размеров товара.")
        return rows

    def submit_discounts(self, changes):
        if not 1 <= len(changes) <= 1000:
            raise ValueError("Expected 1 to 1000 discounts")
        return self.submit_price_changes([
            {"nmID": int(nm_id), "discount": int(discount)} for nm_id, discount in changes
        ])

    def submit_price_changes(self, entries, *, request_id=None):
        """Use the existing metered, journaled and non-retrying WB write path.

        The caller must enforce seller authorization and price policy.
        This adapter does not expose a new user-facing operation by itself.
        """
        from .wb_price_edits import normalize_price_operation,operation_body,PROMO_PATH
        path,entries=normalize_price_operation(entries)
        body=operation_body(path,entries)
        if path==PROMO_PATH:
            result=self._request_to(self.PROMOTIONS_BASE_URL,"POST",path,body=body,request_id=request_id)
        elif request_id is None:
            result = self._request("POST", path, body=body)
        else:
            result = self._request("POST", path, body=body, request_id=request_id)
        data = result.get("data") if isinstance(result, dict) else None
        upload_id = data.get("uploadID" if path==PROMO_PATH else "id") if isinstance(data, dict) else None
        if not wb_write_journal.valid_upload_id(upload_id):
            raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE)
        return upload_id

    def get_upload_state(self, upload_id, *, source=None):
        if source is not None:
            # Fenced basic-token flow explicitly selects one endpoint. The
            # worker persists fallback for the next allowed request window.
            if source not in ("history", "buffer"):
                raise WBApiError("Неизвестный источник статуса загрузки WB.")
            result = self._request("GET", f"/api/v2/{source}/tasks", {"uploadID": upload_id})
        else:
            try:
                result = self._request("GET", "/api/v2/history/tasks", {"uploadID": upload_id})
            except WBApiError as error:
                if error.status not in {400, 404}:
                    raise
                result = self._request("GET", "/api/v2/buffer/tasks", {"uploadID": upload_id})
        data = result.get("data")
        if not isinstance(data, dict) or "status" not in data:
            raise WBApiError("WB upload status is missing")
        return int(data["status"])

    def get_upload_details(self, upload_id):
        details = []
        offset = 0
        while True:
            result = self._request("GET", "/api/v2/history/goods/task", {
                "uploadID": upload_id, "limit": 1000, "offset": offset,
            })
            page = result.get("data", {}).get("historyGoods")
            if not isinstance(page, list):
                raise WBApiError("WB upload details are missing")
            if not page:
                return details
            details.extend(page)
            offset += len(page)
