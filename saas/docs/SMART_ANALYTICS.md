# R6.4 — Smart Analytics, 2026-12-06

Official https://dev.wildberries.ru/docs/openapi/analytics:
POST /api/analytics/v3/sales-funnel/products — selectedPeriod, pastPeriod,
nmIds <=1000, limit<=1000/offset. No Jam stated for summary. Daily history POST /api/analytics/v3/sales-funnel/products/history
for one owned SKU, aggregationLevel=day, last seven closed days, absent
days unknown, signed base 3/min; unsigned 2/hour.
POST /api/v2/search-report/product/search-texts — Jam subscription
required; <=50 items; top 30 (100 advanced/premium). One owned SKU,
top 20 by orders, direct search texts excluding substituted SKUs.
Both signed base 3/min, 20s; unsigned summary 2/hour, search 1/hour. Separate read-only Analytics token,
same verified seller, consent, encrypted, manual only. Conservative
shared 75s window, metering, owner API budget, unknown not free.
No generic origin, CSV task, buyer/order data or external model transfer.
Fixed two 7-day periods, explicit sorted active local cohort <=250,
chunks of 50 exact nmIds, no unfiltered all-store request; missing items
and cap are partial, never inferred zeros or full store totals. Comparison
uses WB reported conversions, does not claim unique-user ratios. Buyouts
and cancellations may be attributed to order date and later revised,
not financial settlements or confirmed goods returns. Search 402 explicit,
no promised Jam access; no auto purchase. Recommendations deterministic
only on complete sample <=2h old, no causal or profit claim. Daily history is separate from funnel summary, and Finance sales/returns
are shown separately using the existing complete consented period helper;
no additional finance calls or matched-order inference. Repeated fresh complete funnel or same selected detail report reuses cache
for 2h, without another WB request. Independent freshness of daily and
search observations is displayed. First-page time
preserved across chunks; stale pages do not become fresh at final chunk.
Read-only MCP wb_analytics: owner opt-in default false plus technical
Smart readiness, current seller entitlement and consented cached identity.
Up to five numeric SKU count rows, period, partial/stale flags, no search
terms or credentials, no live request. Existing deterministic chat answer
uses the same tool. Revocation deletes analytics cache, not already
submitted chat history (existing separate consent).
Default-off, Standard unchanged, actual signed WB acceptance required.
