"""Read-only comparison of authorized base cadences for a verified catalogue.

The workload is hypothetical; settings, grants, invoices and provider traffic
are untouched. Costs are a subtotal, not a seller-facing payable quote.
"""
from collections import defaultdict

from django.utils import timezone
from .access import capabilities_for_plan
from .pricing_formula import calculate, card_interval
from .resource_forecast import DAYS, _planned, _history, _pooled_cost, _receipts
from datetime import timedelta

MAX_COMPARISON_STORES = 20


def compare(policy, workload, revision, *, store_id=None, now=None):
    """Reuse the Standard forecast's max(planned, observed) package contract.

    Read historical receipts once per verified store. For every choice, pool
    all the customer's stores, including the unchanged stores. This avoids
    rounding each store independently or double counting historical reads.
    """
    from guard.wb_priority import base_choices
    now = now or timezone.now()
    stores = workload["wb_stores"]
    if not stores or len(stores) > MAX_COMPARISON_STORES:
        return dict(rows=[], blocker="catalogue_scope_unavailable")
    choices = [(s.pk, s.name) for s, _ in stores]
    target = next(((s,w) for s,w in stores if s.pk == store_id), None)
    if store_id is None:
        target = stores[0]
    if target is None:
        return dict(rows=[], stores=choices, blocker="store_not_in_catalogue")
    store, original = target
    intervals = sorted(set(base_choices(store)) | {original[1]})
    start = now-timedelta(days=DAYS)
    history = {}
    for s,w in stores:
        history[s.pk] = _history(_receipts(s,start,now),revision)
    rows = []
    caps = capabilities_for_plan("standard")
    for minutes in intervals:
        planned = defaultdict(int)
        combined = defaultdict(int)
        unknown, excluded = set(), set()
        truncated = False
        for s,w in stores:
            hypothetical = (w[0],minutes,card_interval(minutes)) if s.pk==store.pk else w
            p, missing = _planned(revision,s,hypothetical,caps,now)
            h, missing_history, other, cut = history[s.pk]
            unknown.update(missing | missing_history)
            excluded.update(other)
            truncated |= cut
            for key in p.keys() | h.keys():
                planned[key] += p.get(key,0)
                combined[key] += max(p.get(key,0),h.get(key,0))
        planned_cost, _, mp = _pooled_cost(revision,planned) if revision else (None,[],set())
        known_cost, packages, mc = _pooled_cost(revision,combined) if revision else (None,[],set())
        unknown.update(mp | mc)
        if truncated:
            known_cost=None
        partial=calculate(policy,plan="standard",products=workload["products"],
            resource_costs=(known_cost,)).total_kopecks
        incomplete = bool(unknown or excluded or truncated or workload["unsupported"] or known_cost is None)
        rows.append(dict(minutes=minutes,current=minutes==original[1],
            planned_kopecks=planned_cost, known_kopecks=known_cost,
            partial_kopecks=partial, total_kopecks=None if incomplete else partial,
            incomplete=incomplete,
            packages=packages))
    baseline=next(row["partial_kopecks"] for row in rows if row["current"])
    for row in rows:
        row["delta_kopecks"]=None if baseline is None or row["partial_kopecks"] is None else row["partial_kopecks"]-baseline
    return dict(rows=rows,stores=choices,store_id=store.pk,current_minutes=original[1],
        blocker=None,full_cost_available=all(not row["incomplete"] for row in rows),commercial_change=False)
