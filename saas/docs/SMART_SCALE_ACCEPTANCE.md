# Smart synthetic scale acceptance (#153 / #142)

The existing Standard scheduler catalogue matrix (50/100/500/1000/10000
products, two customers, overlapping IDs, paged inventory and 429 recovery)
remains part of full regression. Correct Smart scenario calls to reflect the
real adapters: floor(catalogue/page)+1, including the final empty page for exact
multiples. Keep metered entities unchanged; admission reservation uses page
limit, not the actual response count.

New isolated tests use real PostgreSQL locking and accounting, without provider
connections. 28 concurrent simulated admissions across four rate groups
(price, advertising read/pause, analytics/fulfillment, feedback read/write),
8 workers, 6 synthetic customers; assert a single winner per shared service
group, 429 propagates within the correct group, other price group remains
available. 32 mixed accounting admissions contend for a global cap; verify
no over-admission, transport-unknown keeps reserve, known HTTP 429/503 releases
only its own reserve, and shared package cost differs from per-request reserve.
Owner report aggregates 10,000 synthetic attempts across 50 stores/10 customers
with bounded SQL query count, no customer IDs or raw data exposed, accurate
verb/endpoint/status counts and NO-GO. CI stdout prints SMART_RATE_SCALE,
SMART_BUDGET_SCALE, SMART_REPORT_SCALE; timing is local evidence only.

These are admission/aggregation tests, not concurrent live end-to-end seller
requests, network load, or a provider SLA. They do not prove Standard monetary
priority under a shared global cap; optional Smart requests can consume that cap.
Require an owner-approved priority/reserve policy and controlled signed read-only
acceptance, real provider costs and independent review before a public Smart GO.
No new rollout flag, no actual write, no deployment, no change to tariffs.
