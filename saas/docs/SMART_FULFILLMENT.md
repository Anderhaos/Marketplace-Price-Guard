# R6.5 — Smart fulfillment read-only, 2026-12-06

Documentary matrix (not live seller/provider acceptance):
- Analytics, https://dev.wildberries.ru/docs/openapi/analytics:
  POST /api/v2/stocks-report/products/products, explicit one owned nmID,
  stockType wb or mp, seven closed days, signed base 3/min, 20 s;
  unsigned 2/hour. WB-reported inventory/turnover/availability, not calculated
  demand or supply quantity. mp aggregates seller schemes, not per warehouse.
- POST /api/analytics/v1/stocks-report/wb-warehouses: signed base, 3/min,
  20s, burst 1; WB size/warehouse rows, updated every 30 minutes. Bounded
  pages of 100 rows; no store-wide total or sum over possible aggregate rows.
- POST /api/analytics/v1/stocks-report/seller-warehouses requires Personal
  or Service token; not available in this signed base contract.
- POST /api/analytics/v1/order-feed: signed base 1/min, unsigned 1/3h.
  https://dev.wildberries.ru/knowledge-base/articles/01a09d9e-4f79-7016-b641-0718252e6572
  Uses status date, not creation date. Pages of 100 rows of one SKU, server-owned snapshotTime and offset; require the same snapshot on every subsequent page. A nonempty page is never claimed complete. Aggregate known statuses
  by WB versus seller warehouse; do not retain order IDs, destination or prices.
- FBW, https://dev.wildberries.ru/docs/openapi/orders-fbw:
  POST /api/v1/supplies, Supplies category signed base 30/min, 2s,
  unsigned 2/hour. Pages of 100 entries, explicit status IDs, no phone fields
  retained. Supply draft write APIs Personal/Service only, not implemented.
- FBS/DBS/DBW/pickup: independent Marketplace categories and contracts,
  not inferred from mp totals or order feed. Direct assembly, dispatch,
  cancel, stock adjustment and irreversible operations are NOT enabled;
  separate endpoint/permission/status/deadline/approval/readback acceptance
  required before any operational write.

Owner readiness default false, Smart only. Reuse existing consented Analytics
read-only token via cascading source relation, additional seller opt-in,
separate read-only Supplies base token with same identity. Revocation deletes
observations; analytics token revocation cascades; recheck current ownership,
active SKU, plan and CAS before save. Shared analytics 75s gate, independent
supplies 75s gate, signed-only, mandatory existing budget receipts; unknown
pricing is not free. No external model access or arbitrary network origin.
Manual refresh and previous/next navigation, at most ten pages per report; only the current page is retained. Mutable supplies/warehouse pages are never aggregated. Order pages require a stable snapshotTime, no user-provided cursor. Freshness separate from financial facts.
No production change or Standard grant change. Real WB and financial
acceptance, operation-specific permissions and
approved writes remain separate work.
