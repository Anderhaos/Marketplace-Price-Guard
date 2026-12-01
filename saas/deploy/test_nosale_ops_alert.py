"""Isolated operational alerts test; no actual Docker or network calls."""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

file_path = Path(__file__).with_name("nosale-ops-alert.py")
spec = importlib.util.spec_from_file_location("nosale_ops_alert", file_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class OpsAlertTests(TestCase):
    def test_transient_failure_and_recovery_do_not_send(self):
        state = mod.empty_group()
        state, mail = mod.monitor("services", ["mpnosale-saas-web-1: starting"], 1000, state)
        self.assertIsNone(mail)
        state, mail = mod.monitor("services", [], 1300, state)
        self.assertIsNone(mail)
        self.assertFalse(state["alerted"])

    def test_persistent_failure_and_recovery(self):
        state = mod.empty_group()
        state, mail = mod.monitor("services", ["mpnosale-saas-web-1: starting"], 1000, state)
        self.assertIsNone(mail)
        state, mail = mod.monitor("services", ["public NoSale health endpoint unreachable"], 1300, state)
        self.assertIn("Авария сервисов", mail[0])
        state.update(alerted=True, pending_since=None)
        for now in (1600, 1900, 2200):
            state, mail = mod.monitor("services", ["public NoSale health endpoint unreachable"], now, state)
            self.assertIsNone(mail)
        state, mail = mod.monitor("services", [], 2500, state)
        self.assertIsNone(mail)
        state, mail = mod.monitor("services", [], 2800, state)
        self.assertIn("Сервисы восстановлены", mail[0])

    def test_backup_is_separate_and_mail_failure_can_retry(self):
        state = mod.empty_group()
        state, mail = mod.monitor("backup", ["most recent offsite backup service failed"], 1000, state)
        self.assertIsNone(mail)
        state, mail = mod.monitor("backup", ["most recent offsite backup service failed"], 1300, state)
        self.assertIn("Ошибка резервного копирования", mail[0])
        self.assertNotIn("Авария сервисов", mail[0])
        # Without a mail acknowledgement the same transition remains pending.
        state, retry = mod.monitor("backup", ["most recent offsite backup service failed"], 1600, state)
        self.assertEqual(mail, retry)
        state.update(alerted=True, pending_since=None)
        state, mail = mod.monitor("backup", [], 1900, state)
        self.assertIsNone(mail)
        state, mail = mod.monitor("backup", [], 2200, state)
        self.assertIn("Резервное копирование восстановлено", mail[0])
        self.assertEqual(mod.issue_group("public NoSale health endpoint unreachable"), "services")
        self.assertEqual(mod.issue_group("latest completed offsite backup is missing or stale"), "backup")

    def test_old_sample_does_not_confirm_failure(self):
        state, mail = mod.monitor("services", ["public NoSale failed"], 1000, mod.empty_group())
        state, mail = mod.monitor("services", ["public NoSale failed"], 3000, state)
        self.assertIsNone(mail)

    def test_current_production_paths_and_private_state_migration(self):
        self.assertEqual(str(mod.APP_ENV), "/opt/nosale/source/saas/.env")
        self.assertEqual(str(mod.BACKUPS), "/opt/nosale/secure-backups/offsite")
        self.assertEqual(mod.HEALTH_URL, "https://nosale.pro/health/")
        service = file_path.with_suffix(".service").read_text(encoding="utf-8")
        self.assertIn("/opt/nosale/source/saas/deploy/nosale-ops-alert.py", service)
        with TemporaryDirectory() as directory:
            p = Path(directory) / "alerts" / "state.json"
            groups = mod.load_state(p)
            self.assertFalse(groups["services"]["alerted"])
            mod.save_state(groups, p)
            self.assertEqual(mod.load_state(p), groups)
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            p.write_text(json.dumps({"issues": ["most recent offsite backup service failed"], "last_sent": 100}))
            groups = mod.load_state(p)
            self.assertTrue(groups["backup"]["alerted"])
            self.assertFalse(groups["services"]["alerted"])

    def test_collect_health_issues_without_real_services(self):
        with TemporaryDirectory() as directory:
            backup = Path(directory)
            snap = backup / "20261025T112529Z"
            snap.mkdir()
            sums = snap / "SHA256SUMS"
            sums.write_text("fixture", encoding="ascii")

            def cmd(*args, **kwargs):
                if args[:2] == ("docker", "inspect"):
                    return json.dumps({"Status": "running", "Health": {"Status": "healthy"}})
                if args[:2] == ("systemctl", "is-active"):
                    return "active"
                if args[:2] == ("systemctl", "show"):
                    return "success"
                if args[0] == "curl":
                    return "200"
                raise AssertionError(f"Unexpected: {args}")

            with patch.object(mod, "BACKUPS", backup), patch.object(mod, "command", side_effect=cmd), \
                 patch.object(mod.subprocess, "run") as verifier:
                self.assertEqual(mod.collect_issues(now=sums.stat().st_mtime), [])
                verifier.assert_called_once()
                issues = mod.collect_issues(now=sums.stat().st_mtime + 41 * 3600)
                self.assertIn("latest completed offsite backup is missing or stale", issues)

            def failed(*args, **kwargs):
                if args[:2] == ("docker", "inspect"):
                    if args[-1] == "mpnosale-saas-worker-1":
                        return json.dumps({"Status": "running", "Health": {"Status": "unhealthy"}})
                    return json.dumps({"Status": "running", "Health": {"Status": "healthy"}})
                if args[:2] == ("systemctl", "is-active"):
                    return "active"
                if args[:2] == ("systemctl", "show"):
                    return "failed"
                if args[0] == "curl":
                    return "503"
                raise AssertionError(args)
            with patch.object(mod, "BACKUPS", backup), patch.object(mod, "command", side_effect=failed), \
                 patch.object(mod.subprocess, "run"):
                issues = mod.collect_issues(now=sums.stat().st_mtime)
            self.assertTrue(any("worker-1" in issue for issue in issues))
            self.assertTrue(any("backup service failed" in issue for issue in issues))
            self.assertTrue(any("non-200" in issue for issue in issues))

    def test_no_unapproved_mail_relay_hosts(self):
        with self.assertRaisesRegex(RuntimeError, "approved"):
            mod.send_owner_alert("Synthetic", "Test", {
                "MAIL_RELAY_URL": "https://evil.example/svdev-relay.php",
                "MAIL_RELAY_TOKEN": "a" * 40,
                "NOSALE_OWNER_EMAIL": "person@example.org",
                "SMTP_FROM": "noreply@svdev.pro",
            })

    def test_no_secret_in_alert_subject_or_health_issue_text(self):
        with TemporaryDirectory() as directory:
            p = Path(directory) / ".env"
            p.write_text("MAIL_RELAY_TOKEN='secret_test_123'\nNOSALE_OWNER_EMAIL=owner@example.test\n", encoding="utf-8")
            env = mod.read_env(p)
            self.assertEqual(env["MAIL_RELAY_TOKEN"], "secret_test_123")
            self.assertEqual(env["NOSALE_OWNER_EMAIL"], "owner@example.test")
            state, _ = mod.monitor("services", ["worker unhealthy"], 100, mod.empty_group())
            _, mail = mod.monitor("services", ["worker unhealthy"], 400, state)
            self.assertNotIn("secret_test_123", mail[1])
