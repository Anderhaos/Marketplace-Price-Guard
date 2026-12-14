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
but complete resource-cost source is not available; selecting a formula row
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
