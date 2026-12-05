#!/usr/bin/env python3
"""Host-side NoSale liveness / backup monitor with owner email on transitions.

Runs with systemd as root and uses the same restricted mail relay as NoSale OTP.
Never reads seller records, changes app settings, or invokes WB/AI/Tochka APIs.
"""
import argparse
import json
from pathlib import Path
import re
from email.utils import parseaddr
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler

# Reuse the same strict schema in the host writer and unprivileged reader.
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from nosale_mcp.runtime_evidence import (empty, publish, match, IMAGE, CONTAINER, STAMP, SHA, attach_release)

APP_ENV = Path("/opt/nosale/source/saas/.env")
STATE = Path("/var/lib/nosale-ops-alert/state.json")
BACKUPS = Path("/opt/nosale/secure-backups/offsite")
CONTAINERS = (
    "mpnosale-saas-db-1",
    "mpnosale-saas-web-1",
    "mpnosale-saas-mcp-1",
    "mpnosale-saas-worker-1",
    "mpnosale-saas-notifications-1",
    "mpnosale-saas-reconciliation-1",
)
BACKUP_MAX_AGE_SECONDS = 40 * 3600
HEALTH_URL = "https://nosale.pro/health/"
CONFIRM_SECONDS = 300
MAX_SAMPLE_GAP = 900
GROUPS = ("services", "backup")


def command(*args, timeout=12):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout).stdout.strip()


def collect_issues(now=None, evidence=None):
    now = time.time() if now is None else now
    issues = []
    for container in CONTAINERS:
        name=container.removeprefix("mpnosale-saas-").removesuffix("-1")
        row={"health":"unknown","image":None,"container":None}
        try:
            payload = json.loads(command("docker", "inspect", "--format",
                '{"state":{{json .State}},"image":{{json .Image}},"id":{{json .Id}}}', container))
            state=payload["state"]
            row["image"]=payload["image"] if match(IMAGE,payload["image"]) else None
            row["container"]=payload["id"] if match(CONTAINER,payload["id"]) else None
            if state.get("Status") != "running":
                row["health"]="unhealthy"
                issues.append(f"{container}: container not running")
            elif (state.get("Health") or {}).get("Status") != "healthy":
                row["health"]="unhealthy"
                issues.append(f"{container}: Docker health is not healthy")
            elif row["image"] is not None and row["container"] is not None:
                row["health"]="healthy"
            else:
                issues.append(f"{container}: Docker inspection failed")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
            issues.append(f"{container}: Docker inspection failed")
        if evidence is not None:
            evidence["services"][name]=row

    backup=evidence["backup"] if evidence is not None else empty(now)["backup"]
    try:
        active=command("systemctl", "is-active", "nosale-backup-offsite.timer") == "active"
        backup["timer"]="pass" if active else "fail"
        if not active:
            issues.append("daily offsite backup timer is inactive")
    except (OSError, subprocess.SubprocessError):
        issues.append("offsite backup systemd status unavailable")
    try:
        success=command("systemctl", "show", "nosale-backup-offsite.service", "-p", "Result", "--value") == "success"
        backup["service"]="pass" if success else "fail"
        if not success:
            issues.append("most recent offsite backup service failed")
    except (OSError, subprocess.SubprocessError):
        issues.append("offsite backup systemd status unavailable")

    try:
        archives = [p for p in BACKUPS.glob("20*T*Z/SHA256SUMS")
                    if match(STAMP,p.parent.name) and not p.is_symlink() and not p.parent.is_symlink()]
        if not archives:
            issues.append("no completed local offsite backup exists")
            backup["local_checksum"]="fail"
        else:
            newest = max(archives, key=lambda path: path.stat().st_mtime)
            backup["archive"]=newest.parent.name
            age = now - newest.stat().st_mtime
            if age < -300 or age > BACKUP_MAX_AGE_SECONDS:
                issues.append("latest completed offsite backup is missing or stale")
                backup["local_checksum"]="fail"
            else:
                try:
                    subprocess.run(("sha256sum", "-c", "SHA256SUMS"), cwd=newest.parent,
                                   check=True, capture_output=True, timeout=15)
                    backup["local_checksum"]="pass"
                except (OSError, subprocess.SubprocessError):
                    issues.append("latest local offsite archive checksum failed")
                    backup["local_checksum"]="fail"
    except OSError:
        issues.append("latest local offsite archive checksum failed")

    try:
        status = command("curl", "--silent", "--show-error", "--max-redirs", "0", "--max-time", "8",
                         "--output", "/dev/null", "--write-out", "%{http_code}", HEALTH_URL)
        if evidence is not None:
            evidence["public_health"]="pass" if status=="200" else "fail"
        if status != "200":
            issues.append("public NoSale health endpoint returned non-200")
    except (OSError, subprocess.SubprocessError):
        issues.append("public NoSale health endpoint unreachable")

    if evidence is not None:
        collect_cloud_comparison(backup)
        collect_release_observation(evidence["release"])
        attach_release(evidence)
    return sorted(set(issues))


def collect_cloud_comparison(backup):
    # A successful local checksum or old journal line is not cloud proof.
    if backup["service"]!="pass" or backup["local_checksum"]!="pass":
        return
    try:
        unit="nosale-backup-offsite.service"
        invocation=command("systemctl","show",unit,"-p","InvocationID","--value",timeout=3)
        if not re.fullmatch(r"[a-f0-9]{32}",invocation) or invocation=="0"*32:
            return
        if command("systemctl","show",unit,"-p","ExecMainStatus","--value",timeout=3)!="0":
            return
        if command("systemctl","show",unit,"-p","ActiveState","--value",timeout=3)!="inactive":
            return
        # Scope to latest invocation and exact archive. Bounded and filtered,
        # never persist raw logs or paths.
        lines=command("journalctl","--no-pager","-o","cat","-n","2",
            "--grep=^NOSALE_DIRECT_YADISK_VERIFIED=",
            "_SYSTEMD_INVOCATION_ID="+invocation, "_SYSTEMD_UNIT="+unit,timeout=3).splitlines()
        if len(lines)!=1:
            return
        result=re.fullmatch(r"NOSALE_DIRECT_YADISK_VERIFIED=(20[0-9]{6}T[0-9]{6}Z) SNAPSHOT=([a-f0-9]{8})",lines[0])
        if not result or result[1]!=backup["archive"]:
            return
        if command("systemctl","show",unit,"-p","InvocationID","--value")!=invocation:
            return
        if command("systemctl","show",unit,"-p","Result","--value",timeout=3)!="success":
            return
        backup["cloud_compare"]="pass"
        backup["snapshot"]=result[2]
    except (OSError, subprocess.SubprocessError):
        return


def collect_release_observation(release):
    # Checkout SHA is not proof of running container source. Actual observed
    # image/container IDs are reported separately and never used as a GO gate.
    try:
        repo=str(APP_ENV.parent.parent)
        sha=command("git","-C",repo,"rev-parse","HEAD",timeout=3)
        if match(SHA,sha):
            release["checkout_sha"]=sha
            release["tracked_clean"]=not bool(command("git","-c","core.fsmonitor=false","-C",repo,"status","--porcelain","--untracked-files=no",timeout=3))
    except (OSError, subprocess.SubprocessError):
        return

def read_env(path=APP_ENV):
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        env[key] = value
    return env


def send_owner_alert(subject, body, env):
    url = env.get("MAIL_RELAY_URL", "")
    token = env.get("MAIL_RELAY_TOKEN", "")
    owner = env.get("NOSALE_OWNER_EMAIL", "")
    sender = env.get("SMTP_FROM", "")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "mail.beclients.ru"
            or parsed.path != "/svdev-relay.php" or parsed.query or parsed.fragment
            or parsed.port not in (None, 443) or parsed.username or parsed.password):
        raise RuntimeError("mail relay URL is not the approved NoSale endpoint")
    if len(token) < 32 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", owner):
        raise RuntimeError("mail relay credentials/owner recipient are unconfigured")
    if not parseaddr(sender)[1].lower().endswith("@svdev.pro"):
        raise RuntimeError("mail sender must match the configured domain")

    payload = json.dumps({
        "kind": "codes", "to": owner, "subject": subject,
        "text": body, "html": "",
    }, ensure_ascii=False).encode("utf-8")
    req = Request(url, method="POST", data=payload,
                  headers={"Content-Type": "application/json", "x-svdev-relay-token": token})
    with build_opener(ProxyHandler({})).open(req, timeout=12) as response:
        if response.status not in (200, 202):
            raise RuntimeError("mail relay rejected alert")


def issue_group(issue):
    return "services" if issue.startswith(("mpnosale-saas-", "public NoSale")) else "backup"


def empty_group():
    return {"alerted": False, "pending_since": None, "last_sample": None}


def load_state(path=STATE):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") == 2 and isinstance(data.get("groups"), dict):
            return {key: {**empty_group(), **data["groups"].get(key, {})} for key in GROUPS}
        # Preserve already notified incidents across the upgrade.
        if isinstance(data.get("issues"), list):
            return {key: {**empty_group(), "alerted": any(
                issue_group(issue) == key for issue in data["issues"] if isinstance(issue, str))}
                for key in GROUPS}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {key: empty_group() for key in GROUPS}


def monitor(group, issues, now, old):
    """Debounce both transitions; a brief failure never becomes an incident."""
    state = {**empty_group(), **old}
    failed = bool(issues)
    previous = state["last_sample"]
    state["last_sample"] = now
    if failed == state["alerted"]:
        state["pending_since"] = None
        return state, None
    since = state["pending_since"]
    if (since is None or previous is None or now < previous
            or now - previous > MAX_SAMPLE_GAP):
        state["pending_since"] = now
        return state, None
    if now - since < CONFIRM_SECONDS:
        return state, None
    if group == "backup":
        subject = "[NoSale] Ошибка резервного копирования" if failed else "[NoSale] Резервное копирование восстановлено"
        body = ("Проверки резервного копирования обнаружили устойчивую проблему. "
                "Это не означает остановку сайта или защиты." if failed
                else "Проверки резервного копирования снова проходят успешно.")
    else:
        subject = "[NoSale] Авария сервисов" if failed else "[NoSale] Сервисы восстановлены"
        body = ("Повторные проверки выявили устойчивую недоступность сервиса."
                if failed else "Повторные проверки доступности завершились успешно.")
    if failed:
        body += "\n\n" + "\n".join("- " + item for item in sorted(set(issues)))
    return state, (subject, body)


def save_state(groups, path=STATE):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 2, "groups": groups}), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-only", action="store_true", help="Print issue count; no email/state")
    parser.add_argument("--test-email", action="store_true", help="Send a labeled test email without changing monitoring state")
    args = parser.parse_args()
    if args.test_email:
        send_owner_alert("[NoSale] Проверка аварийных уведомлений",
                         "Тестовое сообщение NoSale E5. Сбоев не обнаружено; это проверка канала оповещения.",
                         read_env())
        print("NOSALE_TEST_EMAIL_SENT")
        return 0
    evidence=None if args.check_only else empty(time.time())
    issues = collect_issues(evidence=evidence)
    if args.check_only:
        print(f"NOSALE_ISSUE_COUNT={len(issues)}")
        for issue in issues:
            print(issue)
        return int(bool(issues))
    now = time.time()
    groups = load_state()
    failed = False
    try:
        publish(evidence)
    except Exception:
        # Receipt failure must not suppress the existing alert path.
        failed = True
        print("NOSALE_EVIDENCE_PUBLISH_FAILED",file=sys.stderr)
    for group in GROUPS:
        current = [issue for issue in issues if issue_group(issue) == group]
        state, notification = monitor(group, current, now, groups[group])
        groups[group] = state
        if notification:
            try:
                send_owner_alert(*notification, read_env())
            except Exception:
                # Keep the transition pending for retry; never lose an alert.
                failed = True
                print("NOSALE_MONITOR_MAIL_FAILED=" + group, file=sys.stderr)
            else:
                state["alerted"] = bool(current)
                state["pending_since"] = None
                print("NOSALE_ALERT_SENT=" + group)
        # Persist each category after its own confirmed delivery.
        save_state(groups)
        if current:
            print("NOSALE_ISSUES=" + group + ":" + str(len(current)))
            for issue in current:
                print(issue)
    if not issues:
        print("NOSALE_HEALTH_OK")
    if failed:
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Never print credentials, HTTP response bodies, or private env details.
        print(f"NOSALE_MONITOR_FAILED={type(exc).__name__}", file=sys.stderr)
        sys.exit(2)
