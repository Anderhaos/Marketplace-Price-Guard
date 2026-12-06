# R6.4 — Smart Analytics, 2026-12-06

Official https://dev.wildberries.ru/docs/openapi/analytics:
POST /api/analytics/v3/sales-funnel/products — selectedPeriod, pastPeriod,
nmIds <=1000, limit<=1000/offset. No Jam stated for summary. Daily
history limited to 7 days; not implemented in this slice.
POST /api/v2/search-report/product/search-texts — Jam subscription
required; <=50 items; top 30 (100 advanced/premium). One owned SKU,
top 20 by orders, direct search texts excluding substituted SKUs.
Both signed base 3/min, 20s; unsigned summary 2/hour, search 1/hour. Separate Analytics token,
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
only on fresh complete sample, no causal or profit claim. Read-only MCP
projection and daily dynamics/financial returns remain follow-up.
Default-off, Standard unchanged, actual signed WB acceptance required.
