# Smart scenario economics (#153 / #141 / #142)

Owner-only existing Economy / Calculator / Smart. Pure 30-day scenario with explicit
paid customer count, stores/customer, products/store, Standard price/card refresh
and single-entity write assumptions, plus per-method additional calls/average and
maximum billed units for the same 26 WB method registry. Shared package pooling,
zero initial open capacity, no duplicate Standard package rounding. Separate
conservative per-request reserve (full package, using explicit maximum), not a
provider invoice. Additional entity maxima are unverified assumptions; this model
does not bypass runtime API budget's stricter selectors or provider rate gates.
Missing pricing or expected units blocks the total. Costs of AI/STT and overhead
and fees explicitly entered; empty is unknown, 0 is explicit assumption. Local
AI/STT configured reservations separately shown. Tariff price is a scenario input,
never changes offers. Compares store/product quota, assumed price frequency, API
caps, chat/STT monthly volumes against daily caps times 30; not scheduling proof.
No actual expense, profit, policy activation, or commercial GO. Real measured
cost and complete traffic inventory remain acceptance prerequisites.
