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


## Confirmed pause slice — 2026-12-06

Official promotion docs GET /adv/v0/pause, status 9 -> 11, signed base
5/sec, unsigned 5/hour. GET is a WRITE. Only dedicated transport, one
attempt with durable receipt committed before send. Reuse shared
SmartActionProposal, owner policy, Smart consent, metering and rate windows.
Separate default-off NOSALE_SMART_ADS_PAUSE_READY; global read-only blocks.
No new worker. Seller initiates preview, targeted fresh catalog read by
advertIds, explicit confirmation after the 75s shared interval, one
send, later independent targeted readback. 200 only submitted; status
11 observed is confirmation. No auto retry; crash or ambiguous response
keeps an unresolved identity/campaign hold. Known rejection never retries
same receipt. Revoked or rotated advertising token cannot approve an old
proposal; readback may use a newly consented token of same identity.
Minimal receipts retained separately from revoked snapshot to fence repeats;
proposal records only campaign ID, status, payment/currency and SKU IDs,
not campaign names, bids or financial payload. Orphaned unresolved receipts
stay fenced; a reviewed owner resolution path is required before live enable.
Readback proves current status, not causal attribution to this request.
No increased spend, start, bid changes, topup or stop/delete. Launch and
bid changes need live supported spend limits and configuration evidence.
Provider/independent acceptance remains required.
