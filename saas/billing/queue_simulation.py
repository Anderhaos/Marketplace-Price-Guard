"""Deterministic event queue; no network or production state.

Optimistic price-only scheduling using the existing conservative local rate
windows and continuation delay. A full-size page requires a final short
(possibly empty) page. No assumption of verified signed access for real stores.
"""
from heapq import heapify, heappop, heappush
from .wb_rate_gate import PRICE_INTERVAL, SIGNED_PRICE_INTERVAL

DAY_MS = 86400000
MAX_STORES = 1000
MAX_EVENTS = 250000
CONTINUATION_MS = 5000


def simulate(catalog_sizes, reads_per_day, *, signed=False):
    sizes = tuple(catalog_sizes)
    if not sizes or len(sizes)>MAX_STORES or any(type(n) is not int or not 0<=n<=100000 for n in sizes):
        raise ValueError("Invalid simulation catalogue")
    if type(reads_per_day) is not int or not 1<=reads_per_day<=1440:
        raise ValueError("Invalid simulation cadence")
    interval=(DAY_MS+reads_per_day-1)//reads_per_day
    seller_gap=int((SIGNED_PRICE_INTERVAL if signed else PRICE_INTERVAL).total_seconds()*1000)
    continuation=max(seller_gap,CONTINUATION_MS if signed else seller_gap)
    pages=[n//1000+1 for n in sizes]
    queue=[(0,i,0) for i in range(len(sizes))]
    heapify(queue)
    completed=[0]*len(sizes)
    first=[None]*len(sizes)
    last=[None]*len(sizes)
    maximum_gap=0
    events=0
    shared_ready=0
    max_wait=0
    while queue:
        due,i,page=heappop(queue)
        start=max(due,shared_ready) if signed else due
        if start>=DAY_MS:
            break
        if events>=MAX_EVENTS:
            raise ValueError("Simulation event bound exceeded")
        events+=1
        max_wait=max(max_wait,start-due)
        if signed:
            shared_ready=start+seller_gap
        page+=1
        if page==pages[i]:
            completed[i]+=1
            if first[i] is None:
                first[i]=start
            if last[i] is not None:
                maximum_gap=max(maximum_gap,start-last[i])
            last[i]=start
            heappush(queue,(start+max(interval,seller_gap),i,0))
        else:
            heappush(queue,(start+continuation,i,page))
    return dict(profile="verified_signed" if signed else "basic", stores=len(sizes),
        requested=len(sizes)*reads_per_day, completed=sum(completed), calls=events,
        min_completed=min(completed), max_completed=max(completed),
        stores_without_scan=sum(n==0 for n in completed),
        max_gap_minutes=round(maximum_gap/60000,2), max_queue_wait_seconds=round(max_wait/1000,2),
        max_first_minutes=round(max((x for x in first if x is not None),default=0)/60000,2),
        unachieved=max(0,len(sizes)*reads_per_day-sum(completed)))
