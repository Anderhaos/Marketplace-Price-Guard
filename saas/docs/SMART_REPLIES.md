# R6.6 first customer reply — 2026-12-06

Verified official https://dev.wildberries.ru/docs/openapi/customer-communication
and https://dev.wildberries.ru/knowledge-base/articles/019d49a4-0b26-7620-8d0b-e3050b7cd01d/obshchenie-s-pokupateliami
(updated 29 Nov 2026). GET /api/v1/question and /api/v1/feedback by id.
PATCH /api/v1/questions {id,answer:{text},state:"wbRu"}; 200 error=false
is admission only, moderation required. POST /api/v1/feedbacks/answer
{id,text}, 204 empty is admission only; WB explicitly does not validate
feedback ID on send. Readback must verify same id, owned nmId, exact answer
and documented publication state. wbRu is provider-confirmed status,
reviewRequired is moderation, other states unknown unless rejected.
Signed base 3/s, 333ms burst 6; unsigned 5/hour. Shared durable 5s gate
for list/detail/send, existing metering and owner budget, unknown not free.
Local limits: first unanswered text-bearing recent message (30 days),
question 1000 characters, feedback 5000; no reply editing, rejection of
questions, complaints, returns or archive writes. Independent default-off
reply readiness, global network/read-only fences, existing Smart owner
policy/consent plus separate scoped read-write token and explicit seller
confirmation. Shared SmartActionProposal stores digest and encrypted draft;
new durable receipt has no raw buyer ID or text. Fresh exact-detail check
before send; compare all normalized terms; wait >=5s, <=5min, expiry 10min.
Single-send admission committed before HTTP, recheck policy, credentials
and snapshot revision; never retry uncertain outcomes. Readback remains
possible with action consent revoked/write flag off using separate read-only
token. Revoking feedback removes encrypted proposals, keeps minimal hash
fence; revoking writer prevents new sends. No AI or MCP text egress.
WB readback status does not independently verify public rendering. No
production activation; actual seller permissions/billing acceptance and
full card update (schema, sizes, barcodes, documents, error list) remain open.
