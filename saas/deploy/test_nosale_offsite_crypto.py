"""Regression tests for NoSale's public-key encrypted offsite format."""
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

SCRIPT = Path(__file__).with_name("nosale-backup-offsite.sh")


def gpg(home, *arguments, stdin=None):
    return subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--yes", *arguments],
        input=stdin, capture_output=True, check=True, timeout=45,
    )


class EncryptedBackupContractTests(TestCase):
    def test_direct_yandex_contract_requires_public_only_key_and_ciphertext(self):
        script = SCRIPT.read_text(encoding="utf-8")
        for required in (
            "NOSALE_GPG_RECIPIENT:?",
            'test "$FPR" = "$NOSALE_GPG_RECIPIENT"',
            '"$STAGING/postgres.dump.gpg"',
            '"$STAGING/saas.env.gpg"',
            'test ! -e "$STAGING/postgres.dump"',
            'test ! -e "$STAGING/saas.env"',
            "sha256sum --status -c SHA256SUMS",
            'if gpg --homedir "$NOSALE_GPG_HOME" --batch --list-secret-keys',
            'REPO=rclone:yadisk:NoSale',
            'restic -r "$REPO" backup',
            'restic -r "$REPO" restore',
            'cmp "$SNAP/$f" "$VERIFY/$SUBDIR/$f"',
        ):
            self.assertIn(required, script)
        for obsolete in (
            "NOSALE_OFFSITE_HOST", "NOSALE_OFFSITE_USER", "REMOTE_PARTIAL",
            "rsync ", "ssh -i", "77.221.153.51",
        ):
            self.assertNotIn(obsolete, script)

    def test_current_production_backup_unit_has_no_intermediary(self):
        service = SCRIPT.with_suffix(".service").read_text(encoding="utf-8")
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("EnvironmentFile=/etc/nosale-yadisk/backup.env", service)
        self.assertIn("WorkingDirectory=/opt/nosale/source/saas", service)
        self.assertIn(
            "ExecStart=/usr/bin/bash /opt/nosale/source/saas/deploy/nosale-backup-offsite.sh",
            service,
        )
        self.assertIn("/opt/nosale/secure-backups/offsite", script)
        self.assertIn("/opt/nosale/source/saas/.env", service + script)
        self.assertNotIn("/etc/nosale-saas/offsite.env", service)
        self.assertNotIn("NOSALE_OFFSITE_SSH_KEY", service + script)

    @skipUnless(shutil.which("gpg"), "GnuPG required for crypto integration test")
    def test_public_only_encryption_and_independent_private_key_recovery(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            private_home = base / "private"
            public_home = base / "public"
            private_home.mkdir(mode=0o700)
            public_home.mkdir(mode=0o700)
            identity = "NoSale Fixture <no-reply@example.test>"
            gpg(private_home, "--pinentry-mode", "loopback", "--passphrase", "",
                "--quick-generate-key", identity, "rsa2048", "encr", "0")
            key = gpg(private_home, "--armor", "--export", identity).stdout
            gpg(public_home, "--import", stdin=key)
            self.assertEqual(gpg(public_home, "--list-secret-keys", "--with-colons").stdout, b"")
            plaintext = b"synthetic database dump and fake config; no credentials"
            ciphertext = gpg(public_home, "--trust-model", "always",
                             "--recipient", identity, "--encrypt", stdin=plaintext).stdout
            self.assertNotIn(plaintext, ciphertext)
            cannot_decrypt = subprocess.run(
                ["gpg", "--homedir", str(public_home), "--batch", "--decrypt"],
                input=ciphertext, capture_output=True, timeout=30,
            )
            self.assertNotEqual(cannot_decrypt.returncode, 0)
            restored = gpg(private_home, "--decrypt", stdin=ciphertext).stdout
            self.assertEqual(restored, plaintext)
