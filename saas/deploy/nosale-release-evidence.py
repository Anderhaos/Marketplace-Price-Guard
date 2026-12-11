#!/usr/bin/env python3
"""Operator-only tracked source comparison. No deploy, secrets or provider calls."""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from nosale_mcp.runtime_evidence import (APP_SERVICES, SHA, IMAGE, CONTAINER,
    RELEASE, match, publish_release)

REPO=Path("/opt/nosale/source")
PATHS=("saas/manage.py","saas/guard","saas/billing","saas/push","saas/portal","saas/nosale_mcp")
MAX_FILES=5000
MAX_INPUT=1024*1024

# Executed read-only in each fixed running app container; the manifest is
# Git blob metadata, not content or credentials. Never print file names/data.
CONTAINER_CHECK=r"""
import hashlib,json,os,re,stat,sys
from pathlib import Path,PurePosixPath
try:
    raw=sys.stdin.buffer.read(1048577)
    assert len(raw)<=1048576
    rows=json.loads(raw)
    assert type(rows) is list and 0<len(rows)<=5000
    total=0
    for name,digest in rows:
        rel=PurePosixPath(name)
        assert not rel.is_absolute() and ".." not in rel.parts
        assert name=="manage.py" or rel.parts[0] in ("guard","billing","push","portal","nosale_mcp")
        assert re.fullmatch(r"[a-zA-Z0-9_./-]+",name) and re.fullmatch(r"[a-f0-9]{40}",digest)
        path=Path("/app")/name
        assert path.resolve()==path and stat.S_ISREG(path.stat().st_mode)
        size=path.stat().st_size
        assert size<=32*1024*1024
        total+=size
        assert total<=128*1024*1024
        h=hashlib.sha1(b"blob "+str(size).encode("ascii")+b"\x00",usedforsecurity=False)
        with path.open("rb") as f:
            for chunk in iter(lambda:f.read(65536),b""):
                h.update(chunk)
        assert h.hexdigest()==digest
    print("TRACKED_APP_SOURCE_MATCH")
except Exception:
    sys.exit(1)
"""


def command(*args,input_data=None,timeout=12):
    result=subprocess.run(args,input=input_data,check=True,capture_output=True,
                          text=True,encoding="utf-8",timeout=timeout)
    return result.stdout.strip()


def checkout_matches(expected):
    return (command("git","-C",str(REPO),"rev-parse","HEAD")==expected
        and not command("git","-c","core.fsmonitor=false","-C",str(REPO),"status",
                        "--porcelain","--untracked-files=no"))


def manifest(expected):
    raw=command("git","-C",str(REPO),"ls-tree","-r","-z",expected,"--",*PATHS)
    if len(raw.encode("utf-8"))>MAX_INPUT:
        raise ValueError("Manifest too large")
    rows=[]
    for entry in raw.split("\x00"):
        if not entry:
            continue
        meta,path=entry.split("\t",1)
        mode,kind,digest=meta.split(" ")
        if mode not in ("100644","100755") or kind!="blob" or not match(SHA,digest):
            raise ValueError("Unexpected Git tree entry")
        rel=PurePosixPath(path)
        if (rel.is_absolute() or ".." in rel.parts or not re.fullmatch(r"[a-zA-Z0-9_./-]+",path)
                or not any(path==prefix or path.startswith(prefix+"/") for prefix in PATHS)):
            raise ValueError("Unexpected Git tree path")
        rows.append([path.removeprefix("saas/"),digest])
    if not 0<len(rows)<=MAX_FILES or not any(name=="manage.py" for name,_ in rows):
        raise ValueError("Incomplete manifest")
    payload=json.dumps(rows,separators=(",",":"))
    if len(payload.encode("ascii"))>MAX_INPUT:
        raise ValueError("Manifest too large")
    return payload


def runtime_ids():
    result={}
    for name in APP_SERVICES:
        row=json.loads(command("docker","inspect","--format",
            '{"state":{{json .State}},"image":{{json .Image}},"id":{{json .Id}}}',
            "mpnosale-saas-"+name+"-1"))
        if (row["state"].get("Status")!="running" or (row["state"].get("Health") or {}).get("Status")!="healthy"
                or not match(IMAGE,row["image"]) or not match(CONTAINER,row["id"])):
            raise RuntimeError("Runtime service not healthy")
        result[name]={"image":row["image"],"container":row["id"]}
    return result


def verify_release(expected):
    if not match(SHA,expected) or not checkout_matches(expected):
        raise ValueError("Expected clean checkout required")
    # Invalidate old proof before a new verification attempt. A failed
    # comparison on unchanged IDs must not preserve a previous success.
    RELEASE.unlink(missing_ok=True)
    before=runtime_ids()
    payload=manifest(expected)
    for name in APP_SERVICES:
        if command("docker","exec","-i",before[name]["container"],"python","-I","-c",CONTAINER_CHECK,
                   input_data=payload,timeout=60)!="TRACKED_APP_SOURCE_MATCH":
            raise RuntimeError("Tracked source mismatch")
    if runtime_ids()!=before or not checkout_matches(expected):
        raise RuntimeError("Runtime changed during verification")
    proof={"version":1,"verified_at":int(time.time()),"checkout_sha":expected,"services":before}
    publish_release(proof)
    return proof


def main():
    parser=argparse.ArgumentParser(description="Read-only verification of tracked app source on current runtime")
    parser.add_argument("expected_sha",help="Explicit accepted 40-hex source commit")
    args=parser.parse_args()
    try:
        verify_release(args.expected_sha)
    except Exception:
        print("NOSALE_RUNTIME_SOURCE_UNVERIFIED",file=sys.stderr)
        return 1
    print("NOSALE_TRACKED_APP_SOURCE_MATCH")
    return 0


if __name__=="__main__":
    sys.exit(main())
