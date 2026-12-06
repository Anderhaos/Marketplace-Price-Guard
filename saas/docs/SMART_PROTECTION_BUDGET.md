# Protected base-budget headroom (#153 / #142)

Owner-configured percentage of the existing service/customer/store/effective
tariff caps is unavailable to additional paid Smart requests. Default 0
(disabled); enabling a nonzero percentage requires enabled service budget and
positive cap. Optional admission uses the same serialized singleton policy and
total existing reservations (not an independent ledger). Formula:
optional ceiling=floor(cap*(100-percent)/100). Base consumption also reduces
available optional capacity; conservative unused reserve is not released.
Verified-free calls unaffected. Unknown prices remain blocked by existing
budget policy. Unknown transport outcomes retain the existing reservation.
The configured reserve is not an unlimited guarantee: base operations still
respect hard caps and provider rate windows; historical unmetered traffic
remains unaccounted. No rate scheduling or live provider SLA claim.

Server-only classification: dedicated advertising, analytics, supplies,
feedback, card schema/error/update, targeted card reads, and new Smart
agent-owned queued/ready jobs (trusted context, not a seller field). Standard
shared finance/calendar audits and normal price/inventory/manual operations
remain base. Existing sent agent jobs/readback/journal recovery remain base to
avoid abandoning known writes. A priority-only pre-network denial terminates
the unsent Smart job rather than repeatedly delaying the guard worker.
Other errors and uncertain writes follow the existing recovery path. Rate
reservations may still impose a cooldown even when a request was not sent.

No changes to Standard offer, actual policy settings or production. Owner
must explicitly choose reserve using real observed cost and controlled rollout.
Synthetic concurrency tests and scenario/readiness support; live acceptance
remains separate.
