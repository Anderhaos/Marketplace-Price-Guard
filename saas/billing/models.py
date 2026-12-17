from decimal import Decimal
from django.core.validators import MinValueValidator, MaxValueValidator
from django.conf import settings
from django.db import models
from django.utils import timezone

class AccessGrant(models.Model):
    # As in BeClients: time-bounded grants are the access source of truth.
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="saas_access_grants")
    source = models.CharField(max_length=24, choices=[("trial","Trial"),("payment","Payment"),("admin","Admin")])
    source_ref = models.CharField(max_length=128, unique=True)
    plan = models.CharField(max_length=16, choices=[("standard", "Standard"), ("smart", "Smart")], default="standard")
    standard_tier = models.CharField(max_length=1, blank=True, default="", choices=[("s","S"),("m","M"),("l","L")])
    standard_max_products = models.PositiveIntegerField(null=True, blank=True)
    starts_at = models.DateTimeField(default=timezone.now)
    ends_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        indexes = [models.Index(fields=["user","starts_at","ends_at"])]

class SubscriptionPayment(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="saas_payments")
    provider = models.CharField(max_length=24, default="tochka")
    plan = models.CharField(max_length=16, choices=[("standard", "Standard"), ("smart", "Smart")], default="standard")
    standard_tier = models.CharField(max_length=1, blank=True, default="", choices=[("s","S"),("m","M"),("l","L")])
    standard_max_products = models.PositiveIntegerField(null=True, blank=True)
    operation_id = models.CharField(max_length=128, blank=True)
    amount_kopeks = models.PositiveIntegerField()
    currency = models.CharField(max_length=3, default="RUB")
    status = models.CharField(max_length=16, default="pending", choices=[
        ("pending","Pending"),("paid","Paid"),("failed","Failed"),("refunded","Refunded")])
    period_months = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)
    paid_at = models.DateTimeField(null=True, blank=True)
    last_reconciled_at = models.DateTimeField(null=True, blank=True)
    payment_url = models.URLField(max_length=2048, blank=True)
    link_expires_at = models.DateTimeField(null=True, blank=True)
    @property
    def tariff_label(self):
        return f"Standard {self.standard_tier.upper()}" if self.plan == "standard" and self.standard_tier else self.get_plan_display()

    @property
    def amount_rubles(self):
        return Decimal(self.amount_kopeks) / Decimal(100)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["provider","operation_id"], condition=~models.Q(operation_id=""), name="unique_provider_operation")]


class PaymentRefundAttempt(models.Model):
    """One durable full-refund request per bank payment; never resend on uncertainty.

    Tochka has no client-supplied refund idempotency key for this endpoint.
    The unique payment relation is the server-side duplicate/refund barrier.
    """
    payment = models.OneToOneField(
        SubscriptionPayment, on_delete=models.PROTECT, related_name="refund_attempt",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="requested_nosale_refunds",
    )
    bank_operation_id = models.CharField(max_length=128)
    amount_kopeks = models.PositiveIntegerField()
    status = models.CharField(max_length=16, default="sending", choices=[
        ("sending", "Запрос зафиксирован"),
        ("submitted", "Банк принял запрос"),
        ("confirmed", "Возврат подтверждён"),
        ("uncertain", "Требуется проверка банка"),
        ("rejected", "Банк отклонил запрос"),
    ])
    bank_status = models.CharField(max_length=32, blank=True)
    bank_refund_order_id = models.CharField(max_length=128, blank=True)
    failure_code = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Запрос возврата Точки"
        verbose_name_plural = "Журнал запросов возврата Точки"


class OwnerAISettings(models.Model):
    """Singleton NoSale AI control plane (non-secret configuration only).

    Service credentials belong in the environment/AI Platform, never in this
    table or an editable Django Admin form. Unused until R2/R4 AI integration.
    """
    id = models.PositiveSmallIntegerField(primary_key=True, editable=False)
    ai_enabled = models.BooleanField(default=False, help_text="Выключает AI, но не контроль скидок.")
    web_assistant_enabled = models.BooleanField(
        default=False, help_text="Устаревший ручной чат выключен; AI работает только для плановых сводок."
    )
    web_messages_per_day = models.PositiveSmallIntegerField(
        default=80, validators=[MinValueValidator(1), MaxValueValidator(1000)],
        help_text="Общий лимит сообщений Standard и Smart за 24 часа (1–1000). Ограничение 8/мин остаётся обязательным.",
    )
    gateway_model_id = models.CharField(max_length=120, blank=True, help_text="Точный опубликованный идентификатор модели в AI Platform.")
    prompt_version = models.CharField(max_length=32, default="v1")
    system_instructions = models.TextField(blank=True, help_text="Дополнительные инструкции ассистенту. Запрещено давать право записи в WB.")
    standard_questions_per_day = models.PositiveSmallIntegerField(default=1)
    smart_questions_per_day = models.PositiveSmallIntegerField(default=2)
    smart_briefs_per_day = models.PositiveSmallIntegerField(default=2)
    smart_morning_hour = models.PositiveSmallIntegerField(default=8, validators=[MaxValueValidator(23)], help_text="Утренняя сводка по местному времени пользователя.")
    smart_evening_hour = models.PositiveSmallIntegerField(default=20, validators=[MaxValueValidator(23)], help_text="Вечерняя сводка по местному времени пользователя.")
    smart_reserve_kopeks = models.PositiveIntegerField(default=100, validators=[MinValueValidator(1)], help_text="Резерв на один DeepSeek-ответ в копейках; не фактическая стоимость модели.")
    ai_platform_cost_cap_confirmed = models.BooleanField(default=False, help_text="Реальный отдельный лимит расходов подтверждён в AI Platform.")
    max_output_tokens = models.PositiveSmallIntegerField(default=500)
    timeout_seconds = models.PositiveSmallIntegerField(default=20)
    monthly_budget_kopeks = models.PositiveIntegerField(default=0, help_text="0 = AI вызовы запрещены даже при включённом переключателе.")
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def __str__(self):
        return "NoSale — AI и лимиты"

    @property
    def ready_for_gateway(self):
        return bool(self.ai_enabled and self.gateway_model_id.strip() and self.monthly_budget_kopeks > 0)

    class Meta:
        verbose_name = "Настройки AI владельца"
        verbose_name_plural = "Настройки AI владельца"


class OwnerTariffOffer(models.Model):
    """Two editable commercial offers, not a second subscription/access ledger."""
    PLAN_CHOICES = [("standard", "Standard"), ("smart", "Smart")]
    slug = models.CharField(max_length=16, primary_key=True, choices=PLAN_CHOICES)
    name = models.CharField(max_length=50)
    price_kopeks = models.PositiveIntegerField(validators=[MinValueValidator(100), MaxValueValidator(10_000_000)], help_text="Цена за месяц в копейках. Редактируется в админке в рублях.")
    enabled = models.BooleanField(default=False, help_text="При выключении новые покупки этого тарифа запрещены.")
    # None retains pre-constructor rights for historical plans. [] explicitly
    # removes all capabilities, including from existing paid/trial grants.
    features = models.JSONField(
        null=True, blank=True, default=None,
        help_text="Возможности действующих подписчиков тарифа. Не управляет оплатой или правами владельца.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name or self.get_slug_display()

    class Meta:
        verbose_name = "Тариф для продажи"
        verbose_name_plural = "Тарифы для продажи"
        ordering = ["slug"]


class OwnerAIGatewayConnection(models.Model):
    """Private per-product AI Platform connection, as in MiniBook gateway settings.

    The key is Fernet-encrypted with the SaaS secret; admin form never displays it.
    Project-specific upstream keys stay exclusively in AI Platform.
    """
    id = models.PositiveSmallIntegerField(primary_key=True, editable=False)
    base_url = models.URLField(default="https://platform.svdev.pro/v1", max_length=255)
    catalog_mode = models.CharField(
        max_length=12, choices=[("curated", "Curated"), ("scoped", "Chat only"), ("full", "Full")],
        default="scoped",
    )
    encrypted_service_token = models.TextField(blank=True, editable=False)
    catalog_models = models.JSONField(default=list, blank=True, editable=False)
    catalog_tool_models = models.JSONField(default=list, blank=True, editable=False)
    last_checked_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_check_ok = models.BooleanField(null=True, blank=True, editable=False)
    last_check_message = models.CharField(max_length=220, blank=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def __str__(self):
        return "AI Platform — подключение NoSale"

    @property
    def configured(self):
        return bool(self.encrypted_service_token)

    class Meta:
        verbose_name = "Подключение AI Platform"
        verbose_name_plural = "Подключение AI Platform"


class OwnerMCPAdapter(models.Model):
    """Owner-operated registry of reviewed in-process MCP marketplace adapters.

    Only known first-party adapter drivers exist. Enabling a row never installs
    code, adds a new URL, accepts credentials, or enables marketplace writes.
    """
    KNOWN = {
        "wb": ("Wildberries", "read_only_cached"),
        "ozon": ("Ozon", "status_only_unimplemented"),
    }
    slug = models.CharField(
        max_length=16, primary_key=True, editable=False,
        choices=[("wb", "Wildberries"), ("ozon", "Ozon")],
    )
    enabled = models.BooleanField(
        default=True, verbose_name="Разрешён владельцем",
        help_text=(
            "Отключение запрещает вызовы всех MCP-инструментов этой площадки. "
            "Защита WB через прямой API и другие площадки продолжают работать."
        ),
    )
    implementation = models.CharField(
        max_length=32, editable=False, choices=[
            ("read_only_cached", "Встроен: чтение сохранённых данных"),
            ("status_only_unimplemented", "Только статус: API не подключён"),
        ],
    )
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if self.slug not in self.KNOWN:
            raise ValueError("Unsupported MCP marketplace adapter")
        # The implementation type is a compiled safety boundary, not a flag.
        self.implementation = self.KNOWN[self.slug][1]
        super().save(*args, **kwargs)

    @classmethod
    def permits(cls, slug):
        if slug not in cls.KNOWN:
            return False
        return cls.objects.filter(slug=slug, enabled=True).exists()

    def __str__(self):
        return self.KNOWN.get(self.slug, (self.slug, ""))[0]

    class Meta:
        verbose_name = "Адаптер MCP маркетплейса"
        verbose_name_plural = "Адаптеры MCP маркетплейсов"


class OwnerMCPSettings(models.Model):
    """Singleton owner-operated policy for installed read-only MCP tools.

    Endpoint host, credential handling and write bans remain non-configurable
    security invariants, but operational toggles and query sizes live in DB.
    """
    id = models.PositiveSmallIntegerField(primary_key=True, editable=False)
    enabled = models.BooleanField(
        default=True,
        help_text="Общий переключатель внутренних MCP-инструментов. Выключение не останавливает прямую защиту скидок WB.",
    )
    wb_enabled = models.BooleanField(default=True, help_text="Разрешить чтение сохранённых данных WB через MCP.")
    wb_overview_enabled = models.BooleanField(default=True, verbose_name="WB: сводка магазина")
    wb_products_enabled = models.BooleanField(default=True, verbose_name="WB: товары и скидки")
    wb_events_enabled = models.BooleanField(default=True, verbose_name="WB: события")
    wb_promotions_enabled = models.BooleanField(default=True, verbose_name="WB: акции")
    wb_analytics_enabled = models.BooleanField(default=False, verbose_name="WB: сохранённая аналитика Smart")
    ozon_status_enabled = models.BooleanField(
        default=True, verbose_name="Ozon: только состояние адаптера",
        help_text="Пока API Ozon не подключён, инструмент сообщает только статус not_implemented.",
    )
    max_products = models.PositiveSmallIntegerField(
        default=20, validators=[MinValueValidator(1), MaxValueValidator(20)],
        help_text="Максимум товаров, которые Smart может запросить за один MCP-вызов (1–20).",
    )
    max_events = models.PositiveSmallIntegerField(
        default=20, validators=[MinValueValidator(1), MaxValueValidator(20)],
        help_text="Максимум событий в одном MCP-вызове (1–20).",
    )
    max_promotions = models.PositiveSmallIntegerField(
        default=15, validators=[MinValueValidator(1), MaxValueValidator(15)],
        help_text="Максимум акций в одном MCP-вызове (1–15).",
    )
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def __str__(self):
        return "NoSale — MCP и маркетплейсы"

    @classmethod
    def runtime(cls):
        # Fail closed if the singleton was deleted or the migration not applied.
        return cls.objects.filter(pk=1).first()

    def allows(self, name):
        names = {
            "wb_overview": "wb_overview_enabled",
            "wb_products": "wb_products_enabled",
            "wb_events": "wb_events_enabled",
            "wb_promotions": "wb_promotions_enabled",
            "wb_analytics": "wb_analytics_enabled",
            "ozon_adapter_status": "ozon_status_enabled",
        }
        if name not in names or not self.enabled:
            return False
        if name=="wb_analytics" and not getattr(settings,"NOSALE_SMART_ANALYTICS_READY",False):
            return False
        marketplace = "wb" if name.startswith("wb_") else "ozon"
        if name.startswith("wb_") and not self.wb_enabled:
            return False
        # A fresh PostgreSQL read gates every client and server tool call.
        # Missing adapters fail closed; seller-provided data cannot register one.
        return bool(getattr(self, names[name])) and OwnerMCPAdapter.permits(marketplace)

    class Meta:
        verbose_name = "Инструменты MCP владельца"
        verbose_name_plural = "Инструменты MCP владельца"


class OwnerOperationsSettings(models.Model):
    """Live, owner-controlled background-work policy in PostgreSQL.

    Technical network, provider-scope and seller permissions remain separate
    hard safety invariants. Missing singleton fails closed for network work.
    """
    id = models.PositiveSmallIntegerField(primary_key=True, editable=False)
    guard_checks_enabled = models.BooleanField(
        default=True,
        verbose_name="Новые фоновые проверки WB",
        help_text="Опасно отключать: остановятся новые циклы контроля цен/скидок всех продавцов. Уже начатый запрос может завершиться.",
    )
    ozon_writes_enabled = models.BooleanField(
        default=False, verbose_name="Разрешить автоматическую защиту Ozon",
        help_text="Допуск к записи Ozon. Требуются проверенные права API, активный тариф и явное включение защиты или применение правила продавцом. Не включает защиту за продавца.",
    )
    instant_events_enabled = models.BooleanField(
        default=True, verbose_name="Мгновенные события в Push",
        help_text="Если отключено, события остаются в журнале, но новые push-доставки для них не создаются.",
    )
    daily_digests_enabled = models.BooleanField(
        default=True, verbose_name="Ежедневные сводки Push",
        help_text="Отключает создание новых ежедневных сводок. Не стирает уже созданные.",
    )
    push_delivery_enabled = models.BooleanField(
        default=True, verbose_name="Отправка Web Push",
        help_text="При паузе ожидающие доставки сохраняются для дальнейшей отправки.",
    )
    guard_poll_seconds = models.PositiveSmallIntegerField(
        default=10, validators=[MinValueValidator(5), MaxValueValidator(60)],
        verbose_name="Интервал опроса Guard, секунд (5–60)",
    )
    wb_card_refresh_minutes = models.PositiveIntegerField(
        default=0, validators=[MaxValueValidator(10080)],
        verbose_name="Интервал обновления карточек WB, минут",
        help_text="0 — прежнее обновление в каждом цикле. Положительное значение — независимая периодичность метаданных после проверки цен.",
    )
    notifications_poll_seconds = models.PositiveSmallIntegerField(
        default=30, validators=[MinValueValidator(15), MaxValueValidator(300)],
        verbose_name="Интервал опроса Push, секунд (15–300)",
    )
    push_batch_size = models.PositiveSmallIntegerField(
        default=20, validators=[MinValueValidator(1), MaxValueValidator(20)],
        verbose_name="Максимум Push за цикл (1–20)",
    )
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def runtime(cls):
        return cls.objects.filter(pk=1).first()

    def __str__(self):
        return "NoSale — фоновые процессы и уведомления"

    class Meta:
        verbose_name = "Фоновые процессы SaaS"
        verbose_name_plural = "Фоновые процессы SaaS"


class MarketplacePriceRevision(models.Model):
    """Immutable imported price data; activation is stored separately."""
    marketplace = models.CharField(max_length=16, default="wb")
    effective_date = models.DateField()
    source_sha256 = models.CharField(max_length=64, unique=True)
    rules = models.JSONField(editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.marketplace.upper()} {self.effective_date} ({self.source_sha256[:12]})"

    class Meta:
        ordering = ["-effective_date", "-pk"]


class MarketplacePriceSelection(models.Model):
    """The owner chooses a verified full catalogue. Missing selection = unknown."""
    marketplace = models.CharField(max_length=16, primary_key=True)
    revision = models.ForeignKey(MarketplacePriceRevision, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.marketplace.upper()} — {self.revision.effective_date}"


class MarketplaceAPIAttempt(models.Model):
    """Minimal HTTP receipt. Internal actor IDs are not foreign keys, so
    independent accounting never locks a seller's business transaction."""
    request_id = models.UUIDField()
    started_at = models.DateTimeField(db_index=True)
    finished_at = models.DateTimeField(null=True)
    marketplace = models.CharField(max_length=16)
    method = models.CharField(max_length=8)
    endpoint = models.CharField(max_length=180)
    customer_id = models.PositiveBigIntegerField(null=True)
    store_id = models.PositiveBigIntegerField(null=True)
    # Pseudonymous verified store identity; independent of local connection IDs.
    provider_store_key = models.CharField(max_length=64, blank=True, default="", editable=False)
    classification = models.CharField(max_length=8, default="unknown")
    revision_id = models.PositiveBigIntegerField(null=True)
    package = models.CharField(max_length=100, blank=True)
    package_size = models.PositiveIntegerField(null=True)
    package_price_kopecks = models.PositiveIntegerField(null=True)
    units = models.PositiveBigIntegerField(null=True)
    # Preflight maximum billable entities, not an invoice or a hard-budget debit.
    estimated_max_units = models.PositiveBigIntegerField(null=True, editable=False)
    signed = models.BooleanField(default=False)
    # Only allowlisted numeric WB response quota headers, never raw headers.
    wb_rate_headers = models.JSONField(default=dict, null=True, blank=True, editable=False)
    status = models.PositiveSmallIntegerField(null=True)
    outcome = models.CharField(max_length=24, default="pending")
    latency_ms = models.PositiveIntegerField(null=True)
    budget_exposure_kopecks = models.PositiveBigIntegerField(null=True)

    class Meta:
        indexes = [
            models.Index(fields=["marketplace", "started_at"], name="api_attempt_market_time"),
            models.Index(fields=["marketplace", "provider_store_key", "started_at"], name="api_attempt_store_time"),
        ]


class WBOpeningExposure(models.Model):
    """Conservative local opening amount, never an actual provider charge.

    Separate from immutable transport evidence; retained with its receipt.
    Only finalized, attributable and bounded legacy receipts may be covered.
    """
    receipt = models.OneToOneField(MarketplaceAPIAttempt, primary_key=True,
        on_delete=models.CASCADE, related_name="opening_exposure")
    amount_kopecks = models.PositiveBigIntegerField()
    evidence_sha256 = models.CharField(max_length=64, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)


class OwnerWBServiceSecret(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, editable=False)
    encrypted_secret = models.TextField(blank=True, editable=False)
    enabled = models.BooleanField(default=False)
    service_asid = models.CharField(max_length=64, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return "Сервисный секрет WB"


class WBRateWindow(models.Model):
    """Durable request window with an unresolved provider response fence."""
    key = models.CharField(max_length=64, primary_key=True, editable=False)
    next_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)
    pending_request = models.UUIDField(null=True, editable=False, db_index=True)
    pending_since = models.DateTimeField(null=True, editable=False)
    pending_customer_id = models.PositiveBigIntegerField(null=True, editable=False)
    pending_store_id = models.PositiveBigIntegerField(null=True, editable=False)

    class Meta:
        indexes = [models.Index(fields=["next_at"], name="wb_rate_window_next")]


class OwnerTariffLimitRevision(models.Model):
    """Immutable owner-approved policy draft, attached to the existing offer."""
    offer = models.ForeignKey(OwnerTariffOffer, on_delete=models.PROTECT, related_name="limit_revisions")
    max_stores = models.PositiveIntegerField(null=True)
    max_products = models.PositiveIntegerField(null=True)
    min_price_minutes = models.PositiveIntegerField(null=True)
    min_promotion_minutes = models.PositiveIntegerField(null=True)
    monthly_api_kopecks = models.PositiveBigIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.offer_id}: версия лимитов {self.pk}"


class OwnerTariffLimitSelection(models.Model):
    offer = models.OneToOneField(OwnerTariffOffer, on_delete=models.PROTECT, primary_key=True)
    revision = models.ForeignKey(OwnerTariffLimitRevision, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)


class OwnerAPIBudgetPolicy(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, editable=False)
    enabled = models.BooleanField(default=False)
    emergency_stop = models.BooleanField(default=False)
    service_kopecks = models.PositiveBigIntegerField(null=True)
    customer_kopecks = models.PositiveBigIntegerField(null=True)
    store_kopecks = models.PositiveBigIntegerField(null=True)
    warning_percent = models.PositiveSmallIntegerField(default=80)
    protection_reserve_percent = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(100)])
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return "Бюджет запросов WB"



class WBWriteJournal(models.Model):
    """One unresolved price-write intent per verified provider store identity.

    Operational state, separate from metering. No credentials or raw payloads.
    Retained until a definite rejection, durable local upload, or owner review.
    """
    key = models.CharField(max_length=64, primary_key=True, editable=False)
    operation = models.UUIDField(unique=True, editable=False)
    customer_id = models.PositiveBigIntegerField()
    store_id = models.PositiveBigIntegerField()
    changes = models.JSONField(default=list)
    upload_id = models.PositiveBigIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"WB: операция {self.operation}"


class WBPackageReconciliation(models.Model):
    """Immutable owner-entered WB aggregate and contemporaneous local estimate.

    No raw report, credentials, seller identifiers or assumed provider balance.
    Identical submissions are idempotent; corrections are new observations.
    """
    fingerprint = models.CharField(max_length=64, unique=True, editable=False)
    package = models.CharField(max_length=100)
    start_date = models.DateField()
    end_date = models.DateField()
    provider_units = models.PositiveBigIntegerField(null=True)
    provider_charge_kopecks = models.PositiveBigIntegerField(null=True)
    local_summary = models.JSONField(default=dict, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"WB: {self.package}, {self.start_date} — {self.end_date}"


class StandardTierOffer(models.Model):
    """SKU bands share Standard features and the existing payment ledger."""
    tier = models.CharField(max_length=1, primary_key=True, choices=[("s","S"),("m","M"),("l","L")])
    max_products = models.PositiveIntegerField(validators=[MinValueValidator(1), MaxValueValidator(100000)])
    price_kopeks = models.PositiveIntegerField(null=True, blank=True,
        validators=[MinValueValidator(100), MaxValueValidator(10000000)],
        help_text="Для S цена берётся из действующего предложения Standard; здесь оставьте пусто.")
    published = models.BooleanField(default=False,
        help_text="S включает сетку Standard. M/L доступны только после отдельной публикации и при опубликованном S.")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return "Standard "+self.tier.upper()

    class Meta:
        ordering = ["tier"]
        verbose_name = "Размер тарифа Standard"
        verbose_name_plural = "Размеры тарифа Standard"

class PricingFormulaRevision(models.Model):
    """Immutable owner draft. Never used by checkout until separately accepted."""
    base_kopecks = models.PositiveIntegerField()
    plan_coefficients = models.JSONField()
    scale_bands = models.JSONField()
    expense_markup_bps = models.PositiveIntegerField()
    tolerance_percent = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    def clean(self):
        from .pricing_formula import validate_policy
        validate_policy(self)

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if not self._state.adding:
            raise ValidationError("Версия неизменяема. Создайте новую версию.")
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Формула №{self.pk} — черновик"

    class Meta:
        ordering = ["-pk"]
        verbose_name = "Версия формулы цены"
        verbose_name_plural = "Конфигуратор цены (черновики)"


class FormulaPaymentSnapshot(models.Model):
    """Immutable server quote attached before a formula invoice is sent to the bank.

    Existing fixed-price payments have no snapshot. This is not a publication
    switch and never changes an existing grant.
    """
    payment = models.OneToOneField(SubscriptionPayment, on_delete=models.CASCADE,
                                  related_name="formula_snapshot")
    policy = models.ForeignKey(PricingFormulaRevision, on_delete=models.PROTECT)
    provider_revision = models.ForeignKey(MarketplacePriceRevision, on_delete=models.PROTECT)
    payload = models.JSONField(editable=False)
    fingerprint = models.CharField(max_length=64, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def clean(self):
        from .formula_checkout import validate_snapshot
        validate_snapshot(self)

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if not self._state.adding:
            raise ValidationError("Оплачиваемый расчёт неизменяем.")
        self.full_clean()
        super().save(*args, **kwargs)


class StandardFormulaSelection(models.Model):
    """Controlled release. An empty pilot list freezes new purchases."""
    pilot_user_ids = models.JSONField(default=list)
    public = models.BooleanField(default=False)
    approval_source = models.URLField(max_length=240, blank=True)
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    revision = models.ForeignKey(PricingFormulaRevision, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(id=1),
                                               name="standard_formula_singleton")]


class FormulaCheckoutConfirmation(models.Model):
    """One signed seller action binds permanently to one formula invoice.

    Several confirmations can resume the same outstanding invoice; replaying
    any of them must not initiate another paid period.
    """
    id = models.UUIDField(primary_key=True, editable=False)
    payment = models.ForeignKey(SubscriptionPayment, on_delete=models.CASCADE,
                                related_name="formula_confirmations")
    created_at = models.DateTimeField(auto_now_add=True)


class StandardReleaseReceipt(models.Model):
    """Append-only owner attestation, never an upstream verification or GO."""
    criterion = models.CharField(max_length=32)
    verdict = models.CharField(max_length=12, choices=[
        ("accepted", "Подтверждено владельцем"), ("withdrawn", "Отозвано"),
    ])
    observed_on = models.DateField()
    source = models.URLField(max_length=240)
    scope = models.JSONField(default=dict, editable=False)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-pk"]
        verbose_name = "Доказательство приёмки Standard"
        verbose_name_plural = "Доказательства приёмки Standard"

    def clean(self):
        from .release_receipts import validate_receipt
        validate_receipt(self)

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        from .release_receipts import current_scope
        if not self._state.adding:
            raise ValidationError("Доказательство неизменяемо. Добавьте новую запись.")
        if not self.recorded_by_id or not self.recorded_by.is_active or not self.recorded_by.is_superuser:
            raise ValidationError("Запись доступна только владельцу.")
        self.scope = current_scope(self.criterion)
        self.full_clean()
        super().save(*args, **kwargs)
