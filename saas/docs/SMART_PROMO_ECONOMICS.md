# Smart promo economics — #155, first read-only slice (2026-12-05)

Reuse Product, PromotionSnapshot and existing finance evidence. New per-product
seller-owned scenario input has explicit null (unknown) vs zero. No tariff
migration, no provider/AI requests, no new queue or external dependency.
NOSALE_SMART_PROMO_ECONOMICS_READY=False; exact Smart entitlement, existing
promotion/Guard capabilities and owned WB store required. Standard unchanged.

For one successful sale: contribution = seller price - seller-entered unit
cost - ceil(price * commission_pct / 100 to kopeck) - logistics - allocated
return cost - other allocated expenses. Margin is contribution / price.
Seller must include all remaining costs such as tax, ad and storage in
other; this is a scenario, not verified actual profit. Target minimum
price conservatively covers commission rounding and positive contribution;
maximum whole discount is bounded by the existing Guard cap/floor.
Missing inputs, stale 30-day assumptions, 20-minute price data, 24-hour
campaign observation, partial cohort, non-RUB, ambiguous size prices,
mismatched terms, non-active ordinary campaign or insufficient contribution
prevent recommendation. No automatic changes to Guard, promotions or prices.
The existing manual promotion execution pipeline remains unchanged.

Official WB references checked 2026-12-05:
- https://dev.wildberries.ru/docs/openapi/documents-and-accounting : POST
  /api/finance/v1/sales-reports/detailed, Finance category, base+secret
  1/min; base without secret 2/24h. Legacy /list and /detailed/{reportId}
  require personal/service; not an accepted base-token path.
- https://dev.wildberries.ru/knowledge-base/articles/01a20b21-e05e-7cbf-89e4-8ac1dac520aa
  : cursor rrdId, complete report reconciliation; do not treat a partial
  report as profit. Existing normalized finance rows lack operation/quantity
  and expense decomposition; only historical row count/date displayed,
  with consent and finance capability, not used as unit costs.
- https://dev.wildberries.ru/docs/openapi/promotion : GET calendar/details,
  nomenclatures (inAction=false candidates, true participants, limit
  <=1000, offset), POST upload for ordinary promos only; signed base
  category 10/6s interval 600ms burst 5, unsigned calendar 1/hour.
  Upload task is not actual participation; existing engine must verify
  status and membership. Pricing/actual provider availability not proven.
- https://dev.wildberries.ru/news/324/daidzhest-wb-api-iiun-2026 :
  varying-size prices not supported by promotion upload; do not automate
  changing size prices as workaround.

Remaining #155: #32 base-token finance adapter, normalized complete facts
with explicit consent and provider/economy verification; economic approval
revision bound to #154 proposal, re-check before worker send and readback
through existing #169/#173 ordinary promotion engine. No direct Smart write
until these gates and synthetic/real acceptance are met. No auto promo
SKU or withdrawal claims. Full live finance and provider costs remain unknown.


## Historical comparison (second read-only slice)

No new network calls or persistent derived ledger. In Smart only, compare
the existing scenario against the currently consented identity-bound base
period snapshot. Require 204-terminated pagination, no last error or
refresh lease, observation <=7 days old, period end <=30 days old, date
bounds and ordered unique report row IDs. These are conservative local
freshness choices, not WB guarantees. A complete API response is not a
reconciled financial statement. For each visible product, require RUB and
matching operation/document classification and positive quantity for
sales/returns, explicit operation date within period. Unknown/ambiguous
rows suppress comparison for that SKU; unallocated store rows counted
separately, not spread across SKUs. Missing values remain unknown.
Sale proceeds use forPay as reported (do not subtract commission or
acquiring again); return proceeds separate, no guessed sign. Seller price
and commission percent weighted by sold quantity; sum logistics only
on classified delivery lines and divide by sold units as a period
observation, not a forward rate or matched-order cost. No assumed zero
logistics if no delivery rows. Historical storage, other adjustments,
tax, cost and profit are not reconciled; do not generate or auto-update
scenario input or use observed comparisons to authorize a write.
Default-off existing Smart/Finance gates retained, no Standard UX change.
