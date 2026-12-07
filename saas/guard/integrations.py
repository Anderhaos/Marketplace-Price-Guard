"""Safe, one-time WB API onboarding and token replacement for SaaS sellers."""
from django.conf import settings
from django.db import transaction, IntegrityError
from django.db.models import F
from django.utils import timezone

from .crypto import encrypt_token, decrypt_token
from .store_identity import wb_identity
from .models import GuardAccount, GuardEvent, Upload, WBInventoryScan, WBCardScan, WBQuarantineSnapshot, PromotionSnapshot
from .wb import WBApiError, WBClient, get_token_permissions, get_token_type, get_token_expiry
from billing.api_usage import scope_for
from billing.models import AccessGrant
from billing.marketplace_limits import check_connection, lock_customer, TariffLimitReached, can_add_store


class ConnectError(Exception):
    pass


def connect_wb_token(account, token):
    if account.marketplace != "wb":
        raise ConnectError("Для Wildberries выберите отдельное подключение WB.")
    token = (token or "").strip()
    if not token or len(token) > 4096:
        raise ConnectError("Вставьте полный API-токен Wildberries.")
    # Token onboarding calls the live WB API. Never bypass the global
    # network switch just because token validation is independently enabled.
    if not settings.SAAS_WB_NETWORK_ENABLED:
        raise ConnectError("Подключение WB API отключено в тестовой среде. Попробуйте позже.")
    if not getattr(settings, "SAAS_WB_TOKEN_VALIDATION_ENABLED", False):
        raise ConnectError("Проверка WB API пока недоступна. Попробуйте позже.")
    expiry=get_token_expiry(token)
    if expiry is not None and expiry<=timezone.now():
        raise ConnectError("Срок действия API-токена WB истёк. Создайте новый ключ.")
    permissions = get_token_permissions(token)
    if not permissions:
        raise ConnectError("Не удалось определить права токена. Создайте новый токен WB.")
    if permissions["token_type"] == "personal":
        raise ConnectError("Этот персональный токен подходит для Solo на вашей инфраструктуре, но WB запрещает использовать его в облачном SaaS. Для NoSale создайте отдельный базовый токен с категориями «Контент» и «Цены и скидки» и правами «Чтение и запись». Токен Solo менять не нужно.")
    if permissions["token_type"] == "test":
        raise ConnectError("Тестовый токен работает только в песочнице WB. Нужен токен реального магазина.")
    if permissions["token_type"] not in ("service", "base"):
        raise ConnectError("Неизвестный тип токена WB. Создайте сервисный или базовый токен.")
    required = {"Цены и скидки", "Контент"}
    if not required.issubset(set(permissions["categories"])):
        raise ConnectError("Добавьте категории «Цены и скидки» и «Контент» при создании токена.")
    # WB allows both access levels for Basic tokens. A read-only token can
    # display products but can never restore an excessive discount.
    if permissions["access"] != "Чтение и запись":
        raise ConnectError("Для защиты скидок нужен уровень «Чтение и запись». Создайте токен с правом изменения скидок.")

    try:
        identity = wb_identity(token)
    except ValueError:
        raise ConnectError("WB не предоставил идентификатор продавца. Создайте новый токен.") from None
    if not account.token_ciphertext and not can_add_store(account.user_id):
        raise ConnectError("Достигнут лимит подключённых магазинов по тарифу.")
    # First validate read-only: never send discount changes during onboarding.
    try:
        client = WBClient(token)
        client._api_scope = scope_for(account)
        if permissions["token_type"] == "base":
            client.validate_token(probe_prices=False)
        else:
            client.validate_token()
    except WBApiError as error:
        if error.status == 401:
            raise ConnectError("WB отклонил токен. Проверьте срок действия и скопируйте его полностью.") from error
        if error.status == 403:
            raise ConnectError("WB отказал в доступе. Проверьте категории и права токена.") from error
        raise ConnectError("Не удалось проверить WB API. Повторите попытку позже.") from error
    ciphertext = encrypt_token(token)
    try:
        _save_wb_connection(account, ciphertext, token, identity)
    except TariffLimitReached as error:
        raise ConnectError(str(error)) from None
    except IntegrityError:
        raise ConnectError("Этот магазин уже подключён к NoSale. Используйте существующее подключение или обратитесь в поддержку.") from None
    return permissions, None, False


def _save_wb_connection(account, ciphertext, token, identity):
    with transaction.atomic():
        lock_customer(account.user_id)
        current = GuardAccount.objects.select_for_update().get(pk=account.pk, user_id=account.user_id, marketplace="wb")
        check_connection(account.user_id,current)
        if current.lock_until and current.lock_until > timezone.now():
            raise ConnectError("Проверка WB выполняется. Дождитесь её завершения и повторите замену ключа.")
        if current.token_ciphertext:
            try:
                previous = current.external_store_identity or wb_identity(decrypt_token(current.token_ciphertext))
            except (ValueError, TypeError):
                raise ConnectError("Не удалось подтвердить прежний магазин WB. Обратитесь в поддержку.") from None
            if previous != identity:
                raise ConnectError("Это другой магазин WB. Подключите его отдельно — прежние правила не перенесены.")
        if GuardAccount.objects.filter(marketplace="wb", external_store_identity=identity).exclude(pk=current.pk).exists():
            raise ConnectError("Этот магазин уже подключён к NoSale. Используйте существующее подключение или обратитесь в поддержку.")
        if current.token_ciphertext:
            pending = Upload.objects.filter(account=current, status="pending").update(
                status="unknown", details="API-токен изменён до получения ответа WB."
            )
            if pending:
                GuardEvent.objects.create(
                    account=current, kind="upload_unknown",
                    message="Ожидавшие подтверждения WB операции требуют проверки после смены API.",
                )
        # WB limits are per seller account, not per token. Reconnecting
        # credentials must not reset an active HTTP 429 cooldown.
        preserve_cooldown = bool(current.token_ciphertext and current.next_check_at > timezone.now())
        current.wb_reconnecting = bool(current.wb_reconnecting or (
            current.initial_sync_completed_at is not None
            and (not settings.SAAS_ACCESS_ENFORCED or AccessGrant.objects.filter(user_id=current.user_id).exists())))
        cooldown_until = current.next_check_at
        cooldown_reason = current.last_error
        WBInventoryScan.objects.filter(account=current).delete()
        WBCardScan.objects.filter(account=current).delete()
        WBQuarantineSnapshot.objects.filter(account=current).delete()
        PromotionSnapshot.objects.filter(account=current).delete()
        current.external_store_identity = identity
        current.token_ciphertext = ciphertext
        current.token_hint = token[:4] + "…" + token[-4:] if len(token) >= 12 else "сохранён"
        current.enabled = False  # users explicitly opt in to automatic corrections
        # Never replay pending price writes against a newly connected store.
        current.apply_all_requested = False
        current.apply_requested_ids = []
        current.basic_staged_changes = []
        current.basic_staged_rules_version = 0
        current.check_requested = True  # read-only first refresh, if enabled
        current.lock_until = None
        current.rules_version += 1  # fences active workers on stale credentials/rules
        current.last_error = cooldown_reason if preserve_cooldown else ""
        current.last_check_at = None
        current.initial_sync_completed_at = None
        current.wb_cards_refreshed_at = None
        # A credential replacement never clears an outstanding metadata cooldown.

        current.next_check_at = cooldown_until if preserve_cooldown else timezone.now()
        current.save(update_fields=[
            "external_store_identity", "token_ciphertext", "token_hint", "enabled", "apply_all_requested",
            "apply_requested_ids", "basic_staged_changes",
            "basic_staged_rules_version", "check_requested", "lock_until",
            "rules_version", "last_error", "last_check_at", "initial_sync_completed_at", "wb_reconnecting", "next_check_at", "wb_cards_refreshed_at",
        ])
        # Validation and WB import NEVER issue an AccessGrant. Trial starts
        # only on the seller's explicit Guard activation after local setup.
