"""Service-wide WB Standard forecast and exact proportional cost allocation.

One shared zero-opening-capacity scenario, not actual WB settlement, an
admission allowance, or an input to live checkout. Incomplete clients are
reported explicitly; no missing costs are imputed as zero.
"""
from django.utils import timezone

from .api_budget import package_bound
from .pricing_formula import customer_workload, selected_price
from .resource_forecast import standard_forecast

MAX_CUSTOMERS = 100
MAX_CONNECTED_STORES = 500


def allocate_packages(customers):
    """Round once per package, allocate integer kopecks by largest remainder.

    Input is a mapping of customer ID to their known forecast package rows,
    all from the same selected revision. Stable ID tie-break, no floats.
    Inconsistent terms fail rather than merge different package contracts.
    """
    groups = {}
    standalone = dict.fromkeys(customers, 0)
    allocated = dict.fromkeys(customers, 0)
    for customer, rows in sorted(customers.items()):
        seen = set()
        for row in rows:
            name, size, price, units = (row[k] for k in
                ("package", "size", "price_kopecks", "units"))
            if not isinstance(name, str) or not name or name in seen:
                raise ValueError("Invalid or repeated package")
            seen.add(name)
            cost = package_bound({"size": size, "price_kopecks": price}, units)
            if cost is None or cost != row["cost_kopecks"]:
                raise ValueError("Invalid standalone package cost")
            standalone[customer] += cost
            group = groups.setdefault(name, {"size": size, "price": price, "units": {}})
            if (group["size"], group["price"]) != (size, price):
                raise ValueError("Inconsistent package terms")
            group["units"][customer] = units
    result = []
    for name, group in sorted(groups.items()):
        size, price = group["size"], group["price"]
        weights = group["units"]
        units = sum(weights.values())
        cost = package_bound({"size": size, "price_kopecks": price}, units)
        shares = {}
        if units:
            remainders = []
            for customer, weight in weights.items():
                share, remainder = divmod(cost * weight, units)
                shares[customer] = share
                remainders.append((remainder, customer))
            left = cost - sum(shares.values())
            for _, customer in sorted(remainders, key=lambda x: (-x[0], x[1]))[:left]:
                shares[customer] += 1
        else:
            shares = dict.fromkeys(weights, 0)
        for customer, amount in shares.items():
            allocated[customer] += amount
        result.append(dict(package=name, units=units, size=size, price_kopecks=price,
                           openings=(units+size-1)//size, cost_kopecks=cost))
    pooled = sum(row["cost_kopecks"] for row in result)
    assert sum(allocated.values()) == pooled
    return dict(packages=result, known_pooled_kopecks=pooled,
                standalone_kopecks=sum(standalone.values()),
                rounding_difference_kopecks=sum(standalone.values())-pooled,
                allocated=allocated, standalone=standalone)


def service_forecast(*, now=None):
    """Bounded operator-only scenario, no network or data writes.

    All connected WB customers are included, even if not paying, since the
    service may incur their traffic. Mixed/Ozon connections never imply free
    Ozon. Actual bills and complete Standard COGS remain unknown.
    """
    from guard.models import GuardAccount

    now = now or timezone.now()
    revision = selected_price()
    report = dict(as_of=now.isoformat(), horizon_days=30, revision_id=revision.pk if revision else None,
                  zero_opening_capacity=True, provider_settlement_verified=False,
                  full_cost_kopecks=None, known_pooled_kopecks=None,
                  standalone_kopecks=None, rounding_difference_kopecks=None,
                  packages=[], customers=[], truncated=False,
                  wb_projection_complete=False)
    connected = GuardAccount.objects.filter(token_ciphertext__gt="")
    stores = list(connected.order_by("pk").values("user_id","marketplace")[:MAX_CONNECTED_STORES+1])
    if len(stores)>MAX_CONNECTED_STORES:
        report["truncated"] = True
        report["blocker"] = "connected_store_limit"
        return report
    ids = sorted({row["user_id"] for row in stores if row["marketplace"]=="wb"})
    report["wb_customers"] = len(ids)
    report["wb_stores"] = sum(row["marketplace"]=="wb" for row in stores)
    report["other_stores"] = sum(row["marketplace"]!="wb" for row in stores)
    if len(ids)>MAX_CUSTOMERS:
        report["truncated"] = True
        report["blocker"] = "customer_limit"
        return report
    if not ids or revision is None:
        report["blocker"] = "no_wb_customers" if not ids else "no_selected_price"
        return report
    packages = {}
    for customer in ids:
        workload = customer_workload(customer)
        row = dict(customer_id=customer, known_allocation_kopecks=None,
                   standalone_kopecks=None, unknown_methods=[], excluded_methods=[])
        report["customers"].append(row)
        if workload is None:
            row.update(complete=False, blocker="catalogue_unknown")
            continue
        forecast = standard_forecast(workload, revision, now=now)
        row.update(wb_products=sum(w[0] for w in workload["wb"]),
                   total_products=workload["products"], other_marketplace=workload["unsupported"],
                   unknown_methods=forecast["unknown_methods"],
                   excluded_methods=forecast["excluded_methods"], truncated=forecast["truncated"])
        if forecast["known_kopecks"] is None or forecast["truncated"]:
            row.update(complete=False, blocker="forecast_unavailable")
            continue
        # Mixed marketplace affects full COGS, not the known WB subtotal.
        row["complete"] = not (row["unknown_methods"] or row["excluded_methods"])
        packages[customer] = forecast["packages"]
    if not packages:
        report["blocker"] = "no_known_forecast"
        return report
    try:
        result = allocate_packages(packages)
    except ValueError:
        report["blocker"] = "inconsistent_package_terms"
        return report
    for row in report["customers"]:
        customer = row["customer_id"]
        row["known_allocation_kopecks"] = result["allocated"].get(customer)
        row["standalone_kopecks"] = result["standalone"].get(customer)
    report.update({k:v for k,v in result.items() if k not in ("allocated","standalone")})
    report["wb_projection_complete"] = all(row["complete"] for row in report["customers"])
    return report
