# R6.3 advertising initial read-only slice — 2026-12-06

Official https://dev.wildberries.ru/en/docs/openapi/promotion:
GET /api/advert/v3/adverts (limit 50, next cursor, signed base 5/sec);
GET /api/advert/v4/fullstats (31d, <=50 campaign IDs, signed base 3/min);
POST /api/advert/v2/budget (read-only, <=50 IDs, signed base 20/min).
v2 adverts deprecated Jan 10 2027. Separate promotion-only base token and
seller identity, explicit consent, no unsigned fallback. Shared durable
seller/service windows at 75s, existing metering and budget, no generic
advert host egress (GET start/pause/delete are writes). Price unknown if
new method absent from imported price list; do not assume free.
Bounded one manual page, 250 campaigns, 3000 stats rows, 2 MiB response.
Direct/associated/multicard separately; order amount not actual revenue.
WB September digest (2026-10-02): https://dev.wildberries.ru/en/news/343
confirms budget total in base units, bids and daily limits in minor units.
For RUB, budget is displayed directly, bids divided by 100. Non-RUB unknown.
No ad writes or auto top-up.
Daily CPC limits and config methods personal/service only; base-token
write activation must not assume daily caps. Independent live acceptance
and safe spend bound required. Standard and production unchanged.
