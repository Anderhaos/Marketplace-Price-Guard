from decimal import Decimal, ROUND_CEILING
from uuid import uuid4
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


class GuardAccount(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="seller_stores")
    name = models.CharField(max_length=90, default="Магазин WB")
    marketplace = models.CharField(max_length=16, default="wb", choices=[("wb", "Wildberries"), ("ozon", "Ozon")])
    token_ciphertext = models.TextField(blank=True)
    # Stable provider identity, not a credential. Never expose in seller UI.
    external_store_identity = models.CharField(max_length=64, null=True, blank=True, editable=False)
    token_hint = models.CharField(max_length=32, blank=True)
    ozon_write_capable = models.BooleanField(default=False)
    enabled = models.BooleanField(default=False)
    check_requested = models.BooleanField(default=False)
    apply_all_requested = models.BooleanField(default=False)
    apply_requested_ids = models.JSONField(default=list)
    # A basic WB token permits one price API request per 15 minutes. Store
    # reductions from a verified read so upload occurs in a separate cycle.
    basic_staged_changes = models.JSONField(default=list)
    basic_staged_rules_version = models.PositiveIntegerField(default=0)
    default_allowed_discount = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(99)])
    interval_minutes = models.PositiveIntegerField(default=10, validators=[MinValueValidator(5), MaxValueValidator(1440)])
    max_fixes = models.PositiveIntegerField(default=20, validators=[MinValueValidator(1), MaxValueValidator(1000)])
    next_check_at = models.DateTimeField(default=timezone.now)
    lock_until = models.DateTimeField(null=True, blank=True)
    last_check_at = models.DateTimeField(null=True, blank=True)
    initial_sync_completed_at = models.DateTimeField(null=True, blank=True)
    catalog_required_products = models.PositiveIntegerField(null=True, blank=True, editable=False)
    catalog_required_at = models.DateTimeField(null=True, blank=True, editable=False)
    # Keep an established cabinet navigable during read-only key refresh.
    wb_reconnecting = models.BooleanField(default=False, editable=False)
    wb_cards_refreshed_at = models.DateTimeField(null=True, blank=True, editable=False)
    wb_cards_retry_at = models.DateTimeField(null=True, blank=True, editable=False)
    wb_priority_retry_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_error = models.TextField(blank=True)
    rules_version = models.PositiveIntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=["user", "marketplace"])]
        constraints = [models.UniqueConstraint(fields=["marketplace", "external_store_identity"],
                                               name="one_connection_per_market_store")]

    def __str__(self):
        return f"{self.name} ({self.get_marketplace_display()})"


class Product(models.Model):
    account = models.ForeignKey(GuardAccount, on_delete=models.CASCADE, related_name="products")
    nm_id = models.PositiveBigIntegerField()
    vendor_code = models.CharField(max_length=255, blank=True)
    title = models.CharField(max_length=500, blank=True)
    photo_url = models.URLField(blank=True)
    price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    discounted_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, default="RUB")
    current_discount = models.PositiveSmallIntegerField(default=0)
    allowed_discount_override = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MaxValueValidator(99)])
    priority_interval_minutes = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(1440)])
    price_floor_rub = models.PositiveIntegerField(null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(2147483647)])
    wb_price_facts = models.JSONField(null=True, blank=True, editable=False)
    checked_at = models.DateTimeField(default=timezone.now)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account", "nm_id"], name="one_product_per_account")]
        ordering = ["vendor_code", "nm_id"]

    @property
    def allowed_discount(self):
        if self.allowed_discount_override is not None:
            return self.allowed_discount_override
        return self.account.default_allowed_discount

    @property
    def effective_discount(self):
        from .wb_price_floor import effective_ceiling
        return effective_ceiling(self.allowed_discount, self.price_floor_rub, self.wb_price_facts)

    @property
    def floor_state(self):
        from .wb_price_floor import floor_state
        return floor_state(self.price_floor_rub, self.wb_price_facts)

    @property
    def floor_breached(self):
        return self.floor_state in ("below", "base_below")

    @property
    def wb_base_range(self):
        from .wb_price_floor import base_range
        return base_range(self.wb_price_facts)

    @property
    def wb_discounted_range(self):
        from .wb_price_floor import discounted_range
        return discounted_range(self.wb_price_facts)

    @property
    def wb_club_range(self):
        from .wb_price_floor import club_range
        return club_range(self.wb_price_facts)


class Upload(models.Model):
    account = models.ForeignKey(GuardAccount, on_delete=models.CASCADE, related_name="uploads")
    upload_id = models.PositiveBigIntegerField()
    status = models.CharField(max_length=16, default="pending")
    wb_status_source = models.CharField(max_length=8, default="history", editable=False)
    manual_price_edit = models.BooleanField(default=False, null=True, editable=False)
    product_ids = models.JSONField(default=list)
    corrected_count = models.PositiveIntegerField(default=0)
    change_details = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    checked_at = models.DateTimeField(null=True, blank=True)
    details = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account", "upload_id"], name="one_upload_per_account")]


class GuardEvent(models.Model):
    account = models.ForeignKey(GuardAccount, on_delete=models.CASCADE, related_name="events")
    created_at = models.DateTimeField(default=timezone.now)
    kind = models.CharField(max_length=32)
    nm_id = models.PositiveBigIntegerField(null=True, blank=True)
    message = models.TextField()
    details = models.JSONField(default=dict, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class EmailPinChallenge(models.Model):
    """Single active, rate-limited email challenge per recipient and purpose."""
    PURPOSE_REGISTER = "register"
    PURPOSE_RECOVER = "recover"
    PURPOSE_OWNER = "owner"
    PURPOSE_CHOICES = [
        (PURPOSE_REGISTER, "Регистрация"),
        (PURPOSE_RECOVER, "Восстановление PIN"),
        (PURPOSE_OWNER, "Подтверждение входа владельца"),
    ]

    email = models.EmailField(max_length=254)
    purpose = models.CharField(max_length=16, choices=PURPOSE_CHOICES)
    code_hash = models.CharField(max_length=256, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    sent_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    verified_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["email", "purpose"], name="saas_email_challenge_one_active")]


class OwnerTrustedDevice(models.Model):
    """Revocable browser trust, issued only after owner email challenge."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="nosale_trusted_devices")
    token_digest = models.CharField(max_length=64, unique=True)
    user_agent_digest = models.CharField(max_length=64)
    label = models.CharField(max_length=80)
    created_at = models.DateTimeField(default=timezone.now)
    last_used_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at"]


class EmailPinLoginThrottle(models.Model):
    """Persisted across Gunicorn workers; limits guesses against six-digit PINs."""
    email = models.EmailField(max_length=254, unique=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    lock_count = models.PositiveSmallIntegerField(default=0)
    first_failed_at = models.DateTimeField(null=True, blank=True)
    locked_until = models.DateTimeField(null=True, blank=True)


class AssistantMessage(models.Model):
    """Bounded, tenant-scoped web assistant history; no secrets or raw WB payloads."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="nosale_assistant_messages")
    account = models.ForeignKey(GuardAccount, on_delete=models.CASCADE, related_name="assistant_messages")
    ai_request = models.OneToOneField("AssistantAIRequest", null=True, blank=True, on_delete=models.SET_NULL, related_name="chat_message")
    question = models.CharField(max_length=400)
    answer = models.TextField(max_length=2000)
    mode = models.CharField(max_length=8, choices=[("basic", "Базовый"), ("smart", "AI Smart")], default="basic")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["user", "account", "created_at"], name="guard_assis_user_id_593b14_idx")]

    def __str__(self):
        return f"Помощник: магазин {self.account_id}, {self.created_at:%Y-%m-%d}"


class AssistantAIRequest(models.Model):
    """Atomic server-side reservation for paid AI questions. Never stores prompts."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="nosale_ai_requests")
    account = models.ForeignKey(GuardAccount, on_delete=models.CASCADE, related_name="ai_requests")
    created_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=12, default="reserved", choices=[
        ("reserved", "Reserved"), ("success", "Success"), ("failed", "Failed"),
    ])
    model_id = models.CharField(max_length=120)
    source = models.CharField(max_length=12, default="manual", choices=[("manual", "Legacy manual"), ("scheduled", "Scheduled brief"), ("chat", "Smart chat"), ("voice", "Smart voice")])
    request_id = models.UUIDField(null=True, blank=True, editable=False)
    reserved_kopeks = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=["user", "created_at"], name="guard_ai_req_user_time_idx")]
        constraints = [models.UniqueConstraint(fields=["account", "request_id"], name="unique_smart_chat_request")]

    def __str__(self):
        return f"Smart AI request {self.pk} ({self.status})"


class PromotionSnapshot(models.Model):
    """Last read-only campaign audit for one seller-owned WB store.

    JSON stores only curated campaign/product facts, never WB API credentials.
    """
    account = models.OneToOneField(
        GuardAccount, on_delete=models.CASCADE, related_name="promotion_snapshot",
    )
    promotions = models.JSONField(default=list)
    refresh_requested = models.BooleanField(default=False)
    scan_state = models.JSONField(default=dict,editable=False)
    completed_at = models.DateTimeField(null=True,blank=True)
    partial = models.BooleanField(default=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    next_refresh_at = models.DateTimeField(null=True, blank=True)
    locked_until = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=220, blank=True)

    def __str__(self):
        return f"Акции WB: магазин {self.account_id}"


class FinanceSnapshot(models.Model):
    """Opt-in WB Finance credentials and minimal report evidence per owned store.

    Financial permissions are deliberately separate from price/discount tokens.
    Never store raw Finance rows, buyer information, seller names, or API tokens
    in report metadata. A report total is NOT proof of a promotion's funding.
    """
    account = models.OneToOneField(
        GuardAccount, on_delete=models.CASCADE, related_name="finance_snapshot",
    )
    encrypted_finance_token = models.TextField(blank=True)
    token_hint = models.CharField(max_length=32, blank=True)
    consented_at = models.DateTimeField(null=True, blank=True)
    reports = models.JSONField(default=list)
    partial = models.BooleanField(default=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    detail_report_id = models.PositiveBigIntegerField(null=True, blank=True)
    mode = models.CharField(max_length=16, default="service")
    period_identity = models.CharField(max_length=64, blank=True, editable=False)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    detail_rows = models.JSONField(default=list)
    detail_fetched_at = models.DateTimeField(null=True, blank=True)
    detail_partial = models.BooleanField(default=True)
    next_refresh_at = models.DateTimeField(null=True, blank=True)
    locked_until = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=220, blank=True)

    def __str__(self):
        return f"WB Finance: магазин {self.account_id}"


class FinanceRateGate(models.Model):
    """Per NoSale user cooldown that survives token rotation and revocation.

    The official WB limit is per *actual seller account*. Until verified seller
    ID mapping exists, this additionally limits all this user's WB stores.
    """
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="finance_rate_gate",
    )
    next_allowed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"WB Finance rate gate user {self.user_id}"


class OzonProduct(models.Model):
    """Seller-owned Ozon prices; deliberately separate from WB discount controls.

    marketing_price stores the seller-side promotional price (not the buyer checkout price).
    A seller's protected_floor is a monitoring threshold, never an API write.
    """
    account = models.ForeignKey(
        GuardAccount, on_delete=models.CASCADE, related_name="ozon_products",
    )
    product_id = models.PositiveBigIntegerField()
    offer_id = models.CharField(max_length=255, blank=True)
    title = models.CharField(max_length=500, blank=True)
    photo_url = models.URLField(blank=True)
    seller_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    marketing_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    min_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    old_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    protected_floor = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    reference_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    reference_currency = models.CharField(max_length=3, blank=True)
    guard_checked_at = models.DateTimeField(null=True, blank=True)
    guard_verified_until = models.DateTimeField(null=True, blank=True)
    # Ownership evidence only after a successful import and exact API readback.
    managed_min_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    managed_min_baseline = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    managed_min_currency = models.CharField(max_length=3, blank=True)
    guard_issue = models.CharField(max_length=240, blank=True)
    allowed_discount_override = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MaxValueValidator(99)])
    currency = models.CharField(max_length=3, default="RUB")
    active = models.BooleanField(default=True)
    checked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["account", "product_id"], name="one_ozon_product_per_account"),
        ]
        indexes = [models.Index(fields=["account", "active"])]

    @property
    def below_floor(self):
        return (
            self.protected_floor is not None
            and self.marketing_price is not None
            and self.marketing_price < self.protected_floor
        )

    @property
    def nm_id(self):
        return self.product_id

    @property
    def vendor_code(self):
        return self.offer_id

    @property
    def allowed_discount(self):
        return self.allowed_discount_override if self.allowed_discount_override is not None else self.account.default_allowed_discount

    @property
    def reference_valid(self):
        return self.reference_price is not None and self.reference_price > 0 and self.reference_currency == self.currency

    @property
    def price(self):
        return self.reference_price if self.reference_valid else self.seller_price

    @property
    def discounted_price(self):
        return self.marketing_price

    @property
    def current_discount(self):
        if self.price is None or self.price <= 0 or self.marketing_price is None or self.marketing_price <= 0:
            return None
        return max(Decimal(0), (1 - self.marketing_price / self.price) * 100).quantize(Decimal("0.01"), rounding=ROUND_CEILING)

    @property
    def effective_floor(self):
        floors = []
        if self.reference_valid:
            floors.append((self.reference_price * (100 - self.allowed_discount) / 100).quantize(
                Decimal("0.01"), rounding=ROUND_CEILING))
        if self.protected_floor is not None:
            floors.append(self.protected_floor)
        return max(floors) if floors else None

    def owns_minimum(self, minimum, currency):
        return bool(self.managed_min_price is not None
                    and self.managed_min_baseline is not None
                    and 0 <= self.managed_min_baseline < self.managed_min_price
                    and minimum == self.managed_min_price
                    and currency == self.managed_min_currency)

    @property
    def external_minimum_above_limit(self):
        floor = self.effective_floor
        return bool(floor is not None and self.min_price is not None
                    and self.min_price > floor
                    and not self.owns_minimum(self.min_price, self.currency))

    @property
    def over_limit(self):
        floor = self.effective_floor
        return floor is not None and self.marketing_price is not None and 0 < self.marketing_price < floor


class FeedbackRateGate(models.Model):
    """Bounded feedback delivery per authenticated user, across web workers."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                primary_key=True, related_name="nosale_feedback_gate")
    window_started_at = models.DateTimeField(default=timezone.now)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)


class LegalAcceptance(models.Model):
    """Explicit, versioned signup acceptance; no retrospective fabrication."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="nosale_legal_acceptances")
    kind = models.CharField(max_length=16, choices=[("offer","Оферта"),("personal_data","Персональные данные")])
    edition = models.CharField(max_length=32)
    accepted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user","kind","edition"], name="one_legal_acceptance_per_edition")]


class WBInventoryScan(models.Model):
    """Bounded, resumable read snapshot; never a source of write authorization."""
    account = models.OneToOneField(GuardAccount, on_delete=models.CASCADE, related_name="wb_inventory_scan")
    generation = models.UUIDField(unique=True, editable=False)
    rules_version = models.PositiveIntegerField()
    started_at = models.DateTimeField()
    updated_at = models.DateTimeField(db_index=True)
    next_offset = models.PositiveIntegerField(default=0)
    complete = models.BooleanField(default=False)
    manual_repeat = models.BooleanField(default=False)


class WBInventoryScanItem(models.Model):
    scan = models.ForeignKey(WBInventoryScan, on_delete=models.CASCADE, related_name="items")
    nm_id = models.PositiveBigIntegerField()
    observed_at = models.DateTimeField()
    # Only curated price fields, no provider raw response, credentials or URLs.
    vendor_code = models.CharField(max_length=255, blank=True)
    discount = models.PositiveSmallIntegerField()
    price = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    discounted_price = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    currency = models.CharField(max_length=3, default="RUB")
    wb_price_facts = models.JSONField(null=True, blank=True, editable=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["scan", "nm_id"], name="one_wb_scan_item_per_nm")]


class WBCardScan(models.Model):
    """Resumable content metadata; never authorizes a price write."""
    account = models.OneToOneField(GuardAccount,on_delete=models.CASCADE,related_name="wb_card_scan")
    generation = models.UUIDField(unique=True,editable=False)
    rules_version = models.PositiveIntegerField()
    started_at = models.DateTimeField()
    updated_at = models.DateTimeField(db_index=True)
    cursor = models.JSONField(default=dict)
    complete = models.BooleanField(default=False)
    count = models.PositiveIntegerField(default=0)


class WBCardScanItem(models.Model):
    scan = models.ForeignKey(WBCardScan,on_delete=models.CASCADE,related_name="items")
    nm_id = models.PositiveBigIntegerField()
    title = models.CharField(max_length=500,blank=True)
    photo_url = models.URLField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["scan","nm_id"],name="one_wb_card_scan_item_per_nm")]


WB_MANUAL_EDIT_RUNNABLE = ("queued", "ready", "sending", "submitted")
WB_MANUAL_EDIT_ACTIVE = (*WB_MANUAL_EDIT_RUNNABLE, "conflict")


class WBManualPriceEdit(models.Model):
    """Seller-confirmed immutable ordinary price/discount batch.

    No raw token or provider payload is stored. One active batch per store,
    and a durable send ID joins the existing write journal on recovery.
    """
    id = models.UUIDField(primary_key=True, editable=False)
    account = models.ForeignKey(GuardAccount, on_delete=models.CASCADE, related_name="manual_price_edits")
    # Durable provenance, not a nullable FK that disappears with the proposal.
    agent_origin = models.BooleanField(default=False, editable=False)
    state = models.CharField(max_length=16, default="queued")
    rows = models.JSONField(default=list)
    results = models.JSONField(default=list)
    conflicts = models.JSONField(null=True, blank=True, editable=False)
    verification = models.JSONField(null=True,blank=True,editable=False)
    rules_version = models.PositiveIntegerField()
    credential_digest = models.CharField(max_length=64, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField()
    observed_at = models.DateTimeField(null=True)
    send_id = models.UUIDField(null=True, unique=True, editable=False)
    upload_id = models.PositiveBigIntegerField(null=True)
    message = models.CharField(max_length=240, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account"],
            condition=models.Q(state__in=WB_MANUAL_EDIT_ACTIVE), name="one_active_wb_manual_edit")]


class WBQuarantineSnapshot(models.Model):
    """Seller-scoped observations; in-progress pages never replace a complete read."""
    account = models.OneToOneField(GuardAccount,on_delete=models.CASCADE,related_name="wb_quarantine")
    credential_digest = models.CharField(max_length=64,editable=False)
    rows = models.JSONField(default=list)
    staged_rows = models.JSONField(default=list)
    next_offset = models.PositiveIntegerField(default=0)
    requested_at = models.DateTimeField(null=True)
    attempted_at = models.DateTimeField(null=True)
    fetched_at = models.DateTimeField(null=True)
    next_request_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=220,blank=True)


class SmartActionConsent(models.Model):
    """Explicit, revocable seller opt-in; no migration enables existing grants."""
    account = models.OneToOneField(GuardAccount, on_delete=models.CASCADE, related_name="smart_action_consent")
    enabled = models.BooleanField(default=False)
    revision = models.UUIDField(editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class SmartActionProposal(models.Model):
    """Immutable original proposal; existing WB job is the execution journal."""
    id = models.UUIDField(primary_key=True, editable=False)
    account = models.ForeignKey(GuardAccount, on_delete=models.CASCADE, related_name="smart_action_proposals")
    request_id = models.UUIDField(editable=False)
    action = models.CharField(max_length=32)
    arguments = models.JSONField()
    rows = models.JSONField()
    preview_token = models.TextField(editable=False, blank=True)
    consent_revision = models.UUIDField(editable=False)
    policy_revision = models.DateTimeField(editable=False)
    observed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    approved_at = models.DateTimeField(null=True)
    cancelled_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account", "request_id"], name="one_smart_action_request_per_store")]


class OwnerMCPGrant(models.Model):
    """Separate, revocable owner-only bearer; raw credential never persisted."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    session = models.ForeignKey("sessions.Session", null=True, on_delete=models.SET_NULL)
    token_digest = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True)
    calls = models.PositiveIntegerField(default=0)
    allow_proposals = models.BooleanField(default=False)


class OwnerMCPAudit(models.Model):
    grant = models.ForeignKey(OwnerMCPGrant, on_delete=models.PROTECT)
    action = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    outcome = models.CharField(max_length=16, default="accepted")


class OwnerMCPProposal(models.Model):
    """Fixed notification-policy proposal; MCP cannot apply it."""
    id = models.UUIDField(primary_key=True, editable=False)
    grant = models.ForeignKey(OwnerMCPGrant, on_delete=models.PROTECT)
    request_id = models.UUIDField(editable=False)
    setting = models.CharField(max_length=32)
    before = models.BooleanField()
    after = models.BooleanField()
    policy_revision = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=12, default="pending")
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["grant", "request_id"], name="one_owner_mcp_request_per_grant"),
        ]


class ProductEconomics(models.Model):
    """Seller-entered scenario inputs, not verified WB financial facts."""
    product = models.OneToOneField(Product, on_delete=models.CASCADE, related_name="economics")
    cost_rub = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(1000000000)])
    commission_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)])
    logistics_rub = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(1000000000)])
    returns_rub = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(1000000000)])
    other_rub = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(1000000000)])
    target_margin_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)])
    revision = models.UUIDField(default=uuid4, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class SmartAdvertisingSnapshot(models.Model):
    """Seller-consented bounded advertising observations, not a trading account."""
    account = models.OneToOneField(GuardAccount,on_delete=models.CASCADE,related_name="smart_advertising")
    identity = models.CharField(max_length=64,editable=False)
    encrypted_token = models.TextField(editable=False)
    consented_at = models.DateTimeField()
    revision = models.UUIDField(default=uuid4,editable=False)
    campaigns = models.JSONField(default=list)
    cursor = models.CharField(max_length=2048,blank=True,editable=False)
    cursor_hashes = models.JSONField(default=list,editable=False)
    complete = models.BooleanField(default=False)
    fetched_at = models.DateTimeField(null=True,blank=True)
    stats = models.JSONField(default=dict)
    budget = models.JSONField(default=dict)
    locked_until = models.DateTimeField(null=True,blank=True)
    next_at = models.DateTimeField(null=True,blank=True)
    last_error = models.CharField(max_length=220,blank=True)


class SmartAdPauseReceipt(models.Model):
    """Durable single-send receipt; retain unresolved identity fence on deletion."""
    proposal = models.OneToOneField(SmartActionProposal,on_delete=models.SET_NULL,null=True,related_name="ad_pause")
    identity = models.CharField(max_length=64,editable=False)
    campaign = models.PositiveBigIntegerField()
    state = models.CharField(max_length=16,default="prepared")
    checked_at = models.DateTimeField(null=True)
    sent_at = models.DateTimeField(null=True)
    verified_at = models.DateTimeField(null=True)
    message = models.CharField(max_length=220,blank=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["identity","campaign"],
            condition=models.Q(state__in=("prepared","ready","sending","submitted","unknown")),
            name="one_unresolved_ad_pause")]


class SmartAnalyticsSnapshot(models.Model):
    """Bounded, identity-bound saved funnel and search observations."""
    account=models.OneToOneField(GuardAccount,on_delete=models.CASCADE,related_name="smart_analytics")
    identity=models.CharField(max_length=64,editable=False)
    encrypted_token=models.TextField(editable=False)
    consented_at=models.DateTimeField()
    revision=models.UUIDField(default=uuid4,editable=False)
    cohort=models.JSONField(default=list)
    rows=models.JSONField(default=list)
    period=models.JSONField(default=dict)
    offset=models.PositiveIntegerField(default=0)
    truncated=models.BooleanField(default=False)
    complete=models.BooleanField(default=False)
    fetched_at=models.DateTimeField(null=True)
    search=models.JSONField(default=dict)
    history=models.JSONField(default=dict)
    locked_until=models.DateTimeField(null=True)
    next_at=models.DateTimeField(null=True)
    last_error=models.CharField(max_length=220,blank=True)


class SmartFulfillmentSnapshot(models.Model):
    """Separate consent for stock/order observations and FBW supply reads."""
    account = models.ForeignKey(GuardAccount, on_delete=models.CASCADE, related_name="smart_fulfillment")
    kind = models.CharField(max_length=16)
    analytics_source = models.ForeignKey(SmartAnalyticsSnapshot, on_delete=models.CASCADE, null=True, blank=True)
    identity = models.CharField(max_length=64, editable=False)
    encrypted_token = models.TextField(blank=True, editable=False)
    consented_at = models.DateTimeField()
    revision = models.UUIDField(default=uuid4, editable=False)
    reports = models.JSONField(default=dict)
    locked_until = models.DateTimeField(null=True)
    next_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=220, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account", "kind"], name="one_fulfillment_kind")]


class SmartContentSnapshot(models.Model):
    """Seller-only bounded encrypted card/communication observations and local drafts."""
    account = models.ForeignKey(GuardAccount,on_delete=models.CASCADE,related_name="smart_content")
    kind = models.CharField(max_length=16)
    identity = models.CharField(max_length=64,editable=False)
    encrypted_token = models.TextField(editable=False)
    consented_at = models.DateTimeField()
    revision = models.UUIDField(default=uuid4,editable=False)
    encrypted_reports = models.TextField(blank=True,editable=False)
    locked_until = models.DateTimeField(null=True)
    next_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=220,blank=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["account","kind"],name="one_smart_content_kind")]


class SmartReplyReceipt(models.Model):
    """Durable single-send fence; no raw buyer identifier or answer text."""
    proposal = models.OneToOneField(SmartActionProposal,on_delete=models.SET_NULL,null=True,related_name="reply_receipt")
    identity = models.CharField(max_length=64,editable=False)
    target_hash = models.CharField(max_length=64,editable=False)
    state = models.CharField(max_length=16,default="prepared")
    checked_at = models.DateTimeField(null=True)
    sent_at = models.DateTimeField(null=True)
    verified_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["identity","target_hash"],
            condition=models.Q(state__in=("prepared","ready","sending","submitted","unknown","moderation","confirmed","rejected")),
            name="one_reply_send_fence")]


class SmartCardEditReceipt(models.Model):
    """Single-card write fence; retain hashes after revocation, never repeat uncertain sends."""
    proposal = models.OneToOneField(SmartActionProposal,on_delete=models.SET_NULL,null=True,related_name="card_edit_receipt")
    identity = models.CharField(max_length=64,editable=False)
    nm_id = models.PositiveBigIntegerField()
    state = models.CharField(max_length=16,default="prepared")
    encrypted_plan = models.TextField(blank=True,editable=False)
    plan_digest = models.CharField(max_length=64,blank=True,editable=False)
    checked_at = models.DateTimeField(null=True)
    sent_at = models.DateTimeField(null=True)
    verified_at = models.DateTimeField(null=True)
    error_count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["identity","nm_id"],
            condition=models.Q(state__in=("prepared","ready","sending","submitted","unknown")),
            name="one_active_smart_card_edit")]


class MarketPriceSettings(models.Model):
    """Owner-owned integration; no seller token or arbitrary URL."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    enabled = models.BooleanField(default=False)
    licence_confirmed = models.BooleanField(default=False)
    encrypted_key = models.TextField(blank=True, editable=False)
    daily_limit = models.PositiveIntegerField(default=100, validators=[MinValueValidator(1), MaxValueValidator(2880)])
    next_request_at = models.DateTimeField(null=True, blank=True, editable=False)
    quota_day = models.DateField(null=True, blank=True, editable=False)
    quota_used = models.PositiveIntegerField(default=0, editable=False)
    last_status = models.CharField(max_length=32, blank=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def ready(self):
        return bool(self.enabled and self.licence_confirmed and self.encrypted_key)


class MarketPriceQuery(models.Model):
    """Shared public search results, not customer-owned product data."""
    query = models.CharField(max_length=200, unique=True)
    rows = models.JSONField(default=list, blank=True, editable=False)
    observed_at = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(default=timezone.now, db_index=True)
    status = models.CharField(max_length=32, default="queued")


class MarketPriceWatch(models.Model):
    product = models.OneToOneField(Product, on_delete=models.CASCADE)
    search = models.ForeignKey(MarketPriceQuery, on_delete=models.CASCADE, related_name="watches")
    requested_at = models.DateTimeField(default=timezone.now)


class WBPriorityAllocation(models.Model):
    """Owner-approved extension, never a bank payment or auto-renewal."""
    account = models.OneToOneField(GuardAccount,on_delete=models.CASCADE,related_name="wb_priority_allocation")
    grant = models.ForeignKey("billing.AccessGrant",on_delete=models.CASCADE)
    provider_identity = models.CharField(max_length=64,editable=False)
    enabled = models.BooleanField(default=False)
    max_products = models.PositiveSmallIntegerField(validators=[MinValueValidator(1),MaxValueValidator(1000)])
    min_minutes = models.PositiveSmallIntegerField(validators=[MinValueValidator(1),MaxValueValidator(1440)])
    monthly_surcharge_kopecks = models.PositiveIntegerField(validators=[MinValueValidator(100),MaxValueValidator(10000000)])
    approval_ref = models.CharField(max_length=128)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Приоритет WB: {self.account_id}"

    class Meta:
        verbose_name = "Расширение частоты WB"
        verbose_name_plural = "Расширения частоты WB"
