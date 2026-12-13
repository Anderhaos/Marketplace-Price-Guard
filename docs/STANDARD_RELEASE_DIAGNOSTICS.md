# #12 — Standard release diagnostics in the owner console

The existing /admin/integrations/ page presents the canonical read-only
`billing.release_readiness.release_report` results. Local conditions and
external acceptance are counted separately; each blocked local criterion
has an actionable label and its actual evidence. Historical receipts retain
date, scope, provenance link and partial/historical status. No second
calculation or launch-approval POST is added.

The report distinguishes fixed Standard, obsolete published bands and a
selected formula revision. The fixed 599 RUB legal receipt cannot satisfy
a different commercial contract. Immutable quote/confirmation is implemented
but complete resource-cost source is not available; selecting a formula row
alone cannot authorize payment or satisfy release readiness. The public
fixed offer/trial disclosure already exists and is not redesigned here.
Controlled beta is a local baseline check, not a provider cadence/SLA.
Production approval, provider reconciliation, independent review and
real payment/enrollment acceptance remain separate.

Tests: existing verified owner/admin boundaries, provider calls forbidden,
diagnostic POST refused, exact formula scope mismatch, no public GO.
No migration, pricing, flags, provider write, or payment changes.
