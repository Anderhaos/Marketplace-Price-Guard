# Smart R6 acceptance — local evidence, not launch permission

Refs #153, #141, #142. Reuses owner economics and existing release checker.
Owner-only GET tab Economy API / Smart: acceptance; no settings writes, secrets,
provider calls or new tariff engine. CLI: python manage.py nosale_release_check
--scope smart --json (existing default Standard unchanged). --require-public-go
always fails until the separate external approval process is completed.

Fixed method/verb registry covers current additional Smart paths, including
GET writes and POST reads; historical observations aggregated by verb/endpoint
for a rolling 30 days, signed 2xx outcome=ok with attributed store. Shared
methods are not evidence of Smart-specific use. Price classification uses the
same metering classifier and selected revision, not a second price catalogue.
Unknown counts, local budget reserve, AI reserve, tariff limits, unresolved
and orphaned receipt counts exposed without seller IDs or raw data.
No estimate of actual spend, no price recommendation until live WB/AI/infra
costs and scope are accepted. Existing shared package scenario and reconciliation
remain source of truth; do not sum reservations as expense.

Required external proofs listed explicitly, including controlled reads/writes,
privacy, actual costs, device/browser and rollback evidence, owner GO.
Feature flags are not external proof. PWA and Owner MCP separate; external
Seller MCP optional. Remaining scope limitations shown, no automatic change
to Standard, Smart availability or production.
