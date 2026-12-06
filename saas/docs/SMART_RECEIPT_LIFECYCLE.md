# Smart receipt lifecycle (#153 / #159)

ORM proposal deletion, including account/user cascade, erases detached encrypted
card plans before SET_NULL. Only definitely unsent prepared/ready receipts
without a send timestamp become cancelled. Sending/submitted/unknown and
reply moderation/confirmed/rejected fences survive. Data migration erases
previously detached plans and cancels old orphan unsent fences; erasure is
irreversible. Existing identifiers/hashes required by deduplication are retained.
No network call, resend, automatic resolution, or reset of an uncertain fence.

Reader or writer rotation / writer-only revoke cancels and deletes definitely
unsent content/reply proposals under the existing customer lock, preserving
sent proposal evidence for authorized readback. Full reader revoke deletes
content/reply proposals and snapshots; signal handles the plan. Active
card/reply operations are displayed before recent history. Owner readiness
blocks orphan unsent fences and detached encrypted plans; no raw identifiers
or payload in owner report.

Scope: Django ORM deletion, not direct database SQL or historical backups.
Existing advertising snapshot revoke retains existing proposal audit history
and sent fence; no expansion of its permission. An orphan uncertain write
still requires manual investigation in WB; there is no automated release.
No rollout or production changes.
