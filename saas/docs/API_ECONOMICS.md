# WB API price catalogue (R5.2 / #141)

Owner-supplied source: price_list_26.10.2026.xlsx; SHA-256 `6d5e04764c9ec0f76940d7256bd79476aa74af3d57ec51755feb09587dd34906`. Inspection of the actual workbook: 235 methods, 75 packages, effective 26.10.2026 Moscow. The workbook is not bundled or automatically activated. Upload the official complete XLSX in /admin/control/economics/, preview, then explicitly confirm completeness and activate. Re-select an older revision to roll back; deactivate to return to unknown. Do not mark an unverified list complete. 

WB charges entities only for successful HTTP 2xx, based on request/response data or method calls. The official billing article updated 26.11.2026 states that the full package price is fixed and charged when the first entity opens it; an unused remainder expires after 30 calendar days. The local model estimates opening liability, not the date of actual debits. See [official WB documentation](https://dev.wildberries.ru/knowledge-base/articles/019d49a1-403a-792b-ac13-443aa8a8fe14/paid-access-to-wb-api). Price classification and exact fractional marginal cost are groundwork, not provider invoice or actual usage. Ozon stays unknown. No subscription changes or outbound calls in this slice. 


## HTTP receipts and registration

Current SaaS network paths: WB inventory/price worker, token validation, promotion refresh, Finance (independent opt-in), Ozon initial validation, inventory and authorized Guard. MCP uses cached DB observations, not live marketplace traffic. Legacy root app/ is excluded. Each server caller binds internal customer/store IDs; initial Ozon probe is customer-only until a real store exists. Low-level unbound calls are blocked except explicit transport unit-test overrides. Every signed attempt requires a persisted starting receipt; completion failure retains a pending receipt. Current WB transport fails closed on metering DB failure regardless of signing; historical gaps and unfinished receipts still mean local observations are not complete provider statistics. Ozon behavior is unchanged. PostgreSQL uses a separate autocommit alias (same database, no seller FK locks); SQLite fixture uses its existing connection and does not provide production rollback durability. Worker purges receipts older than 90 days in bounded batches.

WB registration secret is write-only encrypted, disabled by default and on rotation. Owner explicitly confirms provider approval to enable. Only current allowlisted WB HTTPS origins get the secret; no redirect or environment proxy. Existing base throttling, guard/write and network gates remain. Catalog service tokens require enabled registration and matching NoSale ASID even when signing is disabled; otherwise no provider request is made. OAuth is not implemented. See official WB token rules: https://dev.wildberries.ru/en/knowledge-base/articles/019dce8b-49db-7678-b825-993a47be62c7/token-usage-rules. An enabled secret does not prove provider attribution or extended quota.

The owner report models observed 30-day usage and shared package openings across price revisions, replaying earlier observations. Existing packages retain their remaining capacity until exhausted or expired; newly opened packages use the new price and size. Expiry is modeled by Moscow calendar date. Unknown/partial counts and unsigned traffic are visible, and package estimates are not actual WB invoices or balance. Actual provider reconciliation, verified secret activation and live import remain external/runtime gates. Source-only test receipts must not close those gates.


## R5.3 — optional metadata refresh and scenario model

Owner may opt in through Economics to a persisted interval (0 preserves legacy
full card refresh on each price cycle). Initial import always requires a
complete card snapshot. Subsequent optimized cycles run metadata after price
work, preserve last complete snapshot and separate metadata cooldown from
price state. New card display metadata can lag. Credential replacement resets
freshness. WB Content pagination follows https://dev.wildberries.ru/en/knowledge-base/articles/01a10373-58cd-7698-b5e3-9d6f6425ca45/export-listings
and refuses malformed/full-page missing or repeated cursors; a failed export
is not a successful snapshot. Price API pagination and shared cross-process
rate/budget admission are separate remaining #142 work.

The read-only 30-day scenario uses the active full WB catalogue, counts
entities/calls, rounds shared packages across stores and includes optional
subscription revenue. No catalogue or incompatible rule means unknown, not
zero. Initial capacity assumed zero; no quota/availability guarantee; no
charges, tariff changes or policy enforcement. The new interval defaults to
legacy mode and is not activated by this source change.


## Shared basic price admission — foundation, not activated

A PostgreSQL-backed window keyed by the verified provider identity, not the
token, serializes basic-token price attempts before network, including
retry/fallback attempts. Provider 429 and zero-remaining headers can extend
but not shorten a window. A denied local reservation is not an upstream
HTTP 429 and creates no provider usage receipt. The interval stays at the
existing conservative 16 minutes, even with a configured secret. This
foundation only covers the current basic WB price method group.
The technical rollout fence SAAS_WB_SHARED_PRICE_GATE_READY is false until
persisted resumable price pagination, upload fallback, scheduler/UI freshness
and cooldown persistence fault handling are accepted; it is not an operator
switch. The single-page API exposes a bounded continuation for that work.
No service-token, verified extended-profile, content, promotions or Ozon
shared limiter is claimed in this slice.
Official source: https://dev.wildberries.ru/en/knowledge-base/articles/019d49a1-28ca-7735-bf2f-98210695abc7/wb-api-rate-limits
and https://dev.wildberries.ru/en/docs/openapi/item-management (2026-12-03).


## Resumable price inventory foundation

One generation per connected WB store, bounded to 100,000 curated price rows,
36 hours total age and six hours idle. Persist one page and continuation at a
time, reject duplicate nmIDs indicating offset drift, bind to connection and
rules version, preserve actual observation timestamps, discard on reconnect,
and purge expired temporary generations in the worker. Complete snapshots are
read-only evidence. No product-table mutations or trading decisions from a
partial generation. Offset pagination does not guarantee an atomic provider
snapshot even when no duplicates are detected. Integration into the worker's
price-protection path, per-page freshness/write authorization, status fallback
and seller-facing degraded state remain mandatory before the shared rate gate
can be enabled. Existing runtime path is unchanged.


The fenced basic-token first-free-import worker now advances one page per
cycle, keeps the cabinet locked and leaves the previous successful-check time
unchanged during partial scans. After complete prices and cards, publication
and readiness are atomic, and a card failure reuses the saved complete price
snapshot. No trial is granted or write submitted. Existing grants/protection
and per-page corrections still require a separately accepted flow. The
technical shared-gate fence is still false. Single-page complete imports may
deactivate missing old rows; a multi-page traversal conservatively retains
unobserved old rows, because WB offset pagination is not an atomic snapshot.


### Paid-store page observations and upload status continuation

Behind the same disabled rollout fence, a connected paid basic-token store
now publishes only each observed page and stages its local correction intents
in the same transaction as the continuation. A completed pass is not an
atomic provider snapshot; only a single short page may deactivate absent
products. Multi-page observations retain real timestamps, and seller UI
shows oldest active observation plus in-progress count. Manual all/selected
requests repeat until a complete pass finds no remaining observed excess;
unobserved selected products in a multi-page traversal are not silently
cleared. A staged price observation older than 35 minutes is rejected and
the scan restarted; this is a conservative technical age bound, not an
assertion about remote concurrency or a provider guarantee. Provider prices
can still change between read and write. The upload status source is
persisted across history/buffer fallback; one request per allowed window.
No global gate activation yet: ambiguous write outcome handling, durable
cooldown fault policy, verified provider profiles and runtime/load acceptance
remain necessary. No change to tariff/grant policy.


## Owner commercial controls — R5.3

Tariff-limit revisions attach to existing Standard/Smart offers. Blank limits
mean unlimited; drafts do not alter any grant or checkout. Explicit owner
activation applies to new connection admission and first catalog import;
existing connected stores/catalogs remain protected if over quota (visible
overage, no silent truncation). Minimum monitoring/campaign cadence is
separate from provider quota and cannot accelerate existing cooldowns.
The pre-trial initial admission uses Standard; expired grants remain subject
to the existing access gate.

Optional WB budget admission is separate from invoices. The cap is a
deliberately conservative upper bound: a whole package for each admitted
request (not shared-capacity netting). It is serialized with the starting
receipt, retains pending/unknown outcomes and releases known non-2xx
exposure. Monthly counters include only reserved attempts; earlier unreserved
traffic is shown as incomplete coverage. Unknown/unbounded WB methods are
denied under enabled budget control. Known free methods remain available;
Ozon price is unknown and excluded, not declared free. Emergency stop is an
explicit owner operation, not a seller charge. No configuration is enabled
by migration.

An explicitly selected monthly WB tariff cap is enforced even with the global owner budget switch disabled. Global service/customer/store caps apply only when the global switch is enabled; the emergency stop and verified free-method behavior are unchanged. Historical unreserved traffic remains visible, not retrospectively reserved.



## Uncertain WB discount writes

The documented POST /api/v2/upload/task is asynchronous: HTTP 200 or 208
with a positive upload ID permits subsequent status polling, not a local
success claim. WB processed/unprocessed state requires uploadID. No automatic
retry of a write on 5xx, connection loss, malformed or unexpected response,
or missing ID. Only definite documented rejections (400/401/402/403/429)
or a proven pre-network denial remove its unresolved intent. Read retries
keep their existing policy.

One operational journal row per verified provider store identity is created
on the independent usage connection before network and retains only internal
owner/store attribution, requested product IDs/discounts and the accepted
upload ID, not credentials or raw provider payload. A crash leaves the row
blocking further writes; known IDs restore local pending Upload atomically.
Existing confirmed IDs are never reset by a 208. Unknown outcomes or changed
owner/store association remain blocked; the affected protection cycle is
explicitly degraded. Other stores and independent reads remain available.
The owner console can release after explicit inspection in WB, no active
lease and at least 15 minutes; this is manual attestation, not provider proof.
It discards stale staged observations, preserves provider cooldown and
requires a new read, not a replay. A missing verified identity stops real
writes until reconnection; synthetic unscoped transport fixtures are exempt.

Official reference: https://dev.wildberries.ru/en/docs/openapi/item-management
(03.12.2026), Set Prices and Discounts, Processed/Unprocessed Upload State.
No activation of the shared rate rollout, provider call, or production deploy.
Remaining: durable provider cooldown fault recovery, broader verified quota
profiles, package-pool reconciliation, real provider and load acceptance.



## Registered WB signed price quota — local admission

Official WB API information and Item Management (03.12.2026):
https://dev.wildberries.ru/en/docs/openapi/api-information
https://dev.wildberries.ru/en/docs/openapi/item-management

Basic tokens without signing: 4/hour, 15-minute interval, burst 1.
Signed basic: 10/6s, 600ms interval, burst 5 for the price category.
WB documents a common service limit across its tokens. NoSale conservatively
reserves a service-wide window in addition to the existing seller window,
with 700ms spacing and no bursts. All price methods already used by the
client share the respective windows. Signed admission uses the actual
outgoing secret header, not mere stored configuration. Both windows are
atomic; denial spends neither; cooldown applies to both because the
provider header does not establish which scope was exhausted. Seller keys
are unchanged across token rotation, connection replacement and signing.
Response headers are processed before JSON decoding, including malformed
responses. Database failure while recording provider cooldown still needs a
durable fault fence; it is not claimed solved here.

Both rollout fences are OFF. A separate code-reviewed signed-profile fence
requires verified provider attribution and end-to-end scheduler acceptance;
without it the seller window remains 16 minutes even for signed traffic.
The scheduler cadence is deliberately unchanged in this slice. No actual
provider calls, secret activation, Ozon changes or production deployment.



## Durable rate observation fence

A real gated price request atomically reserves the seller and (when signed)
service windows with an unresolved observation UUID, before provider egress.
While that UUID is present, admission in either affected window is denied
even after the ordinary request interval. The pre-network marker survives
process/DB failure; response headers extend windows and clear the marker
in the same independent transaction. Successful WB responses (including
accepted upload IDs) are still returned if observation persistence fails;
the marker remains closed. Stale completion cannot clear a newer marker.
Unsent budget/journal denials clear only their own marker, keeping spacing.
A lost transport response with a working DB receives a one-hour local
fallback pause plus 5 seconds; an unknown outcome is not provider proof.
The 429 fallback and exhausted quota without a valid reset use the same
conservative hour. Valid retry headers are never shortened.

The owner's economics console lists pending request IDs by internal
customer/store. Explicit confirmation of completed provider work and
reviewed pause, at least 15 minutes after reservation, is required to
release a stranded marker. Release atomically audits and sets at least one
additional hour, preserving any longer stored pause. Retention never
purges pending windows. This trades availability for safety and does not
automatically establish provider quota. Signed request headers serialize
until durable observation (not the whole body). Both rollout fences remain
OFF; no live WB traffic, secret activation or production deploy.


## Owner reconciliation of shared WB packages (#142)

No verified provider report format or automatic import is assumed. The owner
may manually attest package units and/or actual charged kopecks from the WB
company profile for a completed Moscow-date interval (up to 30 days, start
within 60 days). Empty and zero are different. An immutable local snapshot
compares signed WB receipts for that package across all sellers, replaying
30 days of warm-up with the same package-opening helper as the existing
report. It exposes modeled opening count, liability and remaining capacity
at period end; unknown history, truncated samples and absent observations
suppress numerical comparisons as applicable. Unknown signed pricing cannot
be assigned to a package, so conservatively makes reconciliation incomplete.
A warm-up initialized with zero remaining is an estimate, not guaranteed
provider capacity. Provider values are owner-entered, not authenticated API
statistics. Free transition charges may legitimately differ from opening
liability. Repeated identical submissions are idempotent; corrected values
create a new audited snapshot. Only last 30 observations displayed, no
summing overlapping periods or raw provider payload retention. No provider
balance is invented, no budget admission or commercial price changes.


## Iteration 01: Standard operational acceptance

The worker filters effective plan capabilities before the queue, reserves up
to ten priority slots for unresolved uploads/staged corrections, and fills
remaining slots by oldest due time; actual admission is limited to 20
stores per cycle, and leases start at claim time. Failure and incomplete
upload phases no longer overwrite the last successful observation. UI
manual requests preserve an existing failure pause. No accelerated WB
profile is activated by these source changes.

New metering receipts retain the existing verified pseudonymous WB store
identity, so a store cap includes subsequent connections for the same
verified identity. Historical receipts without that key count by their
original internal store ID; deleted historical connections cannot be
reconstructed. Ozon has no invented price or identity-based WB budget.
Existing conservative full-package per-request admission is preserved;
estimated remaining package capacity is not proof of available funds.

Hourly worker evaluation emits deduplicated monthly warnings through the
existing notification outbox, using actual reserved exposure, explicit
service/customer/store caps and active tariff cap. Owner notices contain
no seller data; seller notices refer only to their own account/store and
do not assert payment liability. Notification consent/preferences and
existing outbox delivery remain respected. Budget exhaustion still uses
the ordinary error path; no artificial fresh timestamp.

The read-only release checker now targets Standard 599 RUB, Smart hidden,
WB only (Ozon compatibility preserved). It distinguishes local readiness
from provider attribution, real seller onboarding/payment/refund, external
restore and runtime acceptance. A configured secret, local 2xx, selected
catalogue and green CI are not public GO. The signed and shared limiter
fences remain OFF until authorized live verification.

The signed scheduler uses the verified/signable profile only when both
technical fences are on: continuation phases use a local 5-second cadence,
complete scans retain the configured commercial interval, and transport
admission remains authoritative. The basic gate additionally covers the
exact existing Listings and Calendar read methods in separate groups.
Official Listings limit is 80/min (750ms); local spacing is one second.
Calendar list/details unsigned basic limit is 1/hour (65min local), signed
10/6s (700ms local). The more restrictive calendar rule is applied to
nomenclatures too. Service-wide signed keys are separate by group. No
new WB mutation method or token category is enabled. Promo refresh preserves
provider backoff and discards a late result on connection/version change.
Official references verified 03.12.2026:
https://dev.wildberries.ru/en/docs/openapi/item-management (Listings, Prices)
https://dev.wildberries.ru/en/docs/openapi/promotion (Promo Calendar)
https://dev.wildberries.ru/en/docs/openapi/api-information (service limits).


## Iteration 01: catalog continuation and credential health

Fenced basic WB content reads now persist a separate bounded cursor generation
and normalized metadata per store, ten pages at most per worker cycle.
Previously committed pages survive quota deferrals, process restart and
transport failure; duplicates, invalid cursors, changed rules or connection
reject publication. Initial catalog opens only after completed price and card
generations. Existing paid price checks retain priority; partial metadata
does not overwrite prices or mark metadata fresh. Legacy non-fenced reads
retain complete traversal semantics. Metadata publication uses batched
updates; expired staging is removed by bounded retention. Initial price
observations retain their real timestamps; metadata progress does not
extend the maximum age of the price generation.

Local JWT exp is parsed without exposing claims/credentials or asserting
provider validity. A definite expired timestamp prevents new WB requests;
unknown exp is not treated as valid or expired. Hourly reminders seven days
before expiry and at expiry reuse the tenant-scoped notification outbox,
deduplicated per expiry/stage; old connection results cannot publish after
rotation. Seller settings show claimed expiry; dashboard shows stale price
coverage and expired-key state separately from enabled control. WB catalog
pagination exposes all filtered rows instead of silently limiting access
to the first 500. Shared and signed rollout fences remain OFF.

## Budget opening preflight (#142)

`python manage.py nosale_wb_budget_preflight` reports existing calendar-month local conservative exposure before an owner rollout. Include unreserved and underreserved receipts, known successful units, bounded pending outcomes, missing price/entity evidence, stable provider-store attribution, prior-month unresolved receipts (retained ledger only), and headroom for service/customer/store caps. Aggregate per-request upper costs, never pooled package savings. Unknown or truncated evidence and omitted opening liability block the local release gate even when all caps have been configured. No backfill, reservation rewrite, admission change, new network request, automatic stop or activation. A local pass is not provider reconciliation or permission to launch. `--require-local-ready` is a strict diagnostic exit code. The current runtime still counts only explicit reservations: resolve opening coverage and external settlement before enabling it. This report does not prove lifetime package carryover or actual charges.

### Owner activation interlock (#142)

Before arming or tightening positive global/service/customer/store caps or positive tariff API caps, the existing owner POST acquires the same singleton row lock used by WB receipt admission and checks opening coverage/headroom in the transaction. A rejected action neither saves policy/selection nor rewrites historical receipts. No new UI component or pricing setting. Explicit emergency stop, zero cap, raising an existing positive cap, and removing restrictions remain available; re-arming positive global caps after emergency stop rechecks evidence. Tariff caps independently use service-wide opening evidence because plan membership may change. Local evidence is necessary, not sufficient for external provider acceptance. No automatic activation, no provider balance assumption, and no use of hard per-request reserves in subscription pricing.


### Month boundary and unresolved request exposure (#142)

Admission, budget notices, opening preflight and legacy opening coverage now share a conservative monthly exposure window. A retained request started before the current month remains in that window if its provider outcome is unknown or its completion crosses the boundary. A completed request wholly before the month does not consume new allowance. A crossing request may conservatively count in both periods; this is not double provider billing or a settlement statement. A prior potential liability without a recorded reserve blocks new paid admission in the affected active cap scope, rather than silently using zero. Existing 90-day receipt retention remains; no inference about older deleted data. The package forecast is still grouped by request start; its shadow reserve is not the admission window. No actual provider charges, new caps, or settings are published.
