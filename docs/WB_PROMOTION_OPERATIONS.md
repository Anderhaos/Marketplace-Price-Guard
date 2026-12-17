# #179 — Ordinary promotion enrollment from the campaign

The existing seller-owned WB campaign dialogue now offers selection of saved
regular-promotion candidates that are in bounds by the current local rules.
Only an active campaign with recent candidate evidence, eligible profile,
network/access, no active price job or unresolved provider write can offer
selection. The displayed cohort is bounded to the existing first 100 rows;
the catalogue link retains full existing selection functionality.

No new provider action or alternate write pipeline. POST to the existing
price-edit preview endpoint; exact signed preview, consent, queued job,
fresh provider terms, shared write journal, grant/token/rule revalidation,
upload receipt and actual membership readback remain authoritative. Browser
selection is not authorization. Stale/invalid terms, unsafe products, foreign
IDs and unavailable profiles fail closed. No auto-promotion write or exit.

The existing preview returns to the Promotions route only for an explicitly
named internal destination (no arbitrary return URLs). The same page shows
the last ten seller-initiated promotion operations for its selected store,
including an active operation; status and per-item result are historical
database evidence. Before sending, the same cancellation endpoint is
available; after sending, cancellation is unavailable and cannot succeed
through crafted POST. A bounded local status poll observes the existing
authorized status endpoint without issuing provider requests. It does not
discard an open dialogue or unsubmitted selection.

Regression coverage: direct selection, rejected rows, exact preview and
confirmation, queued cancellation, late cancellation denied, submitted
versus confirmed actual membership, scope isolation, stale/auto/unsigned
campaigns. Existing isolated browser price-editor fixture exercises both
catalogue and direct-dialog flows at 1365, 390 and 320 px; no WB writes.
This is source functionality, not live provider acceptance, commercial
activation or rollout of the pending #142 candidate.

Late preflight and membership responses are fenced by the original account
lease and persisted operation phase. A replaced/expired lease or newer job
progress cannot publish a result or authorize a send. Upload state is re-read
under the phase lock before publishing participation. Regression tests cover
late responses, stale ready workers and upload state changes. No provider
write, retry policy, commercial setting or rollout flag is changed.
