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
with the WB tariff basis described below. Selecting a formula row
alone cannot authorize payment or satisfy release readiness. The public
fixed offer/trial disclosure already exists and is not redesigned here.
Controlled beta is a local baseline check, not a provider cadence/SLA.
Production approval, provider reconciliation, independent review and
real payment/enrollment acceptance remain separate.

Tests: existing verified owner/admin boundaries, provider calls forbidden,
diagnostic POST refused, exact formula scope mismatch, no public GO.
No migration, pricing, flags, provider write, or payment changes.


## Scoped owner acceptance register (#12)

The verified owner may append an acceptance or withdrawal for provider attribution/pricing, real seller onboarding, card/SBP/refund, ordinary promotion membership, legal and support. A specific NoSale GitHub issue/PR comment with redacted factual evidence is required; the form does not fetch or independently validate it. No arbitrary URL, raw financial data or seller credentials. The server captures the relevant current price/secret generation, rollout fences, contract/limit revisions and acquiring configuration; a changed scope or withdrawal cannot silently reuse the previous approval. Latest entry wins; older records remain immutable. Reports as of an earlier time do not include later attestations. Status is explicitly owner-attested, not independent review or provider-verified. CI/review, SaaS registration and offsite restore cannot be granted by this form. All existing local checks and explicit public GO gate remain; no subscription, seller, WB, provider or payment mutation, no seeded receipts. The last confirmed technical deployment evidence is updated to #264, not misrepresented as commercial acceptance.

## 17 Dec 2026 · WB-only tariff and independent release review (#12, #229)

The commercial formula check requires a validated paid or refunded payment snapshot
for the selected policy and current effective WB price. A fixed price, draft, selection
alone, pending link, mismatched source, or obsolete bands cannot pass. Operator review
and actual card/SBP acceptance remain separate. Only WB synchronization is priced.

The host operator checks the final commit's Actions run, independent review, rollback
and live smoke results. Record redacted evidence in issue #12. After a successful
tracked-source comparison and a fresh healthy monitor sample, install a root-owned
regular file /var/lib/nosale-owner-evidence/standard-review.json atomically (0644,
directory not group/world writable). Never include secrets. The web mount is read-only.
The file is an operator attestation, not a GitHub API verification. Its independent
reviewer must be a different person from the implementer. Record numeric GitHub IDs
and comment IDs, not account names. Do not generate an approval from CI alone.

Required fields: integer version 1, sha (40 lowercase hex), verified_at (epoch seconds
from release.json), accepted_at (epoch seconds at or after verification), ci_run,
review_comment, rollback_comment, runtime_comment, reviewer_id, implementer_id, and
checks. The checks object requires django-tests, postgres-tests and browser-e2e
with value success, independent_review with value approved, rollback and runtime
with value verified. No extra fields. Remove the file to withdraw approval.
A changed SHA, container mismatch, refreshed comparison timestamp, stale or unhealthy
monitor report or untrusted receipt invalidates the evidence. No approval through the
owner form. This never grants authorization for public sales.

### Controlled formula checkout

Use the operator command in the web service. Omitting --apply validates the transition without changing data. Only an authorized operator may apply it after checking the actual owner decision and approved terms. The link is a reference, never a signature. Keep the operator log and redacted GitHub receipt. No automatic transition on deployment.

- pilot --revision N --seller ID [--seller ID ...] --owner-decision URL selects a complete, approved WB formula for the named active sellers. Requires a fresh operator review, functioning core configuration, verified price, a complete per-seller quote and no outstanding payable pilot invoices. Run with python manage.py nosale_standard_rollout followed by those arguments. Use this only in the agreed pilot window. New fixed-price purchases and nonpilot Standard purchases will stop. Outstanding links and existing grants remain valid.
- freeze --revision N --owner-decision URL blocks new purchases while keeping the selection. Never delete the selection to stop sales. Previously issued payment links are not cancelled.
- public --revision N --owner-decision URL requires an active pilot, all current readiness checks and a distinct owner GO comment in issue #12. Issue URLs must point to a specific comment. No command sends payments or calls WB. No automatic revision switch.

Migration 0037 defaults to closed. A database downgrade to 0036 loses the pilot restriction, so **disable Standard checkout and reconcile outstanding payments before reverting**. Never run old checkout code against a pilot selection with sales enabled. Prefer the freeze operation for an operational stop.
