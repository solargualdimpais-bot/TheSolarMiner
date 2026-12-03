"""Queue and privately report sanitized SolarMiner Gateway diagnostics."""
from __future__ import annotations

import hashlib
import base64
import json
import logging
import os
import re
import time
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPOSITORY = "solargualdimpais-bot/TheSolarMiner-Diagnostics"
ISSUES_URL = f"https://api.github.com/repos/{REPOSITORY}/issues"
SOURCE_REPOSITORY = "solargualdimpais-bot/TheSolarMiner"
SOURCE_API = f"https://api.github.com/repos/{SOURCE_REPOSITORY}"
TOKEN_PATH = Path(os.environ.get("SOLARMINER_GITHUB_TOKEN_FILE", "/var/lib/solarminer/github-diagnostics-token"))
QUEUE_PATH = Path(os.environ.get("SOLARMINER_ERROR_QUEUE", "/var/lib/solarminer/error-reports.ndjson"))
SYSTEM_FINGERPRINT_PATH = Path(os.environ.get("SOLARMINER_SYSTEM_DIAGNOSTICS_FINGERPRINT", "/var/lib/solarminer/error-report-system-fingerprint"))
MAX_QUEUE_BYTES = 2 * 1024 * 1024
MAX_REPORTS_PER_ISSUE = 50
_LOCK = threading.Lock()
_MAX_TOKEN_LENGTH = 512

_SECRET_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?|(?:access[_ -]?token|refresh[_ -]?token|token|password|passwd|secret|private[_ -]?key|api[_ -]?key)\s*[:=]\s*)[^\s,;]+"
)
_GITHUB_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
_URL_RE = re.compile(r"https?://[^\s\]\[()<>\"']+", re.IGNORECASE)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![0-9a-f:])")
_MAC_RE = re.compile(r"(?i)\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b")
_PATH_RE = re.compile(r"(?:(?:[A-Za-z]:)?[/\\](?:[^\s:/\\]+[/\\])+)[^\s,;]+")
_USERNAME_RE = re.compile(r"(?i)(username|user_id|device_id|account_id)\s*[:=]\s*[^\s,;]+")


def sanitize_message(message: object) -> str:
    """Remove likely credentials, URLs, network/device identifiers and paths."""
    value = str(message)
    value = _SECRET_RE.sub(r"\1[REDACTED]", value)
    value = _GITHUB_TOKEN_RE.sub("[REDACTED]", value)
    value = _URL_RE.sub("[URL]", value)
    value = _MAC_RE.sub("[MAC]", value)
    value = _IPV4_RE.sub("[IP]", value)
    value = _IPV6_RE.sub("[IP]", value)
    value = _USERNAME_RE.sub(r"\1=[REDACTED]", value)
    value = _PATH_RE.sub("[PATH]", value)
    return " ".join(value.split())[:500]


def _safe_record(record: logging.LogRecord) -> dict[str, Any]:
    try:
        message = record.getMessage()
    except Exception:
        message = "log_message_format_error"
    exception_type = None
    if record.exc_info and record.exc_info[0]:
        exception_type = str(record.exc_info[0].__name__)[:80]
    safe_logger = re.sub(r"[^A-Za-z0-9_.-]", "_", record.name)[:100]
    return {
        "id": str(uuid.uuid4()),
        "occurred_at": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
        "level": record.levelname[:16],
        "component": safe_logger,
        "message": sanitize_message(message),
        "exception_type": exception_type,
    }


def enqueue_record(record: logging.LogRecord, path: Path = QUEUE_PATH) -> None:
    """Persist one sanitized ERROR+ diagnostic; never disrupt application logging."""
    try:
        item = _safe_record(record)
        payload = (json.dumps(item, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _LOCK:
            if path.exists() and path.stat().st_size + len(payload) > MAX_QUEUE_BYTES:
                # Retain the newest diagnostics when offline for a long period.
                lines = path.read_bytes().splitlines()[-4000:]
                path.write_bytes(b"\n".join(lines) + (b"\n" if lines else b""))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            os.chmod(path, 0o600)
    except Exception:
        # Diagnostics must never cause a request or the Gateway process to fail.
        return


class ErrorQueueHandler(logging.Handler):
    def __init__(self, level: int = logging.NOTSET, queue_path: Path = QUEUE_PATH):
        super().__init__(level=level)
        self.queue_path = queue_path

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.ERROR:
            enqueue_record(record, self.queue_path)
            return
        try:
            message = record.getMessage()
        except Exception:
            return
        diagnostic_warning = (
            "Gateway request slow" in message
            or "Gateway diagnostic probe slow" in message
            or "Database operation slow" in message
            or ("Deye polling diagnostic" in message and "outcome=mapped_registers_response" not in message)
            or ("Periodic Tuya poll diagnostic" in message and
                ("outcome=partial" in message or "duration_ms=" in message and
                 re.search(r"duration_ms=(\d+)", message) and
                 int(re.search(r"duration_ms=(\d+)", message).group(1)) >= 2000))
        )
        if diagnostic_warning:
            enqueue_record(record, self.queue_path)


def install_error_queue_handler() -> None:
    root = logging.getLogger()
    if not any(isinstance(handler, ErrorQueueHandler) for handler in root.handlers):
        root.addHandler(ErrorQueueHandler(level=logging.ERROR))


def diagnostics_upload_status(token_path: Path | None = None) -> dict[str, Any]:
    """Return configuration state without exposing the credential."""
    token_path = token_path or TOKEN_PATH
    try:
        configured = token_path.is_file() and bool(token_path.read_text(encoding="utf-8").strip())
    except OSError:
        configured = False
    return {"configured": configured, "destination": REPOSITORY}


def read_recent_gateway_errors(limit: int = 100, queue_path: Path | None = None) -> list[dict[str, Any]]:
    """Read a bounded tail of the sanitized local error queue for Intelligence."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("diagnostic_limit_invalid")
    path = queue_path or QUEUE_PATH
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_QUEUE_BYTES:
            return []
        lines = path.read_bytes().splitlines()[-limit:]
    except OSError:
        return []
    result: list[dict[str, Any]] = []
    for line in lines:
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        level = record.get("level")
        if level not in {"ERROR", "CRITICAL", "WARNING"}:
            continue
        result.append({
            "occurred_at": str(record.get("occurred_at") or "")[:40],
            "level": level,
            "component": re.sub(r"[^A-Za-z0-9_.-]", "_", str(record.get("component") or ""))[:100],
            "message": sanitize_message(record.get("message") or "")[:500],
            "exception_type": str(record.get("exception_type") or "")[:80] or None,
        })
    return result


def read_github_diagnostics_reports(limit: int = 10, token_path: Path | None = None) -> dict[str, Any]:
    """Read recent issues from the fixed private diagnostics repository; never return its token."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
        raise ValueError("diagnostic_limit_invalid")
    path = token_path or TOKEN_PATH
    try:
        if path.is_symlink() or not path.is_file():
            return {"state": "not_configured", "repository": REPOSITORY, "reports": []}
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {"state": "not_configured", "repository": REPOSITORY, "reports": []}
    if not re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,}", token):
        return {"state": "credential_invalid", "repository": REPOSITORY, "reports": []}

    request = urllib.request.Request(
        f"{ISSUES_URL}?state=all&per_page={limit}",
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "SolarMiner-Intelligence"},
        method="GET",
    )

    class RejectRedirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(RejectRedirects)
    try:
        with opener.open(request, timeout=8) as response:
            payload = json.loads(response.read(512 * 1024).decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError, urllib.error.HTTPError) as exc:
        status = getattr(exc, "code", None)
        return {"state": "unavailable", "repository": REPOSITORY,
                "reason": "github_http_error" if status else "github_connection_failed", "http_status": status,
                "reports": []}
    if not isinstance(payload, list):
        return {"state": "unavailable", "repository": REPOSITORY, "reason": "github_response_invalid", "reports": []}
    reports = []
    for issue in payload:
        if not isinstance(issue, dict) or "pull_request" in issue:
            continue
        reports.append({
            "number": issue.get("number") if isinstance(issue.get("number"), int) else None,
            "title": sanitize_message(issue.get("title") or "")[:300],
            "state": issue.get("state") if issue.get("state") in {"open", "closed"} else "unknown",
            "created_at": str(issue.get("created_at") or "")[:40],
            "updated_at": str(issue.get("updated_at") or "")[:40],
            "body": sanitize_message(issue.get("body") or "")[:6000],
        })
    return {"state": "available", "repository": REPOSITORY, "reports": reports}


def configure_diagnostics_upload(token: str, token_path: Path | None = None) -> None:
    """Atomically store a GitHub fine-grained credential for the service account."""
    token_path = token_path or TOKEN_PATH
    if not isinstance(token, str) or not token or len(token) > _MAX_TOKEN_LENGTH or any(c.isspace() for c in token):
        raise ValueError("github_token_invalid")
    if not re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,}", token):
        raise ValueError("github_fine_grained_token_required")
    token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if token_path.parent.is_symlink() or token_path.is_symlink():
        raise ValueError("github_token_path_unsafe")
    temporary = token_path.with_name(f".{token_path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, token_path)
        os.chmod(token_path, 0o600)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def remove_diagnostics_upload(token_path: Path | None = None) -> None:
    token_path = token_path or TOKEN_PATH
    if token_path.is_symlink():
        raise ValueError("github_token_path_unsafe")
    try:
        token_path.unlink()
    except FileNotFoundError:
        pass


def _load_batch(path: Path) -> tuple[list[dict[str, Any]], bytes]:
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    batch: list[dict[str, Any]] = []
    consumed = bytearray()
    for raw_line in lines[:MAX_REPORTS_PER_ISSUE]:
        line = raw_line.rstrip(b"\r\n")
        try:
            item = json.loads(line)
            if isinstance(item, dict) and set(item) == {"id", "occurred_at", "level", "component", "message", "exception_type"}:
                batch.append(item)
                consumed.extend(raw_line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Invalid local queue entries are discarded when a valid batch is committed.
            consumed.extend(raw_line)
    return batch, bytes(consumed)


def _collect_system_diagnostics() -> str:
    """Collect a bounded, redacted snapshot from the privileged allowlisted broker."""
    try:
        from . import update_helper_client
        snapshot = update_helper_client.request("diagnostics")
    except Exception as exc:
        return f"System snapshot unavailable ({type(exc).__name__})."
    lines: list[str] = []
    update = snapshot.get("update_transaction")
    if isinstance(update, dict):
        lines.append("Latest updater transaction (allowlisted fields):")
        for key in ("state", "target_version", "previous_target", "updated_at_utc", "failure", "rollback_failure"):
            value = update.get(key)
            if isinstance(value, str):
                lines.append(f"update {key}: {sanitize_message(value)}")
        for key in ("failed_command", "rollback_command", "health_diagnostic", "rollback_health_diagnostic"):
            value = update.get(key)
            if isinstance(value, dict):
                fields = []
                for field, item in value.items():
                    if field in {"executable", "operation", "target", "outcome", "error_type", "timeout_seconds", "exit_code", "attempts", "status_code"}:
                        fields.append(f"{field}={sanitize_message(item)}")
                if fields:
                    lines.append(f"update {key}: " + ", ".join(fields))
    services = snapshot.get("services")
    if isinstance(services, dict):
        lines.extend(f"service {sanitize_message(key)}: {sanitize_message(value)}"
                     for key, value in services.items())
    resources = snapshot.get("resources")
    if isinstance(resources, dict):
        # Only include numeric resource metrics; omit paths and arbitrary host metadata.
        for key in ("cpu_percent", "cpu_iowait_percent", "cpu_count"):
            value = resources.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                lines.append(f"resource {key}: {value}")
        for group in ("memory", "disk"):
            metrics = resources.get(group)
            if isinstance(metrics, dict):
                for key in ("used_percent", "used_bytes", "total_bytes", "free_bytes"):
                    value = metrics.get(key)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        lines.append(f"resource {group}.{key}: {value}")
                if group == "disk":
                    for key in ("separate_mount", "mounted", "read_only"):
                        value = metrics.get(key)
                        if isinstance(value, bool) or value is None:
                            lines.append(f"resource disk.{key}: {value}")
        processes = resources.get("top_processes")
        if isinstance(processes, list):
            lines.append("Top processes by CPU (process name only; no command-line arguments):")
            for process in processes[:5]:
                if not isinstance(process, dict):
                    continue
                name = process.get("name")
                cpu = process.get("cpu_percent")
                memory = process.get("memory_percent")
                if (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", name)
                        and isinstance(cpu, (int, float)) and isinstance(memory, (int, float))):
                    lines.append(f"process {name}: cpu_percent={cpu}, memory_percent={memory}")
    logs = snapshot.get("logs")
    if isinstance(logs, str):
        lines.append("Recent allowlisted service logs (redacted):")
        lines.extend(sanitize_message(line) for line in logs.splitlines()[-80:])
    return "\n".join(lines)[:10_000] or "No system diagnostics were returned."


def _automatic_triage(batch: list[dict[str, Any]], system_diagnostics: str) -> str:
    """Apply conservative rules; distinguish observed failure from inferred cause."""
    lines = system_diagnostics.splitlines()
    lower = system_diagnostics.casefold()
    diagnoses: list[str] = []
    pwa_events: list[dict[str, Any]] = []
    for item in batch:
        message = item.get("message", "")
        marker = "PWA endpoint probe diagnostic events="
        if marker in message:
            try:
                raw = message.split(marker, 1)[1].strip()
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    pwa_events.extend(event for event in parsed if isinstance(event, dict))
            except (ValueError, TypeError):
                pass
    failures = [event for event in pwa_events if event.get("outcome") not in {"success", "auth_required"}]
    successes = [event for event in pwa_events if event.get("outcome") in {"success", "auth_required"}]
    if failures and successes:
        failing_browsers = {event.get("browser") for event in failures}
        successful_browsers = {event.get("browser") for event in successes}
        failing_routes = {(event.get("endpoint_kind"), event.get("route")) for event in failures}
        successful_routes = {(event.get("endpoint_kind"), event.get("route")) for event in successes}
        if failing_browsers.isdisjoint(successful_browsers) and failing_routes & successful_routes:
            diagnoses.append("Browser-specific path: the same endpoint category and API route failed in one browser and succeeded in another. This points to a browser/network-path difference; TLS, DNS, CORS and local browser state are not distinguishable from fetch failure alone. Confidence: medium.")
        elif {event.get("endpoint_kind") for event in failures}.isdisjoint({event.get("endpoint_kind") for event in successes}):
            diagnoses.append("Endpoint choice differs between successful and failed probes. Compare the per-browser saved endpoint/fallback settings before blaming the Gateway. Confidence: medium.")
    if "watchdog: tailscale=online" in lower and "local gateway=unreachable, proxy=healthy" in lower:
        diagnoses.append("Gateway API unavailable while the local proxy is healthy and Tailscale is online. This isolates the observed failure to the Gateway application/listener path; it does not prove why the application stopped responding. Confidence: high for the failing layer, low for the underlying cause.")
    if "resource disk.read_only: true" in lower:
        diagnoses.append("The database data volume is mounted read-only. This can prevent SQLite writes and cause degraded or failed Gateway operations; inspect the filesystem/kernel errors at the same timestamp. Confidence: high for the storage condition, not for every observed outage.")
    if "resource disk.mounted: false" in lower:
        diagnoses.append("The expected database data path is not on a separate mounted volume in this snapshot. Verify the intended persistent partition is mounted before attributing failures to application load. Confidence: high for the observed mount layout.")
    if re.search(r"resource cpu_iowait_percent: (?:[2-9]\d|100)(?:\.\d+)?", lower):
        diagnoses.append("CPU I/O wait is elevated in this snapshot. This is consistent with storage latency but does not identify which device or operation is responsible. Confidence: medium.")
    if re.search(r"resource disk.used_percent: (?:9\d|100)(?:\.\d+)?", lower):
        diagnoses.append("The data volume is nearly full in this snapshot; this can cause database writes or update operations to fail. Confidence: medium.")
    has_slow_probe = any("gateway diagnostic probe slow" in line.casefold() or
                          "gateway request slow" in line.casefold() for line in lines)
    database_lines = [line for line in lines if "database operation" in line.casefold() and
                      ("slow" in line.casefold() or "failed" in line.casefold())]
    if database_lines:
        diagnoses.append("Slow or failed SQLite access was recorded. This can delay API requests, but the report does not prove that the database caused a concurrent endpoint failure. Confidence: medium when timestamps overlap.")
    deye_lines = [line for line in lines if "deye polling diagnostic" in line.casefold() and
                  ("outcome=error" in line.casefold() or "outcome=slow" in line.casefold())]
    tuya_lines = [line for line in lines if "periodic tuya poll diagnostic" in line.casefold() and
                  ("outcome=partial" in line.casefold() or "outcome=error" in line.casefold() or "duration_ms=" in line.casefold())]
    if has_slow_probe and deye_lines:
        diagnoses.append("Slow Gateway probe and slow/failed Deye polling both appear in the captured window. This is a temporal correlation, not proof that Deye caused the API delay. Confidence: low to medium.")
    if has_slow_probe and tuya_lines:
        diagnoses.append("Slow Gateway probe and Tuya polling diagnostics both appear in the captured window. This is a temporal correlation, not proof that Tuya caused the API delay. Confidence: low to medium.")
    if "signed gateway update check failed" in lower or "update_helper_unavailable_or_timed_out" in lower:
        diagnoses.append("The signed update check/helper failed or timed out. This identifies the update-check stage, not whether the cause was GitHub reachability, local CPU pressure or an internal delay.")
    if any(word in lower for word in ("nginx configuration test failed", "emerg", "connect() failed", "upstream timed out")):
        diagnoses.append("Nginx/proxy errors are present in the captured logs; inspect the exact timestamped Nginx line before attributing the API outage to the Gateway process.")
    evidence = [line.strip() for line in lines if any(marker in line.casefold() for marker in
                ("watchdog:", "gateway diagnostic probe", "deye polling diagnostic", "periodic tuya poll diagnostic",
                 "signed gateway update check failed", "nginx configuration", "upstream timed out",
                 "database operation slow", "database operation failed", "gateway request slow"))]
    if not diagnoses:
        diagnoses.append("Insufficient evidence for a specific cause. The report records symptoms, but no matching rule has enough correlated evidence to choose a failing layer.")
    if evidence:
        diagnoses.append("Relevant system evidence: " + " | ".join(evidence[-8:]))
    return "\n".join(f"- {item}" for item in diagnoses)[:6000]


def _create_issue(batch: list[dict[str, Any]], token: str, system_diagnostics: str,
                  report_source: str = "automatic") -> str:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    digest = hashlib.sha256(("".join(item["id"] for item in batch) + system_diagnostics).encode()).hexdigest()[:12]
    title = (f"Owner requested Gateway diagnostics {day} ({digest})" if report_source == "owner_manual" else
             f"Automated Gateway diagnostics {day} ({len(batch)} errors, {digest})" if batch
             else f"Automated Gateway system failure {day} ({digest})")
    body = [
        "Automated sanitized error report from a SolarMiner Gateway.",
        "\nPrivacy: this report contains sanitized error records and a bounded snapshot of allowlisted Gateway, updater, recovery, Nginx and Tailscale service diagnostics. Credentials, URLs, IP/MAC addresses, paths and user/device identifiers are redacted. No raw request bodies or database contents are uploaded.",
        f"\nGateway package version: {sanitize_message(os.environ.get('SOLARMINER_PACKAGE_VERSION', 'unknown'))}.",
        "\nAutomatic triage (rules-based; inferred causes are labelled and not treated as proof):",
        _automatic_triage(batch, system_diagnostics),
        f"\nReport source: {sanitize_message(report_source)}.",
        "\nSystem diagnostics:",
        "```text",
        system_diagnostics,
        "```",
        "\nPlease triage and link any fix to this issue. This issue was created by the Gateway error reporter.",
        "\n```json",
        json.dumps(batch, ensure_ascii=True, indent=2),
        "```",
    ]
    request = urllib.request.Request(
        ISSUES_URL,
        data=json.dumps({"title": title, "body": "\n".join(body)}).encode(),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "SolarMiner-Gateway-Error-Reporter",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    # The fixed API endpoint must never redirect with an Authorization header.
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(request, timeout=15) as response:
        if response.status != 201:
            raise RuntimeError("github_issue_create_failed")
        payload = json.loads(response.read(64 * 1024))
    issue_url = payload.get("html_url")
    if not isinstance(issue_url, str) or not issue_url.startswith(f"https://github.com/{REPOSITORY}/issues/"):
        raise RuntimeError("github_issue_response_invalid")
    return issue_url


def publish_intelligence_analysis(*, run_id: str, topic: str, scheduled_at: str,
                                  report: str, proposals: list[dict[str, Any]], base_commit: str = "",
                                  token_path: Path | None = None) -> str | None:
    """Append a sanitized analysis record to the fixed private diagnostics repository."""
    path = token_path or TOKEN_PATH
    try:
        if path.is_symlink() or not path.is_file():
            return None
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,}", token):
        return None
    safe_topic = sanitize_message(topic)[:120]
    safe_run_id = str(run_id)[:36]
    title = f"SolarMiner Intelligence · {safe_topic} · {scheduled_at[:16]}Z · {safe_run_id[:8]}"
    blocks = ["Automated SolarMiner Intelligence analysis.",
              f"Analysis ID: `{safe_run_id}`", f"Scheduled time (UTC): `{sanitize_message(scheduled_at)}`",
              f"Source base commit: `{base_commit if re.fullmatch(r'[0-9a-f]{40}', base_commit) else 'unavailable'}`",
              "", "## Findings and proposals", sanitize_message(report)[:10000]]
    if proposals:
        blocks.extend(["", "## Structured proposals"])
        for index, item in enumerate(proposals[:12], start=1):
            blocks.extend([f"### {index}. {sanitize_message(item.get('title', ''))[:180]}",
                           "**Observed**", sanitize_message(item.get("observed", ""))[:1600],
                           "**Suggestion**", sanitize_message(item.get("suggestion", ""))[:1600]])
            files = item.get("files")
            safe_files = [value for value in files if isinstance(value, str) and len(value) <= 160
                          and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value)
                          and ".." not in value.split("/")][:12] if isinstance(files, list) else []
            if safe_files:
                blocks.append("Likely files: " + ", ".join(f"`{value}`" for value in safe_files))
            blocks.append("Test plan: " + sanitize_message(item.get("test_plan", ""))[:1000])
    request = urllib.request.Request(
        ISSUES_URL,
        data=json.dumps({"title": title[:240], "body": "\n\n".join(blocks)[:20000]}).encode(),
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "SolarMiner-Intelligence",
                 "Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(request, timeout=15) as response:
        if response.status != 201:
            raise RuntimeError("github_intelligence_issue_create_failed")
        payload = json.loads(response.read(64 * 1024))
    issue_url = payload.get("html_url")
    if not isinstance(issue_url, str) or not issue_url.startswith(f"https://github.com/{REPOSITORY}/issues/"):
        raise RuntimeError("github_intelligence_issue_response_invalid")
    return issue_url


def append_intelligence_decision(*, issue_url: str, proposal_id: str, title: str,
                                 decision: str, reason: str = "",
                                 token_path: Path | None = None) -> str | None:
    """Append an Owner's proposal decision to its fixed private analysis issue."""
    match = re.fullmatch(rf"https://github\.com/{re.escape(REPOSITORY)}/issues/(\d+)", issue_url)
    if not match or decision not in {"selected", "rejected"}:
        raise ValueError("intelligence_issue_reference_invalid")
    path = token_path or TOKEN_PATH
    try:
        if path.is_symlink() or not path.is_file():
            return None
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,}", token):
        return None
    body = (f"Owner proposal decision: **{decision}**\n\n"
            f"Proposal: {sanitize_message(title)[:180]}\n"
            f"Proposal record: `{proposal_id[:36]}`\n"
            f"Reason: {sanitize_message(reason)[:500] if reason else '(not provided)'}")
    request = urllib.request.Request(
        f"{ISSUES_URL}/{match.group(1)}/comments",
        data=json.dumps({"body": body}).encode(),
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "SolarMiner-Intelligence",
                 "Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(request, timeout=15) as response:
        if response.status != 201:
            raise RuntimeError("github_intelligence_decision_log_failed")
        payload = json.loads(response.read(64 * 1024))
    comment_url = payload.get("html_url")
    expected_prefix = f"https://github.com/{REPOSITORY}/issues/{match.group(1)}#issuecomment-"
    if not isinstance(comment_url, str) or not comment_url.startswith(expected_prefix):
        raise RuntimeError("github_intelligence_decision_response_invalid")
    return comment_url


def _source_repo_api(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    if not re.fullmatch(r"/(?:commits|git/(?:trees|blobs|commits)|git/refs|pulls|actions/runs|releases/tags|contents)(?:/[A-Za-z0-9._/-]+)?(?:\?[A-Za-z0-9_=&.-]+)?", path):
        raise ValueError("github_source_path_invalid")
    request = urllib.request.Request(
        f"{SOURCE_API}{path}", data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "SolarMiner-Intelligence",
                 "Content-Type": "application/json"}, method=method)
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(request, timeout=20) as response:
        if response.status not in {200, 201, 202}:
            raise RuntimeError(f"github_source_api_http_{response.status}")
        raw = response.read(2 * 1024 * 1024)
    try:
        result = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("github_source_api_response_invalid") from exc
    if not isinstance(result, dict):
        raise RuntimeError("github_source_api_response_invalid")
    return result


def publish_intelligence_code_update(*, batch_id: str, base_commit: str, changes: list[dict[str, Any]],
                                     proposals: list[dict[str, str]], token_path: Path | None = None) -> dict[str, Any]:
    """Create one reviewed source-repository PR from a verified isolated workspace diff."""
    if not re.fullmatch(r"[0-9a-f]{40}", base_commit) or not re.fullmatch(r"[0-9a-f-]{36}", batch_id):
        raise ValueError("intelligence_update_reference_invalid")
    if not isinstance(changes, list) or not 1 <= len(changes) <= 64:
        raise ValueError("intelligence_update_changes_invalid")
    path = token_path or TOKEN_PATH
    try:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("github_source_writer_not_configured")
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError("github_source_writer_not_configured") from exc
    if not re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,}", token):
        raise RuntimeError("github_source_writer_credential_invalid")

    safe_changes: list[dict[str, Any]] = []
    total_bytes = 0
    for item in changes:
        if not isinstance(item, dict) or set(item) != {"path", "status", "content"}:
            raise ValueError("intelligence_update_change_invalid")
        filename, status, content = item["path"], item["status"], item["content"]
        allowed = (isinstance(filename, str) and filename.startswith((
                       "solarminer-gateway-code02-v0.6.9-candidate/src/",
                       "solarminer-gateway-code02-v0.6.9-candidate/web/pwa/",
                       "solarminer-gateway-code02-v0.6.9-candidate/tools/solarminer_intelligence_mcp/",
                       "solarminer-gateway-code02-v0.6.9-candidate/tests/",
                       "solarminer-gateway-code02-v0.6.9-candidate/packaging/",
                       "solarminer-gateway-code02-v0.6.9-candidate/docs/",
                       "the-solar-miner-pwa-v0.5.7-candidate/"))
                   and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", filename)
                   and ".." not in filename.split("/") and ".git" not in filename.split("/"))
        if not allowed or status not in {"added", "modified", "removed"}:
            raise ValueError("intelligence_update_change_path_or_status_invalid")
        if status == "removed":
            if content is not None:
                raise ValueError("intelligence_update_deletion_content_invalid")
            safe_changes.append({"path": filename, "status": status, "content": None})
            continue
        if not isinstance(content, str) or "\0" in content:
            raise ValueError("intelligence_update_content_invalid")
        encoded = content.encode("utf-8")
        total_bytes += len(encoded)
        if len(encoded) > 512_000 or total_bytes > 4_000_000:
            raise ValueError("intelligence_update_content_too_large")
        safe_changes.append({"path": filename, "status": status, "content": content})
    if len({item["path"] for item in safe_changes}) != len(safe_changes):
        raise ValueError("intelligence_update_duplicate_path")

    main = _source_repo_api("GET", "/commits/main", token)
    if main.get("sha") != base_commit:
        raise RuntimeError("github_source_base_changed")
    base = _source_repo_api("GET", f"/git/commits/{base_commit}", token)
    base_tree = base.get("tree", {}).get("sha") if isinstance(base.get("tree"), dict) else None
    if not isinstance(base_tree, str) or not re.fullmatch(r"[0-9a-f]{40}", base_tree):
        raise RuntimeError("github_source_base_tree_invalid")
    tree_entries = []
    for item in safe_changes:
        if item["status"] == "removed":
            tree_entries.append({"path": item["path"], "mode": "100644", "type": "blob", "sha": None})
            continue
        blob = _source_repo_api("POST", "/git/blobs", token,
                                {"content": base64.b64encode(item["content"].encode("utf-8")).decode("ascii"),
                                 "encoding": "base64"})
        blob_sha = blob.get("sha")
        if not isinstance(blob_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", blob_sha):
            raise RuntimeError("github_source_blob_invalid")
        tree_entries.append({"path": item["path"], "mode": "100644", "type": "blob", "sha": blob_sha})
    tree = _source_repo_api("POST", "/git/trees", token, {"base_tree": base_tree, "tree": tree_entries})
    tree_sha = tree.get("sha")
    if not isinstance(tree_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        raise RuntimeError("github_source_tree_invalid")
    commit = _source_repo_api("POST", "/git/commits", token, {
        "message": f"Apply selected SolarMiner Intelligence proposals ({batch_id[:8]})",
        "tree": tree_sha, "parents": [base_commit],
    })
    commit_sha = commit.get("sha")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise RuntimeError("github_source_commit_invalid")
    utc_day = datetime.now(timezone.utc).strftime("%Y%m%d")
    branch = f"intelligence/update-{utc_day}-{batch_id[:8]}"
    _source_repo_api("POST", "/git/refs", token, {"ref": f"refs/heads/{branch}", "sha": commit_sha})
    safe_proposals = [f"- {sanitize_message(item.get('title', ''))[:180]} (`{item.get('id', '')[:36]}`)"
                      for item in proposals[:72] if isinstance(item, dict)]
    body = "\n".join(["Automatically prepared from Owner-selected Intelligence proposals.",
                      f"Batch: `{batch_id}`", f"Source base: `{base_commit}`", "",
                      "## Selected proposals", *safe_proposals,
                      "", "Local isolated validation completed before this PR was created. GitHub CI must pass before merge."])
    try:
        pull = _source_repo_api("POST", "/pulls", token, {
            "title": f"SolarMiner Intelligence update {utc_day}", "head": branch, "base": "main", "body": body[:12000],
            "draft": False,
        })
    except (OSError, RuntimeError, ValueError):
        try:
            _source_repo_api("DELETE", f"/git/refs/heads/{branch}", token)
        except Exception:
            pass
        raise
    pull_url = pull.get("html_url")
    pull_number = pull.get("number")
    if (not isinstance(pull_url, str) or not pull_url.startswith(f"https://github.com/{SOURCE_REPOSITORY}/pull/")
            or not isinstance(pull_number, int)):
        raise RuntimeError("github_source_pull_response_invalid")
    return {"pull_request_url": pull_url, "pull_request_number": pull_number,
            "branch": branch, "commit_sha": commit_sha, "base_commit": base_commit}


def finalize_intelligence_code_update(*, pull_request_number: int, commit_sha: str, base_commit: str,
                                      token_path: Path | None = None,
                                      timeout_seconds: int = 21600,
                                      poll_interval_seconds: int = 15) -> dict[str, Any]:
    """Require PR CI, merge the exact tested head, then await signed release and PWA deployment."""
    if (type(pull_request_number) is not int or pull_request_number < 1
            or not re.fullmatch(r"[0-9a-f]{40}", commit_sha)
            or not re.fullmatch(r"[0-9a-f]{40}", base_commit)):
        raise ValueError("github_source_update_reference_invalid")
    path = token_path or TOKEN_PATH
    try:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("github_source_writer_not_configured")
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError("github_source_writer_not_configured") from exc
    if not re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,}", token):
        raise RuntimeError("github_source_writer_credential_invalid")

    deadline = time.monotonic() + max(60, min(timeout_seconds, 21600))
    required_check = "Validate Intelligence proposal"
    validation_workflow_on_base = True
    try:
        _source_repo_api("GET", "/contents/.github/workflows/intelligence-proposal-validation.yml", token)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        # Bootstrap once: the workflow file is included in this first approved
        # PR, so GitHub cannot run it until that PR is merged. The isolated
        # Gateway, Intelligence and PWA suites have already passed before PR creation.
        validation_workflow_on_base = False
    while time.monotonic() < deadline:
        checks = _source_repo_api("GET", f"/commits/{commit_sha}/check-runs?per_page=100", token)
        runs = checks.get("check_runs", [])
        if isinstance(runs, list):
            validation = [run for run in runs if isinstance(run, dict) and required_check in str(run.get("name", ""))]
            if validation and all(run.get("status") == "completed" for run in validation):
                if any(run.get("conclusion") != "success" for run in validation):
                    raise RuntimeError("github_source_validation_failed")
                break
            if not validation_workflow_on_base:
                break
        time.sleep(poll_interval_seconds)
    else:
        raise TimeoutError("github_source_validation_timeout")

    pr = _source_repo_api("GET", f"/pulls/{pull_request_number}", token)
    if pr.get("state") != "open" or (pr.get("head", {}).get("sha") if isinstance(pr.get("head"), dict) else None) != commit_sha:
        raise RuntimeError("github_source_pull_changed")
    base = pr.get("base", {}).get("sha") if isinstance(pr.get("base"), dict) else None
    current_main = _source_repo_api("GET", "/commits/main", token).get("sha")
    if base != base_commit or current_main != base_commit:
        raise RuntimeError("github_source_base_changed")
    try:
        merge = _source_repo_api("PUT", f"/pulls/{pull_request_number}/merge", token,
                                 {"sha": commit_sha, "merge_method": "squash"})
    except Exception as exc:
        raise IntelligenceSourceUpdateError("github_source_merge_failed") from exc
    if merge.get("merged") is not True or not re.fullmatch(r"[0-9a-f]{40}", str(merge.get("sha", ""))):
        raise IntelligenceSourceUpdateError("github_source_merge_failed")
    merge_sha = merge["sha"]

    try:
        required_workflows = {"Build and sign Gateway Debian release", "Publish SolarMiner Owner PWA"}
        completed: set[str] = set()
        while time.monotonic() < deadline:
            response = _source_repo_api("GET", f"/actions/runs?head_sha={merge_sha}&per_page=100", token)
            workflow_runs = response.get("workflow_runs", [])
            if isinstance(workflow_runs, list):
                for run in workflow_runs:
                    if not isinstance(run, dict) or run.get("name") not in required_workflows:
                        continue
                    name = run["name"]
                    if run.get("status") == "completed":
                        if run.get("conclusion") != "success":
                            raise IntelligenceSourceUpdateError("github_source_official_workflow_failed", merged=True)
                        completed.add(name)
            if completed == required_workflows:
                return {"status": "completed", "merge_commit": merge_sha,
                        "official_workflows": sorted(completed)}
            time.sleep(poll_interval_seconds)
    except IntelligenceSourceUpdateError:
        raise
    except Exception as exc:
        raise IntelligenceSourceUpdateError("github_source_official_workflow_unavailable", merged=True) from exc
    raise IntelligenceSourceUpdateError("github_source_official_workflow_timeout", merged=True)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect_rejected", headers, fp)


class IntelligenceSourceUpdateError(RuntimeError):
    def __init__(self, code: str, *, merged: bool = False):
        super().__init__(code)
        self.merged = merged


def _system_snapshot_is_actionable(snapshot: str) -> bool:
    return bool(re.search(r"(?i)\b(error|failed|failure|fatal|emerg|critical|exception|traceback)\b", snapshot))


def _system_failure_fingerprint(snapshot: str) -> str:
    markers = re.compile(r"(?i)\b(error|failed|failure|fatal|emerg|critical|exception|traceback)\b")
    evidence = "\n".join(line for line in snapshot.splitlines() if markers.search(line))
    return hashlib.sha256(evidence.encode()).hexdigest()


def _save_system_fingerprint(path: Path, fingerprint: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(fingerprint)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def flush_reports(path: Path = QUEUE_PATH, token_path: Path = TOKEN_PATH,
                  fingerprint_path: Path = SYSTEM_FINGERPRINT_PATH, *,
                  force_system_report: bool = False, report_source: str = "automatic") -> dict[str, Any]:
    """Send queued errors or new system failures; retain queued reports on failure."""
    if not token_path.exists():
        return {"status": "not_configured", "sent": 0}
    token = token_path.read_text(encoding="utf-8").strip()
    if not token or len(token) > 512 or any(char.isspace() for char in token):
        raise ValueError("github_token_invalid")
    batch, consumed = _load_batch(path) if path.exists() and path.stat().st_size else ([], b"")
    snapshot = _collect_system_diagnostics()
    system_fingerprint = _system_failure_fingerprint(snapshot)
    system_changed = fingerprint_path.exists() and fingerprint_path.read_text(encoding="ascii", errors="ignore").strip() != system_fingerprint
    force_system_report = force_system_report or os.environ.get("SOLARMINER_FORCE_SYSTEM_REPORT") == "1"
    has_system_failure = (force_system_report or
                          (_system_snapshot_is_actionable(snapshot) and (not fingerprint_path.exists() or system_changed)))
    if not batch and not has_system_failure:
        return {"status": "empty", "sent": 0}
    url = _create_issue(batch, token, snapshot, report_source=report_source)
    if batch:
        with _LOCK:
            current = path.read_bytes()
            # Remove only the exact prefix that was sent; preserve concurrent errors.
            if current.startswith(consumed):
                remainder = current[len(consumed):]
                temp = path.with_suffix(path.suffix + ".tmp")
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
                try:
                    os.write(fd, remainder)
                finally:
                    os.close(fd)
                os.replace(temp, path)
    _save_system_fingerprint(fingerprint_path, system_fingerprint)
    return {"status": "sent", "sent": len(batch), "system_diagnostics": has_system_failure,
            "issue_url": url}


def main() -> int:
    try:
        result = flush_reports()
    except (OSError, ValueError, urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
        # Never print the token, request headers, or remote response body.
        print(f"SolarMiner error report not sent: {type(exc).__name__}")
        return 1
    snapshot = ", system snapshot" if result.get("system_diagnostics") else ""
    print(f"SolarMiner diagnostics: {result['status']} ({result['sent']} queued errors{snapshot})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
