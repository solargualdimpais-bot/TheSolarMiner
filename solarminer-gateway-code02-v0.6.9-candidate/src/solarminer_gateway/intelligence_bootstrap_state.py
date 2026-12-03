"""Atomic persistent status and checkpoint ledger for Intelligence bootstrap."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path


def update(path: Path, state: str, stage: str, message: str,
           percent: str = "-", downloaded: str = "-", total: str = "-") -> dict:
    if state not in {"running", "failed", "completed"}:
        raise ValueError("invalid bootstrap state")
    if not stage or len(stage) > 80:
        raise ValueError("invalid bootstrap stage")

    payload: dict = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("schema") == 1:
                payload = loaded
        except (OSError, ValueError):
            # A corrupt checkpoint must not prevent repair; preserve no untrusted data.
            payload = {}

    completed = payload.get("completed_stages", [])
    if not isinstance(completed, list):
        completed = []
    completed = [item for item in completed if isinstance(item, str)][:64]
    previous_stage = payload.get("stage")
    previous_state = payload.get("state")
    last_completed = payload.get("last_completed_stage")
    resume_from = payload.get("resume_from")
    last_failure = payload.get("last_failure")

    if state == "failed":
        if previous_stage and previous_stage != stage and previous_state == "running":
            if previous_stage not in completed:
                completed.append(previous_stage)
            last_completed = previous_stage
        last_failure = {"stage": stage, "message": message[:500], "at": time.time()}
        resume_from = stage
    elif state == "completed":
        if previous_stage and previous_stage != stage and previous_state == "running":
            if previous_stage not in completed:
                completed.append(previous_stage)
        if stage not in completed:
            completed.append(stage)
        last_completed = stage
        resume_from = None
    elif previous_stage and previous_stage != stage and previous_state == "running":
        if previous_stage not in completed:
            completed.append(previous_stage)
        last_completed = previous_stage
    elif state == "running" and previous_state == "failed":
        resume_from = previous_stage

    def as_int(value: str):
        return int(value) if value.isdigit() else None

    payload.update({
        "schema": 1,
        "state": state,
        "stage": stage,
        "message": message[:180],
        "percent": as_int(percent),
        "downloaded_bytes": as_int(downloaded),
        "total_bytes": as_int(total),
        "updated_at": time.time(),
        "completed_stages": completed[-64:],
        "last_completed_stage": last_completed,
        "resume_from": resume_from,
        "last_failure": last_failure,
    })

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".intelligence-bootstrap-status-", dir=path.parent)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            if hasattr(os, "fsync"):
                os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        # Preserve the Owner console's established group-readable status contract.
        try:
            import grp
            os.chown(path, 0, grp.getgrnam("solarminer").gr_gid)
        except (ImportError, KeyError, OSError):
            pass
        os.chmod(path, 0o640)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return payload


if __name__ == "__main__":
    if len(sys.argv) not in {5, 8}:
        raise SystemExit("usage: intelligence_bootstrap_state.py PATH STATE STAGE MESSAGE [PERCENT DOWNLOADED TOTAL]")
    update(Path(sys.argv[1]), *sys.argv[2:])
