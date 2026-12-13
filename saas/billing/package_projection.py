"""Read-only local package projection, never used to admit or charge traffic.

Calendar-month cohort with zero opening capacity, no credit across price
revisions. Actual provider expiry, previous usage and settlement timing are
unknown. Both an observed-unit estimate and a preflight-quantity scenario
are shown, not an invoice or a guarantee of actual provider charges.
"""
from django.db.models import Count, F, Q, Sum, Value, BigIntegerField
from django.db.models.functions import Coalesce
from django.utils import timezone
from .api_budget import month_start, exposure_expression
from .models import MarketplaceAPIAttempt

MAX_GROUPS = 1000


def _cost(units, size, price):
    return ((units + size - 1) // size) * price


def projection(*, now=None, queryset=None):
    now = now or timezone.now()
    source = MarketplaceAPIAttempt.objects.all() if queryset is None else queryset
    rows = source.filter(
        marketplace="wb", started_at__gte=month_start(now), started_at__lte=now,
    ).exclude(classification="free")
    valid = Q(classification="paid", package_size__gt=0,
              package_price_kopecks__isnull=False, revision_id__isnull=False) & ~Q(package="")
    unknown_price = rows.exclude(valid).count()
    groups = list(rows.filter(valid).values(
        "package", "revision_id", "package_size", "package_price_kopecks",
    ).annotate(
        attempts=Count("pk"),
        observed=Sum("units"),
        upper=Sum(Coalesce("units", "estimated_max_units", Value(0), output_field=BigIntegerField())),
        unknown_units=Count("pk", filter=Q(units__isnull=True)),
        unbounded=Count("pk", filter=Q(units__isnull=True, estimated_max_units__isnull=True)),
        exceeded=Count("pk", filter=Q(units__gt=F("estimated_max_units"))),
        unreserved=Count("pk", filter=Q(budget_exposure_kopecks__isnull=True,opening_exposure__isnull=True)),
        hard_reserve=Sum(exposure_expression()),
    ).order_by("package","revision_id","package_size","package_price_kopecks")[:MAX_GROUPS+1])
    truncated = len(groups)>MAX_GROUPS
    groups=groups[:MAX_GROUPS]
    observed=upper=missing=unbounded=exceeded=0
    for row in groups:
        size,price=row["package_size"],row["package_price_kopecks"]
        row["observed"]=row["observed"] or 0
        row["upper"]=row["upper"] or 0
        row["hard_reserve"]=row["hard_reserve"] or 0
        row["observed_cost"]=_cost(row["observed"],size,price)
        row["projected_cost"]=_cost(row["upper"],size,price) if not row["unbounded"] and not row["exceeded"] else None
        observed+=row["observed_cost"]
        upper+=row["projected_cost"] or 0
        missing+=row["unknown_units"]
        unbounded+=row["unbounded"]
        exceeded+=row["exceeded"]
    incomplete=bool(unknown_price or unbounded or exceeded or truncated)
    return dict(rows=groups, observed_cost=observed if not truncated else None,
        projected_cost=None if incomplete else upper, missing_units=missing,
        unknown_price=unknown_price, unbounded=unbounded, exceeded=exceeded,
        truncated=truncated, incomplete=incomplete)
