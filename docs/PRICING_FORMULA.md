# Pricing Engine (#229), stage 1: draft configuration

Owner decision 08 Dec: replace the unpublished fixed S/M/L grid, not the existing payment/access ledger.
Formula: base × package coefficient × scale coefficient + automatically sourced resource costs × resource markup.
Owner-only immutable drafts: 5 settings (base, package coefficients, ascending catalogue thresholds, markup, upward tolerance).
No approved new price or coefficients are seeded. Initial form suggests current Standard base, identity bands, 1.5 markup and 15% tolerance; owner can change these. No public activation or checkout path in this slice.

Preview uses the existing selected effective WB catalogue and the complete server-observed seller inventory; synthetic rows are labelled scenarios. Scheduled read estimate pools packages for 30 days, zero opening capacity, no quota guarantee. Other cost families are explicitly unknown; full quote is unavailable, no manual expense fields. For actual catalogue, require verified identity and completed non-reconnecting import; count both marketplaces, no seller-entered SKU total. Unsupported costs never become zero.

Next stage: complete resource forecast and provider reconciliation; separate hard-budget package accounting (#142); then server-authoritative quote fingerprint, versioned checkout/immutable payment snapshot + grant baseline, renewal and notification on > tolerance. Do not silently charge, downgrade or disable protection. No production config/tariff change or payment call.

## Stage 2 (#231): source-derived Standard API forecast

Owner preview for a verified current catalogue includes the planned full-price/card reads, selected priority workloads and a scheduled calendar list floor. It also reads the last 30 days of metered Standard methods scoped to both customer and verified provider identity, including price writes, calendar traversal and receipts. Reprice with the selected effective WB revision; historical response/request units require compatible old charge shape. Unknown outcomes can use recorded bounded maxima; missing/unbounded units, unsupported methods and truncated history are explicit. No history extrapolation. For each store and method use max(planned, observed upper) then pool once by package. This is a known subtotal, not a complete forecast or actual charge. A calendar list floor does not predict details, cohorts or user-triggered writes. No source for infrastructure/other marketplaces is fabricated.

Compare current-month per-request hard reserve with existing scoped package projection. No admission changes or relaxation, no new price publication, no checkout. Keep full cost unknown until all required cost sources and workload assumptions are accepted; never treat missing costs as free. Package expiry and provider settlement need separate validation before changing hard reserve.
