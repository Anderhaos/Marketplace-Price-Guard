"""Fixed schema for sanitized host observations. No Django, network or shell."""
import json
import os
import re
import stat
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path("/var/lib/nosale-owner-evidence")
STATUS = ROOT / "status.json"
MAX_BYTES = 16384
MAX_AGE = 900
BACKUP_MAX_AGE = 40 * 3600
SERVICES = ("db", "web", "mcp", "worker", "notifications", "reconciliation")
APP_SERVICES = tuple(s for s in SERVICES if s != "db")
HEALTH = ("healthy", "unhealthy", "unknown")
CHECK = ("pass", "fail", "unknown")
SHA = re.compile(r"[0-9a-f]{40}\Z")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}\Z")
CONTAINER = re.compile(r"[0-9a-f]{64}\Z")
STAMP = re.compile(r"20[0-9]{6}T[0-9]{6}Z\Z")
SNAPSHOT = re.compile(r"[0-9a-f]{8}\Z")


def match(pattern, value):
    return type(value) is str and bool(pattern.fullmatch(value))


def empty(now):
    return {"version":1,"observed_at":int(now),
        "services":{name:{"health":"unknown","image":None,"container":None} for name in SERVICES},
        "public_health":"unknown",
        "backup":{"timer":"unknown","service":"unknown","local_checksum":"unknown",
                  "archive":None,"cloud_compare":"unknown","snapshot":None},
        "release":{"checkout_sha":None,"tracked_clean":None}}


def _keys(value, keys):
    return type(value) is dict and set(value) == set(keys)


def _optional(pattern, value):
    return value is None or match(pattern,value)


def validate(data):
    """Reject entire malformed receipt; never echo fields that fail validation."""
    if not _keys(data,("version","observed_at","services","public_health","backup","release")):
        return False
    if type(data["version"]) is not int or data["version"] != 1 or type(data["observed_at"]) is not int:
        return False
    if data["observed_at"] <= 0 or data["public_health"] not in CHECK:
        return False
    services=data["services"]
    if not _keys(services,SERVICES):
        return False
    for row in services.values():
        if not _keys(row,("health","image","container")) or row["health"] not in HEALTH:
            return False
        if not _optional(IMAGE,row["image"]) or not _optional(CONTAINER,row["container"]):
            return False
        if row["health"]=="healthy" and (row["image"] is None or row["container"] is None):
            return False
    backup=data["backup"]
    if not _keys(backup,("timer","service","local_checksum","archive","cloud_compare","snapshot")):
        return False
    if any(backup[k] not in CHECK for k in ("timer","service","local_checksum","cloud_compare")):
        return False
    if not _optional(STAMP,backup["archive"]) or not _optional(SNAPSHOT,backup["snapshot"]):
        return False
    if backup["local_checksum"]=="pass" and backup["archive"] is None:
        return False
    if backup["cloud_compare"]=="pass" and (backup["snapshot"] is None or backup["archive"] is None
            or backup["service"]!="pass" or backup["local_checksum"]!="pass"):
        return False
    if backup["cloud_compare"]!="pass" and backup["snapshot"] is not None:
        return False
    release=data["release"]
    return (_keys(release,("checkout_sha","tracked_clean"))
            and _optional(SHA,release["checkout_sha"])
            and (release["tracked_clean"] is None or type(release["tracked_clean"]) is bool))


def _trusted(st, uid, kind):
    return (kind(st.st_mode) and st.st_uid==uid and not st.st_mode & 0o022)


def publish(data, path=STATUS, *, owner_uid=0):
    """Host monitor only: atomic replace in protected directory."""
    if not validate(data):
        raise ValueError("Invalid host evidence")
    path=Path(path)
    path.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
    if not _trusted(path.parent.lstat(),owner_uid,stat.S_ISDIR):
        raise PermissionError("Untrusted evidence directory")
    payload=json.dumps(data,ensure_ascii=True,separators=(",",":")).encode("ascii")
    if len(payload)>MAX_BYTES:
        raise ValueError("Oversized host evidence")
    temp=None
    try:
        with NamedTemporaryFile(dir=path.parent,prefix=".status-",delete=False) as stream:
            temp=Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temp.chmod(0o644)
        os.replace(temp,path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def read_status(path=STATUS, *, now=None, owner_uid=0):
    """Read only the fixed receipt. Never return stale or untrusted contents."""
    now=time.time() if now is None else now
    path=Path(path)
    try:
        if not _trusted(path.parent.lstat(),owner_uid,stat.S_ISDIR):
            return {"status":"unavailable","reason":"untrusted"}
        # Reject links and special files before opening; O_NOFOLLOW/O_NONBLOCK
        # on production Linux also prevent a symlink/FIFO race.
        if not _trusted(path.lstat(),owner_uid,stat.S_ISREG):
            return {"status":"unavailable","reason":"untrusted"}
        fd=os.open(path,os.O_RDONLY | getattr(os,"O_NOFOLLOW",0) | getattr(os,"O_NONBLOCK",0))
        with os.fdopen(fd,"rb") as stream:
            info=os.fstat(stream.fileno())
            if not _trusted(info,owner_uid,stat.S_ISREG):
                return {"status":"unavailable","reason":"untrusted"}
            if info.st_size>MAX_BYTES:
                return {"status":"unavailable","reason":"invalid"}
            raw=stream.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:
            return {"status":"unavailable","reason":"invalid"}
        data=json.loads(raw)
        if not validate(data):
            return {"status":"unavailable","reason":"invalid"}
    except FileNotFoundError:
        return {"status":"unavailable","reason":"missing"}
    except (OSError,ValueError,TypeError,UnicodeError):
        return {"status":"unavailable","reason":"invalid"}
    if not 0<=now-data["observed_at"]<=MAX_AGE:
        return {"status":"unavailable","reason":"stale_or_future"}
    # A host sample is NOT a live probe, restore drill or deployment approval.
    return {"status":"observed","age_seconds":int(now-data["observed_at"]),
        "observed_at":data["observed_at"],"services":data["services"],
        "public_health":data["public_health"],"backup":{**data["backup"],
            "decrypted_database_restore":"not_verified"},
        "release":{**data["release"],"runtime_source_match":"not_verified",
                   "release_authorized":False}}
