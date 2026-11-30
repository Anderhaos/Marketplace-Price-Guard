#!/usr/bin/env bash
# Direct NoSale Moscow VPS -> personal Yandex Disk. No intermediate servers.
# PostgreSQL and SaaS env are encrypted with the pre-existing PUBLIC GPG key,
# then the already encrypted files are stored in restic's encrypted Yandex repo.
set -euo pipefail
umask 077
test "$(id -u)" -eq 0
: "${NOSALE_GPG_RECIPIENT:?}"
: "${NOSALE_GPG_HOME:?}"
: "${NOSALE_PRIVATE_ENV:?}"
: "${NOSALE_DB_CONTAINER:?}"
: "${NOSALE_LOCAL_ROOT:?}"
: "${RESTIC_PASSWORD_FILE:?}"
: "${RCLONE_CONFIG:?}"
[[ "$NOSALE_GPG_RECIPIENT" =~ ^[A-F0-9]{40}$ ]]
[[ "$NOSALE_DB_CONTAINER" =~ ^[a-zA-Z0-9_-]+$ ]]
test -s "$NOSALE_PRIVATE_ENV"
test -r "$RESTIC_PASSWORD_FILE"
test -r "$RCLONE_CONFIG"
test -d "$NOSALE_GPG_HOME"
test -d "$NOSALE_LOCAL_ROOT"
test "$(stat -c %a "$NOSALE_LOCAL_ROOT")" = 700

# Never put a private OpenPGP decryption key on the production server.
if gpg --homedir "$NOSALE_GPG_HOME" --batch --list-secret-keys --with-colons 2>/dev/null | grep -q '^sec:'; then
    echo "REFUSE: GPG private recovery key on production" >&2
    exit 2
fi
FPR="$(gpg --homedir "$NOSALE_GPG_HOME" --batch --with-colons --list-keys "$NOSALE_GPG_RECIPIENT" 2>/dev/null | awk -F: '$1=="fpr" {print $10; exit}')"
test "$FPR" = "$NOSALE_GPG_RECIPIENT"

exec 9>"$NOSALE_LOCAL_ROOT/.yadisk-backup.lock"
flock -n 9 || { echo "NOSALE_YADISK_ALREADY_RUNNING"; exit 1; }

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
STAGING="$NOSALE_LOCAL_ROOT/.$STAMP.partial"
SNAP="$NOSALE_LOCAL_ROOT/$STAMP"
test ! -e "$STAGING"
test ! -e "$SNAP"
mkdir -m 700 "$STAGING"
VERIFY=""
cleanup() {
    if [[ -n "$VERIFY" && -d "$VERIFY" ]]; then rm -rf -- "$VERIFY"; fi
    if [[ -d "$STAGING" ]]; then rm -rf -- "$STAGING"; fi
}
trap cleanup EXIT
GPG=(gpg --homedir "$NOSALE_GPG_HOME" --batch --yes --no-tty
     --trust-model always --recipient "$NOSALE_GPG_RECIPIENT" --encrypt)
echo "NOSALE_LOCAL_ENCRYPTED_DUMP_START=$STAMP"
docker exec "$NOSALE_DB_CONTAINER" sh -lc 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' |
    "${GPG[@]}" --output "$STAGING/postgres.dump.gpg"
"${GPG[@]}" --output "$STAGING/saas.env.gpg" "$NOSALE_PRIVATE_ENV"
printf 'format=nosale-openpgp-v1\nrecipient=%s\n' "$NOSALE_GPG_RECIPIENT" > "$STAGING/FORMAT"
(cd "$STAGING"; sha256sum postgres.dump.gpg saas.env.gpg FORMAT > SHA256SUMS; sha256sum --status -c SHA256SUMS)
test ! -e "$STAGING/postgres.dump"
test ! -e "$STAGING/saas.env"
mv "$STAGING" "$SNAP"

export RESTIC_PASSWORD_FILE RCLONE_CONFIG
REPO=rclone:yadisk:NoSale
echo "NOSALE_CLOUD_UPLOAD_START=$STAMP"
restic -r "$REPO" backup --host nosale-prod-msk --tag direct-prod-to-yandex \
    "$SNAP/FORMAT" "$SNAP/SHA256SUMS" "$SNAP/postgres.dump.gpg" "$SNAP/saas.env.gpg"
LATEST_ID="$(restic -r "$REPO" snapshots --json --host nosale-prod-msk --tag direct-prod-to-yandex --latest 1 |
    python3 -c 'import json,sys; a=json.load(sys.stdin); assert a; print(max(a,key=lambda x:x["time"])["id"])')"
VERIFY="$(mktemp -d /var/tmp/nosale-cloud-verify-XXXXXX)"
restic -r "$REPO" restore "$LATEST_ID" --target "$VERIFY" --verify >/dev/null
SUBDIR="${SNAP#/}"
for f in FORMAT SHA256SUMS postgres.dump.gpg saas.env.gpg; do
    cmp "$SNAP/$f" "$VERIFY/$SUBDIR/$f"
done
(cd "$VERIFY/$SUBDIR" && sha256sum --status -c SHA256SUMS)
echo "NOSALE_DIRECT_YADISK_VERIFIED=$STAMP SNAPSHOT=${LATEST_ID:0:8}"
