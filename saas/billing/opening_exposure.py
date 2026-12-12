"""Conservative legacy exposure coverage; never a WB statement or charge."""
from hashlib import sha256
import json
import re

from django.db import transaction
from django.utils import timezone

from .api_budget import month_start
from .budget_preflight import MAX_ROWS, _local_upper
from .models import (MarketplaceAPIAttempt, MarketplacePriceRevision,
    OwnerAPIBudgetPolicy, WBOpeningExposure)
from .api_pricing import match_rule, PriceListError


FIELDS = ("pk", "request_id", "started_at", "finished_at", "marketplace",
    "method", "endpoint", "customer_id", "store_id", "provider_store_key",
    "classification", "revision_id", "package", "package_size",
    "package_price_kopecks", "status", "outcome", "units",
    "estimated_max_units", "budget_exposure_kopecks", "signed")


def _digest(data):
    return sha256(json.dumps(data, sort_keys=True, default=str,
        separators=(",", ":")).encode()).hexdigest()


def _matches_original_price(row, revisions, alias):
    revision_id = row["revision_id"]
    if revision_id not in revisions:
        revisions[revision_id] = MarketplacePriceRevision.objects.using(alias).filter(
            pk=revision_id, marketplace="wb").first() if revision_id else None
    revision = revisions[revision_id]
    if not revision or revision.effective_date > timezone.localdate(row["started_at"]):
        return False
    try:
        _, path = row["endpoint"].split(":", 1)
        rule = match_rule(revision.rules, row["method"], path)
        return bool(rule and (rule["package"], rule["size"], rule["price_kopecks"]) ==
            (row["package"], row["package_size"], row["package_price_kopecks"]))
    except (ValueError, KeyError, TypeError, PriceListError):
        return False


def _plan(*, alias, now):
    qs = MarketplaceAPIAttempt.objects.using(alias).filter(
        marketplace="wb", started_at__gte=month_start(now), started_at__lte=now,
        budget_exposure_kopecks__isnull=True, opening_exposure__isnull=True,
    ).exclude(classification="free")
    rows = qs.order_by("pk").values(*FIELDS)[:MAX_ROWS+1]
    pending, unknown, ignored, total, count = 0, 0, 0, 0, 0
    candidates = []
    revisions = {}
    for row in rows.iterator(chunk_size=1000):
        count += 1
        if count > MAX_ROWS:
            break
        upper, incomplete = _local_upper(row)
        if not row["finished_at"] or row["finished_at"] > now or row["outcome"] == "pending":
            pending += 1
            continue
        if not upper and not incomplete:
            ignored += 1  # definite non-billable or known zero
            continue
        if (incomplete or not 0 < upper <= 10**15
                or not row["customer_id"] or not row["store_id"]
                or not re.fullmatch(r"[a-f0-9]{64}", row["provider_store_key"] or "")
                or not _matches_original_price(row, revisions, alias)):
            unknown += 1
            continue
        candidates.append((row["pk"], upper, _digest(row)))
        total += upper
    truncated = count > MAX_ROWS
    # Binding the exact set prevents applying a stale operator preview.
    fingerprint = _digest({"month": month_start(now).isoformat(),
        "candidates": candidates, "truncated": truncated,
        "unresolved": unknown, "unfinished": pending, "known_zero": ignored})
    report = dict(period_start=month_start(now).isoformat(),
        recoverable_attempts=len(candidates), recoverable_kopecks=total,
        unresolved_attempts=unknown, unfinished_attempts=pending,
        known_zero_attempts=ignored, truncated=truncated,
        fingerprint=fingerprint, provider_settlement_verified=False,
        activation_authorized=False)
    return report, candidates


def preview(*, now=None, alias="default"):
    return _plan(alias=alias, now=now or timezone.now())[0]


def cover(*, fingerprint, now=None, alias="default"):
    """Operator-confirmed exact preview. No activation or historic edits.

    The admission lock excludes new receipt starts. Only terminal receipts
    can be covered, so normal completion cannot alter candidate evidence.
    """
    with transaction.atomic(using=alias):
        OwnerAPIBudgetPolicy.objects.using(alias).get_or_create(pk=1)
        policy = OwnerAPIBudgetPolicy.objects.using(alias).select_for_update().get(pk=1)
        if policy.enabled:
            raise ValueError("Disable enforcement before recovering legacy exposure.")
        report, candidates = _plan(alias=alias, now=now or timezone.now())
        if report["truncated"] or fingerprint != report["fingerprint"]:
            raise ValueError("Opening preview changed or truncated; preview again.")
        WBOpeningExposure.objects.using(alias).bulk_create([
            WBOpeningExposure(receipt_id=pk, amount_kopecks=amount,
                evidence_sha256=digest) for pk, amount, digest in candidates
        ], batch_size=500)
        return dict(report, covered_attempts=len(candidates))
