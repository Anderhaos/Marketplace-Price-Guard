# Private Owner MCP — first read-only slice

Separate from the seller MCP; no new resources in the default Compose project.
The optional `owner-mcp` profile binds only to host loopback 8100. Keep
`NOSALE_OWNER_MCP_READY=False` until independent security review and runtime
acceptance. No public ingress or nginx mapping. For an authorized owner client,
use an existing authenticated SSH tunnel to loopback; do not forward seller
credentials. The owner access page requires active staff+superuser, PIN enabled,
fresh email step-up (5 min), CSRF; token TTL <=10 min and <=60 calls.
One active token per owner, digest only; session revocation/password change/
role removal/expiry are checked on each call. Issue/rotation/revocation and
accepted tool outcomes are audited without arguments or raw tokens.

Six tools return fixed, bounded local summaries. No raw logs, SQL/shell,
secrets, product rows, other sellers' trading actions, live WB/bank/AI calls
or release authorization. No host Docker socket. Actual worker/container
health and offsite restore remain separate verified evidence; do not infer
health from configured flags. API aggregates are estimates, not provider bills.

Remaining #185: independent review, private client protocol acceptance,
sanitized operational receipts and narrowly controlled administrative actions
with separate explicit approval, backup/release integration via existing pipeline.
No activation, deployment, new VPS, tariff changes or public Seller MCP in this slice.


## Controlled notification proposals (#192)

The second gate `NOSALE_OWNER_MCP_ACTIONS_READY` remains false. An owner
must opt in at issuance to the additional `nosale:owner:propose` scope.
The MCP tool accepts only three fixed boolean notification switches, with a
UUID4 idempotency key. It creates a five-minute proposal bound to the exact
grant and configuration revision, never performs the operation. Only a
freshly email-verified owner in the same live session can confirm through
CSRF-protected web POST, with an explicit confirmation checkbox. Changes to
the configuration, grant rotation/revocation, expiry or logout invalidate
approval. Cancellation is available independently of the proposal gate
for the owning owner. One setting changes atomically with audit and admin
LogEntry; no queued provider operation, seller trade, billing or deploy.
"Applied" means the database policy changed, not that any background delivery
or already-running job has stopped. No additional service or resources.


## Runtime observations (#194)

`owner_runtime_evidence` reads one small, root-owned, non-writable,
strict-schema JSON file from the existing five-minute host monitor. Only
the optional owner MCP container mounts its directory read-only; the seller
MCP, web and workers do not receive it. No Docker socket, shell, raw journal,
private config or backup directories are mounted. The file is atomically
published by the root monitor, and missing, malformed, future or >15-minute
old samples are unavailable. A failed publish cannot suppress existing
owner alert processing.

Docker health is an observed state, not a live promise. The backup result
separates timer, service, local checksum and the exact latest systemd
invocation's encrypted cloud restore/compare marker matching the local
archive. This is not a decrypted PostgreSQL restore drill. Checkout SHA
and tracked cleanliness are separate from actual running container/image
IDs; without a separately verified runtime source receipt no deployment
provenance or release authorization is claimed. No public activation.

An authorized operator may run the one-time host command
`python3 saas/deploy/nosale-release-evidence.py EXPECTED_ACCEPTED_SHA`
**after** the established deploy and runtime smoke. It compares all tracked
app files copied by the existing Dockerfiles (Git blob hashes, no contents
leave containers) across web, Guard, notification, reconciliation and
Seller MCP containers. It requires the exact clean tracked checkout,
healthy services and stable container/image IDs before/after. An atomic
root-owned proof is bound to these IDs, same checkout and a maximum age of
seven days; failures invalidate the previous proof for that verification.
This is a past source-file comparison, not full image attestation,
CI/review evidence, extra-file integrity, host safety or release approval.
No periodic docker exec, no deployment endpoint and no new service.


## Private native client transport (#196)

The optional owner process refuses startup while its reviewed readiness
gate is disabled. Production HTTP app and TCP tests use the same
transport: stateless MCP v2, bounded body, only the Host
`127.0.0.1:8100` or `localhost:8100`, no browser Origin (including
same-origin), no trusted forwarded headers. The Compose binding is
host loopback only. Native SDK tests use real TCP on a reserved ephemeral
loopback socket (the intended Host header is unchanged). No fake
verification, no production DB, no public endpoint.

**Activation runbook — not executed by this code change.** After independent
review, accepted deployment with owner gate intentionally enabled, and
existing monitor receipt verified, an authorized operator checks that only
host loopback 8100 is published and no nginx/public route exists. Use an
existing SSH account and verified host key:

    ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8100:127.0.0.1:8100 APPROVED_SSH_HOST

Use the native SDK/compatible local MCP client against
`http://127.0.0.1:8100/mcp`. Fresh owner email verification issues a
short-lived diagnostics-only bearer by default. Supply it in the
Authorization header from a private in-memory credential input; do not
paste into chat, URLs, shell history, config committed to Git or logs.
Verify tools/list, system/queue/runtime evidence, no unauthorized proposal
scope, and 401 after web revocation; close the tunnel. A remote/cloud
client cannot reach this local endpoint merely by specifying its URL.
Do not enable public ingress to make a client compatible. Actual
production SSH acceptance is not implied by the local TCP regression.
