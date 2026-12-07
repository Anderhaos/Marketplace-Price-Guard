# R5.3 #223 — fair scheduling and observed freshness
- Two existing lanes retained: maximum 10 urgent confirmations/manual/staged intents, then all remaining eligible accounts to the 20-claim cycle cap. Per-customer window ranking in each lane prevents a legacy multistore customer from taking all same-deadline slots when others are eligible. Oldest due within round; existing durable leases, access, and rate-window gates remain authoritative, no acceleration by configuration alone. Not a real-time throughput guarantee.
- A no-op result never marks a successful price read or first import and does not erase pending requests/error or overwrite protection state.
- WB catalogue shows counts of observed prices inside the configured seller/plan target vs stale or unavailable prices; per-card timestamps and filter. Target is not a guaranteed provider interval; an enabled toggle is not proof of protection. No change to Ozon dashboard or seller cadence.
- Scheduled calendar reads use optional budget headroom, not the critical reserve. Local admission deferral is not a provider 429; upstream cooldown remains in force. Existing confirmed writes/receipt reconciliation unchanged.
- No production configuration or commercial activation. No live requests in tests.

The synchronous legacy web path also preserves failed/no-op evidence. Smart's existing advisory age metric uses the same configured target. Ozon treats a stale-filter URL as all products; no new Ozon freshness promise.

Explicit prices_observed (completed even if empty or no correction required) differs from False (no observation); prices_observed_pending retains concurrent intents and does not claim a write. Browser first-import and empty-catalog regression remain mandatory.
