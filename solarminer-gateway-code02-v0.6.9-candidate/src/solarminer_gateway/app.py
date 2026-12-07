from __future__ import annotations

import hashlib
import http.client
import ipaddress
import math
import asyncio
import base64
import csv
from html.parser import HTMLParser
import json
import logging
import io
import os
import re
import socket
import shutil
import secrets
import ssl
import stat
import subprocess
import statistics
from concurrent.futures import ThreadPoolExecutor
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import sqlite3
import threading
import time
import unicodedata
import uuid
import zipfile
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urlencode, urlsplit
from urllib.request import Request as URLRequest, urlopen
from urllib.error import HTTPError, URLError

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError

# argon2-cffi renamed InvalidHash to InvalidHashError in newer releases.
# Debian stable packages may still expose the older class name.
try:
    from argon2.exceptions import InvalidHashError
except ImportError:
    from argon2.exceptions import InvalidHash as InvalidHashError
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from . import connectors as connector_manager
from . import energy_registry
from . import energy_engine
from . import tuya_dps_registry
from . import site_profile
from . import integrations as hardware_integrations
from . import network_scanner
from . import shelly_credentials
from . import shelly_product_registry
from . import intelligence_bootstrap_client
from . import update_helper_client
from . import updates as update_manager
from . import error_reporting
from . import user_automation
from . import smart_device_engine
from . import system_components
from .error_reporting import install_error_queue_handler

VERSION = "0.6.0"  # Public API compatibility contract; package version is tracked separately.
PACKAGE_VERSION = "0.6.313"
DATA_DIR = Path(os.environ.get("SOLARMINER_DATA_DIR", "/var/lib/solarminer"))
DB_PATH = Path(os.environ.get("SOLARMINER_DB_PATH", str(DATA_DIR / "gateway.db")))
INTELLIGENCE_LOCAL_TOKEN_PATH = Path(os.environ.get("SOLARMINER_INTELLIGENCE_CLIENT_TOKEN_FILE", "/etc/solarminer/intelligence-client.token"))
INTELLIGENCE_BOOTSTRAP_STATUS_PATH = Path(os.environ.get("SOLARMINER_INTELLIGENCE_BOOTSTRAP_STATUS_FILE", str(DATA_DIR / "intelligence-bootstrap-status.json")))
BOOTSTRAP_PATH = Path(os.environ.get("SOLARMINER_BOOTSTRAP_PATH", str(DATA_DIR / "bootstrap.token")))
INSTANCE_MARKER = Path(os.environ.get("SOLARMINER_INSTANCE_MARKER", str(DATA_DIR / "initialized.marker")))
BOOTSTRAP_TTL = 15 * 60
SESSION_TTL = 8 * 60 * 60
PRESENCE_TTL_SECONDS = 120
PRESENCE_MIN_INTERVAL_SECONDS = 5
NONCE_WINDOW = 5 * 60
MAC_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
PASSWORDS = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2, hash_len=32, salt_len=16)
LOG = logging.getLogger("solarminer.gateway")
logging.basicConfig(level=os.environ.get("SOLARMINER_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
install_error_queue_handler()

# Deye polling is deliberately bounded to avoid overlapping slow Modbus reads.
_energy_sample_lock = threading.Lock()
_deye_read_lock = threading.Lock()
_deye_latency_state_lock = threading.Lock()
_deye_last_success_latency_seconds: float | None = None
_deye_next_poll_delay_seconds = 5.0
_last_deye_diagnostic_log_at = 0.0
_latest_deye_sample: dict[str, Any] | None = None
_recent_deye_samples: list[dict[str, Any]] = []
DEYE_IP_RECOVERY_AFTER_SECONDS = 60.0
DEYE_IP_RECOVERY_RETRY_SECONDS = 60.0
_deye_ip_recovery_lock = threading.Lock()
_deye_unreachable_since: dict[tuple[str, str, str, str], float] = {}
_deye_last_ip_recovery_attempt: dict[tuple[str, str, str, str], float] = {}
_tuya_last_diagnostic_log_at = 0.0
SMART_DEVICE_ENGINE_STATE_KEY = "smart_device_engine_snapshot"
SMART_DEVICE_ENGINE_CONCURRENCY = 8
_smart_device_engine_tasks: set[asyncio.Task] = set()
_smart_device_engine_status: dict[str, Any] = {
    "state": "starting", "consecutive_failures": 0, "last_error_type": None,
    "last_failure_at": None, "retry_in_seconds": 0,
}
_smart_device_command_router = smart_device_engine.SmartDeviceCommandRouter()
_smart_engine_urgent_polls: set[tuple[str, str]] = set()
_smart_engine_urgent_polls_lock = threading.Lock()
_dispatch_lock = threading.Lock()
_user_automation_lock = threading.Lock()
_user_automation_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="user-automation")
_user_automation_futures: dict[str, Any] = {}
_user_automation_futures_lock = threading.Lock()
_user_automation_context_lock = threading.Lock()
_user_automation_context_cache: dict[str, Any] = {"updated_at": 0.0, "weather": None, "solar": None}
_dispatch_last_sent: dict[str, tuple[str, float]] = {}
_deye_history_jobs_lock = threading.Lock()
_deye_history_jobs: dict[str, dict[str, Any]] = {}
_tesla_oauth_pending_lock = threading.Lock()
_tesla_oauth_pending: dict[str, dict[str, Any]] = {}
_intelligence_provider_diagnostics_lock = threading.Lock()
_intelligence_provider_diagnostics: dict[str, dict[str, Any]] = {}


def _provider_diagnostic_update(request_id: str | None, *, stage: str | None = None,
                                state: str | None = None, error_type: str | None = None,
                                error_reason: str | None = None,
                                http_status: int | None = None) -> None:
    """Keep a bounded, secret-free trace for Owner troubleshooting of provider status."""
    if not isinstance(request_id, str):
        return
    try:
        uuid.UUID(request_id)
    except (ValueError, AttributeError):
        return
    now = time.monotonic()
    with _intelligence_provider_diagnostics_lock:
        entry = _intelligence_provider_diagnostics.get(request_id)
        if entry is None:
            return
        if stage and stage != entry.get("stage"):
            previous = entry.get("stage")
            if previous:
                entry["steps"].append({"stage": previous,
                                       "duration_ms": max(0, round((now - entry["stage_started"]) * 1000))})
            entry["stage"] = stage
            entry["stage_started"] = now
        if state:
            entry["state"] = state
        if error_type:
            entry["error_type"] = error_type[:80]
        if error_reason:
            # Stable allow-listed reason, never an exception string or payload.
            entry["error_reason"] = error_reason[:80]
        if http_status is not None:
            entry["http_status"] = http_status
        entry["updated_at"] = utcnow()
        entry["total_elapsed_ms"] = max(0, round((now - entry["started"]) * 1000))
        if stage:
            LOG.info("Intelligence trace diagnostic_id=%s stage=%s state=%s elapsed_ms=%d",
                     request_id, stage[:48], entry.get("state") or "unknown", entry["total_elapsed_ms"])
        if error_type:
            LOG.warning("Intelligence provider diagnostic request_id=%s stage=%s error_type=%s",
                        request_id, entry.get("stage") or "unknown", error_type[:80])


def _safe_intelligence_content_preview(value: str) -> str:
    """Return a short Owner-console preview while removing likely secrets/control chars."""
    preview = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value)).replace("\r", " ").replace("\n", " ")
    preview = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+", r"\1[REDACTED]", preview)
    preview = re.sub(r"(?i)(\b(?:password|passwd|token|secret|api[_-]?key|cookie)\b\s*[:=]\s*)[^\s,;]+", r"\1[REDACTED]", preview)
    preview = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{20,})\b", "[REDACTED]", preview)
    return preview[:240]


def _provider_diagnostic_snapshot(request_id: str) -> dict[str, Any] | None:
    now = time.monotonic()
    with _intelligence_provider_diagnostics_lock:
        entry = _intelligence_provider_diagnostics.get(request_id)
        if entry is None:
            return None
        snapshot = {key: entry.get(key) for key in
                    ("request_id", "state", "stage", "error_type", "error_reason", "http_status", "updated_at")}
        snapshot["total_elapsed_ms"] = max(0, round((now - entry["started"]) * 1000))
        snapshot["stage_elapsed_ms"] = max(0, round((now - entry["stage_started"]) * 1000))
        snapshot["steps"] = list(entry["steps"])
        return snapshot


def _expire_tesla_oauth_pending(state: str) -> None:
    with _tesla_oauth_pending_lock:
        pending = _tesla_oauth_pending.get(state)
        if pending and pending.get("expires_at", 0) <= time.time():
            _tesla_oauth_pending.pop(state, None)
_shelly_blu_read_cache_lock = threading.Lock()
_shelly_blu_read_cache: dict[tuple[str, ...], tuple[float, list[dict[str, Any]], list[dict[str, Any]]]] = {}

ROLES = {"owner", "admin", "operator", "viewer"}
PERMISSIONS = {
    "owner": {"read", "operate", "manage_users", "manage_devices", "manage_roles", "manage_gateway", "recover"},
    "admin": {"read", "operate", "manage_users", "manage_devices"},
    "operator": {"read", "operate"},
    "viewer": {"read"},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS system_state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL, username TEXT NOT NULL UNIQUE,
 password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('owner','admin','operator','viewer')),
 status TEXT NOT NULL CHECK(status IN ('active','revoked')), created_at TEXT NOT NULL,
 credential_version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS devices(
 id TEXT PRIMARY KEY, public_key_pem TEXT NOT NULL, public_key_sha256 TEXT NOT NULL UNIQUE,
 mac_declared TEXT NOT NULL, mac_status TEXT NOT NULL CHECK(mac_status IN ('declared','verified')),
 status TEXT NOT NULL CHECK(status IN ('active','revoked')), created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_devices(
 user_id TEXT NOT NULL REFERENCES users(id), device_id TEXT NOT NULL REFERENCES devices(id),
 status TEXT NOT NULL CHECK(status IN ('active','revoked')), created_at TEXT NOT NULL,
 PRIMARY KEY(user_id, device_id)
);
CREATE TABLE IF NOT EXISTS bootstrap(
 id INTEGER PRIMARY KEY CHECK(id=1), token_sha256 TEXT NOT NULL, expires_at INTEGER NOT NULL,
 consumed_at INTEGER, state TEXT NOT NULL, setup_password_hash TEXT
);
CREATE TABLE IF NOT EXISTS bootstrap_attempts(ip_hash TEXT NOT NULL, attempted_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_bootstrap_attempts_ip_time ON bootstrap_attempts(ip_hash,attempted_at);
CREATE TABLE IF NOT EXISTS password_device_attempts(ip_hash TEXT NOT NULL, account_hash TEXT NOT NULL, attempted_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_password_device_attempts_ip_time ON password_device_attempts(ip_hash,attempted_at);
CREATE TABLE IF NOT EXISTS sessions(
 token_sha256 TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), device_id TEXT NOT NULL REFERENCES devices(id),
 created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, revoked_at INTEGER, credential_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS nonces(
 device_id TEXT NOT NULL REFERENCES devices(id), nonce TEXT NOT NULL, timestamp INTEGER NOT NULL,
 PRIMARY KEY(device_id, nonce)
);
CREATE TABLE IF NOT EXISTS audit(
 id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL, actor_user_id TEXT,
 action TEXT NOT NULL, target TEXT, outcome TEXT NOT NULL, details_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intelligence_service_tokens(
 id TEXT PRIMARY KEY, label TEXT NOT NULL, token_sha256 TEXT NOT NULL UNIQUE,
 created_at TEXT NOT NULL, revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS intelligence_request_limits(
 user_id TEXT NOT NULL, window_start INTEGER NOT NULL, request_count INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(user_id, window_start)
);
CREATE TABLE IF NOT EXISTS intelligence_workspace_test_limits(
 service_id TEXT NOT NULL, window_start INTEGER NOT NULL, request_count INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(service_id, window_start)
);
CREATE TABLE IF NOT EXISTS intelligence_device_latency_observations(
 device_key TEXT NOT NULL, last_attempt_at REAL NOT NULL, latency_ms REAL NOT NULL,
 sampled_at TEXT NOT NULL, PRIMARY KEY(device_key,last_attempt_at)
);
CREATE TABLE IF NOT EXISTS intelligence_reviews(
 id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
 review_kind TEXT NOT NULL CHECK(review_kind IN ('daily_engine_review')),
 report_text TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'scheduled_openclaude'
);
CREATE TABLE IF NOT EXISTS intelligence_analysis_delivery_failures(
 id TEXT PRIMARY KEY, topic_id TEXT NOT NULL, scheduled_for_utc TEXT NOT NULL, attempted_at TEXT NOT NULL,
 request_sha256 TEXT NOT NULL, submitted_payload TEXT NOT NULL, gateway_http_status INTEGER,
 gateway_response TEXT NOT NULL DEFAULT '', error_code TEXT NOT NULL DEFAULT '', github_url TEXT NOT NULL DEFAULT '',
 github_sync_status TEXT NOT NULL DEFAULT 'pending'
);
CREATE INDEX IF NOT EXISTS idx_intelligence_delivery_failures_attempted ON intelligence_analysis_delivery_failures(attempted_at DESC);
CREATE TABLE IF NOT EXISTS intelligence_analysis_settings(
 topic_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)), updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intelligence_analysis_runs(
 id TEXT PRIMARY KEY, topic_id TEXT NOT NULL, scheduled_for_utc TEXT NOT NULL, created_at TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('completed','no_findings','failed','skipped')),
 title TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', findings_json TEXT NOT NULL DEFAULT '[]',
 report_text TEXT NOT NULL DEFAULT '', base_commit TEXT NOT NULL DEFAULT '', error_code TEXT NOT NULL DEFAULT '',
 github_url TEXT NOT NULL DEFAULT '', github_sync_status TEXT NOT NULL DEFAULT 'pending',
 UNIQUE(topic_id,scheduled_for_utc)
);
CREATE TABLE IF NOT EXISTS intelligence_analysis_proposals(
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES intelligence_analysis_runs(id), topic_id TEXT NOT NULL,
 title TEXT NOT NULL, observed TEXT NOT NULL, suggestion TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '[]',
 files_json TEXT NOT NULL DEFAULT '[]', test_plan TEXT NOT NULL DEFAULT '', base_commit TEXT NOT NULL DEFAULT '',
 decision TEXT NOT NULL DEFAULT 'pending' CHECK(decision IN ('pending','selected','rejected','applied')),
 decision_at TEXT, rejection_reason TEXT NOT NULL DEFAULT '', applied_at TEXT, archived_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_intelligence_proposals_decision ON intelligence_analysis_proposals(decision,topic_id);
CREATE TABLE IF NOT EXISTS intelligence_update_batches(
 id TEXT PRIMARY KEY, utc_day TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('queued','running','completed','failed','conflict')),
 proposal_ids_json TEXT NOT NULL, base_commit TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
 completed_at TEXT, github_url TEXT NOT NULL DEFAULT '', error_code TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS device_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL, device_id TEXT NOT NULL,
 device_name TEXT NOT NULL, event_type TEXT NOT NULL, channel_code TEXT NOT NULL DEFAULT '',
 old_value_json TEXT, new_value_json TEXT, source TEXT NOT NULL DEFAULT 'TUYA_LAN'
);
CREATE TABLE IF NOT EXISTS device_observations(
 device_id TEXT NOT NULL, observation_key TEXT NOT NULL, value_json TEXT NOT NULL,
 observed_at TEXT NOT NULL, PRIMARY KEY(device_id, observation_key)
);
CREATE TABLE IF NOT EXISTS network_device_inventory(
 mac TEXT PRIMARY KEY, name TEXT NOT NULL, device_type TEXT NOT NULL DEFAULT 'unknown',
 manufacturer TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', last_ip TEXT NOT NULL DEFAULT '',
 product_id TEXT NOT NULL DEFAULT '',
 source_provider TEXT NOT NULL DEFAULT '', source_device_id TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_seen_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS gateway_device_inventory(
 device_key TEXT PRIMARY KEY, source_provider TEXT NOT NULL DEFAULT '', source_device_id TEXT NOT NULL DEFAULT '',
 source_links_json TEXT NOT NULL DEFAULT '[]', name TEXT NOT NULL, name_source TEXT NOT NULL DEFAULT 'source',
 device_type TEXT NOT NULL DEFAULT 'unknown', mac TEXT NOT NULL DEFAULT '', last_ip TEXT NOT NULL DEFAULT '',
 manufacturer TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', product_id TEXT NOT NULL DEFAULT '',
 confirmation_status TEXT NOT NULL DEFAULT 'pending' CHECK(confirmation_status IN ('pending','confirmed')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_seen_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS shelly_command_history(
 command_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, channel_id INTEGER NOT NULL,
 requested_on INTEGER NOT NULL, command_state TEXT NOT NULL, observed_on INTEGER,
 occurred_at TEXT NOT NULL, completed_at TEXT
);
CREATE TABLE IF NOT EXISTS shelly_devices(
 device_id TEXT PRIMARY KEY, mac TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
 host TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', generation INTEGER NOT NULL,
 device_type TEXT NOT NULL DEFAULT 'smart',
 protocol TEXT NOT NULL, firmware TEXT NOT NULL DEFAULT '', capabilities_json TEXT NOT NULL DEFAULT '[]',
 room TEXT NOT NULL DEFAULT '', auth_ciphertext BLOB NOT NULL DEFAULT X'', enabled INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_seen_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS shelly_blu_devices(
 mac TEXT PRIMARY KEY, name TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', device_type TEXT NOT NULL DEFAULT 'smart_sensor',
 bridge_mac TEXT NOT NULL, bridge_host TEXT NOT NULL, last_rssi INTEGER, values_json TEXT NOT NULL DEFAULT '[]',
 last_seen_at TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shelly_blu_scan_observations(
 bridge_mac TEXT NOT NULL, mac TEXT NOT NULL, observed_at REAL NOT NULL, details_json TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(bridge_mac,mac)
);
CREATE INDEX IF NOT EXISTS idx_shelly_blu_scan_observations_age ON shelly_blu_scan_observations(observed_at);
CREATE INDEX IF NOT EXISTS idx_shelly_devices_host ON shelly_devices(host);
CREATE TABLE IF NOT EXISTS tuya_product_dps_map(
 protocol TEXT NOT NULL DEFAULT 'tuya', manufacturer TEXT NOT NULL DEFAULT 'Tuya',
 product_id TEXT NOT NULL, product_name TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '',
 device_kind TEXT NOT NULL DEFAULT 'unknown', dps_id INTEGER NOT NULL, dps_code TEXT NOT NULL DEFAULT '',
 semantic_code TEXT NOT NULL DEFAULT 'unknown', description TEXT NOT NULL DEFAULT '',
 data_type TEXT NOT NULL DEFAULT 'unknown', unit TEXT, scale REAL, confidence TEXT NOT NULL DEFAULT 'UNKNOWN',
 source TEXT NOT NULL DEFAULT '', validation_status TEXT NOT NULL DEFAULT 'reference_only',
 read_supported INTEGER NOT NULL DEFAULT 1, write_supported INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL, PRIMARY KEY(protocol, product_id, dps_id)
);
CREATE TABLE IF NOT EXISTS tuya_canonical_features(
 canonical_key TEXT PRIMARY KEY, display_name TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
 canonical_unit TEXT NOT NULL DEFAULT '', canonical_type TEXT NOT NULL DEFAULT 'unknown',
 units_json TEXT NOT NULL DEFAULT '[]', description TEXT NOT NULL DEFAULT '',
 source TEXT NOT NULL DEFAULT 'solarminer_registry', registry_version INTEGER NOT NULL DEFAULT 1,
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smart_product_catalog(
 manufacturer TEXT NOT NULL, protocol TEXT NOT NULL, product_code TEXT NOT NULL,
 product_name TEXT NOT NULL DEFAULT '', device_kind TEXT NOT NULL DEFAULT 'smart',
 capabilities_json TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL DEFAULT '',
 confidence TEXT NOT NULL DEFAULT 'observed', updated_at TEXT NOT NULL,
 PRIMARY KEY(manufacturer,protocol,product_code)
);
CREATE TABLE IF NOT EXISTS smart_product_profile_details(
 manufacturer TEXT NOT NULL, protocol TEXT NOT NULL, product_code TEXT NOT NULL,
 profile_json TEXT NOT NULL, source_url TEXT NOT NULL DEFAULT '', source_revision TEXT NOT NULL DEFAULT '',
 updated_at TEXT NOT NULL,
 PRIMARY KEY(manufacturer,protocol,product_code),
 FOREIGN KEY(manufacturer,protocol,product_code) REFERENCES smart_product_catalog(manufacturer,protocol,product_code)
);
CREATE TABLE IF NOT EXISTS smart_product_catalog_sources(
 source_key TEXT PRIMARY KEY, source_revision TEXT NOT NULL, imported_count INTEGER NOT NULL,
 imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shelly_product_profiles(
 manufacturer TEXT NOT NULL, protocol TEXT NOT NULL, product_code TEXT NOT NULL,
 product_name TEXT NOT NULL, generation INTEGER NOT NULL, device_kind TEXT NOT NULL,
 capabilities_json TEXT NOT NULL, metrics_json TEXT NOT NULL, commands_json TEXT NOT NULL,
 settings_sections_json TEXT NOT NULL, sources_json TEXT NOT NULL, confidence TEXT NOT NULL,
 updated_at TEXT NOT NULL, PRIMARY KEY(manufacturer,protocol,product_code)
);
CREATE INDEX IF NOT EXISTS idx_tuya_dps_category ON tuya_product_dps_map(protocol, category, device_kind, product_id);
CREATE TABLE IF NOT EXISTS tuya_product_identity(
 product_id TEXT NOT NULL, product TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '',
 device_kind TEXT NOT NULL DEFAULT 'unknown', product_name_pt TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
 PRIMARY KEY(product_id,product,category,device_kind)
);
CREATE TABLE IF NOT EXISTS tuya_product_dps_map_scoped(
 product_id TEXT NOT NULL, product TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '',
 device_kind TEXT NOT NULL DEFAULT 'unknown', dps_id INTEGER NOT NULL, dps_code TEXT NOT NULL DEFAULT '',
 semantic_code TEXT NOT NULL DEFAULT 'unknown', description TEXT NOT NULL DEFAULT '', data_type TEXT NOT NULL DEFAULT 'unknown',
 unit TEXT, scale REAL, write_supported INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
 PRIMARY KEY(product_id,product,category,device_kind,dps_id)
);
CREATE TABLE IF NOT EXISTS tuya_pid_dps_editor(
 product_id TEXT NOT NULL, dps_id INTEGER NOT NULL, payload_json TEXT NOT NULL,
 updated_at TEXT NOT NULL, PRIMARY KEY(product_id,dps_id)
);
CREATE TABLE IF NOT EXISTS tuya_pid_capabilities(
 product_id TEXT NOT NULL, source_kind TEXT NOT NULL CHECK(source_kind IN ('function','status')),
 code TEXT NOT NULL, payload_json TEXT NOT NULL, synchronized_at TEXT NOT NULL,
 PRIMARY KEY(product_id,source_kind,code)
);
CREATE TABLE IF NOT EXISTS device_card_templates(
 card_code TEXT PRIMARY KEY, manufacturer TEXT NOT NULL, protocol TEXT NOT NULL,
 product_id TEXT NOT NULL DEFAULT '', product_name TEXT NOT NULL DEFAULT '',
 available INTEGER NOT NULL DEFAULT 1, layout_json TEXT NOT NULL DEFAULT '{}',
 updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_device_card_templates_product
 ON device_card_templates(manufacturer,protocol,product_id);
CREATE TABLE IF NOT EXISTS device_card_assignments(
 device_id TEXT PRIMARY KEY, card_code TEXT NOT NULL REFERENCES device_card_templates(card_code),
 updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shelly_command_history_device_time ON shelly_command_history(device_id,occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_gateway_device_inventory_mac ON gateway_device_inventory(mac);
CREATE INDEX IF NOT EXISTS idx_gateway_device_inventory_status ON gateway_device_inventory(confirmation_status, name);
CREATE INDEX IF NOT EXISTS idx_device_events_device_time ON device_events(device_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_device_events_occurred_at ON device_events(occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_occurred_at ON audit(occurred_at DESC);
CREATE TABLE IF NOT EXISTS owner_recovery_keys(
 id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL REFERENCES users(id),
 verifier_sha256 TEXT NOT NULL, generation INTEGER NOT NULL CHECK(generation >= 1),
 status TEXT NOT NULL CHECK(status IN ('active','consumed')),
 created_at TEXT NOT NULL, consumed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_owner_recovery_one_active
 ON owner_recovery_keys(owner_user_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_nonces_timestamp ON nonces(timestamp);
CREATE INDEX IF NOT EXISTS idx_user_devices_device ON user_devices(device_id);
CREATE TABLE IF NOT EXISTS device_pairing_codes(
 token_sha256 TEXT PRIMARY KEY, created_by_user_id TEXT NOT NULL REFERENCES users(id),
 target_user_id TEXT NOT NULL REFERENCES users(id), created_at INTEGER NOT NULL,
 expires_at INTEGER NOT NULL, used_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_pairing_codes_expiry ON device_pairing_codes(expires_at,used_at);
CREATE TABLE IF NOT EXISTS invites(
 id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL REFERENCES users(id),
 role TEXT NOT NULL CHECK(role IN ('viewer','operator')), label TEXT NOT NULL,
 created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, used_at INTEGER,
 revoked_at INTEGER, revoked_by TEXT REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_invites_owner_created ON invites(owner_id,created_at DESC);
CREATE TABLE IF NOT EXISTS invite_nonces(
 token_hash TEXT NOT NULL, nonce TEXT NOT NULL, timestamp INTEGER NOT NULL,
 PRIMARY KEY(token_hash,nonce)
);
CREATE INDEX IF NOT EXISTS idx_invite_nonces_timestamp ON invite_nonces(timestamp);
CREATE TABLE IF NOT EXISTS invite_attempts(
 ip_hash TEXT NOT NULL, attempted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invite_attempts_ip_time ON invite_attempts(ip_hash,attempted_at);
CREATE TABLE IF NOT EXISTS update_operations(
 id TEXT PRIMARY KEY, state TEXT NOT NULL, installed_version TEXT NOT NULL, target_version TEXT,
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, details_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_update_operations_updated ON update_operations(updated_at DESC);
"""

# Additive presence migration. User/device identity is derived exclusively from
# the authenticated session; the client cannot name another user or device.
PRESENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_presence(
 user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
 last_seen INTEGER NOT NULL,
 expires_at INTEGER NOT NULL,
 connection_method TEXT NOT NULL DEFAULT 'unknown' CHECK(connection_method IN ('unknown')),
 PRIMARY KEY(user_id, device_id)
);
CREATE INDEX IF NOT EXISTS idx_user_presence_expiry ON user_presence(expires_at);
"""

# Additive A1 migration. The trigger is the final integrity boundary even if
# a future API path forgets to check the active-owner invariant.
A1_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS protect_last_active_owner_update
BEFORE UPDATE OF role, status ON users
WHEN OLD.role='owner' AND OLD.status='active'
 AND (NEW.role <> 'owner' OR NEW.status <> 'active')
 AND (SELECT COUNT(*) FROM users WHERE role='owner' AND status='active') <= 1
BEGIN
 SELECT RAISE(ABORT, 'last_active_owner_protected');
END;

CREATE TRIGGER IF NOT EXISTS protect_last_active_owner_delete
BEFORE DELETE ON users
WHEN OLD.role='owner' AND OLD.status='active'
 AND (SELECT COUNT(*) FROM users WHERE role='owner' AND status='active') <= 1
BEGIN
 SELECT RAISE(ABORT, 'last_active_owner_protected');
END;

CREATE TRIGGER IF NOT EXISTS protect_last_active_owner_replace
BEFORE INSERT ON users
WHEN (SELECT COUNT(*) FROM users WHERE role='owner' AND status='active') <= 1
 AND EXISTS (SELECT 1 FROM users WHERE (id=NEW.id OR username=NEW.username)
             AND role='owner' AND status='active')
 AND (NEW.role <> 'owner' OR NEW.status <> 'active')
BEGIN
 SELECT RAISE(ABORT, 'last_active_owner_protected');
END;

CREATE TRIGGER IF NOT EXISTS invalidate_sessions_on_role_change
AFTER UPDATE OF role ON users
WHEN OLD.role <> NEW.role
BEGIN
 UPDATE users SET credential_version=credential_version+1 WHERE id=NEW.id;
END;
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def request_source_ip(request: Request) -> str:
    # The app listens only on loopback behind the packaged Nginx proxy. Nginx
    # overwrites X-Real-IP, so this is the actual client address for rate limits.
    forwarded = request.headers.get("x-real-ip", "").strip()
    if forwarded and len(forwarded) <= 64:
        return forwarded
    return request.client.host if request.client else "unknown"


def normalize_mac(value: str) -> str:
    if not isinstance(value, str) or not MAC_RE.fullmatch(value):
        raise HTTPException(422, "invalid_mac")
    return value.upper()


def local_arp_entries(path: Path = Path("/proc/net/arp")) -> dict[str, str]:
    """Return only unambiguous private LAN IPs indexed by MAC.

    Proxy ARP/extenders can expose one MAC for multiple IPs. Never let a
    last-wins dictionary silently select one of those addresses.
    """
    candidates: dict[str, set[str]] = {}
    try:
        lines = path.read_text(encoding="ascii", errors="ignore").splitlines()[1:]
    except OSError:
        return {}
    for line in lines:
        fields = line.split()
        if len(fields) < 6 or fields[2] != "0x2":
            continue
        try:
            ip = hardware_integrations._private_ip(fields[0])
            mac = normalize_mac(fields[3])
        except (ValueError, HTTPException):
            continue
        candidates.setdefault(mac, set()).add(ip)
    return {mac: next(iter(ips)) for mac, ips in candidates.items() if len(ips) == 1}


def _inventory_mac(value: Any) -> str:
    """Normalize saved MAC aliases to a single uppercase colon form."""
    if not isinstance(value, str):
        return ""
    compact = re.sub(r"[^0-9A-Fa-f]", "", value)
    if len(compact) != 12 or not re.fullmatch(r"[0-9A-Fa-f]{12}", compact):
        return ""
    compact = compact.upper()
    return ":".join(compact[index:index + 2] for index in range(0, 12, 2))


def _shelly_engine_key(host: str, mac: str = "") -> str:
    """Return the configured device key so discovery and polling share a lane."""
    normalized_mac = _inventory_mac(mac)
    try:
        with db() as conn:
            row = conn.execute("""SELECT device_id FROM shelly_devices
                WHERE (?<>'' AND mac=?) OR lower(host)=lower(?)
                ORDER BY CASE WHEN (?<>'' AND mac=?) THEN 0 ELSE 1 END LIMIT 1""",
                (normalized_mac, normalized_mac, str(host or ""), normalized_mac, normalized_mac)).fetchone()
        if row and row[0]:
            return str(row[0])
    except (sqlite3.Error, OSError):
        pass
    return f"shelly:{normalized_mac}" if normalized_mac else f"shelly-host:{str(host or '')[:128]}"


def _enrich_shelly_scan(report: dict[str, Any]) -> None:
    """Ask announced Shelly hosts for their authoritative full MAC identity."""
    for host in report.get("hosts", []):
        if not isinstance(host, dict):
            continue
        evidence = " ".join(str(host.get(key) or "") for key in
                            ("hostname", "friendly_name", "manufacturer", "model")).casefold()
        if "shelly" not in evidence:
            continue
        try:
            host_ip = str(host.get("ip") or "")
            engine_key = _shelly_engine_key(host_ip, str(host.get("mac") or ""))
            identity = _smart_device_engine_command("shelly", engine_key,
                lambda: hardware_integrations.shelly_integration.identify_and_read(host_ip))
            shelly_mac = _inventory_mac(identity.get("mac"))
            arp_mac = _inventory_mac(host.get("mac"))
            if shelly_mac and (not arp_mac or arp_mac == shelly_mac):
                host["mac"] = shelly_mac
                host["mac_source"] = "shelly_device_info"
                host["manufacturer"] = "Shelly"
                host["model"] = identity.get("model") or host.get("model")
                host["shelly_generation"] = identity.get("generation")
                host["protocol"] = identity.get("protocol")
                host["shelly_firmware"] = identity.get("firmware")
                host["discovery_methods"] = sorted(set(host.get("discovery_methods", [])) | {"shelly_device_info"})
                if "bluetooth" in identity.get("capabilities", []):
                    try:
                        bridge = _smart_device_engine_command("shelly", engine_key,
                            lambda: hardware_integrations.shelly_integration.inspect_bluetooth_bridge(host_ip))
                        host["shelly_bluetooth_bridge"] = {
                            "candidate": bool(bridge.get("bridge_candidate")),
                            "bthome_discovery_api": bridge.get("bthome_discovery_api", "not_supported"),
                            "model": bridge.get("model") or identity.get("model"),
                            "firmware": bridge.get("firmware") or identity.get("firmware"),
                        }
                    except (OSError, ValueError, RuntimeError):
                        host["shelly_bluetooth_bridge"] = {"candidate": True, "bthome_discovery_api": "probe_failed"}
            elif shelly_mac and arp_mac and shelly_mac != arp_mac:
                host["identity_conflict"] = {"arp_mac": arp_mac, "device_mac": shelly_mac}
        except (OSError, ValueError, RuntimeError):
            continue


def _remember_shelly_blu_scan(conn: sqlite3.Connection, devices: list[dict[str, Any]]) -> None:
    """Keep short-lived proof that a bridge recently observed each sensor."""
    now = time.time()
    conn.execute("DELETE FROM shelly_blu_scan_observations WHERE observed_at<?", (now - 300,))
    for item in devices:
        if not isinstance(item, dict):
            continue
        bridge_mac, mac = _inventory_mac(item.get("bridge_mac")), _inventory_mac(item.get("mac"))
        if not bridge_mac or not mac:
            continue
        conn.execute("""INSERT INTO shelly_blu_scan_observations(bridge_mac,mac,observed_at,details_json)
            VALUES(?,?,?,?) ON CONFLICT(bridge_mac,mac) DO UPDATE SET observed_at=excluded.observed_at,
            details_json=excluded.details_json""",
            (bridge_mac, mac, now, json.dumps(item, separators=(",", ":"))))


def _recent_shelly_blu_scan_observations(conn: sqlite3.Connection, *, max_age_seconds: int = 300) -> list[dict[str, Any]]:
    """Return recent BLE observations without starting a blocking bridge scan."""
    cutoff = time.time() - max(1, int(max_age_seconds))
    rows = conn.execute("""SELECT mac,observed_at,details_json FROM shelly_blu_scan_observations
        WHERE observed_at>=? ORDER BY observed_at DESC""", (cutoff,)).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        mac = _inventory_mac(row["mac"])
        if not mac or mac in latest:
            continue
        try:
            item = json.loads(row["details_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(item, dict):
            latest[mac] = {**item, "mac": mac, "observed_at": float(row["observed_at"])}
    return list(latest.values())


def _scan_registered_shelly_blu_bridges(conn: sqlite3.Connection, *, duration_seconds: float = 30.0,
                                        bridge_macs: set[str] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read nearby BLU advertisements through already registered local gateways."""
    rows = conn.execute("""SELECT mac,name,host,model,device_type,auth_ciphertext FROM shelly_devices
        WHERE enabled=1 AND (device_type IN ('smart_blugw','smart_gateway') OR model LIKE '%BLU Gateway%'
            OR model LIKE '%BLU GW%' OR model LIKE '%BLUGW%' OR model LIKE '%GWF-KZ01%' OR model LIKE '%SNGW-BT01%'
            OR upper(model) LIKE '%SN-GW-BT01%' OR upper(model) LIKE '%SN GW BT01%')
        ORDER BY name COLLATE NOCASE LIMIT 8""").fetchall()
    if bridge_macs is not None:
        wanted = {_inventory_mac(value) for value in bridge_macs if _inventory_mac(value)}
        rows = [row for row in rows if _inventory_mac(row["mac"]) in wanted]
    devices: dict[str, dict[str, Any]] = {}
    bridges: list[dict[str, Any]] = []
    for row in rows:
        bridge_mac = _inventory_mac(row["mac"])
        try:
            credentials = shelly_credentials.open_credentials(DATA_DIR, row["auth_ciphertext"] or b"")
            result = hardware_integrations.shelly_integration.discover_bluetooth_devices(
                str(row["host"] or ""), username=str(credentials.get("username") or ""),
                password=str(credentials.get("password") or ""), duration_seconds=duration_seconds)
        except (OSError, RuntimeError, ValueError) as exc:
            bridges.append({"mac": bridge_mac, "name": str(row["name"] or "Shelly BLU Gateway")[:120],
                            "state": "unavailable", "reason": str(exc)[:100]})
            continue
        bridge = result.get("bridge") if isinstance(result.get("bridge"), dict) else {}
        scan_diagnostic = result.get("diagnostic") if isinstance(result.get("diagnostic"), dict) else {}
        if scan_diagnostic:
            # Diagnostic contains only bridge-reported scanner state and RPC
            # error metadata; never credentials or script contents.
            LOG.info("Shelly BLU scan diagnostic mac=%s stage=%s result=%s",
                     bridge_mac, str(scan_diagnostic.get("stage") or "unknown")[:48],
                     json.dumps(scan_diagnostic, ensure_ascii=True, separators=(",", ":"))[:1200])
        bridges.append({"mac": bridge_mac or _inventory_mac(bridge.get("mac")),
                        "name": str(row["name"] or "Shelly BLU Gateway")[:120],
                        "model": str(bridge.get("model") or row["model"] or "")[:120],
                        "state": "scanned" if result.get("supported") else "unsupported",
                        "reason": str(result.get("reason") or "")[:100],
                        "diagnostic": scan_diagnostic})
        for item in result.get("devices", []) if isinstance(result.get("devices"), list) else []:
            if not isinstance(item, dict):
                continue
            mac = _inventory_mac(item.get("mac"))
            if not mac:
                continue
            current = devices.get(mac)
            if current is None or (int(item.get("rssi") or -127) > int(current.get("rssi") or -127)):
                devices[mac] = {**item, "bridge_mac": bridge_mac or _inventory_mac(item.get("bridge_mac")),
                                "bridge_host": str(row["host"] or item.get("bridge_host") or "")[:64],
                                "bridge_name": str(row["name"] or "Shelly BLU Gateway")[:120]}
    return list(devices.values()), bridges


def _read_shelly_blu_bridges_cached(conn: sqlite3.Connection, bridge_macs: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Bound live BLE polling to one bridge scan per cache window."""
    key = tuple(sorted({_inventory_mac(value) for value in bridge_macs if _inventory_mac(value)}))
    if not key:
        return [], []
    with _shelly_blu_read_cache_lock:
        cached = _shelly_blu_read_cache.get(key)
        now = time.monotonic()
        if cached and now - cached[0] < 30.0:
            return cached[1], cached[2]
        devices, bridges = _scan_registered_shelly_blu_bridges(
            conn, duration_seconds=5.0, bridge_macs=set(key))
        _shelly_blu_read_cache.clear()
        _shelly_blu_read_cache[key] = (time.monotonic(), devices, bridges)
        return devices, bridges


def register_shelly_blu_device(payload: dict[str, Any],
                               session: dict[str, Any]) -> dict[str, Any]:
    """Verify a Shelly BLU sensor through its registered bridge and add it to inventory."""
    if not isinstance(payload, dict) or set(payload) - {"mac", "name", "device_type", "bridge_mac"}:
        raise HTTPException(422, "shelly_blu_registration_payload_invalid")
    mac, bridge_mac = _inventory_mac(payload.get("mac")), _inventory_mac(payload.get("bridge_mac"))
    name = str(payload.get("name") or "").strip()
    device_type = str(payload.get("device_type") or "smart_sensor").strip().lower()[:48]
    if not mac or not bridge_mac:
        raise HTTPException(422, "shelly_blu_mac_invalid")
    if not name or len(name) > 120:
        raise HTTPException(422, "shelly_blu_name_required")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        bridge_row = conn.execute("""SELECT mac,name,host,model,device_type,auth_ciphertext FROM shelly_devices
            WHERE mac=? AND enabled=1 AND (device_type IN ('smart_blugw','smart_gateway') OR model LIKE '%BLU Gateway%'
                OR model LIKE '%BLU GW%' OR model LIKE '%BLUGW%' OR model LIKE '%GWF-KZ01%' OR model LIKE '%SNGW-BT01%'
                OR upper(model) LIKE '%SN-GW-BT01%' OR upper(model) LIKE '%SN GW BT01%')""",
            (bridge_mac,)).fetchone()
        if not bridge_row:
            raise HTTPException(404, "shelly_blu_bridge_not_registered")
        observation = conn.execute("""SELECT details_json FROM shelly_blu_scan_observations
            WHERE bridge_mac=? AND mac=? AND observed_at>=?""", (bridge_mac, mac, time.time() - 300)).fetchone()
        observed = None
        if observation:
            try:
                candidate = json.loads(observation["details_json"])
                if isinstance(candidate, dict): observed = candidate
            except (TypeError, json.JSONDecodeError):
                observed = None
        if not observed:
            try:
                credentials = shelly_credentials.open_credentials(DATA_DIR, bridge_row["auth_ciphertext"] or b"")
                scan = hardware_integrations.shelly_integration.discover_bluetooth_devices(
                    str(bridge_row["host"] or ""), username=str(credentials.get("username") or ""),
                    password=str(credentials.get("password") or ""), duration_seconds=30.0)
                _remember_shelly_blu_scan(conn, scan.get("devices", []))
                observed = next((item for item in scan.get("devices", []) if isinstance(item, dict)
                                 and _inventory_mac(item.get("mac")) == mac), None)
            except (OSError, RuntimeError, ValueError) as exc:
                raise HTTPException(502, "shelly_blu_bridge_scan_failed") from exc
        if not observed:
            raise HTTPException(409, "shelly_blu_device_not_seen_through_bridge")
        conn.execute("BEGIN IMMEDIATE")
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        now = utcnow()
        values = observed.get("values") if isinstance(observed.get("values"), list) else []
        conn.execute("""INSERT INTO shelly_blu_devices
            (mac,name,model,device_type,bridge_mac,bridge_host,last_rssi,values_json,last_seen_at,enabled,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,1,?,?) ON CONFLICT(mac) DO UPDATE SET name=excluded.name,
            model=CASE WHEN excluded.model<>'' THEN excluded.model ELSE shelly_blu_devices.model END,
            device_type=excluded.device_type,bridge_mac=excluded.bridge_mac,bridge_host=excluded.bridge_host,
            last_rssi=excluded.last_rssi,values_json=excluded.values_json,last_seen_at=excluded.last_seen_at,
            enabled=1,updated_at=excluded.updated_at""",
            (mac, name, str(observed.get("model") or "")[:120], device_type, bridge_mac,
             str(bridge_row["host"] or "")[:64], observed.get("rssi"), json.dumps(values, separators=(",", ":")),
             now, now, now))
        source_id = f"shelly-blu:{mac}"
        conn.execute("""INSERT INTO network_device_inventory
            (mac,name,device_type,manufacturer,model,last_ip,source_provider,source_device_id,created_at,updated_at,last_seen_at)
            VALUES(?,?,?,'Shelly',?,'','shelly_blu',?,?,?,?) ON CONFLICT(mac) DO UPDATE SET
            name=excluded.name,device_type=excluded.device_type,manufacturer='Shelly',model=excluded.model,
            source_provider='shelly_blu',source_device_id=excluded.source_device_id,
            updated_at=excluded.updated_at,last_seen_at=excluded.last_seen_at""",
            (mac, name, device_type, str(observed.get("model") or "")[:120], source_id, now, now, now))
        central = _upsert_gateway_inventory_device(conn, provider="shelly_blu", source_device_id=source_id,
            name=name, device_type=device_type, mac=mac, manufacturer="Shelly",
            model=str(observed.get("model") or ""), status="confirmed", name_source="owner")
        _upsert_smart_product_catalog(conn, manufacturer="Shelly", protocol="shelly_blu",
            product_code=str(observed.get("model") or "Shelly BLU sensor"),
            product_name=str(observed.get("model") or "Shelly BLU sensor"), device_kind=device_type,
            capabilities=[str(value.get("name") or "") for value in values if isinstance(value, dict)],
            source="shelly_blu_advertisement", confidence="device_reported")
        _sync_gateway_device_inventory(conn, hardware_integrations.load_config())
        central = dict(conn.execute("SELECT * FROM gateway_device_inventory WHERE device_key=?",
                                    (central["device_key"],)).fetchone())
        audit(conn, session["user_id"], "smart_device.shelly_blu.register", mac, "success",
              {"bridge_mac": bridge_mac, "model": observed.get("model"), "value_count": len(values)})
        conn.commit()
        return {"device": central, "values": values, "bridge": {"mac": bridge_mac, "name": bridge_row["name"]},
                "source": "shelly_blu_gateway", "cloud_used": False, "commands_sent": False}


def discover_shelly_blu_bridge(device_id: str, session: dict[str, Any]) -> dict[str, Any]:
    """Scan one registered Shelly BLU bridge for nearby BTHome advertisements."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        row = conn.execute("""SELECT mac,name,host,model,device_type FROM shelly_devices
            WHERE device_id=? AND enabled=1 AND (device_type IN ('smart_blugw','smart_gateway') OR model LIKE '%BLU Gateway%'
                OR model LIKE '%BLU GW%' OR model LIKE '%BLUGW%' OR model LIKE '%GWF-KZ01%' OR model LIKE '%SNGW-BT01%'
                OR upper(model) LIKE '%SN-GW-BT01%' OR upper(model) LIKE '%SN GW BT01%')""",
            (device_id,)).fetchone()
        if not row:
            raise HTTPException(404, "shelly_blu_bridge_not_registered")
        bridge = dict(row)
    try:
        with db() as conn:
            devices, bridges = _scan_registered_shelly_blu_bridges(
                conn, duration_seconds=30.0, bridge_macs={bridge["mac"]})
            _remember_shelly_blu_scan(conn, devices)
            result = bridges[0] if bridges else {"mac": _inventory_mac(bridge["mac"]), "name": bridge["name"],
                                             "model": bridge["model"], "state": "unavailable",
                                             "reason": "bridge_not_scanned"}
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(502, "shelly_blu_bridge_scan_failed") from exc
    return {"bridge": result, "devices": devices, "device_count": len(devices),
            "source": "registered_shelly_blu_bridge", "commands_sent": False}


def _unique_lan_ip_for_mac(report: dict[str, Any], mac_value: Any) -> str:
    """Return a current private IP only when this scan ties one IP to one MAC."""
    mac = _inventory_mac(mac_value)
    if not mac:
        return ""
    conflicts = {_inventory_mac(item.get("mac")) for item in report.get("mac_ip_conflicts", [])
                 if isinstance(item, dict)}
    if mac in conflicts:
        return ""
    ips: set[str] = set()
    for host in report.get("hosts", []):
        if not isinstance(host, dict) or _inventory_mac(host.get("mac")) != mac:
            continue
        if not host.get("mac_ip_conflict") and host.get("ip"):
            ips.add(str(host["ip"]).strip())
        candidates = host.get("ip_candidates", [])
        if isinstance(candidates, list):
            ips.update(str(value).strip() for value in candidates if isinstance(value, str) and value.strip())
    if len(ips) != 1:
        return ""
    try:
        return hardware_integrations._private_ip(next(iter(ips)))
    except ValueError:
        return ""


def _lan_ips_for_mac(report: dict[str, Any], mac_value: Any) -> list[str]:
    """Return every private IP candidate attributed to a MAC, including conflicts."""
    mac = _inventory_mac(mac_value)
    if not mac:
        return []
    candidates: set[str] = set()
    for host in report.get("hosts", []):
        if not isinstance(host, dict) or _inventory_mac(host.get("mac")) != mac:
            continue
        if host.get("ip"):
            candidates.add(str(host["ip"]).strip())
        values = host.get("ip_candidates", [])
        if isinstance(values, list):
            candidates.update(str(value).strip() for value in values if isinstance(value, str) and value.strip())
    for conflict in report.get("mac_ip_conflicts", []):
        if not isinstance(conflict, dict) or _inventory_mac(conflict.get("mac")) != mac:
            continue
        values = conflict.get("ip_candidates", conflict.get("ips", []))
        if isinstance(values, list):
            candidates.update(str(value).strip() for value in values if isinstance(value, str) and value.strip())
    valid = set()
    for value in candidates:
        try:
            valid.add(hardware_integrations._private_ip(value))
        except ValueError:
            continue
    return sorted(valid)


def _refresh_deye_host_by_inventory_mac(deye_config: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve an inverter MAC to the sole IP candidate that answers the Deye Modbus probe."""
    try:
        with db() as conn:
            current_config = hardware_integrations.load_config()
            _sync_gateway_device_inventory(conn, current_config)
            rows = conn.execute("""SELECT mac,device_key FROM gateway_device_inventory
                WHERE mac<>'' AND (device_type='inverter' OR source_provider='deye')""").fetchall()
            by_mac = {_inventory_mac(row["mac"]): row["device_key"] for row in rows if _inventory_mac(row["mac"])}
            conn.commit()
        if len(by_mac) != 1:
            return None
        mac, device_key = next(iter(by_mac.items()))
        report = network_scanner.scan_attached_networks()
        candidates = _lan_ips_for_mac(report, mac)
        if not candidates:
            return None
        responsive: list[tuple[str, dict[str, Any]]] = []
        for candidate in candidates:
            try:
                probe = hardware_integrations.read_deye({**deye_config, "host": candidate})
            except (OSError, RuntimeError, TimeoutError, ValueError):
                continue
            state = str(probe.get("connection_state") or "") if isinstance(probe, dict) else ""
            if state in {"mapped_registers_response", "modbus_identity_response", "modbus_register_probe_response",
                         "modbus_exception_response"}:
                responsive.append((candidate, probe))
        # A duplicated MAC is resolved only when exactly one address speaks Modbus.
        # If both answer (or neither does), preserve the current configuration.
        if len(responsive) != 1:
            LOG.warning("Deye IP recovery not applied: %s Modbus-responsive candidates for inventoried MAC", len(responsive))
            return None
        discovered_ip, verified_snapshot = responsive[0]
        latest_config = hardware_integrations.load_config()
        latest_deye = latest_config.get("deye") if isinstance(latest_config.get("deye"), dict) else {}
        old_host = str(latest_deye.get("host") or deye_config.get("host") or "")
        try:
            old_host = hardware_integrations._private_ip(old_host)
        except ValueError:
            old_host = ""
        latest_deye["host"] = discovered_ip
        latest_config["deye"] = latest_deye
        if old_host != discovered_ip:
            hardware_integrations.save_config(latest_config)
        with db() as conn:
            now = utcnow()
            conn.execute("UPDATE gateway_device_inventory SET last_ip=?,last_seen_at=?,updated_at=? WHERE device_key=?",
                         (discovered_ip, now, now, device_key))
            conn.commit()
        return {**latest_deye, "host": discovered_ip, "inventory_mac": mac,
                "ip_changed": old_host != discovered_ip, "verified_snapshot": verified_snapshot}
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        LOG.warning("Deye IP refresh by inventory MAC failed (%s)", type(exc).__name__)
        return None


def _deye_recovery_key(deye_config: dict[str, Any]) -> tuple[str, str, str, str]:
    return (str(deye_config.get("host") or ""), str(deye_config.get("port", 502)),
            str(deye_config.get("unit_id", 1)), _inventory_mac(deye_config.get("local_mac")))


def _read_deye_with_inventory_recovery(deye_config: dict[str, Any]) -> dict[str, Any]:
    """Avoid overlapping periodic and manual Modbus conversations."""
    global _deye_last_success_latency_seconds, _deye_next_poll_delay_seconds, _last_deye_diagnostic_log_at
    if not _deye_read_lock.acquire(blocking=False):
        return {"host": deye_config.get("host"), "port": deye_config.get("port", 502),
                "connection_state": "read_in_progress", "reason": "deye_read_already_in_progress",
                "metrics_decoded": False, "trust": "UNAVAILABLE"}
    started = time.perf_counter()
    result: dict[str, Any] | None = None
    try:
        result = _read_deye_with_inventory_recovery_locked(deye_config)
        return result
    finally:
        elapsed = max(0.0, time.perf_counter() - started)
        outcome = str(result.get("connection_state") or "failed") if result else "no_response"
        with _deye_latency_state_lock:
            if result is not None and result.get("connection_state") == "mapped_registers_response":
                _deye_last_success_latency_seconds = elapsed
                _deye_next_poll_delay_seconds = _deye_poll_delay_for_latency(elapsed)
            else:
                _deye_next_poll_delay_seconds = _deye_failure_backoff_seconds(
                    _deye_last_success_latency_seconds)
            next_delay = _deye_next_poll_delay_seconds
            now = time.monotonic()
            should_summarize_success = now - _last_deye_diagnostic_log_at >= 60.0
            if outcome != "mapped_registers_response" or elapsed >= 2.0 or should_summarize_success:
                _last_deye_diagnostic_log_at = now
                if outcome == "mapped_registers_response" and elapsed < 2.0:
                    LOG.info("Deye polling diagnostic outcome=%s latency_ms=%d next_wait_ms=%d",
                             outcome, round(elapsed * 1000), round(next_delay * 1000))
                else:
                    LOG.warning("Deye polling diagnostic outcome=%s latency_ms=%d next_wait_ms=%d",
                                outcome, round(elapsed * 1000), round(next_delay * 1000))
        _deye_read_lock.release()


def _read_deye_with_inventory_recovery_locked(deye_config: dict[str, Any]) -> dict[str, Any]:
    """Read Deye; only search another IP after 60s of continuous no-response failures."""
    try:
        snapshot = hardware_integrations.read_deye(deye_config)
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        snapshot = {"host": deye_config.get("host"), "port": deye_config.get("port", 502),
                    "connection_state": "tcp_unreachable", "reason": str(exc)[:120],
                    "metrics_decoded": False, "trust": "UNAVAILABLE"}
    if not isinstance(snapshot, dict):
        snapshot = {"connection_state": "failed", "metrics_decoded": False}
    state = str(snapshot.get("connection_state") or "")
    key = _deye_recovery_key(deye_config)
    no_response_states = {"tcp_unreachable", "modbus_timeout", "modbus_transport_error", "invalid_modbus_response"}
    response_states = {"mapped_registers_response", "mapped_register_read_failed", "modbus_identity_response",
                       "modbus_register_probe_response", "modbus_exception_response"}
    if state not in no_response_states:
        # A Modbus response (including an unsupported map/function) proves the
        # configured IP is reachable, so never launch IP discovery for it.
        if state in response_states:
            with _deye_ip_recovery_lock:
                _deye_unreachable_since.pop(key, None)
                _deye_last_ip_recovery_attempt.pop(key, None)
        return snapshot

    now = time.monotonic()
    with _deye_ip_recovery_lock:
        failed_since = _deye_unreachable_since.setdefault(key, now)
        failure_duration = now - failed_since
        if failure_duration < DEYE_IP_RECOVERY_AFTER_SECONDS:
            return snapshot
        last_attempt = _deye_last_ip_recovery_attempt.get(key)
        if last_attempt is not None and now - last_attempt < DEYE_IP_RECOVERY_RETRY_SECONDS:
            return snapshot
        # Reserve the attempt before network scanning so concurrent manual and
        # periodic reads cannot start duplicate LAN scans.
        _deye_last_ip_recovery_attempt[key] = now

    refreshed = _refresh_deye_host_by_inventory_mac(deye_config)
    if not refreshed:
        return snapshot
    try:
        retried = refreshed.pop("verified_snapshot", None) or hardware_integrations.read_deye(refreshed)
        retried["ip_refreshed_by_mac"] = bool(refreshed.get("ip_changed"))
        retried["mac_verified_on_lan"] = True
        if str(retried.get("connection_state") or "") in response_states:
            with _deye_ip_recovery_lock:
                _deye_unreachable_since.pop(key, None)
                _deye_last_ip_recovery_attempt.pop(key, None)
        return retried
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        return {"host": refreshed["host"], "port": refreshed.get("port", 502),
                "connection_state": "tcp_unreachable", "reason": str(exc)[:120],
                "metrics_decoded": False, "trust": "UNAVAILABLE",
                "ip_refreshed_by_mac": bool(refreshed.get("ip_changed")),
                "mac_verified_on_lan": True}


def _upsert_gateway_inventory_device(conn: sqlite3.Connection, *, provider: str, source_device_id: str,
                                     name: str, device_type: str = "unknown", mac: str = "", ip: str = "",
                                     manufacturer: str = "", model: str = "", status: str = "pending",
                                     name_source: str = "source", replace_ip: bool = False,
                                     product_id: str = "") -> dict[str, Any]:
    """Merge a source identity or manually named LAN device into one inventory row."""
    provider, source_device_id = str(provider or "unknown")[:48], str(source_device_id or "")[:160]
    mac = _inventory_mac(mac)
    name, device_type = str(name or "Dispositivo")[:120], str(device_type or "unknown")[:48]
    manufacturer, model, ip, product_id = str(manufacturer or "")[:120], str(model or "")[:120], str(ip or "")[:64], str(product_id or "")[:128]
    status = status if status in {"pending", "confirmed"} else "pending"
    name_source = "owner" if name_source in {"owner", "local"} else "source"
    current = conn.execute("SELECT * FROM gateway_device_inventory WHERE mac=? LIMIT 1", (mac,)).fetchone() if mac else None
    if current is None and source_device_id:
        current = conn.execute("SELECT * FROM gateway_device_inventory WHERE source_provider=? AND source_device_id=? LIMIT 1",
                               (provider, source_device_id)).fetchone()
    now = utcnow()
    if current is None:
        key = f"mac:{mac}" if mac else f"source:{provider}:{source_device_id or uuid.uuid4().hex}"
        links = [{"provider": provider, "device_id": source_device_id}] if source_device_id else []
        conn.execute("""INSERT INTO gateway_device_inventory
            (device_key,source_provider,source_device_id,source_links_json,name,name_source,device_type,mac,last_ip,
             manufacturer,model,product_id,confirmation_status,created_at,updated_at,last_seen_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (key, provider, source_device_id, json.dumps(links, separators=(",", ":")), name, name_source,
             device_type, mac, ip, manufacturer, model, product_id, status, now, now, ""))
        current = conn.execute("SELECT * FROM gateway_device_inventory WHERE device_key=?", (key,)).fetchone()
    else:
        # A source-only record gains its stable MAC key as soon as the MAC is
        # known. The MAC lookup above prevents creating a second row for it.
        mac_key = f"mac:{mac}" if mac else ""
        if mac_key and current["device_key"] != mac_key:
            conn.execute("UPDATE gateway_device_inventory SET device_key=? WHERE device_key=?",
                         (mac_key, current["device_key"]))
            current = conn.execute("SELECT * FROM gateway_device_inventory WHERE device_key=?",
                                   (mac_key,)).fetchone()
        try:
            links = json.loads(current["source_links_json"] or "[]")
        except (TypeError, ValueError):
            links = []
        if not isinstance(links, list):
            links = []
        if source_device_id and not any(isinstance(item, dict) and item.get("provider") == provider and
                                        item.get("device_id") == source_device_id for item in links):
            links.append({"provider": provider, "device_id": source_device_id})
        keep_owner_name = current["name_source"] == "owner" and name_source != "owner"
        resolved_name = current["name"] if keep_owner_name else name
        resolved_name_source = current["name_source"] if keep_owner_name else name_source
        resolved_ip = ip if replace_ip and ip else current["last_ip"] or ip
        resolved_status = "confirmed" if status == "confirmed" else current["confirmation_status"]
        conn.execute("""UPDATE gateway_device_inventory SET
            source_provider=CASE WHEN ?='network' AND source_provider<>'' THEN source_provider ELSE ? END,
            source_device_id=CASE WHEN ?='' THEN source_device_id ELSE ? END,
            source_links_json=?,name=?,name_source=?,device_type=CASE WHEN ?='unknown' THEN device_type ELSE ? END,
            mac=CASE WHEN ?='' THEN mac ELSE ? END,last_ip=?,
            manufacturer=CASE WHEN ?='' THEN manufacturer ELSE ? END,
            model=CASE WHEN ?='' THEN model ELSE ? END,confirmation_status=?,updated_at=?,
            product_id=CASE WHEN ?='' THEN product_id ELSE ? END,
            last_seen_at=CASE WHEN ?<>'' THEN ? ELSE last_seen_at END WHERE device_key=?""",
            (provider, provider, source_device_id, source_device_id, json.dumps(links, separators=(",", ":")),
             resolved_name, resolved_name_source, device_type, device_type, mac, mac, resolved_ip,
             manufacturer, manufacturer, model, model, resolved_status, now, product_id, product_id,
             now if replace_ip and ip else "", now, current["device_key"]))
        current = conn.execute("SELECT * FROM gateway_device_inventory WHERE device_key=?", (current["device_key"],)).fetchone()
    return dict(current)


def _sync_miner_name_from_inventory(conn: sqlite3.Connection, device_key: str, name: str) -> bool:
    """Propagate an Owner-assigned MAC identity name into its miner load/card."""
    config = energy_engine.get_config(conn)
    loads = list(config.get("loads", []))
    matches = [item for item in loads if isinstance(item, dict) and item.get("kind") == "miner"
               and item.get("control_type") == "antminer_braiins" and item.get("device_key") == device_key]
    if len(matches) != 1:
        return False
    load = matches[0]
    load["name"] = name
    saved = energy_engine.save_config(conn, {"loads": loads})
    equipment_id = load.get("equipment_id")
    if equipment_id:
        conn.execute("UPDATE energy_equipment SET name=?,updated_at=? WHERE id=? AND category='mineradoras'",
                     (name, utcnow(), equipment_id))
    return bool(saved)


def _upsert_smart_product_catalog(conn: sqlite3.Connection, *, manufacturer: str, protocol: str,
                                  product_code: str, product_name: str = "", device_kind: str = "smart",
                                  capabilities: list[str] | None = None, source: str = "observed",
                                  confidence: str = "observed") -> None:
    manufacturer, protocol, product_code = str(manufacturer or "").strip()[:80], str(protocol or "").strip()[:48], str(product_code or "").strip()[:128]
    if not manufacturer or not protocol or not product_code:
        return
    caps = sorted({str(value)[:64] for value in (capabilities or []) if isinstance(value, str)})
    conn.execute("""INSERT INTO smart_product_catalog(manufacturer,protocol,product_code,product_name,device_kind,capabilities_json,source,confidence,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(manufacturer,protocol,product_code) DO UPDATE SET
        product_name=CASE WHEN excluded.product_name<>'' THEN excluded.product_name ELSE smart_product_catalog.product_name END,
        device_kind=CASE WHEN excluded.device_kind<>'smart' THEN excluded.device_kind ELSE smart_product_catalog.device_kind END,
        capabilities_json=CASE WHEN excluded.capabilities_json<>'[]' THEN excluded.capabilities_json ELSE smart_product_catalog.capabilities_json END,
        source=excluded.source,confidence=excluded.confidence,updated_at=excluded.updated_at""",
        (manufacturer, protocol, product_code, str(product_name or "")[:120], str(device_kind or "smart")[:64],
         json.dumps(caps, separators=(",", ":")), str(source or "observed")[:80], str(confidence or "observed")[:40], utcnow()))


def _sync_zigbee2mqtt_catalog(conn: sqlite3.Connection) -> int:
    """Import Zigbee2MQTT models into the shared protocol-keyed product catalog once per source revision."""
    source_key = "zigbee2mqtt-device-catalog"
    expected_revision = "e4881099197488956c6ea500355a839e052be764"
    previous = conn.execute("SELECT source_revision FROM smart_product_catalog_sources WHERE source_key=?", (source_key,)).fetchone()
    if previous and previous["source_revision"] == expected_revision:
        return 0
    path = Path(__file__).with_name("zigbee2mqtt-device-catalog.json")
    if not path.is_file():
        # Development/tests keep the generated source artifact under resources/;
        # the Debian package copies it alongside this module.
        path = Path(__file__).resolve().parents[2] / "resources" / "zigbee2mqtt-device-catalog.json"
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        LOG.warning("Bundled Zigbee2MQTT catalog unavailable (%s)", type(exc).__name__)
        return 0
    revision = str(catalog.get("source_commit") or "")[:64]
    if revision != expected_revision or not isinstance(catalog.get("profiles"), list):
        LOG.warning("Bundled Zigbee2MQTT catalog has invalid metadata")
        return 0
    stamp = utcnow()
    catalog_rows, detail_rows = [], []
    for profile in catalog["profiles"]:
        if not isinstance(profile, dict):
            continue
        manufacturer = str(profile.get("manufacturer") or "").strip()[:80]
        model = str(profile.get("model") or profile.get("product_id") or "").strip()[:128]
        if not manufacturer or not model:
            continue
        capabilities = profile.get("capabilities") if isinstance(profile.get("capabilities"), list) else []
        features = profile.get("features") if isinstance(profile.get("features"), list) else []
        labels = sorted({str(item.get("label") or "")[:64] for item in capabilities if isinstance(item, dict) and item.get("label")})
        catalog_rows.append((manufacturer, "zigbee2mqtt", model, str(profile.get("description") or model)[:120],
            "smart", json.dumps(labels or features, ensure_ascii=False, separators=(",", ":")),
            "Koenkk/zigbee2mqtt.io", "manufacturer_documented", stamp))
        detail_rows.append((manufacturer, "zigbee2mqtt", model,
            json.dumps(profile, ensure_ascii=False, separators=(",", ":")), str(profile.get("source_url") or "")[:512], revision, stamp))
    conn.executemany("""INSERT INTO smart_product_catalog(manufacturer,protocol,product_code,product_name,device_kind,capabilities_json,source,confidence,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(manufacturer,protocol,product_code) DO UPDATE SET
        product_name=excluded.product_name,capabilities_json=excluded.capabilities_json,source=excluded.source,
        confidence=excluded.confidence,updated_at=excluded.updated_at""", catalog_rows)
    conn.executemany("""INSERT INTO smart_product_profile_details(manufacturer,protocol,product_code,profile_json,source_url,source_revision,updated_at)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(manufacturer,protocol,product_code) DO UPDATE SET
        profile_json=excluded.profile_json,source_url=excluded.source_url,source_revision=excluded.source_revision,updated_at=excluded.updated_at""", detail_rows)
    conn.execute("""INSERT INTO smart_product_catalog_sources(source_key,source_revision,imported_count,imported_at)
        VALUES(?,?,?,?) ON CONFLICT(source_key) DO UPDATE SET source_revision=excluded.source_revision,
        imported_count=excluded.imported_count,imported_at=excluded.imported_at""", (source_key, revision, len(detail_rows), stamp))
    LOG.info("Imported %d Zigbee2MQTT models into the shared catalog (%s)", len(detail_rows), revision)
    return len(detail_rows)


def _sync_gateway_device_inventory(conn: sqlite3.Connection, config: dict[str, Any]) -> None:
    """Project saved provider identities into the Gateway's shared inventory."""
    tuya = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
    devices = tuya.get("devices", []) if isinstance(tuya.get("devices"), list) else []
    for device in devices:
        if not isinstance(device, dict) or not device.get("device_id"):
            continue
        product_name = str(device.get("product_name") or "")
        manufacturer = str(device.get("manufacturer") or ("Moes" if "moes" in product_name.casefold() else ""))
        product_id = str(device.get("product_id") or "")
        if product_id:
            product = str(device.get("product") or "")[:160]
            category = str(device.get("category") or "")[:64].casefold()
            device_kind = str(device.get("device_kind") or "unknown")[:32].casefold()
            conn.execute("""INSERT INTO tuya_product_identity(product_id,product,category,device_kind,product_name_pt,updated_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(product_id,product,category,device_kind) DO UPDATE SET
                product_name_pt=CASE WHEN excluded.product_name_pt<>'' THEN excluded.product_name_pt ELSE tuya_product_identity.product_name_pt END,
                updated_at=excluded.updated_at""",
                (product_id[:128], product, category, device_kind, str(device.get("product_name_pt") or "")[:160], utcnow()))
        tuya_capabilities = [str(value) for value in (device.get("capability_labels") or {}).keys() if isinstance(value, str)]
        _upsert_smart_product_catalog(conn, manufacturer=manufacturer or "Tuya", protocol="tuya",
            product_code=product_id, product_name=product_name or str(device.get("model") or ""),
            device_kind=str(device.get("device_kind") or "smart"),
            capabilities=tuya_capabilities, source="tuya_cloud_inventory", confidence="cloud_synced")
        _upsert_gateway_inventory_device(conn, provider="tuya", source_device_id=str(device["device_id"]),
            name=str(device.get("name") or "Tuya"), device_type=(str(device.get("device_kind") or "tuya") if str(device.get("device_kind") or "unknown") in hardware_integrations.TUYA_DEVICE_KINDS and device.get("device_kind") != "unknown" else "tuya"),
            mac=str(device.get("local_mac") or device.get("mac") or device.get("mac_address") or ""),
            ip=str(device.get("local_ip") or ""), manufacturer=manufacturer,
            model=str(device.get("model") or product_name),
            product_id=str(device.get("product_id") or ""),
            status="confirmed" if device.get("local_verified") is True else "pending",
            name_source="owner" if device.get("name_source") == "local" else "source")
    for provider, device_type, default_name in (("deye", "inverter", "Deye inverter"),
                                                 ("antminer", "miner", "Antminer"),
                                                 ("tesla", "vehicle", "Tesla")):
        item = config.get(provider, {}) if isinstance(config.get(provider), dict) else {}
        if not any(item.get(key) for key in ("host", "local_ip", "local_mac", "model", "name", "vehicle_ids")):
            continue
        _upsert_gateway_inventory_device(conn, provider=provider, source_device_id="main",
            name=str(item.get("name") or item.get("model") or default_name), device_type=device_type,
            mac=str(item.get("local_mac") or item.get("mac") or ""), ip=str(item.get("local_ip") or item.get("host") or ""),
            manufacturer=str(item.get("manufacturer") or ""), model=str(item.get("model") or ""),
            status="confirmed" if item.get("local_verified") is True else "pending")
    for item in conn.execute("SELECT * FROM shelly_devices WHERE enabled=1").fetchall():
        try:
            capabilities = json.loads(item["capabilities_json"] or "[]")
        except (TypeError, ValueError):
            capabilities = []
        shelly_model = str(item["model"] or "")
        _upsert_smart_product_catalog(conn, manufacturer="Shelly", protocol=str(item["protocol"] or "shelly"),
            product_code=shelly_model, product_name=shelly_model, device_kind=str(item["device_type"] or "smart"),
            capabilities=capabilities if isinstance(capabilities, list) else [], source="shelly_device_identification",
            confidence="device_reported")
        _upsert_gateway_inventory_device(conn, provider="shelly", source_device_id=str(item["device_id"]),
            name=str(item["name"] or item["model"] or "Smart device"), device_type=str(item["device_type"] or "smart"),
            mac=str(item["mac"] or ""), ip=str(item["host"] or ""), manufacturer="Shelly",
            model=str(item["model"] or ""), status="confirmed" if item["protocol"] else "pending")
    # Import scanner labels saved by older versions into the central inventory.
    for item in conn.execute("SELECT * FROM network_device_inventory").fetchall():
        _upsert_gateway_inventory_device(conn, provider=str(item["source_provider"] or "network"),
            source_device_id=str(item["source_device_id"] or item["mac"]), name=str(item["name"]),
            device_type=str(item["device_type"] or "unknown"), mac=str(item["mac"] or ""),
            ip=str(item["last_ip"] or ""), manufacturer=str(item["manufacturer"] or ""),
            model=str(item["model"] or ""), status="pending",
            product_id=str(item["product_id"] or ""),
            name_source="owner" if not item["source_provider"] or item["source_provider"] == "network" else "source")


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


@contextmanager
def db() -> Any:
    started = time.perf_counter()
    outcome = "ok"
    if INSTANCE_MARKER.exists() and not DB_PATH.is_file():
        LOG.error("Database operation failed stage=connect reason=initialized_database_missing")
        raise sqlite3.OperationalError("database missing for initialized instance")
    DB_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Once initialized, never let SQLite's default create-if-missing behavior
    # resurrect an empty database if another task removes the file after the
    # check above. The read-write URI closes that TOCTOU window.
    if INSTANCE_MARKER.exists():
        conn = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=rw", uri=True,
                               timeout=10, isolation_level=None)
    else:
        conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA recursive_triggers=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        yield conn
    except Exception as exc:
        outcome = type(exc).__name__
        raise
    finally:
        conn.close()
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        if elapsed_ms >= 1000 or outcome != "ok":
            level = logging.ERROR if outcome != "ok" else logging.WARNING
            LOG.log(level, "Database operation %s reason=%s duration_ms=%d",
                    "failed" if outcome != "ok" else "slow", outcome, elapsed_ms)


def audit(conn: sqlite3.Connection, actor: str | None, action: str, target: str | None, outcome: str, details: dict | None = None) -> None:
    conn.execute("INSERT INTO audit(occurred_at,actor_user_id,action,target,outcome,details_json) VALUES(?,?,?,?,?,?)",
                 (utcnow(), actor, action, target, outcome, json.dumps(details or {}, separators=(",", ":"))))


def _persist_tuya_product_dps_map(conn: sqlite3.Connection, product_schemas: Any) -> int:
    """Index product-scoped Tuya DP meanings in SQLite for reuse and inspection."""
    if not isinstance(product_schemas, dict):
        return 0
    saved = 0
    stamp = utcnow()
    for product_id, product in product_schemas.items():
        if not isinstance(product_id, str) or not product_id or not isinstance(product, dict):
            continue
        profile = product.get("dps_profile") if isinstance(product.get("dps_profile"), dict) else {}
        manufacturer = str(product.get("manufacturer") or "Tuya")[:80]
        product_name = str(product.get("product_name") or "")[:120]
        _upsert_smart_product_catalog(conn, manufacturer=manufacturer, protocol="tuya", product_code=product_id,
            product_name=product_name, device_kind=str(product.get("device_kind") or "smart"),
            capabilities=[str(row.get("semantic_code") or "") for row in (profile.get("dps") if isinstance(profile.get("dps"), list) else []) if isinstance(row, dict)],
            source="tuya_product_dps_profile", confidence="product_scoped")
        rows = profile.get("dps") if isinstance(profile.get("dps"), list) else []
        overrides = product.get("custom_dps_overrides") if isinstance(product.get("custom_dps_overrides"), dict) else {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            dps_id = item.get("dps_id")
            if isinstance(dps_id, bool) or not isinstance(dps_id, int) or not 1 <= dps_id <= 65535:
                continue
            override = overrides.get(str(dps_id)) if isinstance(overrides.get(str(dps_id)), dict) else {}
            scale = override.get("scale", item.get("scale"))
            if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(float(scale)):
                scale = None
            values = (
                "tuya", str(product.get("manufacturer") or "Tuya")[:64], product_id[:128],
                str(product.get("product_name") or "")[:120], str(product.get("category") or "")[:64],
                str(product.get("device_kind") or "unknown")[:32], dps_id,
                str(override.get("function_code") or item.get("function_code") or "")[:64],
                str(override.get("semantic_code") or item.get("semantic_code") or "unknown")[:64],
                str(override.get("label") or item.get("display_name") or f"DPS {dps_id}")[:80],
                str(override.get("data_type") or item.get("data_type") or "unknown")[:24],
                str(override.get("unit") or item.get("unit") or "")[:16] or None, scale,
                "OWNER_CUSTOM" if override else str(item.get("confidence") or "UNKNOWN")[:32],
                "Gateway Product ID mapping" if override else str(item.get("source") or "")[:160],
                str(item.get("validation_status") or "reference_only")[:64],
                int(bool(item.get("read_supported", item.get("source_kind") == "status"))),
                int(bool(item.get("write_supported")) and item.get("source_kind") == "function"
                    or bool(override.get("write_enabled")) and str(override.get("semantic_code")) in {"switch", "countdown", "child_lock"}), stamp,
            )
            conn.execute("""INSERT INTO tuya_product_dps_map(protocol,manufacturer,product_id,product_name,category,device_kind,dps_id,dps_code,semantic_code,description,data_type,unit,scale,confidence,source,validation_status,read_supported,write_supported,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(protocol,product_id,dps_id) DO UPDATE SET
                manufacturer=excluded.manufacturer,product_name=excluded.product_name,category=excluded.category,device_kind=excluded.device_kind,
                dps_code=excluded.dps_code,semantic_code=excluded.semantic_code,description=excluded.description,data_type=excluded.data_type,
                unit=excluded.unit,scale=excluded.scale,confidence=excluded.confidence,source=excluded.source,
                validation_status=excluded.validation_status,read_supported=excluded.read_supported,write_supported=excluded.write_supported,updated_at=excluded.updated_at""", values)
            saved += 1
    return saved


def _persist_tuya_pid_capabilities(conn: sqlite3.Connection, product_schemas: Any) -> int:
    """Index cloud-declared functions and statuses by exact Tuya Product ID."""
    if not isinstance(product_schemas, dict):
        return 0
    saved = 0
    stamp = utcnow()
    for product_id, product in product_schemas.items():
        if not isinstance(product_id, str) or not product_id or not isinstance(product, dict):
            continue
        for source_kind, key in (("function", "functions"), ("status", "status_spec")):
            entries = product.get(key)
            if not isinstance(entries, list) or not entries:
                continue
            # A cloud refresh is authoritative for the declared schema of this
            # exact PID; stale capabilities of the same origin are removed.
            conn.execute("DELETE FROM tuya_pid_capabilities WHERE product_id=? AND source_kind=?",
                         (product_id, source_kind))
            seen: set[str] = set()
            for item in entries[:128]:
                if not isinstance(item, dict) or not isinstance(item.get("code"), str):
                    continue
                code = item["code"].strip()[:128]
                if not code or code in seen:
                    continue
                seen.add(code)
                payload = {**item, "code": code, "source_kind": source_kind,
                           "read_supported": source_kind == "status",
                           "write_supported": source_kind == "function"}
                conn.execute("""INSERT INTO tuya_pid_capabilities(product_id,source_kind,code,payload_json,synchronized_at)
                    VALUES(?,?,?,?,?) ON CONFLICT(product_id,source_kind,code) DO UPDATE SET
                    payload_json=excluded.payload_json,synchronized_at=excluded.synchronized_at""",
                    (product_id, source_kind, code,
                     json.dumps(payload, ensure_ascii=False, separators=(",", ":")), stamp))
                saved += 1
    return saved


def _persist_tuya_product_dps_maps_scoped(conn: sqlite3.Connection, product_maps: Any) -> int:
    """Persist Owner DPS meanings canonically by Tuya Product ID."""
    if not isinstance(product_maps, dict):
        return 0
    saved = 0
    stamp = utcnow()
    for mapping in product_maps.values():
        if not isinstance(mapping, dict):
            continue
        product_id = str(mapping.get("product_id") or "")[:128]
        product = str(mapping.get("product") or "")[:160]
        category = str(mapping.get("category") or "")[:64].casefold()
        device_kind = str(mapping.get("device_kind") or "unknown")[:32].casefold()
        if not product_id:
            continue
        overrides = mapping.get("custom_dps_overrides") if isinstance(mapping.get("custom_dps_overrides"), dict) else {}
        profile = mapping.get("dps_profile") if isinstance(mapping.get("dps_profile"), dict) else {}
        rows = [row for row in profile.get("dps", []) if isinstance(row, dict)
                and isinstance(row.get("dps_id"), int) and not isinstance(row.get("dps_id"), bool)
                and 1 <= row["dps_id"] <= 65535] if isinstance(profile.get("dps"), list) else []
        if not rows:
            continue
        conn.execute("DELETE FROM tuya_product_dps_map_scoped WHERE product_id=?", (product_id,))
        for row in rows:
            dps_id = row.get("dps_id")
            if isinstance(dps_id, bool) or not isinstance(dps_id, int) or not 1 <= dps_id <= 65535:
                continue
            override = overrides.get(str(dps_id)) if isinstance(overrides.get(str(dps_id)), dict) else {}
            scale = override.get("scale", row.get("scale"))
            if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(float(scale)):
                scale = None
            conn.execute("""INSERT INTO tuya_product_dps_map_scoped
                (product_id,product,category,device_kind,dps_id,dps_code,semantic_code,description,data_type,unit,scale,write_supported,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(product_id,product,category,device_kind,dps_id) DO UPDATE SET
                dps_code=excluded.dps_code,semantic_code=excluded.semantic_code,description=excluded.description,
                data_type=excluded.data_type,unit=excluded.unit,scale=excluded.scale,
                write_supported=excluded.write_supported,updated_at=excluded.updated_at""",
                (product_id, product, category, device_kind, dps_id,
                 str(override.get("function_code") or row.get("function_code") or "")[:64],
                 str(override.get("semantic_code") or row.get("semantic_code") or "unknown")[:64],
                 str(override.get("label") or row.get("display_name") or f"DPS {dps_id}")[:80],
                 str(override.get("data_type") or row.get("data_type") or "unknown")[:24],
                 str(override.get("unit") or row.get("unit") or "")[:16] or None, scale,
                 int(bool(override.get("write_enabled"))), stamp))
            saved += 1
    return saved


def _sync_tuya_canonical_features(conn: sqlite3.Connection) -> int:
    """Idempotently seed/update canonical meanings without deleting old rows."""
    return tuya_dps_registry.sync_canonical_features(conn, utcnow())


def initialize() -> None:
    ensure_private_dir(DB_PATH.parent)
    if INSTANCE_MARKER.exists():
        if not DB_PATH.is_file():
            try:
                BOOTSTRAP_PATH.unlink(missing_ok=True)
            except OSError:
                LOG.error("Could not remove stale bootstrap token after database loss")
            LOG.critical("Database is missing for an initialized instance; refusing automatic reinitialization")
            return
        try:
            with sqlite3.connect(DB_PATH, timeout=2.0) as check:
                integrity = check.execute("PRAGMA integrity_check").fetchone()
                tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            required = {"schema_migrations", "system_state", "users", "devices", "user_devices", "bootstrap", "sessions", "nonces", "audit"}
            if not integrity or integrity[0] != "ok" or not required.issubset(tables):
                LOG.critical("Initialized database failed integrity/schema validation; preserving it and refusing automatic repair")
                return
        except sqlite3.Error as exc:
            LOG.critical("Initialized database cannot be validated (%s); preserving it", type(exc).__name__)
            return
    # WAL is a database-level mode. Set it once during startup instead of
    # asking for it on every API connection, which can contend with active
    # readers/writers and make short health/bootstrap requests time out.
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as journal_conn:
            journal_mode = journal_conn.execute("PRAGMA journal_mode=WAL").fetchone()
            if not journal_mode or str(journal_mode[0]).lower() != "wal":
                raise sqlite3.OperationalError("database_wal_mode_unavailable")
    except sqlite3.Error as exc:
        LOG.critical("Database journal mode could not be initialized (%s)", type(exc).__name__)
        return
    with db() as conn:
        conn.executescript(SCHEMA)
        user_automation.ensure_schema(conn)
        shelly_product_registry.ensure_schema(conn)
        _sync_tuya_canonical_features(conn)
        bootstrap_columns = {row[1] for row in conn.execute("PRAGMA table_info(bootstrap)")}
        if "setup_password_hash" not in bootstrap_columns:
            conn.execute("ALTER TABLE bootstrap ADD COLUMN setup_password_hash TEXT")
        password_attempt_columns = {row[1] for row in conn.execute("PRAGMA table_info(password_device_attempts)")}
        if "account_hash" not in password_attempt_columns:
            conn.execute("ALTER TABLE password_device_attempts ADD COLUMN account_hash TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_password_device_attempts_account_time ON password_device_attempts(account_hash,attempted_at)")
        network_inventory_columns = {row[1] for row in conn.execute("PRAGMA table_info(network_device_inventory)")}
        if "product_id" not in network_inventory_columns:
            conn.execute("ALTER TABLE network_device_inventory ADD COLUMN product_id TEXT NOT NULL DEFAULT ''")
        gateway_inventory_columns = {row[1] for row in conn.execute("PRAGMA table_info(gateway_device_inventory)")}
        if "product_id" not in gateway_inventory_columns:
            conn.execute("ALTER TABLE gateway_device_inventory ADD COLUMN product_id TEXT NOT NULL DEFAULT ''")
        analysis_proposal_columns = {row[1] for row in conn.execute("PRAGMA table_info(intelligence_analysis_proposals)")}
        if "archived_at" not in analysis_proposal_columns:
            conn.execute("ALTER TABLE intelligence_analysis_proposals ADD COLUMN archived_at TEXT")
        analysis_run_columns = {row[1] for row in conn.execute("PRAGMA table_info(intelligence_analysis_runs)")}
        if "github_url" not in analysis_run_columns:
            conn.execute("ALTER TABLE intelligence_analysis_runs ADD COLUMN github_url TEXT NOT NULL DEFAULT ''")
        if "github_sync_status" not in analysis_run_columns:
            conn.execute("ALTER TABLE intelligence_analysis_runs ADD COLUMN github_sync_status TEXT NOT NULL DEFAULT 'pending'")
        shelly_columns = {row[1] for row in conn.execute("PRAGMA table_info(shelly_devices)")}
        if "device_type" not in shelly_columns:
            conn.execute("ALTER TABLE shelly_devices ADD COLUMN device_type TEXT NOT NULL DEFAULT 'smart'")
        conn.executescript(PRESENCE_SCHEMA)
        conn.executescript(A1_TRIGGERS)
        connector_manager.ensure_schema(conn)
        energy_registry.ensure_schema(conn)
        connector_manager.recover_incomplete_operations(conn)
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(1,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(2,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(3,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(4,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(5,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(6,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(7,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(8,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(9,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(10,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(11,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(12,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(12,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(13,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(14,?)", (utcnow(),))
        for topic_id in INTELLIGENCE_ANALYSIS_TOPICS:
            conn.execute("INSERT OR IGNORE INTO intelligence_analysis_settings(topic_id,enabled,updated_at) VALUES(?,1,?)",
                         (topic_id, utcnow()))
        _upsert_smart_product_catalog(conn, manufacturer="Shelly", protocol="shelly_bluetooth_gateway",
            product_code="family:blu-gateway", product_name="Shelly BLU Gateway (modelo por confirmar)",
            device_kind="smart_blugw", capabilities=["bluetooth_gateway"], source="manufacturer_family",
            confidence="family_only")
        for profile in shelly_product_registry.PROFILES:
            _upsert_smart_product_catalog(conn, manufacturer=profile["manufacturer"], protocol=profile["protocol"],
                product_code=profile["product_code"], product_name=profile["product_name"],
                device_kind=profile["device_kind"], capabilities=profile["capabilities"],
                source="manufacturer_documented", confidence=profile["confidence"])
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(11,?)", (utcnow(),))
        conn.execute("INSERT OR IGNORE INTO system_state(key,value) VALUES('bootstrap_state','UNINITIALIZED')")
        if not INSTANCE_MARKER.exists():
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(INSTANCE_MARKER, flags, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as marker:
                    marker.write("solarminer-gateway-v0.6.0-initialized\n")
                    marker.flush()
                    os.fsync(marker.fileno())
                os.chmod(INSTANCE_MARKER, 0o600)
            except OSError:
                LOG.critical("Instance marker could not be created; refusing bootstrap initialization")
                return
        owner = conn.execute("SELECT 1 FROM users WHERE role='owner' AND status='active' LIMIT 1").fetchone()
        if owner:
            conn.execute("UPDATE system_state SET value='OWNER_ACTIVE' WHERE key='bootstrap_state'")
            consumed = conn.execute("SELECT consumed_at FROM bootstrap WHERE id=1").fetchone()
            if consumed and consumed[0] is not None:
                try:
                    BOOTSTRAP_PATH.unlink(missing_ok=True)
                except OSError:
                    LOG.error("Consumed bootstrap token file cleanup failed")
            return
        row = conn.execute("SELECT * FROM bootstrap WHERE id=1").fetchone()
        now = int(time.time())
        if row and row["consumed_at"] is not None:
            conn.execute("UPDATE system_state SET value='RECOVERY_REQUIRED' WHERE key='bootstrap_state'")
            return
        if row and row["setup_password_hash"]:
            conn.execute("UPDATE system_state SET value='BOOTSTRAP_PENDING' WHERE key='bootstrap_state'")
            return
        if row and row["expires_at"] >= now:
            conn.execute("UPDATE system_state SET value='OWNER_SETUP_REQUIRED' WHERE key='bootstrap_state'")
            return
        if row:
            conn.execute("UPDATE bootstrap SET state='expired' WHERE id=1 AND consumed_at IS NULL")
            conn.execute("UPDATE system_state SET value='RECOVERY_REQUIRED' WHERE key='bootstrap_state'")
            try:
                BOOTSTRAP_PATH.unlink(missing_ok=True)
            except OSError:
                LOG.error("Expired bootstrap token file cleanup failed")
            LOG.error("Bootstrap expired; automatic re-issuance is disabled; authorized local recovery is required")
            return
        raw = secrets.token_urlsafe(32)
        expires = now + BOOTSTRAP_TTL
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT OR REPLACE INTO bootstrap(id,token_sha256,expires_at,consumed_at,state) VALUES(1,?,?,NULL,'pending')",
                     (token_hash(raw), expires))
        conn.execute("UPDATE system_state SET value='BOOTSTRAP_PENDING' WHERE key='bootstrap_state'")
        conn.commit()
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(BOOTSTRAP_PATH, flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(raw + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(BOOTSTRAP_PATH, 0o600)
        except OSError:
            # Never expose the secret through logs or HTTP; keep the DB token pending for local recovery.
            LOG.error("Bootstrap token file could not be created; owner setup remains pending")
            with db() as rollback:
                rollback.execute("UPDATE system_state SET value='OWNER_SETUP_REQUIRED' WHERE key='bootstrap_state'")
            return
        LOG.warning("Secure owner bootstrap is pending; token expires in 15 minutes and is available only to the local operator")


def _energy_sample_interval_seconds() -> float:
    with _deye_latency_state_lock:
        return _deye_next_poll_delay_seconds


def _deye_poll_delay_for_latency(latency_seconds: float) -> float:
    """Use one measured latency after success and five times after a failed read."""
    try:
        value = float(latency_seconds)
    except (TypeError, ValueError):
        value = 5.0
    if not math.isfinite(value):
        value = 5.0
    return max(0.1, min(3600.0, value))


def _deye_failure_backoff_seconds(last_success_latency_seconds: float | None) -> float:
    reference = last_success_latency_seconds if last_success_latency_seconds is not None else 5.0
    return _deye_poll_delay_for_latency(reference * 5.0)


def _prune_historical_records(now_utc: datetime | None = None) -> dict[str, int]:
    """Prune time-series and structured event history older than 90 days."""
    now = now_utc.astimezone(timezone.utc) if now_utc else datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=90)).isoformat(timespec="seconds")
    cutoff_epoch = int((now - timedelta(days=90)).timestamp())
    cutoff_day = (now - timedelta(days=90)).date().isoformat()
    removed: dict[str, int] = {}
    with db() as conn:
        connector_manager.ensure_schema(conn)
        energy_registry.ensure_schema(conn)
        energy_engine._ensure_solar_forecast_history(conn)
        for table, column in (
            ("energy_readings", "observed_at"),
            ("audit", "occurred_at"),
            ("device_events", "occurred_at"),
            ("connector_operations", "updated_at"),
            ("energy_test_evidence", "observed_at"),
        ):
            cursor = conn.execute(f"DELETE FROM {table} WHERE {column}<?", (cutoff,))
            removed[table] = max(0, cursor.rowcount)
        cursor = conn.execute("DELETE FROM energy_solar_day_forecasts WHERE local_date<?", (cutoff_day,))
        removed["energy_solar_day_forecasts"] = max(0, cursor.rowcount)
        energy_engine._ensure_solar_horizon_forecasts(conn)
        cursor = conn.execute(f"DELETE FROM {energy_engine.SOLAR_HORIZON_FORECAST_TABLE} WHERE local_date<?", (cutoff_day,))
        removed[energy_engine.SOLAR_HORIZON_FORECAST_TABLE] = max(0, cursor.rowcount)
        cursor = conn.execute("DELETE FROM update_operations WHERE updated_at<?", (cutoff_epoch,))
        removed["update_operations"] = max(0, cursor.rowcount)
        for table in ("bootstrap_attempts", "password_device_attempts", "invite_attempts"):
            cursor = conn.execute(f"DELETE FROM {table} WHERE attempted_at<?", (cutoff_epoch,))
            removed[table] = max(0, cursor.rowcount)
        cursor = conn.execute("DELETE FROM invite_nonces WHERE timestamp<?", (cutoff_epoch,))
        removed["invite_nonces"] = max(0, cursor.rowcount)
        conn.commit()
    return removed


async def _history_retention_loop() -> None:
    """Catch up on startup, then prune daily at the Gateway's local midnight."""
    while True:
        try:
            # Do not let the retention worker create an empty SQLite file if
            # an initialized Gateway has lost its database. initialize()
            # deliberately fails closed in that situation.
            if DB_PATH.is_file() and (not INSTANCE_MARKER.exists() or DB_PATH.stat().st_size > 0):
                removed = await asyncio.to_thread(_prune_historical_records)
                total = sum(removed.values())
                if total:
                    LOG.info("Pruned %s historical rows older than 90 days", total)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning("Daily history retention failed (%s)", type(exc).__name__)
        local_now = datetime.now().astimezone()
        next_midnight = datetime.combine(local_now.date() + timedelta(days=1), datetime.min.time(),
                                          tzinfo=local_now.tzinfo)
        await asyncio.sleep(max(1.0, (next_midnight - local_now).total_seconds()))


def _capture_solar_horizon_forecast_if_due() -> None:
    """Persist the daily 24/48-hour PV forecast after the configured site's sunset."""
    with db() as conn:
        if not energy_engine.solar_horizon_snapshot_due(conn):
            return
        energy_engine.build_summary(conn)
        conn.commit()


async def _solar_horizon_forecast_loop() -> None:
    """Check every five minutes so the sunset forecast is captured without an open PWA."""
    while True:
        try:
            await asyncio.to_thread(_capture_solar_horizon_forecast_if_due)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning("Daily solar horizon forecast capture failed (%s)", type(exc).__name__)
        await asyncio.sleep(300)


async def _energy_sampling_loop() -> None:
    """Adapt Deye polling delay to measured Modbus latency and failures."""
    global _latest_deye_sample
    persist_interval = 15.0
    last_persisted_bucket: int | None = None
    while True:
        next_poll_at: float | None = None
        try:
            config = hardware_integrations.load_config().get("deye", {})
            if config.get("host") and config.get("enabled", True):
                snapshot = await asyncio.to_thread(_read_deye_with_inventory_recovery, config)
                # Start the next interval at response receipt, so local processing
                # and persistence time do not get added to the measured wait.
                next_poll_at = time.monotonic() + _energy_sample_interval_seconds()
                if isinstance(snapshot, dict) and snapshot.get("connection_state") == "read_in_progress":
                    LOG.debug("Periodic Deye sample skipped because another read is in progress")
                elif isinstance(snapshot, dict) and snapshot.get("connection_state") == "mapped_registers_response":
                    with _energy_sample_lock:
                        sample = {**snapshot, "sampled_at": datetime.now(timezone.utc).isoformat(timespec="microseconds")}
                        _latest_deye_sample = sample
                        _recent_deye_samples.append(sample)
                        # Bound RAM use and keep enough high-rate samples for
                        # the SOC integrator to bridge persisted samples.
                        if len(_recent_deye_samples) > 240:
                            del _recent_deye_samples[:-240]
                    # The SOC estimator sees every successful sample in RAM;
                    # SQLite stores at most one representative sample per 15s.
                    persist_bucket = int(time.time() // persist_interval)
                    if persist_bucket != last_persisted_bucket:
                        with db() as conn:
                            conn.execute("BEGIN")
                            count = _persist_deye_telemetry(conn, snapshot)
                            conn.commit()
                        last_persisted_bucket = persist_bucket
                        if not count:
                            LOG.warning("Periodic Deye sample returned no mapped readings")
                elif snapshot is not None:
                    LOG.warning("Periodic Deye sample returned no mapped readings")
            else:
                with _energy_sample_lock:
                    _latest_deye_sample = None
                    _recent_deye_samples.clear()
                # No Deye read is possible until configuration changes; avoid
                # waking the sampler on the short adaptive interval while idle.
                next_poll_at = time.monotonic() + 15.0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Keep the service alive; diagnostic data contains only safe error type.
            LOG.warning("Periodic energy sample failed (%s)", type(exc).__name__)
        if next_poll_at is None:
            # Includes failed reads and failures before a response was returned.
            next_poll_at = time.monotonic() + _energy_sample_interval_seconds()
        # A small floor prevents a zero-delay loop if local work outlasts the interval.
        await asyncio.sleep(max(0.1, next_poll_at - time.monotonic()))


def _run_automatic_dispatch() -> dict[str, Any]:
    """Execute the Owner-enabled plan only when fresh, commissioned telemetry is available."""
    with db() as conn:
        with _energy_sample_lock:
            sample = dict(_latest_deye_sample) if _latest_deye_sample else None
            recent_samples = [dict(item) for item in _recent_deye_samples]
        summary = energy_engine.build_summary(conn, latest_sample=sample, recent_samples=recent_samples)
        plan = summary["dispatch"]
        config = summary["configuration"]
        if plan.get("state") not in {"PLAN_READY", "WAITING_FOR_BATTERY", "WAITING_FOR_BATTERY_RESERVE"}:
            outcome = {"state": plan.get("state", "BLOCKED"), "reason": plan.get("reason"), "actions": []}
            _persist_dispatch_outcome(conn, outcome)
            return outcome
        integration_config = hardware_integrations.load_config()
        tuya_config = integration_config.get("tuya", {})
        # Automatic dispatch consumes the Device Engine's persisted sample. It
        # must never start a competing Tuya poll of its own.
        tuya_states = {}
        if any(action.get("control_type") in {"tuya_smart", "tuya_breaker"} for action in plan.get("actions", [])):
            for device in tuya_config.get("devices", []):
                if isinstance(device, dict) and isinstance(device.get("device_id"), str):
                    tuya_states[device["device_id"]] = _smart_engine_device_view("tuya", device["device_id"])
        results = []
        result_states: dict[str, str] = {}
        plan_actions = plan.get("actions", [])
        loads_by_id = {item.get("id"): item for item in config.get("loads", [])}
        # On falling surplus, stop the miner before opening its Tuya supply relay.
        action_order = {action.get("load_id"): index for index, action in enumerate(plan_actions)}
        plan_actions = sorted(plan_actions, key=lambda action: (
            0 if loads_by_id.get(action.get("load_id"), {}).get("control_type") == "antminer_braiins"
            and int(action.get("target_power_w", 0)) == 0 else 1,
            action_order.get(action.get("load_id"), 1000),
        ))
        for action in plan_actions:
            load = next((item for item in config.get("loads", []) if item.get("id") == action.get("load_id")), None)
            if not load or not load.get("automatic") or not load.get("enabled"):
                continue
            dependency_id = load.get("requires_load_id")
            if dependency_id and int(action.get("target_power_w", 0)) > 0 and result_states.get(dependency_id) != "ON":
                results.append({"load_id": load["id"], "state": "BLOCKED_RELAY_UNCONFIRMED"})
                result_states[load["id"]] = "BLOCKED_RELAY_UNCONFIRMED"
                continue
            control = load.get("control_type")
            desired = "ON" if action.get("state") == "ON" or (action.get("state") == "TARGET" and action.get("target_power_w", 0) > 0) else "OFF"
            if action.get("state") not in {"ON", "TARGET", "WAITING_FOR_SURPLUS", "BELOW_MINIMUM_SURPLUS", "BLOCKED_RELAY_NOT_READY", "OFF_FOR_BATTERY", "STOP_FOR_BATTERY", "STOP_FOR_TESLA_HOME", "OFF_FOR_TESLA_HOME", "OFF_TESLA_AWAY"}:
                continue
            if control in {"tuya_smart", "tuya_breaker"}:
                device_id, code = load.get("tuya_device_id"), load.get("tuya_switch_code")
                device_state = tuya_states.get(device_id, {})
                values = device_state.get("status", []) if device_state.get("measurement_valid") else []
                observed = next((item.get("value") for item in values if isinstance(item, dict) and item.get("code") == code), None)
                if not device_state.get("measurement_valid") or not isinstance(observed, bool):
                    results.append({"load_id": load["id"], "state": "BLOCKED_STATE_UNKNOWN"})
                    result_states[load["id"]] = "BLOCKED_STATE_UNKNOWN"
                    continue
                if observed is (desired == "ON"):
                    results.append({"load_id": load["id"], "state": "ALREADY_AT_TARGET", "target": desired})
                    result_states[load["id"]] = "ON" if observed else "OFF"
                    continue
                with _dispatch_lock:
                    previous = _dispatch_last_sent.get(load["id"])
                dwell_seconds = int(load.get("minimum_on_seconds", 300) if observed else load.get("minimum_off_seconds", 300))
                if previous and time.monotonic() - previous[1] < dwell_seconds:
                    results.append({"load_id": load["id"], "state": "BLOCKED_MINIMUM_DWELL", "target": desired})
                    result_states[load["id"]] = "BLOCKED_MINIMUM_DWELL"
                    continue
                try:
                    result = _smart_device_engine_command(
                        "tuya", device_id,
                        lambda: hardware_integrations.control_tuya_switch(
                            tuya_config, device_id, desired == "ON", code=code))
                    _append_tuya_command_event(conn, device_id, code or "", desired == "ON",
                                               confirmed=bool(result.get("state_confirmed")), automatic=True)
                    outcome = "APPLIED" if result.get("state_confirmed") else "UNCONFIRMED"
                    # An accepted write is not a verified device state. Record
                    # the dwell anchor to prevent a repeated command on every
                    # dispatch tick while the Device Engine awaits its sample.
                    if result.get("command_sent") or result.get("command_accepted"):
                        with _dispatch_lock:
                            _dispatch_last_sent[load["id"]] = (desired, time.monotonic())
                    results.append({"load_id": load["id"], "state": outcome, "target": desired})
                    result_states[load["id"]] = desired if result.get("state_confirmed") else outcome
                    audit(conn, None, "energy.dispatch.tuya", load["id"], outcome.lower(), {"target": desired, "state_confirmed": bool(result.get("state_confirmed"))})
                except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
                    results.append({"load_id": load["id"], "state": "FAILED", "reason": type(exc).__name__})
                    result_states[load["id"]] = "FAILED"
                    audit(conn, None, "energy.dispatch.tuya", load["id"], "failed", {"reason": type(exc).__name__})
            elif control == "antminer_braiins":
                target = int(action.get("target_power_w", 0))
                target = min(target, int(load.get("maximum_power_w", 2900)))
                target_key = f"antminer:{target}"
                with _dispatch_lock:
                    previous = _dispatch_last_sent.get(load["id"])
                if previous and previous[0] == target_key:
                    results.append({"load_id": load["id"], "state": "UNCHANGED", "target_power_w": target})
                    result_states[load["id"]] = "APPLIED"
                    continue
                if previous:
                    try:
                        previous_target = int(previous[0].split(":", 1)[1])
                    except (IndexError, ValueError):
                        previous_target = 0
                    dwell = int(load.get("minimum_on_seconds", 300) if previous_target > 0 else load.get("minimum_off_seconds", 300))
                    if time.monotonic() - previous[1] < dwell:
                        results.append({"load_id": load["id"], "state": "BLOCKED_MINIMUM_DWELL", "target_power_w": target})
                        result_states[load["id"]] = "BLOCKED_MINIMUM_DWELL"
                        continue
                try:
                    miner_config = integration_config.get("antminer", {})
                    if target > 0:
                        result = hardware_integrations.control_antminer(miner_config, "set_power_target", target)
                        hardware_integrations.control_antminer(miner_config, "start")
                        command = "set_power_target_and_start"
                    else:
                        result = hardware_integrations.control_antminer(miner_config, "stop")
                        command = "stop"
                    with _dispatch_lock:
                        _dispatch_last_sent[load["id"]] = (target_key, time.monotonic())
                    results.append({"load_id": load["id"], "state": "APPLIED", "target_power_w": target,
                                    "command_accepted": bool(result.get("command_accepted", True))})
                    result_states[load["id"]] = "APPLIED"
                    audit(conn, None, "energy.dispatch.antminer", load["id"], "success", {"target_power_w": target, "action": command})
                except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
                    results.append({"load_id": load["id"], "state": "FAILED", "reason": type(exc).__name__})
                    result_states[load["id"]] = "FAILED"
                    audit(conn, None, "energy.dispatch.antminer", load["id"], "failed", {"reason": type(exc).__name__})
        outcome = {"state": "COMPLETED", "actions": results}
        _persist_dispatch_outcome(conn, outcome)
        return outcome


def _persist_dispatch_outcome(conn: sqlite3.Connection, outcome: dict[str, Any]) -> None:
    value = {**outcome, "occurred_at": utcnow()}
    conn.execute("INSERT INTO system_state(key,value) VALUES('energy_dispatch_last',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(value, separators=(",", ":")),))


def _activate_energy_manual_override(conn: sqlite3.Connection, actor_id: str, source: str) -> None:
    """Pause automatic dispatch after any successful explicit Owner command."""
    config = energy_engine.get_config(conn)
    manager = {**config.get("surplus_manager", {}), "manual_override": True}
    config["surplus_manager"] = manager
    conn.execute("INSERT INTO system_state(key,value) VALUES('energy_engine_config',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(config, separators=(",", ":")),))
    audit(conn, actor_id, "energy.dispatch.manual_override", source, "paused", {"automatic_dispatch_paused": True})


async def _energy_dispatch_loop() -> None:
    """Run automatic dispatch on its configured cadence; defaults are disabled."""
    last_run = 0.0
    while True:
        try:
            with db() as conn:
                automation = energy_engine.get_config(conn).get("automation", {})
            interval = int(automation.get("decision_interval_seconds", 300))
            now = asyncio.get_running_loop().time()
            if automation.get("enabled") and automation.get("commissioned") and automation.get("deye_map_verified") and now - last_run >= interval:
                outcome = await asyncio.to_thread(_run_automatic_dispatch)
                last_run = now
                LOG.info("Energy dispatch cycle state=%s action_count=%d", outcome.get("state", "unknown"), len(outcome.get("actions", [])))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning("Energy dispatch cycle blocked (%s)", type(exc).__name__)
        await asyncio.sleep(10)


def _record_user_automation_event(conn, rule_id: str, name: str, outcome: str,
                                 reason: str, details: dict[str, Any] | None = None) -> None:
    conn.execute("INSERT INTO user_automation_runs(rule_id,rule_name,outcome,reason,details_json,occurred_at) VALUES(?,?,?,?,?,?)",
        (rule_id, name[:100], outcome[:32], reason[:240], json.dumps(details or {}, ensure_ascii=False, separators=(",", ":")), utcnow()))
    conn.execute("DELETE FROM user_automation_runs WHERE id NOT IN (SELECT id FROM user_automation_runs ORDER BY id DESC LIMIT ?)",
                 (user_automation.MAX_HISTORY,))


def _user_automation_capabilities() -> dict[str, Any]:
    """Expose only locally configured, known-readable triggers and supported LAN outputs."""
    config = hardware_integrations.load_config()
    tuya = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
    triggers: list[dict[str, Any]] = []
    targets: list[dict[str, Any]] = []
    for device in tuya.get("devices", []):
        if not isinstance(device, dict) or not device.get("device_id"):
            continue
        device_id = str(device["device_id"])
        if device.get("local_key") and (device.get("local_ip") or device.get("local_mac")):
            for spec in device.get("status_spec", []):
                if not isinstance(spec, dict) or not isinstance(spec.get("code"), str):
                    continue
                kind = str(spec.get("type") or "").lower()
                if kind not in {"bool", "boolean", "value", "integer", "number", "enum", "string"}:
                    continue
                triggers.append({"id": f"tuya|{device_id}|{spec['code']}", "device_id": device_id,
                    "code": spec["code"], "name": str(device.get("name") or device_id)[:120],
                    "label": str(spec.get("name") or spec["code"])[:100], "type": kind})
            for spec in device.get("functions", []):
                if not isinstance(spec, dict) or str(spec.get("type") or "").lower() not in {"bool", "boolean"}:
                    continue
                code = spec.get("code")
                if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code):
                    continue
                targets.append({"id": f"tuya|{device_id}|{code}", "type": "tuya", "device_id": device_id,
                    "device_name": str(device.get("name") or device_id)[:120], "control_name": str(spec.get("name") or code)[:100],
                    "code": code, "label": f"Tuya · {device.get('name') or device_id} · {spec.get('name') or code}",
                    "value_type": "boolean", "operations": ["switch", "toggle"]})
            for spec in device.get("functions", []):
                if not isinstance(spec, dict) or not isinstance(spec.get("code"), str):
                    continue
                code, kind = spec["code"], str(spec.get("type") or "").lower()
                semantic = " ".join(str(spec.get(key) or "") for key in ("code", "name", "desc")).casefold()
                if not re.search(r"brightness|bright.?value|level|count.?down|timer|mode", semantic):
                    continue
                values = spec.get("values") or {}
                if isinstance(values, str):
                    try: values = json.loads(values)
                    except json.JSONDecodeError: values = {}
                values = values if isinstance(values, dict) else {}
                if kind in {"integer", "int", "number", "value"}:
                    minimum, maximum = values.get("min"), values.get("max")
                    step = values.get("step", 1)
                    if (isinstance(minimum, bool) or not isinstance(minimum, int) or
                            isinstance(maximum, bool) or not isinstance(maximum, int) or maximum <= minimum or
                            isinstance(step, bool) or not isinstance(step, int) or step < 1):
                        continue
                    value_type = "number"
                elif kind == "enum" and isinstance(values.get("range"), list) and values["range"]:
                    value_type = "enum"
                else:
                    continue
                targets.append({"id": f"tuya-setting|{device_id}|{code}", "type": "tuya", "device_id": device_id,
                    "device_name": str(device.get("name") or device_id)[:120], "control_name": str(spec.get("name") or code)[:100],
                    "code": code, "label": f"Tuya · {device.get('name') or device_id} · {spec.get('name') or code}",
                    "value_type": value_type, "minimum": values.get("min"), "maximum": values.get("max"),
                    "step": step if kind in {"integer", "int", "number", "value"} else 1, "scale": values.get("scale", 0), "unit": str(values.get("unit") or "")[:24], "range": values.get("range", []),
                    "operations": ["setting"]})
    with db() as conn:
        rows = conn.execute("SELECT device_id,name,model,generation,device_type,capabilities_json FROM shelly_devices WHERE enabled=1 ORDER BY name").fetchall()
    for row in rows:
        if (int(row["generation"] or 0) < 1 or
                str(row["device_type"] or "").lower() in {"smart_blugw", "smart_gateway"}):
            continue
        device_id = str(row["device_id"])
        shelly_view = _smart_engine_device_view("shelly", device_id)
        shelly_status = shelly_view.get("status") if shelly_view.get("measurement_valid") else None
        if isinstance(shelly_status, dict):
            for component, field, value in _shelly_automation_observations(shelly_status):
                value_type = "boolean" if isinstance(value, bool) else "number" if isinstance(value, (int, float)) else "string"
                code = f"{component}.{field}"
                triggers.append({"id": f"shelly|{device_id}|{code}", "type": value_type,
                    "trigger_type": "shelly_state", "provider": "shelly", "device_id": device_id,
                    "code": code, "name": str(row["name"] or device_id)[:120],
                    "label": f"{component} · {field}"[:100]})
        targets.append({"id": f"shelly|{device_id}|0", "type": "shelly", "device_id": device_id,
                        "device_name": str(row["name"] or device_id)[:120], "control_name": "Interruptor",
                        "channel": 0, "label": f"Shelly · {row['name']} · canal 1", "operations": ["switch", "toggle"]})
        try:
            caps = json.loads(row["capabilities_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            caps = []
        identity = " ".join([str(row["model"] or ""), *[str(item) for item in caps if isinstance(item, str)]]).casefold()
        if any(token in identity for token in ("dimmer", "brightness", "light", "rgb", "cct")):
            targets.append({"id": f"shelly-light|{device_id}|light|0", "type": "shelly_light", "device_id": device_id,
                            "device_name": str(row["name"] or device_id)[:120], "control_name": "Brilho",
                            "component": "light", "channel": 0,
                            "label": f"Shelly · {row['name']} · luminosidade", "operations": ["brightness"]})
    try:
        with db() as conn:
            site = energy_engine.get_config(conn)
        solar_ready = site.get("site_latitude") is not None and site.get("site_longitude") is not None
    except (sqlite3.Error, ValueError, TypeError):
        solar_ready = False
    return {"triggers": triggers[:5000], "targets": targets[:500],
            "schedule_supported": True, "solar_schedule_supported": solar_ready,
            "weather_supported": solar_ready, "source": "gateway_local_integrations"}


def _shelly_automation_observations(status: dict[str, Any]):
    """Yield scalar values from Shelly Gen2 RPC maps and normalized Gen1 arrays."""
    for component, fields in status.items():
        if not isinstance(component, str):
            continue
        if isinstance(fields, dict) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}:[0-9]{1,3}", component):
            indexed_fields = [(component, field, value) for field, value in fields.items()]
        elif component in {"relays", "meters", "emeters", "lights", "inputs"} and isinstance(fields, list):
            indexed_fields = [(f"{component}:{index}", field, value)
                              for index, item in enumerate(fields[:128]) if isinstance(item, dict)
                              for field, value in item.items()]
        else:
            continue
        for component_id, field, value in indexed_fields:
            if (isinstance(field, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", field)
                    and isinstance(value, (bool, str, int, float))
                    and not (isinstance(value, float) and not math.isfinite(value))):
                yield component_id, field, value


def _execute_user_automation_action(action: dict[str, Any]) -> dict[str, Any]:
    """Execute only explicit target states through the existing local adapters."""
    if action.get("type") == "notification":
        # The notification is persisted in the automation run history. This is
        # a Gateway-local inbox event, not a claim of push delivery to a phone.
        return {"command_confirmed": True, "notification_created": True,
                "title": action["title"], "message": action["message"]}
    if action.get("type") == "parallel":
        # The validator restricts this to absolute, idempotent LAN writes. A
        # bounded pool avoids simultaneous toggles or recursive rule starts.
        with ThreadPoolExecutor(max_workers=min(4, len(action["actions"])),
                                thread_name_prefix="automation-parallel") as pool:
            results = list(pool.map(_execute_user_automation_action, action["actions"]))
        return {"command_confirmed": all(item.get("command_confirmed", False) for item in results),
                "parallel_results": results}
    if action.get("type") == "automation":
        with db() as conn:
            updated = conn.execute("UPDATE user_automation_rules SET enabled=?,updated_at=? WHERE id=?",
                                   (int(action["enabled"]), utcnow(), action["automation_id"]))
            if updated.rowcount != 1:
                raise ValueError("automation_rule_not_found")
            audit(conn, None, "user_automation.toggle", action["automation_id"],
                  "enabled" if action["enabled"] else "disabled", {"source": "automation_action"})
            conn.commit()
        return {"command_confirmed": True, "automation_id": action["automation_id"],
                "enabled": action["enabled"]}
    if action["target_type"] == "tuya":
        config = hardware_integrations.load_config().get("tuya", {})
        if action["operation"] == "setting":
            result = _smart_device_engine_command("tuya", action["device_id"],
                lambda: hardware_integrations.control_tuya_setting(config, action["device_id"], action["code"], action["value"]))
            return {"command_confirmed": bool(result.get("command_accepted")), "code": action["code"],
                    "requested_value": action["value"], "transport": "tuya_lan"}
        on = action.get("on")
        if action["operation"] == "toggle":
            status = _smart_engine_device_view("tuya", action["device_id"]).get("status", [])
            entry = next((item for item in status if isinstance(item, dict) and item.get("code") == action["code"]), None) if isinstance(status, list) else None
            current = entry.get("value") if isinstance(entry, dict) else None
            if not isinstance(current, bool):
                raise RuntimeError("automation_toggle_state_unavailable")
            on = not current
        result = _smart_device_engine_command("tuya", action["device_id"],
            lambda: hardware_integrations.control_tuya_switch(config, action["device_id"], on, code=action["code"]))
        return {"command_confirmed": bool(result.get("state_confirmed")),
                "requested_on": on, "observed_on": result.get("observed_state"),
                "transport": "tuya_lan"}
    with db() as conn:
        row = conn.execute("SELECT * FROM shelly_devices WHERE device_id=? AND enabled=1", (action["device_id"],)).fetchone()
    if not row:
        raise ValueError("shelly_device_not_found")
    device = dict(row)
    credentials = shelly_credentials.open_credentials(DATA_DIR, device.get("auth_ciphertext"))
    host = hardware_integrations._private_ip(device.get("host"))
    if action["operation"] in {"switch", "toggle"}:
        on = action.get("on")
        if action["operation"] == "toggle":
            status = _smart_engine_device_view("shelly", action["device_id"]).get("status", {})
            component = status.get(f"switch:{action['channel']}") if isinstance(status, dict) else None
            current = component.get("output") if isinstance(component, dict) else None
            if not isinstance(current, bool):
                raise RuntimeError("automation_toggle_state_unavailable")
            on = not current
        result = _smart_device_engine_command("shelly", action["device_id"], lambda: hardware_integrations.shelly_integration.control_switch(host, int(device.get("generation") or 0),
            action["channel"], on, username=str(credentials.get("username") or ""),
            password=str(credentials.get("password") or "")))
        return {"command_confirmed": result.get("command_state") == "CONFIRMED",
                "requested_on": on, "observed_on": result.get("observed_on"), "transport": "shelly_lan"}
    result = _smart_device_engine_command("shelly", action["device_id"], lambda: hardware_integrations.shelly_integration.control_light(host, int(device.get("generation") or 0),
        action["component"], action["channel"], brightness=action["percent"],
        username=str(credentials.get("username") or ""), password=str(credentials.get("password") or "")))
    return {"command_confirmed": bool(result.get("command_confirmed")), "requested_percent": action["percent"],
            "transport": "shelly_lan"}


def _resolve_user_automation_toggles(actions: list[dict[str, Any]], telemetry: dict[str, Any]) -> list[dict[str, Any]]:
    """Freeze toggle intent to an explicit target before any retry can occur."""
    resolved = []
    for action in actions:
        if action.get("operation") != "toggle" or action.get("target_type") not in {"tuya", "shelly"}:
            resolved.append(action)
            continue
        device_key = action["device_id"] if action["target_type"] == "tuya" else f"__shelly__:{action['device_id']}"
        device = telemetry.get(device_key)
        if (not isinstance(device, dict) or device.get("verified") is not True or
                device.get("measurement_valid") is not True):
            raise RuntimeError("automation_toggle_state_unavailable")
        status = device.get("status")
        current = None
        if action["target_type"] == "tuya" and isinstance(status, list):
            item = next((entry for entry in status if isinstance(entry, dict) and entry.get("code") == action.get("code")), None)
            current = item.get("value") if isinstance(item, dict) else None
        elif action["target_type"] == "shelly" and isinstance(status, dict):
            component = status.get(f"switch:{action.get('channel', 0)}")
            current = component.get("output") if isinstance(component, dict) else None
        if not isinstance(current, bool):
            raise RuntimeError("automation_toggle_state_unavailable")
        resolved.append({**action, "operation": "switch", "on": not current})
    return resolved


def _execute_user_automation_sequence(rule_id: str, actions: list[dict[str, Any]]) -> None:
    """Run ready sequence steps; delays persist a due time without tying up a worker."""
    results: list[dict[str, Any]] = []
    try:
        with db() as conn:
            row = conn.execute("SELECT name,runtime_json,logic_json FROM user_automation_rules WHERE id=? AND enabled=1", (rule_id,)).fetchone()
        if not row:
            return
        name = str(row["name"])
        runtime = user_automation._json(row["runtime_json"])
        rule_logic = user_automation._json(row["logic_json"])
        error_policy = rule_logic.get("error_policy", "stop") if isinstance(rule_logic, dict) else "stop"
        index = max(0, min(len(actions), int(runtime.get("pending_action_index", 0) or 0)))
        stored_results = runtime.get("pending_action_results")
        if isinstance(stored_results, list):
            results = [item for item in stored_results if isinstance(item, dict)]
        while index < len(actions):
            with db() as conn:
                enabled = conn.execute("SELECT enabled FROM user_automation_rules WHERE id=?", (rule_id,)).fetchone()
            if not enabled or not enabled["enabled"]:
                return
            action = actions[index]
            if action.get("type") == "delay":
                due = runtime.get("delay_until")
                if not isinstance(due, (int, float)):
                    due = time.time() + action["seconds"]
                    runtime.update({"delay_until": due, "retry_after": due,
                                    "last_outcome": "waiting", "last_reason": "A aguardar atraso da sequência"})
                    with db() as conn:
                        conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=? AND enabled=1",
                                     (json.dumps(runtime, separators=(",", ":")), rule_id))
                        conn.commit()
                    return
                if time.time() < due:
                    runtime["retry_after"] = due
                    with db() as conn:
                        conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=? AND enabled=1",
                                     (json.dumps(runtime, separators=(",", ":")), rule_id))
                        conn.commit()
                    return
                result = {"delay_completed": True, "seconds": action["seconds"]}
                runtime.pop("delay_until", None)
            elif action.get("type") == "wait":
                now_epoch = time.time()
                wait_index = runtime.get("wait_action_index")
                deadline = runtime.get("wait_deadline")
                if wait_index != index or not isinstance(deadline, (int, float)):
                    deadline = now_epoch + action["timeout_seconds"]
                    runtime.update({"wait_action_index": index, "wait_deadline": deadline})
                telemetry = _user_automation_telemetry()
                condition_met = user_automation.evaluate_condition(
                    action["condition"], telemetry, datetime.now().astimezone())
                if condition_met:
                    result = {"wait_completed": True, "condition_met": True}
                elif now_epoch >= deadline:
                    result = {"wait_completed": False, "timed_out": True,
                              "on_timeout": action["on_timeout"]}
                    if action["on_timeout"] == "stop":
                        runtime["sequence_stopped"] = True
                else:
                    runtime.update({"retry_after": min(deadline, now_epoch + 2),
                                    "last_outcome": "waiting",
                                    "last_reason": "A aguardar condição até ao timeout configurado"})
                    with db() as conn:
                        conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=? AND enabled=1",
                                     (json.dumps(runtime, ensure_ascii=False, separators=(",", ":")), rule_id))
                        conn.commit()
                    return
                runtime.pop("wait_action_index", None)
                runtime.pop("wait_deadline", None)
            else:
                result = None
                try:
                    result = _execute_user_automation_action(action)
                    if result.get("command_confirmed") is False:
                        raise RuntimeError("automation_action_not_confirmed")
                except Exception as action_exc:
                    if error_policy != "continue":
                        raise
                    if isinstance(result, dict):
                        result = {**result, "action_failed": True, "error_type": type(action_exc).__name__}
                    else:
                        result = {"action_failed": True, "error_type": type(action_exc).__name__,
                                  "action_type": action.get("type", action.get("target_type", "unknown"))}
            results.append(result)
            index += 1
            if runtime.pop("sequence_stopped", False):
                index = len(actions)
            runtime.update({"pending_action_index": index, "pending_action_results": results,
                            "attempts": 0, "retry_after": 0})
            with db() as conn:
                conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=? AND enabled=1",
                             (json.dumps(runtime, ensure_ascii=False, separators=(",", ":")), rule_id))
                conn.commit()
        stopped_on_timeout = any(item.get("timed_out") and item.get("on_timeout") == "stop" for item in results)
        confirmed = all(item.get("command_confirmed", True) is True and not item.get("action_failed")
                        for item in results)
        outcome = "failed" if stopped_on_timeout else "confirmed" if confirmed else "unconfirmed"
        reason = ("A sequência parou porque uma espera excedeu o timeout" if stopped_on_timeout else
                  "Todas as ações da sequência terminaram" if confirmed else
                  "A sequência terminou; pelo menos uma ação falhou ou não foi confirmada")
        branch_decisions = runtime.get("pending_action_branches", [])
        runtime.update({"pending_action": False, "pending_action_index": 0, "pending_action_results": [],
                        "retry_after": 0, "attempts": 0, "last_outcome": outcome,
                        "last_reason": reason, "last_run_at": utcnow()})
        runtime.pop("pending_action_payload", None)
        runtime.pop("pending_action_branches", None)
        runtime.pop("delay_until", None)
        runtime.pop("wait_action_index", None)
        runtime.pop("wait_deadline", None)
        with db() as conn:
            conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=?",
                         (json.dumps(runtime, ensure_ascii=False, separators=(",", ":")), rule_id))
            _record_user_automation_event(conn, rule_id, name, outcome, reason,
                                          {"actions": results, "action_count": len(results),
                                           "conditional_branches": branch_decisions})
            audit(conn, None, "user_automation.execute", rule_id, outcome,
                  {"action_count": len(actions), "action_types": [item.get("target_type", item.get("type")) for item in actions]})
            conn.commit()
    except Exception as exc:
        try:
            with db() as conn:
                row = conn.execute("SELECT name,runtime_json FROM user_automation_rules WHERE id=?", (rule_id,)).fetchone()
                if not row:
                    return
                runtime = user_automation._json(row["runtime_json"])
                attempts = min(12, int(runtime.get("attempts", 0) or 0) + 1)
                action_index = max(0, min(len(actions) - 1, int(runtime.get("pending_action_index", 0) or 0)))
                failed_action = actions[action_index] if actions else {}
                action_kind = failed_action.get("target_type", failed_action.get("type", "unknown")) if isinstance(failed_action, dict) else "unknown"
                reason = f"Ação {action_index + 1} ({action_kind}) falhou; será tentada novamente ({type(exc).__name__})"
                runtime.update({"pending_action": True, "attempts": attempts,
                                "retry_after": time.time() + min(300, 5 * (2 ** min(attempts, 6))),
                                "last_outcome": "failed", "last_reason": reason, "last_run_at": utcnow()})
                conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=?",
                             (json.dumps(runtime, ensure_ascii=False, separators=(",", ":")), rule_id))
                _record_user_automation_event(conn, rule_id, str(row["name"]), "failed", reason,
                                              {"error_type": type(exc).__name__, "failed_action_index": action_index,
                                               "action_type": action_kind, "completed_actions": results,
                                               "conditional_branches": runtime.get("pending_action_branches", [])})
                audit(conn, None, "user_automation.execute", rule_id, "failed",
                      {"error_type": type(exc).__name__, "failed_action_index": action_index,
                       "action_type": action_kind})
                conn.commit()
        except Exception:
            LOG.exception("Could not persist user automation sequence failure id=%s", rule_id)
        LOG.warning("User automation sequence failed id=%s type=%s", rule_id, type(exc).__name__)


def _user_automation_baseline(actions: list[dict[str, Any]], telemetry: dict[str, Any]) -> dict[str, bool]:
    baseline: dict[str, bool] = {}
    for action in actions:
        if action.get("target_type") not in {"tuya", "shelly"} or action.get("operation") != "switch":
            continue
        device_key = action.get("device_id") if action["target_type"] == "tuya" else f"__shelly__:{action.get('device_id')}"
        device = telemetry.get(device_key, {})
        status = device.get("status", []) if isinstance(device, dict) else []
        value = None
        if action["target_type"] == "tuya":
            entry = next((item for item in status if isinstance(item, dict) and item.get("code") == action.get("code")), None)
            value = entry.get("value") if isinstance(entry, dict) else None
            key = f"tuya|{action['device_id']}|{action['code']}"
        else:
            channel = str(action.get("channel", 0))
            if isinstance(status, dict):
                component = status.get(f"switch:{channel}") or status.get(f"light:{channel}") or status.get(f"rgb:{channel}")
                value = component.get("output", component.get("ison")) if isinstance(component, dict) else None
            elif isinstance(status, list):
                entry = next((item for item in status if isinstance(item, dict) and str(item.get("id", 0)) == channel), None)
                value = entry.get("output", entry.get("ison")) if isinstance(entry, dict) else None
            key = f"shelly|{action['device_id']}|{channel}"
        if isinstance(value, bool):
            baseline[key] = value
    return baseline


def _user_automation_reversal(actions: list[dict[str, Any]], baseline: dict[str, Any]) -> list[dict[str, Any]]:
    final: dict[str, dict[str, Any]] = {}
    for action in actions:
        if action.get("target_type") in {"tuya", "shelly"} and action.get("operation") == "switch":
            key = f"tuya|{action['device_id']}|{action['code']}" if action["target_type"] == "tuya" else f"shelly|{action['device_id']}|{action['channel']}"
            final[key] = action
    reverse = []
    for key, action in final.items():
        previous = baseline.get(key)
        if isinstance(previous, bool) and previous != action.get("on"):
            reverse.append({"target_type": action["target_type"], "operation": "switch", "device_id": action["device_id"],
                            **({"code": action["code"]} if action["target_type"] == "tuya" else {"channel": action["channel"]}),
                            "on": previous})
    return reverse


def _run_user_automations_once() -> dict[str, int]:
    """Evaluate rules serially; stale readings fail closed and rules fire once per true edge."""
    if not _user_automation_lock.acquire(blocking=False):
        return {"evaluated": 0, "fired": 0}
    evaluated = fired = 0
    try:
        with db() as conn:
            rows = [dict(row) for row in conn.execute("SELECT * FROM user_automation_rules WHERE enabled=1 ORDER BY created_at,id")]
        telemetry = _user_automation_telemetry()
        now = datetime.now().astimezone()
        for row in rows:
            evaluated += 1
            with _user_automation_futures_lock:
                active_future = _user_automation_futures.get(row["id"])
                if active_future is not None and active_future.done():
                    _user_automation_futures.pop(row["id"], None)
                    active_future = None
            if active_future is not None:
                continue
            trigger = user_automation._json(row["trigger_json"])
            logic = user_automation._json(row.get("logic_json", "{}"))
            if not isinstance(logic, dict): logic = {}
            triggers = logic.get("triggers") if isinstance(logic.get("triggers"), list) else [trigger]
            validity = logic.get("validity") if isinstance(logic.get("validity"), dict) else {"window": "all_day", "conditions": []}
            actions = user_automation._json(row["action_json"])
            if isinstance(actions, dict): actions = [actions]
            runtime = user_automation._json(row["runtime_json"])
            previous_runtime_json = row["runtime_json"]
            if not isinstance(runtime, dict): runtime = {}
            if not isinstance(trigger, dict) or not isinstance(triggers, list) or not triggers or not isinstance(actions, list) or not actions or len(actions) > user_automation.MAX_ACTIONS:
                LOG.error("User automation rule is invalid id=%s", row["id"])
                runtime.update({"last_outcome": "blocked", "last_reason": "Regra inválida; edita ou elimina esta regra"})
                serialized = json.dumps(runtime, ensure_ascii=False, separators=(",", ":"))
                if serialized != previous_runtime_json:
                    with db() as conn:
                        conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=?", (serialized, row["id"]))
                        conn.commit()
                continue
            mode = logic.get("trigger_mode", "any")
            _, raw_trigger_results = user_automation.evaluate_trigger_group(triggers, mode, telemetry, now)
            trigger_since = runtime.get("trigger_since") if isinstance(runtime.get("trigger_since"), dict) else {}
            seen_occurrences = runtime.get("schedule_occurrences") if isinstance(runtime.get("schedule_occurrences"), dict) else {}
            once_completed = set(runtime.get("schedule_once_completed", [])) if isinstance(runtime.get("schedule_once_completed"), list) else set()
            results_by_trigger: list[tuple[bool, str]] = []
            schedule_event_fired = False
            now_epoch = time.time()
            for index, item in enumerate(triggers):
                if not isinstance(item, dict):
                    results_by_trigger.append((False, "Iniciador inválido"))
                    continue
                key = str(index)
                if item.get("type") == "schedule":
                    occurrence = user_automation.schedule_occurrence(item, telemetry, now)
                    if item.get("repeat") == "once" and key in once_completed:
                        occurrence = None
                    if occurrence and seen_occurrences.get(key) != occurrence:
                        results_by_trigger.append((True, "Agendado"))
                        seen_occurrences[key] = occurrence
                        schedule_event_fired = True
                        if item.get("repeat") == "once":
                            once_completed.add(key)
                    else:
                        results_by_trigger.append((False, "Fora do horário configurado"))
                    continue
                raw_matched, raw_reason = raw_trigger_results[index]
                if not raw_matched:
                    trigger_since.pop(key, None)
                    results_by_trigger.append((False, raw_reason))
                    continue
                since = trigger_since.get(key)
                if not isinstance(since, (int, float)):
                    since = now_epoch
                    trigger_since[key] = since
                duration = int(item.get("for_seconds", 0) or 0)
                stable = now_epoch - since >= duration
                results_by_trigger.append((stable, "Condição estabilizada" if stable else "A aguardar estabilidade"))
            runtime["trigger_since"] = trigger_since
            runtime["schedule_occurrences"] = seen_occurrences
            runtime["schedule_once_completed"] = sorted(once_completed)
            trigger_matches = [item[0] for item in results_by_trigger]
            trigger_matched = (all(trigger_matches) if mode == "all" else any(trigger_matches)) if trigger_matches else False
            conditions = logic.get("conditions") if isinstance(logic.get("conditions"), list) else []
            condition_mode = logic.get("condition_mode", "all")
            condition_results = [user_automation.evaluate_condition(item, telemetry, now) for item in conditions]
            conditions_matched = (any(condition_results) if condition_mode == "any" else all(condition_results)) if condition_results else True
            matched = trigger_matched and conditions_matched
            scope_valid = user_automation.evaluate_validity(validity, telemetry, now)
            reason = ("Iniciador e condições cumpridos" if matched else
                      next((item[1] for item in results_by_trigger if not item[0]), "Iniciador não confirmado") if not trigger_matched else
                      "As condições adicionais não estão cumpridas")
            evaluation = {
                "trigger_mode": mode,
                "triggers": [{"index": index, "type": item.get("type", "unknown"),
                              "matched": result[0], "reason": result[1]}
                             for index, (item, result) in enumerate(zip(triggers, results_by_trigger))
                             if isinstance(item, dict)],
                "condition_mode": condition_mode,
                "conditions": [{"index": index, "type": item.get("type", "unknown"), "matched": result}
                               for index, (item, result) in enumerate(zip(conditions, condition_results))],
                "conditions_matched": conditions_matched,
                "validity_matched": scope_valid,
            }
            previous_evaluation = runtime.get("last_evaluation") if isinstance(runtime.get("last_evaluation"), dict) else {}
            try:
                evaluation_age = (datetime.now(timezone.utc) - datetime.fromisoformat(
                    str(previous_evaluation.get("at", "")).replace("Z", "+00:00")).astimezone(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                evaluation_age = float("inf")
            if any(previous_evaluation.get(key) != value for key, value in evaluation.items()) or evaluation_age >= 30:
                runtime["last_evaluation"] = {"at": utcnow(), **evaluation}
            bounded_scope = validity.get("window", "all_day") != "all_day" or bool(validity.get("conditions"))
            scope_ended = (bounded_scope and not scope_valid and runtime.get("scope_active") is True
                           and runtime.get("pending_action") is not True)
            # Store the already-resolved branch when a bounded rule first runs.
            # Re-evaluating the original IF/ELSE tree after the scope ends can
            # select a different branch (or no top-level switch at all), leaving
            # a device in the state applied while the scope was active.
            scope_actions = runtime.get("scope_actions")
            if not isinstance(scope_actions, list):
                scope_actions = actions
            scope_restore_actions = (_user_automation_reversal(scope_actions, runtime.get("scope_baseline", {}))
                                     if scope_ended else [])
            stamp = utcnow()
            try: retry_after = float(runtime.get("retry_after", 0) or 0)
            except (TypeError, ValueError, OverflowError): retry_after = time.time() + 300
            retry_pending = runtime.get("pending_action") is True and retry_after <= time.time()
            if retry_pending:
                should_fire = True
            elif runtime.get("pending_action") is True:
                should_fire = False
                runtime.update({"last_outcome": "waiting", "last_reason": "A aguardar repetição segura da ação"})
            else:
                state_trigger_ready = any(result[0] for item, result in zip(triggers, results_by_trigger)
                                          if isinstance(item, dict) and item.get("type") != "schedule")
                should_fire = (trigger_matched and conditions_matched and scope_valid and
                               (schedule_event_fired or (state_trigger_ready and runtime.get("fired_for_condition") is not True)))
                runtime["trigger_active"] = bool(trigger_matched)
                if not trigger_matched and state_trigger_ready is False:
                    runtime["fired_for_condition"] = False
                runtime.update({"last_outcome": "ready" if should_fire else "waiting",
                                "last_reason": reason if not trigger_matched or not conditions_matched else
                                "A condição não cruza com o âmbito de validade" if not scope_valid else
                                "Iniciador estabilizado" if should_fire else "À espera de nova transição do iniciador"})
            stamp = utcnow()
            if scope_ended:
                runtime["scope_active"] = False
                runtime["scope_baseline"] = {}
                runtime.pop("scope_actions", None)
                if scope_restore_actions:
                    actions = scope_restore_actions
                    should_fire = True
                    retry_pending = False
                    runtime.update({"last_reason": "O âmbito terminou; a restaurar o estado anterior dos dispositivos"})
            if should_fire:
                if not retry_pending:
                    try:
                        actions, branch_decisions = user_automation.resolve_action_plan(actions, telemetry, now)
                        actions = _resolve_user_automation_toggles(actions, telemetry)
                    except (RuntimeError, ValueError) as exc:
                        runtime.update({"last_outcome": "blocked",
                                        "last_reason": ("Não foi possível confirmar o estado local para resolver uma ação alternar"
                                                        if isinstance(exc, RuntimeError) else
                                                        "A ramificação condicional guardada não pôde ser avaliada")})
                        with db() as conn:
                            conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=? AND enabled=1 AND runtime_json=?",
                                         (json.dumps(runtime, ensure_ascii=False, separators=(",", ":")),
                                          row["id"], previous_runtime_json))
                            conn.commit()
                        continue
                    runtime["pending_action"] = True
                    runtime["pending_action_payload"] = actions
                    runtime["pending_action_branches"] = branch_decisions
                    runtime["pending_action_index"] = 0
                    runtime["pending_action_results"] = []
                    runtime["attempts"] = 0
                    runtime["retry_after"] = 0
                    if scope_restore_actions:
                        runtime["scope_exit_restore"] = True
                    else:
                        if bounded_scope:
                            runtime["scope_active"] = True
                            runtime["scope_baseline"] = _user_automation_baseline(actions, telemetry)
                            runtime["scope_actions"] = [
                                item for item in actions
                                if isinstance(item, dict) and item.get("target_type") in {"tuya", "shelly"}
                                and item.get("operation") == "switch"
                            ]
                        if state_trigger_ready:
                            runtime["fired_for_condition"] = True
                actions = runtime.get("pending_action_payload") if isinstance(runtime.get("pending_action_payload"), list) else actions
                runtime.update({"last_outcome": "running", "last_reason": "A executar ação", "last_run_at": stamp})
                with db() as conn:
                    cursor = conn.execute("""UPDATE user_automation_rules SET runtime_json=?
                        WHERE id=? AND enabled=1 AND trigger_json=? AND action_json=? AND logic_json=? AND runtime_json=?""",
                        (json.dumps(runtime, separators=(",", ":")), row["id"], row["trigger_json"], row["action_json"], row["logic_json"], previous_runtime_json))
                    conn.commit()
                # The Owner may have paused or removed the rule after this cycle
                # read its snapshot. Do not send a command unless the pending run
                # was still committed against an enabled rule.
                if cursor.rowcount != 1:
                    continue
                with _user_automation_futures_lock:
                    future = _user_automation_futures.get(row["id"])
                    if future is not None and future.done():
                        _user_automation_futures.pop(row["id"], None)
                        future = None
                    if future is None:
                        _user_automation_futures[row["id"]] = _user_automation_executor.submit(
                            _execute_user_automation_sequence, row["id"], actions)
                fired += 1
            else:
                serialized = json.dumps(runtime, ensure_ascii=False, separators=(",", ":"))
                if serialized != previous_runtime_json:
                    with db() as conn:
                        conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=? AND runtime_json=?",
                                     (serialized, row["id"], previous_runtime_json))
                        conn.commit()
        return {"evaluated": evaluated, "fired": fired}
    finally:
        _user_automation_lock.release()


async def _user_automation_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(_run_user_automations_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning("User automation evaluation failed (%s)", type(exc).__name__)
        await asyncio.sleep(1)


def _read_tesla_local_presence() -> dict[str, Any]:
    """Match the configured Tesla MAC against locally learned neighbours."""
    config = hardware_integrations.load_config()
    tesla = config.get("tesla", {}) if isinstance(config.get("tesla"), dict) else {}
    mac = str(tesla.get("local_mac") or "").strip().upper()
    checked_at = utcnow()
    if not mac:
        return {"state": "NOT_CONFIGURED", "checked_at": checked_at, "ip": None}
    ip = local_arp_entries().get(mac)
    return {"state": "DETECTED" if ip else "NOT_DETECTED", "checked_at": checked_at,
            "ip": ip, "reason": None}


def _persist_tesla_presence(snapshot: dict[str, Any]) -> None:
    with db() as conn:
        conn.execute("INSERT INTO system_state(key,value) VALUES('energy_tesla_presence',?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (json.dumps(snapshot, separators=(",", ":")),))
        conn.commit()


async def _tesla_presence_loop() -> None:
    """Refresh Tesla LAN presence without requiring the PWA to stay open."""
    while True:
        try:
            config = hardware_integrations.load_config()
            tesla = config.get("tesla", {}) if isinstance(config.get("tesla"), dict) else {}
            if tesla.get("local_mac"):
                snapshot = await asyncio.to_thread(_read_tesla_local_presence)
                await asyncio.to_thread(_persist_tesla_presence, snapshot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning("Tesla LAN presence check failed (%s)", type(exc).__name__)
        await asyncio.sleep(60)


def _collect_tuya_device_events_once() -> int:
    """Compatibility shim: scheduled device reads are owned by the Device Engine."""
    LOG.info("Legacy Tuya event poll skipped; gateway_smart_device_engine owns LAN reads")
    return 0


def _tuya_event_poll_interval_seconds() -> float:
    try:
        # Keep a quiet interval after each completed fleet pass. A slow/offline
        # device set must not turn the observer into a continuous LAN sweep.
        return max(5.0, min(3600.0, float(os.environ.get("SOLARMINER_TUYA_EVENT_POLL_SECONDS", "5"))))
    except (TypeError, ValueError):
        return 5.0


async def _tuya_device_event_loop() -> None:
    """Retired loop retained for compatibility; it must not poll independently."""
    while True:
        await asyncio.sleep(3600)


def _smart_engine_snapshot() -> dict[str, Any]:
    with db() as conn:
        row = conn.execute("SELECT value FROM system_state WHERE key=?", (SMART_DEVICE_ENGINE_STATE_KEY,)).fetchone()
    if not row:
        return {"schema": 1, "devices": {}}
    try:
        value = json.loads(row["value"])
    except (TypeError, json.JSONDecodeError):
        return {"schema": 1, "devices": {}}
    return value if isinstance(value, dict) and isinstance(value.get("devices"), dict) else {"schema": 1, "devices": {}}


def _smart_device_engine_command(provider: str, device_id: str, operation: Callable[[], Any]) -> Any:
    """Send Tuya/Shelly commands through the Gateway's dedicated command lane."""
    result = _smart_device_command_router.execute(provider, device_id, operation)
    with _smart_engine_urgent_polls_lock:
        _smart_engine_urgent_polls.add((provider, device_id))
    return result


def _smart_engine_device_view(provider: str, device_id: str, *, now: float | None = None) -> dict[str, Any]:
    """Return the stored device sample plus independent LAN and sample-validity flags."""
    now = time.time() if now is None else now
    raw = _smart_engine_snapshot().get("devices", {}).get(f"{provider}:{device_id}", {})
    raw = dict(raw) if isinstance(raw, dict) else {}
    try:
        latency_ms = max(1.0, min(60_000.0, float(raw.get("latency_ms") or 500.0)))
    except (TypeError, ValueError, OverflowError):
        latency_ms = 500.0
    try:
        last_success = float(raw["last_success_at"]) if raw.get("last_success_at") is not None else None
        age = max(0.0, now - last_success) if last_success is not None else None
    except (TypeError, ValueError, OverflowError):
        last_success, age = None, None
    offline_after = 5.0 * latency_ms / 1000.0
    lan_online = age is not None and age <= offline_after
    cloud = raw.get("cloud_availability") if isinstance(raw.get("cloud_availability"), dict) else None
    try:
        cloud_age = now - float(cloud.get("checked_at")) if cloud and cloud.get("checked_at") is not None else None
    except (TypeError, ValueError, OverflowError):
        cloud_age = None
    cloud_fresh = cloud_age is not None and 0 <= cloud_age <= 900
    return {**raw, "provider": provider, "device_id": device_id,
            "latency_ms": raw.get("latency_ms"), "age_seconds": age,
            "offline_after_seconds": offline_after, "lan_online": lan_online,
            "online": lan_online or (provider == "tuya" and cloud_fresh and cloud.get("online") is True),
            "measurement_valid": lan_online,
            "availability_source": ("TUYA_LAN" if provider == "tuya" else "SHELLY_LAN") if lan_online
                else "TUYA_CLOUD" if provider == "tuya" and cloud_fresh else "unknown",
            "cloud_availability": cloud}


def _smart_engine_timestamp_epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            return None
    return None
def _is_private_lan_target(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return False
    return bool(address.is_private and not (address.is_loopback or address.is_multicast
                                             or address.is_unspecified or address.is_link_local))


def _smart_engine_automation_telemetry() -> dict[str, dict[str, Any]]:
    """Expose only fresh Device Engine Tuya samples to rule evaluation."""
    snapshot = _smart_engine_snapshot().get("devices", {})
    result: dict[str, dict[str, Any]] = {}
    if not isinstance(snapshot, dict):
        return result
    now = time.time()
    for key, raw in snapshot.items():
        if not isinstance(key, str) or not key.startswith(("tuya:", "shelly:")) or not isinstance(raw, dict):
            continue
        provider, device_id = key.split(":", 1)
        view = _smart_engine_device_view(provider, device_id, now=now)
        result[device_id if provider == "tuya" else f"__shelly__:{device_id}"] = {
            "device_engine_managed": True,
            "connection_state": "local_responded" if view.get("lan_online") else "offline",
            "verified": bool(view.get("lan_online")),
            "measurement_valid": bool(view.get("measurement_valid")),
            # Shelly reports component-keyed dictionaries; preserve this shape
            # so its local values can be used by automation starters/conditions.
            "status": raw.get("status") if isinstance(raw.get("status"), (dict, list)) else [],
            "observed_at": raw.get("observed_at"),
            "last_attempt_at": raw.get("last_attempt_at"),
        }
    return result


def _user_automation_telemetry() -> dict[str, Any]:
    """Combine fresh local device samples with a short-lived Gateway weather/solar snapshot."""
    result: dict[str, Any] = _smart_engine_automation_telemetry()
    now = time.monotonic()
    with _user_automation_context_lock:
        refresh = now - float(_user_automation_context_cache.get("updated_at", 0)) >= 60
    if refresh:
        weather_current = solar_today = None
        try:
            with db() as conn:
                summary = energy_engine.build_summary(conn)
            forecast = summary.get("forecast", {}) if isinstance(summary, dict) else {}
            weather = forecast.get("weather", {}) if isinstance(forecast, dict) else {}
            weather_current = weather.get("current") if isinstance(weather, dict) else None
            daily = weather.get("daily_forecast", []) if isinstance(weather, dict) else []
            local_date = datetime.now().astimezone().date().isoformat()
            solar_today = next((item for item in daily if isinstance(item, dict) and item.get("date") == local_date), None)
        except Exception as exc:
            LOG.debug("Automation weather snapshot unavailable (%s)", type(exc).__name__)
        with _user_automation_context_lock:
            _user_automation_context_cache.update({"updated_at": now,
                "weather": weather_current if isinstance(weather_current, dict) else None,
                "solar": solar_today if isinstance(solar_today, dict) else None})
    with _user_automation_context_lock:
        weather = _user_automation_context_cache.get("weather")
        solar = _user_automation_context_cache.get("solar")
    if weather: result["__weather__"] = weather
    if solar: result["__solar__"] = solar
    return result


def _store_smart_engine_reading(provider: str, reading: dict[str, Any], latency_seconds: float,
                                online: bool, cloud_status: dict[str, Any] | None = None) -> None:
    """Persist latest Gateway-owned snapshot; a failed poll never erases good measurements."""
    device_id = str(reading.get("device_id") or "")
    if not device_id:
        return
    key = f"{provider}:{device_id}"
    stamp = time.time()
    with db() as conn:
        row = conn.execute("SELECT value FROM system_state WHERE key=?", (SMART_DEVICE_ENGINE_STATE_KEY,)).fetchone()
        try:
            snapshot = json.loads(row["value"]) if row else {"schema": 1, "devices": {}}
        except (TypeError, json.JSONDecodeError):
            snapshot = {"schema": 1, "devices": {}}
        devices = snapshot.setdefault("devices", {})
        previous = devices.get(key) if isinstance(devices.get(key), dict) else {}
        successful = reading.get("connection_state") in {"local_responded", "local_responded_no_properties", "connected"}
        current = dict(previous)
        current.update({"provider": provider, "device_id": device_id,
                        "name": str(reading.get("name") or previous.get("name") or device_id)[:120],
                        "connection_state": ("online" if online else "offline"),
                        "last_attempt_state": "success" if successful else "failed",
                        "last_attempt_at": stamp, "last_attempt_latency_ms": round(latency_seconds * 1000, 1),
                        "last_attempt_error": None if successful else str(reading.get("reason") or "no_lan_response")[:160],
                        "cloud_availability": cloud_status if cloud_status is not None else previous.get("cloud_availability")})
        if successful:
            current.update({"last_success_at": stamp, "latency_ms": round(latency_seconds * 1000, 1),
                            "status": reading.get("status", reading),
                            "source": str(reading.get("source") or ("TUYA_LAN" if provider == "tuya" else "SHELLY_LAN")),
                            "observed_at": reading.get("observed_at", stamp), "last_attempt_error": None})
            if provider == "tuya":
                try:
                    config = hardware_integrations.load_config()
                    _merge_tuya_lan_dps_discoveries(config, [reading], conn)
                except (OSError, ValueError, TypeError, sqlite3.Error):
                    LOG.warning("Smart device engine could not update Tuya DPS profile")
                _persist_tuya_device_events(conn, [reading])
                try:
                    config = hardware_integrations.load_config().get("tuya", {})
                    energy_engine.persist_tuya_telemetry(conn, [reading], config.get("devices", []), config.get("product_schemas", {}),
                                                         measurement_validity_seconds=5.0 * latency_seconds)
                except (OSError, ValueError, TypeError):
                    LOG.warning("Smart device engine could not persist normalized Tuya telemetry")
            elif reading.get("host"):
                conn.execute("UPDATE shelly_devices SET host=?,last_seen_at=?,updated_at=? WHERE device_id=? AND enabled=1",
                             (str(reading.get("host"))[:64], utcnow(), utcnow(), device_id))
        if cloud_status is not None:
            current["cloud_availability"] = cloud_status
        devices[key] = current
        conn.execute("INSERT INTO system_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (SMART_DEVICE_ENGINE_STATE_KEY, json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False)))
        conn.commit()


def _smart_engine_configured_devices() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    config = hardware_integrations.load_config()
    tuya_config = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
    all_tuya = [item for item in tuya_config.get("devices", []) if isinstance(item, dict)]
    by_id = {item.get("device_id"): item for item in all_tuya if isinstance(item.get("device_id"), str)}
    tuya = [item for item in all_tuya if isinstance(item.get("device_id"), str) and
            ((item.get("local_key") and (item.get("local_ip") or item.get("local_mac"))) or
             (item.get("transport") == "tuya_gateway" and
              by_id.get(item.get("parent_device_id"), {}).get("local_key") and
              (by_id.get(item.get("parent_device_id"), {}).get("local_ip") or
               by_id.get(item.get("parent_device_id"), {}).get("local_mac"))))]
    with db() as conn:
        shelly = [dict(row) for row in conn.execute("SELECT device_id,name,room,host,mac,model,generation,protocol,device_type,auth_ciphertext FROM shelly_devices WHERE enabled=1 ORDER BY device_id")]
    # BLE sensors are read through their bridge, not as independently addressable LAN devices.
    shelly = [item for item in shelly if item.get("host") and "blu" not in str(item.get("device_type") or "").casefold()
              and str(item.get("device_type") or "").casefold() not in {"smart_gateway", "smart_blugw"}]
    devices = {f"tuya:{item['device_id']}": {"provider": "tuya", "device_id": item["device_id"]} for item in tuya}
    devices.update({f"shelly:{item['device_id']}": {"provider": "shelly", "device_id": item["device_id"]} for item in shelly})
    # Older or partially migrated Gateway configurations may omit the Tuya
    # section entirely. The device engine should still run Shelly polling and
    # expose an empty Tuya inventory instead of crashing its lifespan task.
    config["tuya"] = {**tuya_config, "devices": tuya}
    return config, {**{f"tuya:{item['device_id']}": item for item in tuya},
                    **{f"shelly:{item['device_id']}": item for item in shelly}}


async def _smart_engine_run_reading(item: smart_device_engine.DeviceCycle, device: dict[str, Any],
                                    config: dict[str, Any], scheduler: smart_device_engine.SmartDeviceScheduler,
                                    semaphore: asyncio.Semaphore) -> None:
    reading: dict[str, Any]
    async with semaphore:
        def read_one_device() -> tuple[dict[str, Any], float]:
            # All LAN reads and writes for a device share one serialized lane.
            # Start timing after acquiring that lane so command contention is
            # not mistaken for the device's network response latency.
            started = time.perf_counter()
            try:
                if item.provider == "tuya":
                    value = hardware_integrations.read_tuya_device(config.get("tuya", {}), item.device_id)
                else:
                    shelly = dict(device)
                    shelly.update(shelly_credentials.open_credentials(DATA_DIR, shelly.pop("auth_ciphertext", b"")))
                    results = hardware_integrations.shelly_integration.read_devices({"devices": [shelly]})
                    value = results[0] if results else {"device_id": item.device_id, "connection_state": "failed", "reason": "shelly_empty_read"}
                return value, max(0.001, time.perf_counter() - started)
            except ValueError as exc:
                return ({"device_id": item.device_id, "name": device.get("name"),
                         "connection_state": "failed", "reason": str(exc)[:120]},
                        max(0.001, time.perf_counter() - started))

        try:
            reading, latency = await asyncio.to_thread(
                _smart_device_command_router.execute, item.provider, item.device_id, read_one_device)
        except asyncio.CancelledError:
            scheduler.complete(item, time.monotonic(), 0.001, False)
            raise
        except Exception as exc:
            reading = {"device_id": item.device_id, "name": device.get("name"),
                       "connection_state": "failed", "reason": f"engine_read_error:{type(exc).__name__}"}
            latency = 0.001
    success = reading.get("connection_state") in {"local_responded", "local_responded_no_properties", "connected"}
    completed_at = time.monotonic()
    scheduler.complete(item, completed_at, latency, success)
    is_online = item.is_online(completed_at)
    try:
        _store_smart_engine_reading(item.provider, reading, latency, is_online)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        LOG.warning("Smart device engine snapshot persistence failed provider=%s reason=%s", item.provider, type(exc).__name__)


async def _smart_engine_check_tuya_cloud(item: smart_device_engine.DeviceCycle, config: dict[str, Any],
                                         scheduler: smart_device_engine.SmartDeviceScheduler) -> None:
    try:
        result = await asyncio.to_thread(hardware_integrations.tuya_cloud_device_availability,
                                         config.get("tuya", {}), item.device_id)
        online = result.get("online") if isinstance(result, dict) else None
        _store_smart_engine_cloud_availability(item.device_id,
            {**result, "status": "online" if online is True else "offline" if online is False else "unknown"})
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _store_smart_engine_cloud_availability(item.device_id,
            {"online": None, "checked_at": time.time(), "source": "TUYA_CLOUD", "error": str(exc)[:160]})
    finally:
        scheduler.complete_cloud_check(item)


def _store_smart_engine_cloud_availability(device_id: str, cloud_status: dict[str, Any]) -> None:
    """Update cloud reachability without changing LAN attempt/sample timestamps."""
    key = f"tuya:{device_id}"
    with db() as conn:
        row = conn.execute("SELECT value FROM system_state WHERE key=?", (SMART_DEVICE_ENGINE_STATE_KEY,)).fetchone()
        try:
            snapshot = json.loads(row["value"]) if row else {"schema": 1, "devices": {}}
        except (TypeError, json.JSONDecodeError):
            snapshot = {"schema": 1, "devices": {}}
        devices = snapshot.setdefault("devices", {})
        current = devices.get(key) if isinstance(devices.get(key), dict) else {}
        current["provider"] = "tuya"
        current["device_id"] = device_id
        current["cloud_availability"] = cloud_status
        devices[key] = current
        conn.execute("INSERT INTO system_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (SMART_DEVICE_ENGINE_STATE_KEY, json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False)))
        conn.commit()


async def _smart_device_engine_loop() -> None:
    """Continuous Gateway-owned polling, scheduled independently per Tuya/Shelly device."""
    _smart_device_engine_status.update({"state": "running", "consecutive_failures": 0,
                                        "last_error_type": None, "last_failure_at": None,
                                        "retry_in_seconds": 0})
    scheduler = smart_device_engine.SmartDeviceScheduler()
    semaphore = asyncio.Semaphore(SMART_DEVICE_ENGINE_CONCURRENCY)
    restored: set[str] = set()
    refresh_at = 0.0
    config: dict[str, Any] = {}
    configured: dict[str, dict[str, Any]] = {}
    consecutive_cycle_failures = 0
    last_failure_log = 0.0
    try:
        while True:
            loop_delay = 0.1
            try:
                now = time.monotonic()
                if now >= refresh_at:
                    config, configured = _smart_engine_configured_devices()
                    scheduler.reconcile([(item["provider"], item["device_id"]) for item in configured.values()], now)
                    snapshot = await asyncio.to_thread(_smart_engine_snapshot)
                    for key, device in configured.items():
                        if key in restored:
                            continue
                        prior = snapshot.get("devices", {}).get(key, {})
                        age = max(0.0, time.time() - float(prior["last_success_at"])) if isinstance(prior, dict) and prior.get("last_success_at") else None
                        scheduler.restore(device["provider"], device["device_id"],
                            latency_seconds=float(prior.get("latency_ms", 500)) / 1000 if isinstance(prior, dict) else 0.5,
                            last_success_age_seconds=age, now=now)
                        restored.add(key)
                    refresh_at = now + 2.0
                with _smart_engine_urgent_polls_lock:
                    urgent = tuple(_smart_engine_urgent_polls)
                    _smart_engine_urgent_polls.clear()
                for provider, device_id in urgent:
                    scheduler.request_now(provider, device_id, now)
                for cycle in scheduler.due(now, SMART_DEVICE_ENGINE_CONCURRENCY):
                    key = f"{cycle.provider}:{cycle.device_id}"
                    device = smart_device_engine.configured_device_for_cycle(cycle, configured)
                    if device is None:
                        # A stale scheduler cycle can survive a config refresh
                        # or be restored from an incomplete inventory. Retire
                        # just that cycle and let reconcile add it back when a
                        # valid device definition appears; never KeyError-loop.
                        scheduler.complete(cycle, now, cycle.latency_seconds, False)
                        fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
                        LOG.warning("Smart device engine retired stale cycle provider=%s device_ref=%s",
                                    cycle.provider, fingerprint)
                        continue
                    task = asyncio.create_task(_smart_engine_run_reading(cycle, device, config, scheduler, semaphore),
                                               name=f"smart-device-read-{cycle.provider}")
                    _smart_device_engine_tasks.add(task)
                    task.add_done_callback(_smart_device_engine_tasks.discard)
                for cycle in scheduler.devices.values():
                    if scheduler.needs_cloud_check(cycle, now):
                        task = asyncio.create_task(_smart_engine_check_tuya_cloud(cycle, config, scheduler),
                                                   name="smart-device-tuya-cloud-presence")
                        _smart_device_engine_tasks.add(task)
                        task.add_done_callback(_smart_device_engine_tasks.discard)
                consecutive_cycle_failures = 0
                _smart_device_engine_status.update({"state": "running", "consecutive_failures": 0,
                                                    "last_error_type": None, "last_failure_at": None,
                                                    "retry_in_seconds": 0})
            except asyncio.CancelledError:
                _smart_device_engine_status["state"] = "stopped"
                raise
            except Exception as exc:
                consecutive_cycle_failures += 1
                loop_delay = smart_device_engine.cycle_retry_delay(consecutive_cycle_failures)
                _smart_device_engine_status.update({"state": "degraded", "consecutive_failures": consecutive_cycle_failures,
                                                    "last_error_type": type(exc).__name__,
                                                    "last_failure_at": int(time.time()),
                                                    "retry_in_seconds": loop_delay})
                current_time = time.monotonic()
                if consecutive_cycle_failures == 1:
                    # Keep the traceback for the first occurrence. Subsequent
                    # repeats are summarized at most once per minute.
                    LOG.exception("Smart device engine cycle failed; retry_in=%.2fs", loop_delay)
                    last_failure_log = current_time
                elif current_time - last_failure_log >= 60:
                    LOG.error("Smart device engine cycle still failing count=%d error_type=%s retry_in=%.2fs",
                              consecutive_cycle_failures, type(exc).__name__, loop_delay)
                    last_failure_log = current_time
            await asyncio.sleep(loop_delay)
    finally:
        tasks = list(_smart_device_engine_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _latest_deye_sample
    initialize()
    hardware_integrations.remove_legacy_huawei_config()
    with _energy_sample_lock:
        _latest_deye_sample = None
        _recent_deye_samples.clear()
    sampler = asyncio.create_task(_energy_sampling_loop(), name="solarminer-energy-sampler")
    dispatcher = asyncio.create_task(_energy_dispatch_loop(), name="solarminer-energy-dispatcher")
    user_automations = asyncio.create_task(_user_automation_loop(), name="solarminer-user-automations")
    tesla_presence = asyncio.create_task(_tesla_presence_loop(), name="solarminer-tesla-presence")
    smart_device_observer = asyncio.create_task(_smart_device_engine_loop(), name="solarminer-smart-device-engine")
    history_retention = asyncio.create_task(_history_retention_loop(), name="solarminer-history-retention")
    solar_horizon_forecast = asyncio.create_task(_solar_horizon_forecast_loop(), name="solarminer-solar-horizon-forecast")
    try:
        yield
    finally:
        sampler.cancel()
        dispatcher.cancel()
        user_automations.cancel()
        tesla_presence.cancel()
        smart_device_observer.cancel()
        history_retention.cancel()
        solar_horizon_forecast.cancel()
        try:
            await sampler
        except asyncio.CancelledError:
            pass
        try:
            await dispatcher
        except asyncio.CancelledError:
            pass
        try:
            await user_automations
        except asyncio.CancelledError:
            pass
        try:
            await tesla_presence
        except asyncio.CancelledError:
            pass
        try:
            await smart_device_observer
        except asyncio.CancelledError:
            pass
        try:
            await history_retention
        except asyncio.CancelledError:
            pass
        try:
            await solar_horizon_forecast
        except asyncio.CancelledError:
            pass


app = FastAPI(title="SolarMiner Gateway", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.middleware("http")
async def report_http_server_errors(request: Request, call_next):
    started = time.perf_counter()
    provider_diagnostic_id = (request.headers.get("X-SolarMiner-Diagnostic-ID") or request.query_params.get("diagnostic_id")) if request.url.path in {
        "/api/v1/intelligence/provider", "/api/v1/intelligence/ask",
    } else None
    if provider_diagnostic_id:
        try:
            provider_diagnostic_id = str(uuid.UUID(provider_diagnostic_id))
        except (ValueError, AttributeError):
            provider_diagnostic_id = None
    if provider_diagnostic_id:
        now = time.monotonic()
        with _intelligence_provider_diagnostics_lock:
            _intelligence_provider_diagnostics[provider_diagnostic_id] = {
                "request_id": provider_diagnostic_id, "state": "in_progress", "stage": "gateway_route",
                "error_type": None, "http_status": None, "updated_at": utcnow(),
                "started": now, "stage_started": now, "steps": [],
            }
            # Keep memory bounded and discard diagnostic traces older than ten minutes.
            for key, value in list(_intelligence_provider_diagnostics.items()):
                if now - value.get("started", now) > 600:
                    _intelligence_provider_diagnostics.pop(key, None)
            while len(_intelligence_provider_diagnostics) > 64:
                oldest = min(_intelligence_provider_diagnostics,
                             key=lambda key: _intelligence_provider_diagnostics[key].get("started", now))
                _intelligence_provider_diagnostics.pop(oldest, None)
    def route_label() -> str:
        route = request.scope.get("route")
        value = getattr(route, "path", "unmatched")
        return value if isinstance(value, str) and value.startswith("/api/v1/") else "unmatched_or_non_api"
    diagnostic_probe = request.url.path in {
        "/api/v1/health", "/api/v1/info", "/api/v1/bootstrap/status",
    }
    try:
        response = await call_next(request)
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        if provider_diagnostic_id:
            _provider_diagnostic_update(provider_diagnostic_id, state="failed", error_type=type(exc).__name__)
        LOG.error("Unhandled Gateway request exception route=%s diagnostic_id=%s type=%s latency_ms=%d",
                  route_label(), provider_diagnostic_id or "none", type(exc).__name__, elapsed_ms)
        raise
    elapsed_ms = round((time.perf_counter() - started) * 1000)
    if provider_diagnostic_id:
        _provider_diagnostic_update(provider_diagnostic_id,
                                    state="failed" if response.status_code >= 500 else
                                    "rejected" if response.status_code >= 400 else None,
                                    http_status=response.status_code)
    if response.status_code >= 500:
        LOG.error("Gateway returned HTTP server error status=%s route=%s diagnostic_id=%s latency_ms=%d",
                  response.status_code, route_label(), provider_diagnostic_id or "none", elapsed_ms)
    elif elapsed_ms >= 1000:
        LOG.warning("Gateway request slow status=%s route=%s diagnostic_id=%s latency_ms=%d",
                    response.status_code, route_label(), provider_diagnostic_id or "none", elapsed_ms)
    elif diagnostic_probe and elapsed_ms >= 1000:
        LOG.warning("Gateway diagnostic probe slow status=%s route=%s latency_ms=%d",
                    response.status_code, request.url.path, elapsed_ms)
    return response
# Cross-origin PWA access is opt-in and exact-origin allow-listed. The official
# GitHub Pages origin is enabled by the package; additional origins must be set
# explicitly by the administrator in SOLARMINER_CORS_ORIGINS.
_CORS_ORIGINS = [item.strip().rstrip("/") for item in os.environ.get(
    "SOLARMINER_CORS_ORIGINS", "https://solargualdimpais-bot.github.io"
).split(",") if item.strip()]
if _CORS_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=_CORS_ORIGINS, allow_credentials=False,
                       allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                       allow_headers=["Authorization", "Content-Type", "Accept", "X-SolarMiner-Diagnostic-ID"])


@app.middleware("http")
async def security_response_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if request.url.path.startswith("/api/v1/"):
        response.headers["Cache-Control"] = "no-store"
    if request.url.path in {"/", "/index.html", "/app.js", "/app-core.js", "/api-client.js", "/auth-client.js", "/gateway-connection.js", "/gateway-auth.js", "/workspace-ui.js", "/features-v053.js", "/demo-mode.js", "/styles.css", "/manifest.webmanifest", "/service-worker.js"} or request.url.path.startswith("/assets/"):
        response.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self'; worker-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self' wss: ws://localhost:* ws://127.0.0.1:* http://localhost:* http://127.0.0.1:*; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'")
    return response


class IntelligenceProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    api_key: StrictStr = Field(min_length=23, max_length=512, pattern=r"^sk-[A-Za-z0-9_-]{20,500}$")
    model: StrictStr = Field(min_length=1, max_length=120,
                              pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")


class IntelligenceAskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    prompt: StrictStr = Field(min_length=1, max_length=8000)
    # Local Ollama is the default. Cloud inference must be explicitly selected
    # for an individual Owner request; scheduled error reviews never use it.
    provider: Literal["ollama", "openai"] = "ollama"


class IntelligenceAgentAuditEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event: StrictStr = Field(pattern=r"^(tool_denied|workspace_file_edit|workspace_file_write|workspace_tests_started|workspace_tests_passed|workspace_tests_failed)$")
    tool: StrictStr = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    path: StrictStr | None = Field(default=None, max_length=256, pattern=r"^[A-Za-z0-9_./-]+$")


class IntelligenceWorkspaceTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    suite: Literal["intelligence", "gateway-python", "pwa"]


INTELLIGENCE_ANALYSIS_TOPICS = {
    "readings": ("Qualidade e continuidade das leituras", "00:05"),
    "solar_forecast": ("Precisão da previsão solar", "04:05"),
    "gateway_communication": ("Comunicação e desempenho do Gateway", "08:05"),
    "automations": ("Fiabilidade dos automatismos", "12:05"),
    "software_quality": ("Qualidade do software e regressões", "16:05"),
    "surplus_management": ("Gestão de excedentes e autoconsumo", "20:05"),
}


class IntelligenceAnalysisSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    analyses: dict[StrictStr, bool]


class IntelligenceFindingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: StrictStr = Field(min_length=1, max_length=180)
    observed: StrictStr = Field(min_length=1, max_length=4000)
    suggestion: StrictStr = Field(min_length=1, max_length=4000)
    evidence: list[StrictStr] = Field(default_factory=list, max_length=12)
    files: list[StrictStr] = Field(default_factory=list, max_length=24)
    test_plan: StrictStr = Field(default="", max_length=2000)


class IntelligenceAnalysisCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    topic_id: StrictStr
    scheduled_for_utc: StrictStr = Field(min_length=20, max_length=40)
    title: StrictStr = Field(min_length=1, max_length=180)
    summary: StrictStr = Field(min_length=1, max_length=4000)
    report_text: StrictStr = Field(min_length=1, max_length=20000)
    base_commit: StrictStr = Field(default="", max_length=64, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})?$")
    status: Literal["completed", "no_findings", "failed", "skipped"] = "completed"
    error_code: StrictStr = Field(default="", max_length=80, pattern=r"^[A-Za-z0-9_.:-]*$")
    findings: list[IntelligenceFindingCreate] = Field(default_factory=list, max_length=12)


class IntelligenceAnalysisDeliveryFailureCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: StrictStr = Field(pattern=r"^[0-9a-f-]{36}$")
    topic_id: StrictStr = Field(min_length=1, max_length=80)
    scheduled_for_utc: StrictStr = Field(min_length=1, max_length=40)
    attempted_at: StrictStr = Field(min_length=20, max_length=40)
    request_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    submitted_payload: StrictStr = Field(min_length=1, max_length=80000)
    gateway_http_status: StrictInt | None = Field(default=None, ge=100, le=599)
    gateway_response: StrictStr = Field(default="", max_length=4000)
    error_code: StrictStr = Field(default="", max_length=80, pattern=r"^[A-Za-z0-9_.:-]*$")


class IntelligenceProposalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decision: Literal["selected", "rejected"]
    rejection_reason: StrictStr = Field(default="", max_length=500)


class IntelligenceProposalBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    proposal_ids: list[StrictStr] = Field(min_length=1, max_length=72)


class IntelligenceSourceChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: StrictStr = Field(min_length=1, max_length=240)
    status: Literal["added", "modified", "removed"]
    content: StrictStr | None = Field(default=None, max_length=512000)


class IntelligenceSourceProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: StrictStr = Field(min_length=36, max_length=36)
    title: StrictStr = Field(min_length=1, max_length=180)


class IntelligenceSourceUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    batch_id: StrictStr = Field(min_length=36, max_length=36)
    base_commit: StrictStr = Field(pattern=r"^[0-9a-f]{40}$")
    changes: list[IntelligenceSourceChange] = Field(min_length=1, max_length=64)
    proposals: list[IntelligenceSourceProposal] = Field(min_length=1, max_length=72)
    test_suites: list[Literal["intelligence", "gateway-python", "pwa"]] = Field(min_length=3, max_length=3)


class BootstrapOwner(BaseModel):
    # bootstrap_token remains optional for older locally issued tokens. Fresh
    # installs use the password chosen on the Gateway console as the one-time
    # bootstrap proof instead.
    bootstrap_token: str | None = Field(default=None, min_length=32, max_length=256)
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=8, max_length=128)
    mac: str | None = None
    public_key_pem: str = Field(min_length=80, max_length=8192)
    signature: str = Field(min_length=80, max_length=256)
    timestamp: int
    nonce: str = Field(min_length=16, max_length=128)


class DeviceLoginRequest(BaseModel):
    user_id: str | None = Field(default=None, min_length=36, max_length=36)
    device_id: str = Field(min_length=36, max_length=36)
    timestamp: int
    nonce: str = Field(min_length=16, max_length=128)
    signature: str = Field(min_length=80, max_length=256)


class LoginRequest(BaseModel):
    username: str
    password: str
    device_id: str
    timestamp: int
    nonce: str = Field(min_length=16, max_length=128)
    signature: str = Field(min_length=80, max_length=256)


class PasswordDeviceLoginRequest(BaseModel):
    """Authenticate a new browser device with an existing account password."""
    model_config = ConfigDict(extra="forbid", strict=True)
    username: StrictStr = Field(min_length=1, max_length=128)
    password: StrictStr = Field(min_length=1, max_length=1024)
    public_key_pem: StrictStr = Field(min_length=80, max_length=8192)
    timestamp: int
    nonce: StrictStr = Field(min_length=16, max_length=128)
    signature: StrictStr = Field(min_length=128, max_length=128, pattern=r"^[0-9a-fA-F]{128}$")


class CreateUser(BaseModel):
    username: str = Field(min_length=3, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=12, max_length=1024)
    role: str
    device_id: str


class CreateDevice(BaseModel):
    mac: str
    public_key_pem: str = Field(min_length=80, max_length=8192)
    mac_status: str = "declared"


class CreatePairingCode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    username: StrictStr = Field(min_length=3, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    expires_in: int = Field(default=300, ge=60, le=600)


class ConsumePairingCode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pairing_code: StrictStr = Field(min_length=32, max_length=128)
    mac: StrictStr
    public_key_pem: StrictStr = Field(min_length=80, max_length=8192)
    timestamp: int
    nonce: StrictStr = Field(min_length=16, max_length=128)
    signature: StrictStr = Field(min_length=128, max_length=128, pattern=r"^[0-9a-fA-F]{128}$")


class CreateInvite(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: StrictStr = Field(min_length=1, max_length=32)
    label: StrictStr = Field(min_length=1, max_length=120)


class RedeemInvite(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    invite_token: StrictStr = Field(min_length=32, max_length=256)
    username: StrictStr = Field(min_length=3, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    password: StrictStr = Field(min_length=12, max_length=1024)
    mac: StrictStr
    client_pubkey_pem: StrictStr = Field(min_length=80, max_length=8192)
    signature: StrictStr = Field(min_length=128, max_length=128, pattern=r"^[0-9a-fA-F]{128}$")
    timestamp: int
    nonce: StrictStr = Field(min_length=16, max_length=128)


class ChangeUserRole(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: StrictStr = Field(min_length=1, max_length=32)
    current_password: StrictStr = Field(min_length=1, max_length=1024)


class ChangeUserStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: StrictStr = Field(min_length=1, max_length=16)
    current_password: StrictStr = Field(min_length=1, max_length=1024)


class RevokeUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    current_password: StrictStr = Field(min_length=1, max_length=1024)


class ConnectorInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirmed: bool


class ConnectorConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    config: dict[str, Any]


class ConnectorTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    host: StrictStr = Field(min_length=3, max_length=64)
    port: int = Field(ge=1, le=65535)


class ConnectorRemoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirmed: bool


class DeviceDiscoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cidr: StrictStr = Field(min_length=9, max_length=43)
    ports: list[int] = Field(min_length=1, max_length=16)
    timeout_seconds: float = Field(default=0.25, ge=0.05, le=1.0)


def load_public_key(pem: str) -> Ed25519PublicKey:
    try:
        key = serialization.load_pem_public_key(pem.encode())
    except Exception as exc:
        raise HTTPException(422, "invalid_device_public_key") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise HTTPException(422, "ed25519_public_key_required")
    return key


def verify_signature(pem: str, message: bytes, signature: str) -> None:
    try:
        sig = bytes.fromhex(signature)
        load_public_key(pem).verify(sig, message)
    except (ValueError, InvalidSignature) as exc:
        raise HTTPException(401, "device_signature_invalid") from exc


def verify_fresh(timestamp: int, nonce: str) -> None:
    now = int(time.time())
    if abs(now - timestamp) > NONCE_WINDOW:
        raise HTTPException(401, "timestamp_out_of_window")
    if not nonce or len(nonce) < 16:
        raise HTTPException(401, "invalid_nonce")


def consume_nonce(conn: sqlite3.Connection, device_id: str, nonce: str, timestamp: int) -> None:
    try:
        conn.execute("INSERT INTO nonces(device_id,nonce,timestamp) VALUES(?,?,?)", (device_id, nonce, timestamp))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(401, "nonce_replayed") from exc
    # A nonce remains stored until outside the maximum acceptance window plus margin.
    conn.execute("DELETE FROM nonces WHERE timestamp < ?", (int(time.time()) - NONCE_WINDOW - 60,))


def current_session(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "authentication_required")
    digest = token_hash(authorization[7:].strip())
    with db() as conn:
        row = conn.execute("""SELECT s.*,u.username,u.role,u.status AS user_status,u.account_id,d.status AS device_status
          FROM sessions s JOIN users u ON u.id=s.user_id JOIN devices d ON d.id=s.device_id
          WHERE s.token_sha256=?""", (digest,)).fetchone()
        if not row or row["revoked_at"] is not None or row["expires_at"] < int(time.time()):
            raise HTTPException(401, "session_invalid_or_expired")
        if row["user_status"] != "active" or row["device_status"] != "active":
            raise HTTPException(401, "identity_revoked")
        if row["credential_version"] != conn.execute("SELECT credential_version FROM users WHERE id=?", (row["user_id"],)).fetchone()[0]:
            raise HTTPException(401, "session_revoked_by_credential_change")
        return dict(row)


def require_permission(permission: str):
    def dependency(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
        if permission not in PERMISSIONS.get(session["role"], set()):
            raise HTTPException(403, "permission_denied")
        return session
    return dependency


def register_shelly_blu_device_endpoint(payload: dict[str, Any],
                                        session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    return register_shelly_blu_device(payload, session)


app.post("/api/v1/integrations/shelly/blu/register")(register_shelly_blu_device_endpoint)


def discover_shelly_blu_bridge_endpoint(device_id: str,
                                         session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    return discover_shelly_blu_bridge(device_id, session)


app.post("/api/v1/integrations/shelly/{device_id}/blu/discover")(discover_shelly_blu_bridge_endpoint)


def _revalidate_actor(conn: sqlite3.Connection, session: dict[str, Any], permission: str) -> sqlite3.Row:
    """Recheck the bearer session and current RBAC state while holding the write lock."""
    row = conn.execute("""SELECT s.token_sha256,s.user_id,s.device_id,s.expires_at,s.revoked_at,
          s.credential_version,u.role,u.status AS user_status,u.credential_version AS current_credential_version,
          d.status AS device_status,
          EXISTS(SELECT 1 FROM user_devices ud WHERE ud.user_id=u.id AND ud.device_id=d.id AND ud.status='active') AS association_active
        FROM sessions s JOIN users u ON u.id=s.user_id JOIN devices d ON d.id=s.device_id
        WHERE s.token_sha256=?""", (session.get("token_sha256"),)).fetchone()
    if not row or row["revoked_at"] is not None or row["expires_at"] < int(time.time()):
        raise HTTPException(401, "session_invalid_or_expired")
    if row["user_status"] != "active" or row["device_status"] != "active" or not row["association_active"]:
        raise HTTPException(401, "identity_revoked")
    if row["credential_version"] != row["current_credential_version"]:
        raise HTTPException(401, "session_revoked_by_credential_change")
    if permission not in PERMISSIONS.get(row["role"], set()):
        raise HTTPException(403, "permission_denied")
    return row


@app.exception_handler(sqlite3.Error)
async def database_error_handler(_: Request, exc: sqlite3.Error) -> JSONResponse:
    LOG.error("Database operation failed (%s)", type(exc).__name__)
    return JSONResponse(status_code=503, content={"error": "database_unavailable"})


@app.get("/api/v1/health")
async def health() -> dict[str, Any]:
    # Liveness stays independent of SQLite and device I/O. The privileged,
    # read-only component digest check is offloaded so it cannot block the
    # event loop; if its broker is unavailable, report unknown but stay live.
    try:
        components = await asyncio.to_thread(intelligence_bootstrap_client.request_system_components_status)
    except Exception as exc:
        LOG.warning("Privileged system component verification unavailable (%s)", type(exc).__name__)
        components = {"status": "UNKNOWN", "version": None, "protocol": None,
                      "reason": "system_component_verifier_unavailable"}
    return {"status": "ok", "version": VERSION, "package_version": PACKAGE_VERSION,
            "system_components_version": components.get("version"),
            "system_components_protocol": components.get("protocol"),
            "system_components_status": components.get("status"),
            "system_components_reason": components.get("reason")}


@app.get("/api/v1/info")
def info() -> dict[str, str]:
    return {"product": "SolarMiner Gateway", "version": VERSION, "pwa": "The Solar Miner"}


@app.get("/api/v1/status")
def status_endpoint(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    with db() as conn:
        state = conn.execute("SELECT value FROM system_state WHERE key='bootstrap_state'").fetchone()[0]
        users = conn.execute("SELECT COUNT(*) FROM users WHERE status='active'").fetchone()[0]
        devices = conn.execute("SELECT COUNT(*) FROM devices WHERE status='active'").fetchone()[0]
    return {"status": "ok", "bootstrap_state": state, "active_users": users, "active_devices": devices}


def _intelligence_service_identity(authorization: str | None = Header(default=None)) -> dict[str, str]:
    """Authenticate a dedicated, revocable, read-only Intelligence credential."""
    if not authorization or not authorization.startswith("Bearer "):
        with db() as conn:
            audit(conn, None, "intelligence.service_auth", None, "failed", {"reason": "missing_bearer"})
        raise HTTPException(401, "authentication_required")
    raw_token = authorization[7:].strip()
    if len(raw_token) < 32 or len(raw_token) > 256:
        with db() as conn:
            audit(conn, None, "intelligence.service_auth", None, "failed", {"reason": "token_shape_invalid"})
        raise HTTPException(401, "service_identity_invalid")
    digest = token_hash(raw_token)
    with db() as conn:
        row = conn.execute("""SELECT id,label,revoked_at FROM intelligence_service_tokens
          WHERE token_sha256=?""", (digest,)).fetchone()
    if not row or row["revoked_at"] is not None:
        with db() as conn:
            audit(conn, None, "intelligence.service_auth", None, "failed", {"reason": "unknown_or_revoked"})
        raise HTTPException(401, "service_identity_invalid_or_revoked")
    with db() as conn:
        audit(conn, None, "intelligence.service_auth", row["id"], "success", {"label": row["label"]})
    return {"service_id": row["id"], "label": row["label"]}


@app.post("/api/v1/intelligence/service-tokens", status_code=201)
def create_intelligence_service_token(
    payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))
) -> dict[str, Any]:
    """Create a one-time read-only service credential; the raw token is never stored."""
    label = str(payload.get("label") or "SolarMiner Intelligence").strip()
    if not label or len(label) > 80:
        raise HTTPException(422, "service_label_must_be_1_to_80_characters")
    service_id = str(uuid.uuid4())
    raw_token = secrets.token_urlsafe(48)
    with db() as conn:
        _require_owner(session, conn)
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        conn.execute("INSERT INTO intelligence_service_tokens(id,label,token_sha256,created_at) VALUES(?,?,?,?)",
                     (service_id, label, token_hash(raw_token), utcnow()))
        audit(conn, session["user_id"], "intelligence.service_token.create", service_id, "success",
              {"label": label, "scope": "read_only"})
    return {"service_id": service_id, "label": label, "scope": ["read"], "token": raw_token,
            "token_display": "shown_once", "expires_at": None}


@app.delete("/api/v1/intelligence/service-tokens/{service_id}")
def revoke_intelligence_service_token(
    service_id: str, session: dict[str, Any] = Depends(require_permission("manage_gateway"))
) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        cursor = conn.execute("UPDATE intelligence_service_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                              (utcnow(), service_id))
        if cursor.rowcount != 1:
            raise HTTPException(404, "service_identity_not_found")
        audit(conn, session["user_id"], "intelligence.service_token.revoke", service_id, "success", {})
    return {"service_id": service_id, "revoked": True}


def _intelligence_safe_device(raw: dict[str, Any], now: float) -> dict[str, Any]:
    provider, sep, device_id = str(raw.get("engine_key") or "").partition(":")
    if not sep or provider not in {"tuya", "shelly"}:
        return {}
    view = _smart_engine_device_view(provider, device_id, now=now)
    # Device DPS are user-/vendor-defined. Exclude likely credentials and network
    # configuration before exposing the remaining cached readings to an agent.
    unsafe = re.compile(r"password|passwd|token|secret|credential|ssid|wifi|private.?key", re.I)
    statuses = view.get("status") if isinstance(view.get("status"), list) else []
    safe_status = [item for item in statuses if isinstance(item, dict)
                   and not unsafe.search(str(item.get("code") or ""))
                   and not unsafe.search(str(item.get("label") or ""))]
    return {"provider": provider, "device_id": device_id,
            "name": str(view.get("name") or device_id)[:120],
            "online": bool(view.get("online")), "lan_online": bool(view.get("lan_online")),
            "measurement_valid": bool(view.get("measurement_valid")),
            "availability_source": view.get("availability_source"),
            "latency_ms": view.get("latency_ms"), "age_seconds": view.get("age_seconds"),
            "last_success_at": view.get("last_success_at"), "last_attempt_at": view.get("last_attempt_at"),
            "status": safe_status}


def _intelligence_event_value(channel_code: Any, encoded: Any) -> Any:
    if re.search(r"password|passwd|token|secret|credential|ssid|wifi|private.?key", str(channel_code or ""), re.I):
        return None
    try:
        value = json.loads(encoded) if encoded is not None else None
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(value, str):
        return value[:256]
    if isinstance(value, (bool, int)) or isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _intelligence_update_history(conn: sqlite3.Connection, limit: int = 20) -> dict[str, Any]:
    """Return update outcomes with a strict diagnostic allowlist; omit arbitrary details/secrets."""
    rows = conn.execute("SELECT state,installed_version,target_version,created_at,updated_at,details_json "
                        "FROM update_operations ORDER BY updated_at DESC,rowid DESC LIMIT ?", (limit,)).fetchall()
    history = []
    allowed = {"reason", "failure", "rollback_failure", "recovery", "rollback_reason", "phase",
               "command", "timeout_seconds", "elapsed_seconds", "finished_at_utc"}
    for row in rows:
        try:
            details = json.loads(row["details_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            details = {}
        safe = {key: value[:300] if isinstance(value, str) else value
                for key, value in details.items() if key in allowed and
                (isinstance(value, (str, int, float, bool)) or value is None)} if isinstance(details, dict) else {}
        pipeline = details.get("pipeline") if isinstance(details, dict) else None
        if isinstance(pipeline, dict):
            safe["pipeline"] = {key: value[:300] if isinstance(value, str) else value
                                for key, value in pipeline.items() if key in allowed and
                                (isinstance(value, (str, int, float, bool)) or value is None)}
        history.append({"state": row["state"], "installed_version": row["installed_version"],
                        "target_version": row["target_version"], "created_at": row["created_at"],
                        "updated_at": row["updated_at"], "diagnostic": safe})
    return {"source": "persisted_update_operations", "records": history,
            "latest_state": history[0]["state"] if history else "no_recorded_updates"}


def _intelligence_device_inventory(conn: sqlite3.Connection, limit: int = 500) -> list[dict[str, Any]]:
    """Expose known inventory identifiers and local addresses, never credentials."""
    rows = conn.execute("SELECT device_key,source_provider,source_device_id,name,device_type,mac,last_ip,"
                        "manufacturer,model,product_id,confirmation_status,last_seen_at "
                        "FROM gateway_device_inventory ORDER BY name COLLATE NOCASE LIMIT ?", (limit,)).fetchall()
    output = []
    for row in rows:
        address = row["last_ip"] if _is_private_lan_target(row["last_ip"]) else None
        mac = str(row["mac"] or "")
        try:
            mac = normalize_mac(mac) if mac else ""
        except HTTPException:
            mac = ""
        output.append({"device_key": row["device_key"], "provider": row["source_provider"],
                       "source_device_id": row["source_device_id"], "name": row["name"],
                       "device_type": row["device_type"], "mac": mac or None, "last_ip": address,
                       "manufacturer": row["manufacturer"], "model": row["model"],
                       "product_id": row["product_id"] or None,
                       "confirmation_status": row["confirmation_status"], "last_seen_at": row["last_seen_at"]})
    return output


def _intelligence_tuya_dps_knowledge() -> dict[str, Any]:
    """Provide the Gateway's existing DPS interpretations, without raw DPS or credentials."""
    try:
        config = hardware_integrations.public_config()
        devices = config.get("tuya", {}).get("devices", [])
    except Exception:
        return {"state": "unavailable", "devices": []}
    result = []
    for device in devices[:200] if isinstance(devices, list) else []:
        if not isinstance(device, dict):
            continue
        knowledge = device.get("dps_knowledge") if isinstance(device.get("dps_knowledge"), dict) else {}
        entries = []
        for item in knowledge.get("dps", [])[:512] if isinstance(knowledge.get("dps"), list) else []:
            if not isinstance(item, dict):
                continue
            entries.append({key: item.get(key) for key in ("dps_id", "semantic_code", "display_name", "data_type",
                "unit", "scale", "confidence", "source", "validation_status", "read_supported", "write_supported",
                "function_code") if key in item})
        result.append({"device_id": str(device.get("device_id") or "")[:128],
                       "product_id": str(device.get("product_id") or "")[:128] or None,
                       "product_name": str(device.get("product_name") or device.get("product_name_pt") or "")[:120],
                       "schema_source": str(device.get("schema_source") or "UNKNOWN")[:48],
                       "confidence": knowledge.get("confidence", "UNKNOWN"),
                       "mapping_conflicts": knowledge.get("mapping_conflicts", [])[:100], "dps": entries})
    return {"state": "available", "source": "SolarMiner_Tuya_DPS_registry_and_saved_product_schema",
            "write_authorized": False, "devices": result}


def _intelligence_update_latency_learning(conn: sqlite3.Connection, identity: dict[str, str],
                                         devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Learn per-device communication baselines from distinct persisted engine samples only."""
    result: list[dict[str, Any]] = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=90)
    conn.execute("DELETE FROM intelligence_device_latency_observations WHERE sampled_at < ?", (cutoff.isoformat(),))
    for device in devices:
        attempt = _smart_engine_timestamp_epoch(device.get("last_attempt_at"))
        raw_latency = device.get("latency_ms")
        if attempt is None or isinstance(raw_latency, bool):
            continue
        try:
            latency = float(raw_latency)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(latency) or not 0 <= latency <= 300_000:
            continue
        device_key = f"{device['provider']}:{device['device_id']}"
        previous = conn.execute("SELECT latency_ms FROM intelligence_device_latency_observations "
                                "WHERE device_key=? ORDER BY last_attempt_at DESC LIMIT 30",
                                (device_key,)).fetchall()
        previous_values = [float(row[0]) for row in previous]
        previous_median = statistics.median(previous_values) if previous_values else None
        threshold = max(previous_median * 2.5, previous_median + 500.0) if previous_median is not None else None
        is_new_sample = conn.execute("INSERT OR IGNORE INTO intelligence_device_latency_observations "
                                      "(device_key,last_attempt_at,latency_ms,sampled_at) VALUES(?,?,?,?)",
                                      (device_key, attempt, latency, utcnow())).rowcount == 1
        is_anomaly = bool(is_new_sample and len(previous_values) >= 5 and threshold is not None and latency > threshold)
        if is_new_sample:
            audit(conn, None, "intelligence.learning.observation", identity["service_id"], "recorded",
                  {"device": device_key, "latency_ms": round(latency, 2), "baseline_samples": len(previous_values)})
        if is_anomaly:
            audit(conn, None, "intelligence.learning.latency_anomaly", identity["service_id"], "detected",
                  {"device": device_key, "latency_ms": round(latency, 2),
                   "baseline_median_ms": round(previous_median, 2), "threshold_ms": round(threshold, 2)})
        values = previous_values + ([latency] if is_new_sample else [])
        result.append({"provider": device["provider"], "device_id": device["device_id"],
                       "method": "rolling_median_30_distinct_engine_samples",
                       "state": "learning" if len(values) < 5 else "baseline_ready",
                       "sample_count": len(values), "median_latency_ms": round(statistics.median(values), 2),
                       "current_latency_ms": round(latency, 2),
                       "anomaly_threshold_ms": round(threshold, 2) if threshold is not None else None,
                       "latency_anomaly": is_anomaly,
                       "sample_is_new": is_new_sample})
    return result


@app.get("/api/v1/intelligence/snapshot")
def intelligence_snapshot(
    history_hours: int = 24,
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    """Read-only aggregate for MCP/agent clients; never polls or commands devices."""
    if isinstance(history_hours, bool) or not 1 <= history_hours <= 168:
        raise HTTPException(422, "history_hours_must_be_1_to_168")
    now = time.time()
    history_cutoff = (datetime.now(timezone.utc) - timedelta(hours=history_hours)).isoformat(timespec="seconds")
    snapshot = _smart_engine_snapshot()
    devices = []
    for key, raw in snapshot.get("devices", {}).items():
        if isinstance(raw, dict):
            view = _intelligence_safe_device({**raw, "engine_key": key}, now)
            if view:
                devices.append(view)
    service_session = {"user_id": None}
    energy = energy_engine_summary(history_hours=history_hours, session=service_session)
    with db() as conn:
        bootstrap = conn.execute("SELECT value FROM system_state WHERE key='bootstrap_state'").fetchone()
        audit_rows = conn.execute("""SELECT occurred_at,action,outcome,target FROM audit
          WHERE occurred_at >= ? ORDER BY id DESC LIMIT 501""", (history_cutoff,)).fetchall()
        event_rows = conn.execute("""SELECT occurred_at,device_name,event_type,channel_code,
          old_value_json,new_value_json,source FROM device_events WHERE occurred_at >= ?
          ORDER BY id DESC LIMIT 501""", (history_cutoff,)).fetchall()
        automation_rows = user_automation.history(conn, 200)
        automation_history = [item for item in automation_rows
                              if isinstance(item.get("occurred_at"), str) and item["occurred_at"] >= history_cutoff]
        recent_audit = audit_rows[:500]
        recent_events = event_rows[:500]
        learning = _intelligence_update_latency_learning(conn, identity, devices)
        inventory = _intelligence_device_inventory(conn)
        update_history = _intelligence_update_history(conn)
        dps_knowledge = _intelligence_tuya_dps_knowledge()
        audit(conn, None, "intelligence.snapshot.read", identity["service_id"], "success",
              {"label": identity["label"], "device_count": len(devices), "history_hours": history_hours,
               "inventory_count": len(inventory),
               "learning_samples": sum(1 for item in learning if item["sample_is_new"])})
    return {"gateway": {"status": "ok", "version": VERSION, "package_version": PACKAGE_VERSION,
                         "bootstrap_state": bootstrap[0] if bootstrap else "unknown"},
            "device_engine": {"state_source": "gateway_persisted_snapshot", "managed_providers": ["tuya", "shelly"],
                              "device_count": len(devices), "devices": devices, "observed_at": now,
                              "learning": {"state": "rolling_historical_baseline", "source": "persisted_device_engine_samples",
                                           "devices": learning, "physical_device_io_performed": False}},
            "energy_engine": energy,
            "recent_audit": [{"occurred_at": row["occurred_at"], "action": row["action"],
                              "outcome": row["outcome"], "target": row["target"]} for row in recent_audit],
            "recent_device_events": [{"occurred_at": row["occurred_at"], "device_name": row["device_name"],
                                      "event_type": row["event_type"], "channel_code": row["channel_code"],
                                      "old_value": _intelligence_event_value(row["channel_code"], row["old_value_json"]),
                                      "new_value": _intelligence_event_value(row["channel_code"], row["new_value_json"]),
                                      "source": row["source"]} for row in recent_events],
            "automation_history": automation_history,
            "history_window": {"hours": history_hours, "since": history_cutoff,
                               "event_limit": 500, "audit_limit": 500, "automation_limit": 200,
                               "events_may_be_truncated": len(event_rows) > 500,
                               "audit_may_be_truncated": len(audit_rows) > 500,
                               "automation_may_be_truncated": len(automation_rows) >= 200},
            "device_inventory": {"source": "gateway_device_inventory_cached", "devices": inventory,
                                 "device_count": len(inventory), "active_discovery_performed": False},
            "tuya_dps_knowledge": dps_knowledge,
            "update_history": update_history,
            "source_semantics": {"device_values": "cached_gateway_values; measurement_valid indicates LAN freshness",
                                 "energy_forecasts": "existing_Energy_Engine_outputs_and_historical_calibration",
                                 "device_io_performed": False}}


@app.get("/api/v1/intelligence/diagnostics")
def intelligence_diagnostics(
    limit: int = 100,
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    """Expose bounded, redacted application errors and allowlisted service journals to the service identity."""
    if isinstance(limit, bool) or not 1 <= limit <= 200:
        raise HTTPException(422, "diagnostic_limit_must_be_1_to_200")
    try:
        gateway = update_helper_client.request("diagnostics")
        if gateway.get("status") != "ok":
            raise RuntimeError("gateway_journal_unavailable")
        app_errors = error_reporting.read_recent_gateway_errors(limit=limit)
    except Exception as exc:
        with db() as conn:
            audit(conn, None, "intelligence.diagnostics.read", identity["service_id"], "failed",
                  {"error_type": type(exc).__name__})
        raise HTTPException(503, "gateway_diagnostics_unavailable") from exc
    logs = gateway.get("logs") if isinstance(gateway.get("logs"), str) else ""
    logs = logs[-24000:]
    with db() as conn:
        audit(conn, None, "intelligence.diagnostics.read", identity["service_id"], "success",
              {"label": identity["label"], "application_error_count": len(app_errors),
               "journal_characters": len(logs)})
    return {"state": "available", "captured_at": utcnow(), "application_errors": app_errors,
            "allowlisted_service_journal": logs, "journal_truncated": len(gateway.get("logs", "")) > len(logs),
            "coverage": {"application_error_queue": "bounded_recent_sanitized_records",
                         "system_journal": "root_broker_allowlisted_services_last_7_days_max_400_lines"}}


@app.get("/api/v1/intelligence/github-reports")
def intelligence_github_reports(
    limit: int = 10,
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    """Read sanitized reports from the already-configured private diagnostics repository."""
    if isinstance(limit, bool) or not 1 <= limit <= 20:
        raise HTTPException(422, "diagnostic_limit_must_be_1_to_20")
    result = error_reporting.read_github_diagnostics_reports(limit=limit)
    with db() as conn:
        audit(conn, None, "intelligence.github_reports.read", identity["service_id"],
              "success" if result.get("state") == "available" else "unavailable",
              {"label": identity["label"], "state": result.get("state"),
               "report_count": len(result.get("reports", []))})
    return result


def _intelligence_redact_report(value: str) -> str:
    return _intelligence_redact_text(value, 20000)


def _intelligence_redact_text(value: str, max_chars: int) -> str:
    value = re.sub(r"\bsk-[A-Za-z0-9_-]{20,}\b", "[REDACTED_OPENAI_KEY]", value)
    value = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{20,}", "Bearer [REDACTED]", value)
    value = re.sub(r"(?i)(api[_ -]?key|password|passwd|secret|token)\s*[:=]\s*[^\s,;]+",
                   r"\1=[REDACTED]", value)
    return value[:max_chars]


def _owner_intelligence_session(conn: sqlite3.Connection, session: dict[str, Any]) -> dict[str, Any]:
    _require_owner(session, conn)
    actor = _revalidate_actor(conn, session, "manage_gateway")
    if actor["role"] != "owner":
        raise HTTPException(403, "owner_required")
    return actor


@app.get("/api/v1/intelligence/analysis-settings")
def intelligence_analysis_settings(
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    with db() as conn:
        _owner_intelligence_session(conn, session)
        rows = conn.execute("SELECT topic_id,enabled,updated_at FROM intelligence_analysis_settings").fetchall()
        audit(conn, session["user_id"], "intelligence.analysis_settings.read", "scheduled_analyses", "success")
    settings = {row["topic_id"]: bool(row["enabled"]) for row in rows}
    return {"analyses": [{"id": topic_id, "title": title, "time_utc": time_utc,
                          "enabled": settings.get(topic_id, True)}
                         for topic_id, (title, time_utc) in INTELLIGENCE_ANALYSIS_TOPICS.items()],
            "timezone": "UTC", "timeout_seconds": 7200}


@app.put("/api/v1/intelligence/analysis-settings")
def intelligence_analysis_settings_update(
    payload: IntelligenceAnalysisSettingsUpdate,
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    if set(payload.analyses) != set(INTELLIGENCE_ANALYSIS_TOPICS) or any(type(value) is not bool for value in payload.analyses.values()):
        raise HTTPException(422, "all_six_analysis_toggles_required")
    now = utcnow()
    with db() as conn:
        actor = _owner_intelligence_session(conn, session)
        conn.execute("BEGIN IMMEDIATE")
        for topic_id, enabled in payload.analyses.items():
            conn.execute("INSERT INTO intelligence_analysis_settings(topic_id,enabled,updated_at) VALUES(?,?,?) "
                         "ON CONFLICT(topic_id) DO UPDATE SET enabled=excluded.enabled,updated_at=excluded.updated_at",
                         (topic_id, int(enabled), now))
        audit(conn, actor["user_id"], "intelligence.analysis_settings.update", "scheduled_analyses", "success",
              {"enabled_topics": [key for key, enabled in payload.analyses.items() if enabled]})
        conn.commit()
    return {"status": "saved", "updated_at": now}


@app.get("/api/v1/intelligence/analysis-schedule")
def intelligence_analysis_schedule(
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with db() as conn:
        rows = conn.execute("SELECT topic_id,enabled FROM intelligence_analysis_settings").fetchall()
        recorded = conn.execute("SELECT topic_id,scheduled_for_utc FROM intelligence_analysis_runs "
                                "WHERE scheduled_for_utc>=? UNION SELECT topic_id,scheduled_for_utc "
                                "FROM intelligence_analysis_delivery_failures WHERE scheduled_for_utc>=? "
                                "ORDER BY scheduled_for_utc", (day_start, day_start)).fetchall()
        audit(conn, None, "intelligence.analysis_schedule.read", identity["service_id"], "success",
              {"label": identity["label"]})
    enabled = {row["topic_id"]: bool(row["enabled"]) for row in rows}
    return {"timezone": "UTC", "timeout_seconds": 7200,
            "analyses": [{"id": key, "title": value[0], "time_utc": value[1],
                          "enabled": enabled.get(key, True)}
                         for key, value in INTELLIGENCE_ANALYSIS_TOPICS.items()],
            "recorded_slots": [{"topic_id": row["topic_id"], "scheduled_for_utc": row["scheduled_for_utc"]}
                               for row in recorded]}


@app.get("/api/v1/intelligence/analysis-status")
def intelligence_analysis_status(
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    observed_at = now.isoformat()
    with db() as conn:
        _owner_intelligence_session(conn, session)
        rows = conn.execute("SELECT topic_id,enabled FROM intelligence_analysis_settings").fetchall()
        last = conn.execute("SELECT topic_id,status,created_at,error_code FROM intelligence_analysis_runs "
                            "ORDER BY created_at DESC,id DESC LIMIT 1").fetchone()
        audit(conn, session["user_id"], "intelligence.analysis_status.read", "scheduled_analyses", "success")
    enabled = {row["topic_id"]: bool(row["enabled"]) for row in rows}
    next_slot = None
    candidates: list[tuple[datetime, str, str, str]] = []
    for topic_id, (title, time_utc) in INTELLIGENCE_ANALYSIS_TOPICS.items():
        if not enabled.get(topic_id, True):
            continue
        hour, minute = (int(value) for value in time_utc.split(":"))
        for day_offset in (0, 1):
            candidate = (now + timedelta(days=day_offset)).replace(
                hour=hour, minute=minute, second=0, microsecond=0)
            if candidate > now:
                candidates.append((candidate, topic_id, title, time_utc))
                break
    if candidates:
        candidate, topic_id, title, time_utc = min(candidates, key=lambda item: item[0])
        next_slot = {"topic_id": topic_id, "title": title, "time_utc": time_utc,
                     "scheduled_for_utc": candidate.isoformat()}

    agent_health: dict[str, Any] = {}
    agent_error_type = None
    try:
        connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=2)
        try:
            connection.request("GET", "/health", headers={"Accept": "application/json"})
            response = connection.getresponse()
            agent_health = json.loads(response.read(8192).decode("utf-8")) if response.status == 200 else {}
        finally:
            connection.close()
        if response.status != 200 or not isinstance(agent_health, dict):
            agent_health = {}
            agent_error_type = "AgentHealthUnavailable"
    except (OSError, ValueError, TypeError, TimeoutError, http.client.HTTPException) as exc:
        agent_health = {}
        agent_error_type = type(exc).__name__

    raw_scheduler = agent_health.get("scheduler") if isinstance(agent_health.get("scheduler"), dict) else {}
    allowed_states = {"starting", "checking", "standby", "running", "error"}
    scheduler = {
        "state": raw_scheduler.get("state") if raw_scheduler.get("state") in allowed_states else "unavailable",
        "last_check_at": raw_scheduler.get("last_check_at") if isinstance(raw_scheduler.get("last_check_at"), str) else None,
        "last_successful_check_at": raw_scheduler.get("last_successful_check_at") if isinstance(raw_scheduler.get("last_successful_check_at"), str) else None,
        "last_run_at": raw_scheduler.get("last_run_at") if isinstance(raw_scheduler.get("last_run_at"), str) else None,
        "last_error_code": raw_scheduler.get("last_error_code") if isinstance(raw_scheduler.get("last_error_code"), str) else None,
        "current_topic_id": raw_scheduler.get("current_topic_id") if isinstance(raw_scheduler.get("current_topic_id"), str) else None,
        "current_scheduled_for_utc": raw_scheduler.get("current_scheduled_for_utc") if isinstance(raw_scheduler.get("current_scheduled_for_utc"), str) else None,
        "analysis_started_at": raw_scheduler.get("analysis_started_at") if isinstance(raw_scheduler.get("analysis_started_at"), str) else None,
    }
    if scheduler["state"] == "unavailable" and agent_health:
        scheduler["state"] = "starting"
    last_analysis = None
    if last:
        last_analysis = {"topic_id": last["topic_id"],
                         "title": INTELLIGENCE_ANALYSIS_TOPICS.get(last["topic_id"], (last["topic_id"], ""))[0],
                         "status": last["status"], "created_at": last["created_at"],
                         "error_code": last["error_code"]}
    return {"observed_at": observed_at,
            "agent_state": "available" if agent_health.get("configured") is True else "starting" if agent_health else "unavailable",
            "agent_error_type": agent_error_type, "scheduler": scheduler,
            "next_analysis": next_slot, "last_analysis": last_analysis}


@app.post("/api/v1/intelligence/analyses", status_code=201)
def intelligence_analysis_create(
    payload: IntelligenceAnalysisCreate,
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    if payload.topic_id not in INTELLIGENCE_ANALYSIS_TOPICS:
        raise HTTPException(422, "unknown_analysis_topic")
    try:
        scheduled = datetime.fromisoformat(payload.scheduled_for_utc.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(422, "scheduled_time_invalid") from exc
    title, slot = INTELLIGENCE_ANALYSIS_TOPICS[payload.topic_id]
    hour, minute = (int(value) for value in slot.split(":"))
    if scheduled.utcoffset() != timedelta(0) or scheduled.hour != hour or scheduled.minute != minute or scheduled.second != 0:
        raise HTTPException(422, "scheduled_time_must_match_topic_utc_slot")
    scheduled_text = scheduled.astimezone(timezone.utc).isoformat()
    run_id = str(uuid.uuid4())
    created = utcnow()
    status_text = payload.status if payload.status in {"failed", "skipped"} else "completed" if payload.findings else "no_findings"
    findings = [item.model_dump() for item in payload.findings]
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("INSERT INTO intelligence_analysis_runs(id,topic_id,scheduled_for_utc,created_at,status,title,summary,findings_json,report_text,base_commit,error_code) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (run_id, payload.topic_id, scheduled_text, created, status_text,
                          payload.title.strip(), payload.summary.strip(), json.dumps(findings, ensure_ascii=False),
                          _intelligence_redact_report(payload.report_text), payload.base_commit, payload.error_code))
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise HTTPException(409, "analysis_slot_already_recorded") from exc
        for finding in payload.findings:
            conn.execute("INSERT INTO intelligence_analysis_proposals(id,run_id,topic_id,title,observed,suggestion,evidence_json,files_json,test_plan,base_commit) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (str(uuid.uuid4()), run_id, payload.topic_id, finding.title.strip(), finding.observed.strip(),
                          finding.suggestion.strip(), json.dumps(finding.evidence, ensure_ascii=False),
                          json.dumps(finding.files, ensure_ascii=False), finding.test_plan.strip(), payload.base_commit))
        audit(conn, None, "intelligence.analysis.create", identity["service_id"], "success",
              {"topic_id": payload.topic_id, "run_id": run_id, "finding_count": len(findings),
               "scheduled_for_utc": scheduled_text})
        conn.commit()
    github_url = ""
    github_sync_status = "not_configured"
    try:
        github_url = error_reporting.publish_intelligence_analysis(
            run_id=run_id, topic=title, scheduled_at=scheduled_text,
            report=payload.report_text, proposals=findings, base_commit=payload.base_commit) or ""
        github_sync_status = "recorded" if github_url else "not_configured"
    except (OSError, ValueError, RuntimeError, TimeoutError, json.JSONDecodeError, HTTPError, URLError) as exc:
        github_sync_status = "failed"
        LOG.warning("Intelligence report GitHub sync failed reason=%s", type(exc).__name__)
    with db() as conn:
        conn.execute("UPDATE intelligence_analysis_runs SET github_url=?,github_sync_status=? WHERE id=?",
                     (github_url, github_sync_status, run_id))
        audit(conn, None, "intelligence.analysis.github_sync", identity["service_id"], github_sync_status,
              {"topic_id": payload.topic_id, "run_id": run_id})
    return {"status": status_text, "run_id": run_id, "topic_id": payload.topic_id,
            "title": title, "created_at": created, "finding_count": len(findings),
            "github_sync_status": github_sync_status, "github_url": github_url}


@app.post("/api/v1/intelligence/analysis-delivery-failures", status_code=201)
def intelligence_analysis_delivery_failure(
    payload: IntelligenceAnalysisDeliveryFailureCreate,
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    """Keep the submitted report and Gateway rejection when normal report validation fails."""
    report_body = _intelligence_redact_text(payload.submitted_payload, 80000)
    gateway_body = _intelligence_redact_report(payload.gateway_response)
    created = utcnow()
    with db() as conn:
        existing_run = conn.execute("SELECT id FROM intelligence_analysis_runs WHERE topic_id=? AND scheduled_for_utc=?",
                                    (payload.topic_id, payload.scheduled_for_utc)).fetchone()
        if existing_run:
            audit(conn, None, "intelligence.analysis.delivery_reconciled", identity["service_id"], "already_recorded",
                  {"delivery_id": payload.id, "run_id": existing_run["id"], "request_sha256": payload.request_sha256})
            return {"status": "already_recorded", "delivery_id": payload.id, "run_id": existing_run["id"]}
        conn.execute("INSERT OR IGNORE INTO intelligence_analysis_delivery_failures "
                     "(id,topic_id,scheduled_for_utc,attempted_at,request_sha256,submitted_payload,gateway_http_status,gateway_response,error_code) "
                     "VALUES(?,?,?,?,?,?,?,?,?)",
                     (payload.id, payload.topic_id, payload.scheduled_for_utc, payload.attempted_at,
                      payload.request_sha256, report_body, payload.gateway_http_status, gateway_body, payload.error_code))
        claim = conn.execute("UPDATE intelligence_analysis_delivery_failures SET github_sync_status='sending' "
                             "WHERE id=? AND github_sync_status IN ('pending','failed')", (payload.id,))
        row = conn.execute("SELECT id,github_url,github_sync_status FROM intelligence_analysis_delivery_failures WHERE id=?",
                           (payload.id,)).fetchone()
        conn.execute("DELETE FROM intelligence_analysis_delivery_failures WHERE id NOT IN "
                     "(SELECT id FROM intelligence_analysis_delivery_failures ORDER BY attempted_at DESC LIMIT 200)")
        audit(conn, None, "intelligence.analysis.delivery_failure", identity["service_id"], "recorded",
              {"delivery_id": payload.id, "topic_id": payload.topic_id,
               "http_status": payload.gateway_http_status, "request_sha256": payload.request_sha256})
    github_url = row["github_url"] if row else ""
    github_sync_status = row["github_sync_status"] if row else "failed"
    if row and claim.rowcount == 1:
        try:
            try:
                submitted = json.loads(report_body)
                report_text = submitted.get("report_text", report_body) if isinstance(submitted, dict) else report_body
            except json.JSONDecodeError:
                report_text = report_body
            report = (f"Delivery diagnostic: HTTP {payload.gateway_http_status or 'sem resposta'}; "
                      f"reason={payload.error_code or 'gateway_rejected_report'}; "
                      f"sha256={payload.request_sha256}.\n\nGateway response:\n{gateway_body[:2000]}\n\n"
                      f"Submitted report:\n{report_text}")
            github_url = error_reporting.publish_intelligence_analysis(
                run_id=payload.id, topic=f"Entrega rejeitada · {payload.topic_id}",
                scheduled_at=payload.scheduled_for_utc, report=report, proposals=[], base_commit="") or ""
            github_sync_status = "recorded" if github_url else "not_configured"
        except (OSError, ValueError, RuntimeError, TimeoutError, json.JSONDecodeError, HTTPError, URLError) as exc:
            github_sync_status = "failed"
            LOG.warning("Intelligence delivery GitHub sync failed reason=%s", type(exc).__name__)
        with db() as conn:
            conn.execute("UPDATE intelligence_analysis_delivery_failures SET github_url=?,github_sync_status=? WHERE id=?",
                         (github_url, github_sync_status, payload.id))
            audit(conn, None, "intelligence.analysis.delivery_github_sync", identity["service_id"], github_sync_status,
                  {"delivery_id": payload.id, "topic_id": payload.topic_id})
    return {"status": "recorded", "delivery_id": payload.id, "created_at": created,
            "request_sha256": payload.request_sha256, "github_sync_status": github_sync_status,
            "github_url": github_url}


@app.get("/api/v1/intelligence/analyses")
def intelligence_analysis_list(
    limit: int = 30,
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    if isinstance(limit, bool) or not 1 <= limit <= 100:
        raise HTTPException(422, "analysis_limit_must_be_1_to_100")
    with db() as conn:
        _owner_intelligence_session(conn, session)
        rows = conn.execute("SELECT * FROM intelligence_analysis_runs ORDER BY scheduled_for_utc DESC,id DESC LIMIT ?",
                            (limit,)).fetchall()
        delivery_rows = conn.execute("SELECT * FROM intelligence_analysis_delivery_failures "
                                     "ORDER BY attempted_at DESC LIMIT ?", (min(limit, 30),)).fetchall()
        run_ids = [row["id"] for row in rows]
        proposals = []
        if run_ids:
            marks = ",".join("?" for _ in run_ids)
            proposals = conn.execute(f"SELECT * FROM intelligence_analysis_proposals WHERE run_id IN ({marks}) AND archived_at IS NULL "
                                      "ORDER BY rowid", run_ids).fetchall()
        audit(conn, session["user_id"], "intelligence.analysis.read", "scheduled_analyses", "success",
              {"run_count": len(rows)})
    by_run: dict[str, list[dict[str, Any]]] = {}
    for row in proposals:
        proposal = dict(row)
        for field in ("evidence_json", "files_json"):
            try: proposal[field.removesuffix("_json")] = json.loads(proposal.pop(field))
            except (TypeError, json.JSONDecodeError): proposal[field.removesuffix("_json")] = []
        by_run.setdefault(proposal["run_id"], []).append(proposal)
    analyses = []
    for row in rows:
        item = dict(row)
        item["topic_title"] = INTELLIGENCE_ANALYSIS_TOPICS.get(item["topic_id"], (item["topic_id"], ""))[0]
        item["findings"] = by_run.get(item["id"], [])
        analyses.append(item)
    deliveries = []
    for row in delivery_rows:
        item = dict(row)
        item["topic_title"] = INTELLIGENCE_ANALYSIS_TOPICS.get(item["topic_id"], (item["topic_id"], ""))[0]
        deliveries.append(item)
    return {"analyses": analyses, "delivery_failures": deliveries, "count": len(analyses)}


@app.patch("/api/v1/intelligence/proposals/{proposal_id}/decision")
def intelligence_proposal_decision(
    proposal_id: str,
    payload: IntelligenceProposalDecision,
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f-]{36}", proposal_id, re.IGNORECASE):
        raise HTTPException(422, "proposal_id_invalid")
    now = utcnow()
    reason = _intelligence_redact_report(payload.rejection_reason).strip() if payload.rejection_reason else ""
    with db() as conn:
        actor = _owner_intelligence_session(conn, session)
        conn.execute("BEGIN IMMEDIATE")
        proposal = conn.execute("SELECT p.decision,p.title,r.github_url FROM intelligence_analysis_proposals p "
                                "JOIN intelligence_analysis_runs r ON r.id=p.run_id WHERE p.id=?", (proposal_id,)).fetchone()
        if not proposal:
            conn.rollback()
            raise HTTPException(404, "proposal_not_found")
        if proposal["decision"] == "applied":
            conn.rollback()
            raise HTTPException(409, "proposal_already_applied")
        conn.execute("UPDATE intelligence_analysis_proposals SET decision=?,decision_at=?,rejection_reason=? WHERE id=?",
                     (payload.decision, now, reason if payload.decision == "rejected" else "", proposal_id))
        audit(conn, actor["user_id"], "intelligence.proposal.decision", proposal_id, "success",
              {"decision": payload.decision, "has_rejection_reason": bool(reason)})
        conn.commit()
    github_url = ""
    github_sync_status = "not_configured"
    try:
        github_url = error_reporting.append_intelligence_decision(
            issue_url=proposal["github_url"], proposal_id=proposal_id, title=proposal["title"],
            decision=payload.decision, reason=reason) or ""
        github_sync_status = "recorded" if github_url else "not_configured"
    except (OSError, ValueError, RuntimeError, TimeoutError, json.JSONDecodeError, HTTPError, URLError) as exc:
        github_sync_status = "failed"
        LOG.warning("Intelligence decision GitHub sync failed reason=%s", type(exc).__name__)
    with db() as conn:
        audit(conn, session["user_id"], "intelligence.proposal.github_sync", proposal_id, github_sync_status,
              {"decision": payload.decision})
    return {"status": "saved", "proposal_id": proposal_id, "decision": payload.decision,
            "decision_at": now, "github_sync_status": github_sync_status, "github_url": github_url}


def _run_intelligence_update_batch(batch_id: str, proposal_ids: list[str], base_commit: str) -> None:
    """Ask the local Intelligence worker to validate and submit one selected batch."""
    try:
        with db() as conn:
            conn.execute("UPDATE intelligence_update_batches SET status='running' WHERE id=? AND status='queued'", (batch_id,))
        local_token = _read_intelligence_local_token()
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", local_token):
            raise RuntimeError("intelligence_local_credential_invalid")
        with db() as conn:
            rows = conn.execute(
                "SELECT id,title,observed,suggestion,files_json,test_plan,base_commit FROM intelligence_analysis_proposals "
                "WHERE id IN (" + ",".join("?" for _ in proposal_ids) + ") AND decision='selected'",
                proposal_ids,
            ).fetchall()
        if len(rows) != len(proposal_ids):
            raise RuntimeError("selected_proposals_changed")
        proposals = []
        for row in rows:
            if row["base_commit"] != base_commit:
                raise RuntimeError("proposal_base_commit_mismatch")
            proposals.append({"id": row["id"], "title": row["title"], "observed": row["observed"],
                              "suggestion": row["suggestion"], "files": json.loads(row["files_json"]),
                              "test_plan": row["test_plan"]})
        connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=7200)
        try:
            connection.request("POST", "/v1/apply-proposals", body=json.dumps({
                "batch_id": batch_id, "base_commit": base_commit, "proposals": proposals,
            }), headers={"Authorization": f"Bearer {local_token}", "Content-Type": "application/json",
                         "Accept": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read(256_000).decode("utf-8"))
        finally:
            connection.close()
        if response.status != 200 or not isinstance(result, dict) or result.get("status") != "submitted":
            reason = result.get("error") if isinstance(result, dict) else None
            raise RuntimeError(reason if isinstance(reason, str) else "intelligence_batch_submission_failed")
        with db() as conn:
            conn.execute("UPDATE intelligence_update_batches SET github_url=? WHERE id=?",
                         (result.get("pull_request_url", ""), batch_id))
        release_result = error_reporting.finalize_intelligence_code_update(
            pull_request_number=result["pull_request_number"], commit_sha=result["commit_sha"],
            base_commit=base_commit)
        with db() as conn:
            conn.execute("UPDATE intelligence_update_batches SET status='completed',completed_at=?,github_url=?,error_code='' WHERE id=?",
                         (utcnow(), result.get("pull_request_url", ""), batch_id))
            conn.executemany("UPDATE intelligence_analysis_proposals SET decision='applied',decision_at=?,applied_at=? WHERE id=? AND decision='selected'",
                             [(utcnow(), utcnow(), item) for item in proposal_ids])
            audit(conn, None, "intelligence.update_batch", batch_id, "completed",
                  {"proposal_count": len(proposal_ids), "base_commit": base_commit,
                   "merge_commit": release_result.get("merge_commit"),
                   "official_workflows": release_result.get("official_workflows", [])})
    except Exception as exc:
        reason = str(exc) if re.fullmatch(r"[a-z0-9_]{1,80}", str(exc)) else "intelligence_batch_failed"
        status_text = "conflict" if reason == "github_source_base_changed" else "failed"
        with db() as conn:
            if isinstance(exc, error_reporting.IntelligenceSourceUpdateError) and exc.merged:
                conn.executemany("UPDATE intelligence_analysis_proposals SET decision='applied',decision_at=?,applied_at=? WHERE id=? AND decision='selected'",
                                 [(utcnow(), utcnow(), item) for item in proposal_ids])
            conn.execute("UPDATE intelligence_update_batches SET status=?,completed_at=?,error_code=? WHERE id=?",
                         (status_text, utcnow(), reason, batch_id))
            audit(conn, None, "intelligence.update_batch", batch_id, status_text, {"reason": reason})
        LOG.warning("Intelligence update batch failed reason=%s", reason)


@app.post("/api/v1/intelligence/update-batches", status_code=202)
def intelligence_update_batch_create(
    payload: IntelligenceProposalBatchRequest,
    background_tasks: BackgroundTasks,
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    ids = payload.proposal_ids
    if len(set(ids)) != len(ids) or any(not re.fullmatch(r"[0-9a-f-]{36}", item, re.IGNORECASE) for item in ids):
        raise HTTPException(422, "proposal_ids_invalid")
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    batch_id = str(uuid.uuid4())
    created = utcnow()
    with db() as conn:
        actor = _owner_intelligence_session(conn, session)
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT id,decision,base_commit FROM intelligence_analysis_proposals WHERE id IN (" +
                            ",".join("?" for _ in ids) + ")", ids).fetchall()
        if len(rows) != len(ids) or any(row["decision"] != "selected" for row in rows):
            conn.rollback()
            raise HTTPException(409, "all_proposals_must_be_selected")
        bases = {row["base_commit"] for row in rows}
        if len(bases) != 1 or not re.fullmatch(r"[0-9a-f]{40}", next(iter(bases), "")):
            conn.rollback()
            raise HTTPException(409, "selected_proposals_need_same_github_base")
        base_commit = next(iter(bases))
        used = conn.execute("SELECT 1 FROM intelligence_update_batches WHERE utc_day=? AND (status IN ('queued','running','completed') OR github_url<>'') LIMIT 1",
                            (day,)).fetchone()
        if used:
            conn.rollback()
            raise HTTPException(409, "daily_update_batch_already_used")
        conn.execute("INSERT INTO intelligence_update_batches(id,utc_day,status,proposal_ids_json,base_commit,created_at) VALUES(?,?,'queued',?,?,?)",
                     (batch_id, day, json.dumps(ids), base_commit, created))
        audit(conn, actor["user_id"], "intelligence.update_batch", batch_id, "queued",
              {"proposal_count": len(ids), "base_commit": base_commit})
        conn.commit()
    background_tasks.add_task(_run_intelligence_update_batch, batch_id, ids, base_commit)
    return {"batch_id": batch_id, "status": "queued", "proposal_count": len(ids)}


@app.get("/api/v1/intelligence/update-batches/{batch_id}")
def intelligence_update_batch_read(
    batch_id: str,
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f-]{36}", batch_id, re.IGNORECASE):
        raise HTTPException(422, "batch_id_invalid")
    with db() as conn:
        _owner_intelligence_session(conn, session)
        row = conn.execute("SELECT * FROM intelligence_update_batches WHERE id=?", (batch_id,)).fetchone()
        if not row:
            raise HTTPException(404, "update_batch_not_found")
        audit(conn, session["user_id"], "intelligence.update_batch.read", batch_id, "success")
    return dict(row)


@app.post("/api/v1/intelligence/source-updates")
def intelligence_source_update_submit(
    payload: IntelligenceSourceUpdateRequest,
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    """Publish an isolated, tested, Owner-selected code diff as a GitHub PR."""
    if len({item.path for item in payload.changes}) != len(payload.changes) or len({item.id for item in payload.proposals}) != len(payload.proposals):
        raise HTTPException(422, "source_update_duplicates_invalid")
    if len({item.id for item in payload.proposals}) != len(payload.proposals):
        raise HTTPException(422, "source_update_proposals_invalid")
    with db() as conn:
        batch = conn.execute("SELECT status,base_commit,proposal_ids_json FROM intelligence_update_batches WHERE id=?",
                             (payload.batch_id,)).fetchone()
        if not batch or batch["status"] != "running":
            raise HTTPException(409, "source_update_batch_not_running")
        if batch["base_commit"] != payload.base_commit:
            raise HTTPException(409, "source_update_base_mismatch")
        try:
            expected_ids = set(json.loads(batch["proposal_ids_json"]))
        except (TypeError, json.JSONDecodeError):
            raise HTTPException(500, "source_update_batch_record_invalid")
        if expected_ids != {item.id for item in payload.proposals}:
            raise HTTPException(409, "source_update_proposals_mismatch")
        rows = conn.execute("SELECT id,decision,base_commit FROM intelligence_analysis_proposals WHERE id IN (" +
                            ",".join("?" for _ in expected_ids) + ")", tuple(expected_ids)).fetchall()
        if len(rows) != len(expected_ids) or any(row["decision"] != "selected" or row["base_commit"] != payload.base_commit for row in rows):
            raise HTTPException(409, "source_update_proposal_state_changed")
        audit(conn, None, "intelligence.source_update.submit", identity["service_id"], "started",
              {"batch_id": payload.batch_id, "proposal_count": len(expected_ids),
               "change_count": len(payload.changes), "test_suites": payload.test_suites})
    if set(payload.test_suites) != {"gateway-python", "intelligence", "pwa"}:
        raise HTTPException(422, "source_update_tests_incomplete")
    try:
        result = error_reporting.publish_intelligence_code_update(
            batch_id=payload.batch_id, base_commit=payload.base_commit,
            changes=[item.model_dump() for item in payload.changes],
            proposals=[item.model_dump() for item in payload.proposals])
    except (OSError, ValueError, RuntimeError, TimeoutError, json.JSONDecodeError, HTTPError, URLError) as exc:
        reason = str(exc) if re.fullmatch(r"[a-z0-9_]{1,80}", str(exc)) else "github_source_update_failed"
        with db() as conn:
            audit(conn, None, "intelligence.source_update.submit", identity["service_id"], "failed",
                  {"batch_id": payload.batch_id, "reason": reason})
        raise HTTPException(503, reason) from exc
    with db() as conn:
        audit(conn, None, "intelligence.source_update.submit", identity["service_id"], "success",
              {"batch_id": payload.batch_id, "pull_request_url": result["pull_request_url"],
               "commit_sha": result["commit_sha"]})
    return {"status": "submitted", **result}


@app.post("/api/v1/intelligence/agent-events", status_code=201)
def intelligence_agent_event(
    payload: IntelligenceAgentAuditEvent,
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    """Append a bounded agent permission, workspace edit, or test lifecycle event."""
    if payload.path and (payload.path.startswith("/") or ".." in payload.path.split("/") or "\\" in payload.path):
        raise HTTPException(422, "invalid_workspace_audit_path")
    outcome = {"tool_denied": "denied", "workspace_tests_failed": "failed"}.get(payload.event, "success")
    with db() as conn:
        audit(conn, None, "intelligence.agent.action", identity["service_id"], outcome,
              {"event": payload.event, "tool": payload.tool, "path": payload.path, "label": identity["label"]})
    return {"status": "recorded"}


@app.post("/api/v1/intelligence/workspace-tests")
def intelligence_workspace_tests(
    payload: IntelligenceWorkspaceTestRequest,
    identity: dict[str, str] = Depends(_intelligence_service_identity),
) -> dict[str, Any]:
    """Run a fixed suite from a root-created, isolated source snapshot."""
    window = int(time.time()) // 3600 * 3600
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO intelligence_workspace_test_limits(service_id,window_start,request_count) VALUES(?,?,0)",
                     (identity["service_id"], window))
        accepted = conn.execute("UPDATE intelligence_workspace_test_limits SET request_count=request_count+1 "
                                "WHERE service_id=? AND window_start=? AND request_count<6",
                                (identity["service_id"], window)).rowcount
        if accepted != 1:
            audit(conn, None, "intelligence.agent.action", identity["service_id"], "rate_limited",
                  {"event": "workspace_tests_rate_limited", "suite": payload.suite,
                   "limit_per_hour": 6, "label": identity["label"]})
            raise HTTPException(429, "intelligence_workspace_test_hourly_limit_reached")
        audit(conn, None, "intelligence.agent.action", identity["service_id"], "started",
              {"event": "workspace_tests_started", "suite": payload.suite, "label": identity["label"]})
    try:
        result = update_helper_client.request("intelligence_workspace_tests", suite=payload.suite)
    except Exception as exc:
        with db() as conn:
            audit(conn, None, "intelligence.agent.action", identity["service_id"], "failed",
                  {"event": "workspace_tests_failed", "suite": payload.suite, "error_type": type(exc).__name__,
                   "label": identity["label"]})
        raise HTTPException(503, "isolated_workspace_tests_unavailable") from exc
    passed = result.get("status") == "passed"
    with db() as conn:
        audit(conn, None, "intelligence.agent.action", identity["service_id"],
              "success" if passed else "failed",
              {"event": "workspace_tests_passed" if passed else "workspace_tests_failed",
               "suite": payload.suite, "exit_code": result.get("exit_code"), "label": identity["label"]})
    return result


@app.get("/api/v1/intelligence/provider")
def intelligence_provider_status(
    request: Request,
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    diagnostic_id = request.headers.get("X-SolarMiner-Diagnostic-ID")
    diagnostic_degraded = False
    def mark(stage: str, *, state: str | None = None, error: BaseException | None = None,
             reason: str | None = None, http_status: int | None = None) -> None:
        nonlocal diagnostic_degraded
        if state == "degraded" or error is not None:
            diagnostic_degraded = True
        _provider_diagnostic_update(diagnostic_id, stage=stage, state=state,
                                    error_type=type(error).__name__ if error else None,
                                    error_reason=reason, http_status=http_status)

    with db() as conn:
        mark("owner_session")
        _require_owner(session, conn)
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    mark("openai_configuration")
    try:
        status_result = update_helper_client.request("intelligence_openai_status")
        openai_state = "configured" if status_result.get("configured") is True else "not_configured"
    except Exception as exc:
        openai_state = "status_unavailable"
        openai_error_type = type(exc).__name__
        mark("openai_configuration", state="degraded", error=exc)
    else:
        openai_error_type = None
    local_state: dict[str, Any] = {"runtime": "unavailable", "installed": None,
                                   "loaded": False, "working": False, "model": "qwen3.5:9b-q4_K_M"}
    agent_state = "unavailable"
    # The Gateway runs as `solarminer`, while the Node/OpenClaude tree is
    # intentionally restricted to `solarminer-intelligence` (root-owned,
    # group mode 0750/0640). Do not stat those protected paths from this
    # service: EACCES here means isolation is working, not that installation
    # failed. A successful local agent health response proves Node started and
    # imported its OpenClaude SDK; otherwise keep both states unknown.
    installation: dict[str, bool | None] = {"node": None, "openclaude": None,
                                            "ollama": None, "model": None}
    mark("ollama_binary_detection")
    try:
        installation["ollama"] = _intelligence_ollama_binary_installed()
    except Exception as exc:
        # A failed executable lookup must not prevent independent runtime and
        # agent checks. Preserve unknown separately from a confirmed absence.
        installation["ollama"] = None
        mark("ollama_binary_detection", state="degraded", error=exc,
             reason="ollama_binary_check_failed")
    mark("ollama_runtime")
    ollama_runtime_available = False
    try:
        connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=2)
        try:
            connection.request("GET", "/api/version", headers={"Accept": "application/json"})
            runtime_response = connection.getresponse()
            runtime_payload = json.loads(runtime_response.read(4096).decode("utf-8")) if runtime_response.status == 200 else {}
            ollama_runtime_available = isinstance(runtime_payload, dict) and isinstance(runtime_payload.get("version"), str)
            if runtime_response.status != 200:
                mark("ollama_runtime", state="degraded", reason="ollama_version_http_error",
                     http_status=runtime_response.status)
            elif not ollama_runtime_available:
                mark("ollama_runtime", state="degraded", reason="ollama_version_response_invalid",
                     http_status=runtime_response.status)
        finally:
            connection.close()
        if ollama_runtime_available:
            connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=3)
            try:
                connection.request("GET", "/api/tags", headers={"Accept": "application/json"})
                tags_response = connection.getresponse()
                tags_payload = json.loads(tags_response.read(16000).decode("utf-8")) if tags_response.status == 200 else {}
            finally:
                connection.close()
            models = tags_payload.get("models") if isinstance(tags_payload, dict) else None
            if tags_response.status != 200:
                mark("ollama_runtime", state="degraded", reason="ollama_tags_http_error",
                     http_status=tags_response.status)
            elif not isinstance(models, list):
                # Some Ollama-compatible runtimes return an incomplete or
                # differently shaped payload. Keep status usable and report the
                # schema fault instead of letting any(...) raise TypeError.
                mark("ollama_runtime", state="degraded", error=TypeError("invalid_ollama_tags_schema"),
                     reason="ollama_tags_response_invalid", http_status=tags_response.status)
            else:
                expected_model = local_state["model"]
                installation["model"] = any(
                    isinstance(item, dict) and
                    (item.get("name") == expected_model or item.get("model") == expected_model)
                    for item in models
                )
                local_state["installed"] = installation["model"]
    except (OSError, ValueError, TypeError, TimeoutError, http.client.HTTPException) as exc:
        reason = "ollama_runtime_type_error" if isinstance(exc, TypeError) else "ollama_runtime_request_failed"
        mark("ollama_runtime", state="degraded", error=exc, reason=reason)
    if not ollama_runtime_available:
        mark("openclaude_agent")
    try:
        connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=3)
        try:
            connection.request("GET", "/health", headers={"Accept": "application/json"})
            response = connection.getresponse()
            agent_payload = json.loads(response.read(8000).decode("utf-8")) if response.status == 200 else {}
        finally:
            connection.close()
        if response.status == 200 and isinstance(agent_payload, dict):
            installation["node"] = True
            installation["openclaude"] = True
            candidate = agent_payload.get("ollama")
            if isinstance(candidate, dict):
                local_state = {key: candidate.get(key) for key in ("runtime", "installed", "loaded", "working", "model")}
            agent_state = "available" if agent_payload.get("configured") is True else "starting_or_not_ready"
        elif response.status != 200:
            mark("openclaude_agent", state="degraded", reason="openclaude_health_http_error",
                 http_status=response.status)
    except (OSError, ValueError, TypeError, TimeoutError, http.client.HTTPException) as exc:
        reason = "openclaude_health_type_error" if isinstance(exc, TypeError) else "openclaude_health_request_failed"
        mark("openclaude_agent", state="degraded", error=exc, reason=reason)
    else:
        mark("bootstrap_state")
    with db() as conn:
        audit(conn, session["user_id"], "intelligence.provider.status", "ollama",
              "success", {"runtime": local_state.get("runtime"), "model_installed": local_state.get("installed"),
                          "openai_state": openai_state})
    try:
        bootstrap_state = _read_intelligence_bootstrap_status()
    except OSError:
        bootstrap_state = {"state": "unavailable", "stage": "unknown",
                           "message": "Não foi possível validar o estado da instalação.",
                           "percent": None, "downloaded_bytes": None, "total_bytes": None, "updated_at": None}
        mark("bootstrap_state", state="degraded", error=OSError("bootstrap_status_unreadable"))
    else:
        mark("system_diagnostics")
    try:
        try:
            component_status = intelligence_bootstrap_client.request_system_components_status()
        except Exception as exc:
            LOG.warning("Privileged system component verification unavailable (%s)", type(exc).__name__)
            component_status = {"status": "UNAVAILABLE", "version": None, "protocol": None,
                                "reason": "system_component_verifier_unavailable"}
        diagnostics = system_components.integrated_diagnostics(PACKAGE_VERSION,
                                                               component_status=component_status)
        mark("complete", state="degraded" if diagnostic_degraded or diagnostics.get("status") != "OK"
             else "completed")
    except Exception as exc:
        # Keep provider/runtime state usable if optional OS diagnostics fail.
        diagnostics = {"status": "UNAVAILABLE", "reason": "system_diagnostics_failed",
                       "diagnostic_error_type": type(exc).__name__,
                       "system_components": {"status": "UNKNOWN"}, "units": {}, "paths": {}}
        mark("complete", state="degraded", error=exc)
    trace = _provider_diagnostic_snapshot(diagnostic_id) if diagnostic_id else None
    return {"default_provider": "ollama", "agent": agent_state, "ollama": local_state,
            "bootstrap": bootstrap_state, "installation": installation,
            "system_components": diagnostics.get("system_components", {}),
            "system_diagnostics": {**diagnostics,
                                   "smart_device_engine": dict(_smart_device_engine_status)},
            "diagnostic": trace,
            "openai": {"state": openai_state, "configured": openai_state == "configured",
                       "error_type": openai_error_type, "credential_display": "never_returned"}}


@app.get("/api/v1/intelligence/provider/diagnostics/{request_id}")
def intelligence_provider_request_diagnostic(
    request_id: str,
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    """Return the short-lived, secret-free server trace for one Owner status request."""
    try:
        normalized_id = str(uuid.UUID(request_id))
    except (ValueError, AttributeError) as exc:
        raise HTTPException(422, "intelligence_diagnostic_id_invalid") from exc
    with db() as conn:
        _require_owner(session, conn)
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    trace = _provider_diagnostic_snapshot(normalized_id)
    agent_trace: dict[str, Any]
    agent_credential_status = "unknown"
    try:
        local_token = _read_intelligence_local_token()
        connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=1.5)
        try:
            connection.request("GET", f"/v1/diagnostics/{normalized_id}",
                               headers={"Authorization": f"Bearer {local_token}",
                                        "Accept": "application/json"})
            response = connection.getresponse()
            agent_credential_status = "rejected" if response.status == 401 else "unknown"
            payload = json.loads(response.read(8192).decode("utf-8")) if response.status == 200 else {}
        finally:
            connection.close()
        if (response.status == 200 and isinstance(payload, dict) and payload.get("state") in {
                "running", "in_progress", "failed", "completed", "not_seen"}):
            agent_credential_status = "accepted"
        if not isinstance(payload, dict) or payload.get("state") not in {
                "running", "in_progress", "failed", "completed", "not_seen"}:
            agent_trace = {"state": "unavailable",
                           "reason": "agent_credential_rejected" if agent_credential_status == "rejected" else "invalid_agent_trace",
                           "credential_status": agent_credential_status}
        else:
            stage = payload.get("stage")
            error_type = payload.get("error_type")
            error_code = payload.get("error_code")
            error_message = payload.get("error_message")
            agent_trace = {"state": "in_progress" if payload["state"] == "running" else payload["state"],
                           "stage": stage if isinstance(stage, str) and re.fullmatch(r"[a-z0-9_]{1,48}", stage) else None,
                           "error_type": error_type if isinstance(error_type, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", error_type) else None,
                           "error_code": error_code if isinstance(error_code, str) and re.fullmatch(r"[A-Z0-9_]{1,32}", error_code) else None,
                           "error_message": error_message[:1000] if isinstance(error_message, str) else None,
                           "mcp_tool_calls": min(1000, max(0, int(payload.get("mcp_tool_calls", 0)))) if isinstance(payload.get("mcp_tool_calls", 0), int) else 0,
                           "mcp_tool_results": min(1000, max(0, int(payload.get("mcp_tool_results", 0)))) if isinstance(payload.get("mcp_tool_results", 0), int) else 0,
                           "mcp_tool_failures": min(1000, max(0, int(payload.get("mcp_tool_failures", 0)))) if isinstance(payload.get("mcp_tool_failures", 0), int) else 0,
                           "credential_status": agent_credential_status,
                           "total_elapsed_ms": min(3600000, max(0, int(payload.get("total_elapsed_ms", 0)))) if isinstance(payload.get("total_elapsed_ms", 0), int) else 0,
                           "stage_elapsed_ms": min(3600000, max(0, int(payload.get("stage_elapsed_ms", 0)))) if isinstance(payload.get("stage_elapsed_ms", 0), int) else 0,
                           "steps": []}
            timeout_ms = payload.get("timeout_ms")
            agent_trace["timeout_ms"] = min(3600000, max(0, timeout_ms)) if isinstance(timeout_ms, int) and not isinstance(timeout_ms, bool) else None
            for field in ("sdk_messages", "sdk_assistant_messages", "sdk_assistant_text_blocks",
                          "sdk_assistant_text_chars", "sdk_non_assistant_text_blocks"):
                value = payload.get(field, 0)
                agent_trace[field] = min(1000000, max(0, value)) if isinstance(value, int) and not isinstance(value, bool) else 0
            event_types = payload.get("sdk_event_types")
            allowed_sdk_events = {"assistant", "user", "result", "system", "progress", "tool_progress", "rate_limit_event"}
            agent_trace["sdk_event_types"] = {
                key: min(100000, max(0, value))
                for key, value in event_types.items()
                if key in allowed_sdk_events and isinstance(value, int) and not isinstance(value, bool)
            } if isinstance(event_types, dict) else {}
            endpoint = payload.get("provider_endpoint")
            agent_trace["provider_endpoint"] = endpoint if endpoint in {"/api/chat", "/v1/chat/completions"} else None
            status_value = payload.get("provider_http_status")
            agent_trace["provider_http_status"] = status_value if isinstance(status_value, int) and not isinstance(status_value, bool) and 100 <= status_value <= 599 else None
            request_ms = payload.get("provider_request_ms")
            agent_trace["provider_request_ms"] = min(3600000, max(0, request_ms)) if isinstance(request_ms, int) and not isinstance(request_ms, bool) else None
            for source_field, target_field in (("provider_stream_bytes", "provider_stream_bytes"),
                                                ("provider_stream_chunks", "provider_stream_chunks"),
                                                ("provider_first_byte_ms", "provider_first_byte_ms"),
                                                ("provider_reasoning_chars", "provider_reasoning_chars"),
                                                ("provider_content_chars", "provider_content_chars")):
                value = payload.get(source_field)
                agent_trace[target_field] = min(1000000000, max(0, value)) if isinstance(value, int) and not isinstance(value, bool) else None
            finish_reason = payload.get("provider_finish_reason")
            agent_trace["provider_finish_reason"] = finish_reason if isinstance(finish_reason, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", finish_reason) else None
            agent_trace["provider_done"] = payload.get("provider_done") if isinstance(payload.get("provider_done"), bool) else None
            content_type = payload.get("provider_content_type")
            agent_trace["provider_content_type"] = content_type if content_type in {"application/json", "text/event-stream", "application/x-ndjson"} else None
            provider_status = payload.get("provider_http_status")
            agent_trace["provider_http_status"] = provider_status if isinstance(provider_status, int) \
                and not isinstance(provider_status, bool) and 100 <= provider_status <= 599 else None
            raw_steps = payload.get("steps")
            if isinstance(raw_steps, list):
                agent_trace["steps"] = [
                    {"stage": item["stage"], "duration_ms": min(3600000, max(0, item["duration_ms"]))}
                    for item in raw_steps[-12:]
                    if isinstance(item, dict) and isinstance(item.get("stage"), str)
                    and re.fullmatch(r"[a-z0-9_]{1,48}", item["stage"])
                    and isinstance(item.get("duration_ms"), int) and not isinstance(item.get("duration_ms"), bool)]
            raw_events = payload.get("events")
            allowed_event_fields = {"elapsed_ms", "event", "sdk_type", "sdk_subtype", "provider_endpoint", "http_status",
                                    "latency_ms", "content_type", "text_blocks", "text_chars", "content_block_types",
                                    "tool_uses", "tool_results", "stop_reason", "duration_ms", "duration_api_ms",
                                    "tool_name", "tool_error",
                                    "error_type", "error_code", "stream_bytes", "stream_chunks", "first_byte_ms",
                                    "reasoning_chars", "provider_done", "timeout_ms"}
            if isinstance(raw_events, list):
                safe_events = []
                for item in raw_events[-64:]:
                    if not isinstance(item, dict) or set(item) - allowed_event_fields:
                        continue
                    event_name = item.get("event")
                    elapsed = item.get("elapsed_ms")
                    if not isinstance(event_name, str) or not re.fullmatch(r"[a-z0-9_]{1,48}", event_name):
                        continue
                    if isinstance(elapsed, bool) or not isinstance(elapsed, int) or not 0 <= elapsed <= 3600000:
                        continue
                    safe_item: dict[str, Any] = {"event": event_name, "elapsed_ms": elapsed}
                    for key in allowed_event_fields - {"event", "elapsed_ms"}:
                        value = item.get(key)
                        if key in {"provider_done", "tool_error"} and isinstance(value, bool):
                            safe_item[key] = value
                        elif key in {"provider_done", "tool_error"}:
                            continue
                        elif key == "content_block_types" and isinstance(value, list):
                            safe_item[key] = [block for block in value[:16] if isinstance(block, str) and re.fullmatch(r"[a-z_]{1,32}", block)]
                        elif key in {"sdk_type", "sdk_subtype", "provider_endpoint", "content_type", "stop_reason", "error_type", "error_code", "tool_name"} and isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./;=+-]{1,96}", value):
                            safe_item[key] = value
                        elif key in {"http_status"} and isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
                            safe_item[key] = value
                        elif key not in {"http_status", "content_block_types", "sdk_type", "sdk_subtype", "provider_endpoint", "content_type", "stop_reason", "error_type", "error_code"} and isinstance(value, int) and not isinstance(value, bool):
                            maximum = 1000000000 if key == "stream_bytes" else 1000000 if key == "stream_chunks" else 3600000
                            if 0 <= value <= maximum:
                                safe_item[key] = value
                    safe_events.append(safe_item)
                agent_trace["events"] = safe_events
            else:
                agent_trace["events"] = []
    except (OSError, ValueError, TypeError, TimeoutError, http.client.HTTPException) as exc:
        agent_trace = {"state": "unavailable", "error_type": type(exc).__name__,
                       "credential_status": agent_credential_status}
    if trace is None:
        return {"state": "not_seen", "request_id": normalized_id,
                "reason": "gateway_route_did_not_record_request", "agent_trace": agent_trace}
    trace["agent_trace"] = agent_trace
    return trace


def _intelligence_ollama_binary_installed() -> bool:
    """Check the installed executable independently from the daemon/API health."""
    executable = shutil.which("ollama")
    return bool(executable and Path(executable).is_file() and os.access(executable, os.X_OK))


@app.post("/api/v1/intelligence/bootstrap")
def start_intelligence_bootstrap(
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    """Queue the fixed, prerequisite-checked Intelligence installer for Owner recovery."""
    with db() as conn:
        _require_owner(session, conn)
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    try:
        current = _read_intelligence_bootstrap_status()
    except OSError:
        current = {"state": "unavailable"}
    if current.get("state") == "running":
        with db() as conn:
            audit(conn, session["user_id"], "intelligence.bootstrap.start", "intelligence", "already_running", {})
        return {"status": "already_running", "queued": False}
    try:
        try:
            result = intelligence_bootstrap_client.request_start()
        except (FileNotFoundError, ConnectionRefusedError):
            # PWA releases switch the application tree atomically but do not
            # install new systemd socket units. Older gateways therefore use
            # the already-installed, fixed-action update broker until a Debian
            # package install has provisioned the dedicated socket.
            result = update_helper_client.request("intelligence_bootstrap_start")
    except Exception as exc:
        with db() as conn:
            audit(conn, session["user_id"], "intelligence.bootstrap.start", "intelligence", "failed",
                  {"error_type": type(exc).__name__})
        raise HTTPException(503, "intelligence_bootstrap_unavailable") from exc
    with db() as conn:
        audit(conn, session["user_id"], "intelligence.bootstrap.start", "intelligence", "queued", {})
    return {"status": "queued" if result.get("queued") is True else "accepted", "queued": True}


@app.put("/api/v1/intelligence/provider")
def configure_intelligence_provider(
    payload: IntelligenceProviderConfig,
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    try:
        result = update_helper_client.request("intelligence_openai_set", api_key=payload.api_key,
                                              model=payload.model)
    except Exception as exc:
        with db() as conn:
            audit(conn, session["user_id"], "intelligence.provider.configure", "openai", "failed",
                  {"error_type": type(exc).__name__})
        raise HTTPException(503, "intelligence_provider_configuration_failed") from exc
    with db() as conn:
        audit(conn, session["user_id"], "intelligence.provider.configure", "openai", "success",
              {"model_configured": payload.model is not None})
    return {"provider": "openai", "configured": result.get("configured") is True,
            "model_configured": True, "credential_display": "stored_once_not_returned",
            "service_restart": "requested"}


@app.delete("/api/v1/intelligence/provider")
def revoke_intelligence_provider(
    session: dict[str, Any] = Depends(require_permission("manage_gateway")),
) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    try:
        result = update_helper_client.request("intelligence_openai_clear")
    except Exception as exc:
        with db() as conn:
            audit(conn, session["user_id"], "intelligence.provider.revoke", "openai", "failed",
                  {"error_type": type(exc).__name__})
        raise HTTPException(503, "intelligence_provider_revocation_failed") from exc
    with db() as conn:
        audit(conn, session["user_id"], "intelligence.provider.revoke", "openai", "success", {})
    return {"provider": "openai", "configured": result.get("configured") is True}


def _read_intelligence_local_token() -> str:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(INTELLIGENCE_LOCAL_TOKEN_PATH, flags)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o027:
            raise OSError("local_agent_credential_permissions_invalid")
        raw = os.read(descriptor, 257)
        if len(raw) > 256:
            raise OSError("local_agent_credential_invalid")
        return raw.decode("ascii").strip()
    finally:
        os.close(descriptor)


def _read_intelligence_bootstrap_status() -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(INTELLIGENCE_BOOTSTRAP_STATUS_PATH, flags)
    except FileNotFoundError:
        return {"state": "not_started", "stage": "waiting", "message": "A instalação do Intelligence ainda não começou.",
                "percent": None, "downloaded_bytes": None, "total_bytes": None, "updated_at": None}
    try:
        metadata = os.fstat(descriptor)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o037 or
                metadata.st_size > 8192):
            raise OSError("intelligence_bootstrap_status_permissions_invalid")
        raw = os.read(descriptor, 8193)
        if len(raw) > 8192:
            raise OSError("intelligence_bootstrap_status_too_large")
    finally:
        os.close(descriptor)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise OSError("intelligence_bootstrap_status_invalid") from exc
    if not isinstance(value, dict) or value.get("state") not in {"running", "completed", "failed"}:
        raise OSError("intelligence_bootstrap_status_invalid")
    stage = value.get("stage")
    message = value.get("message")
    if not isinstance(stage, str) or not re.fullmatch(r"[a-z_]{1,48}", stage):
        raise OSError("intelligence_bootstrap_status_invalid")
    if not isinstance(message, str) or len(message) > 180:
        raise OSError("intelligence_bootstrap_status_invalid")
    percent = value.get("percent")
    if percent is not None and (not isinstance(percent, int) or isinstance(percent, bool) or not 0 <= percent <= 100):
        raise OSError("intelligence_bootstrap_status_invalid")
    byte_values = []
    for key in ("downloaded_bytes", "total_bytes"):
        item = value.get(key)
        if item is not None and (not isinstance(item, int) or isinstance(item, bool) or item < 0 or item > 2**53):
            raise OSError("intelligence_bootstrap_status_invalid")
        byte_values.append(item)
    updated_at = value.get("updated_at")
    if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool) or updated_at < 0:
        raise OSError("intelligence_bootstrap_status_invalid")
    checkpoint_fields: dict[str, Any] = {}
    if value.get("schema") == 1:
        completed_stages = value.get("completed_stages")
        if (not isinstance(completed_stages, list) or len(completed_stages) > 64 or
                any(not isinstance(item, str) or not re.fullmatch(r"[a-z_]{1,48}", item)
                    for item in completed_stages)):
            raise OSError("intelligence_bootstrap_status_invalid")
        last_completed = value.get("last_completed_stage")
        resume_from = value.get("resume_from")
        for item in (last_completed, resume_from):
            if item is not None and (not isinstance(item, str) or not re.fullmatch(r"[a-z_]{1,48}", item)):
                raise OSError("intelligence_bootstrap_status_invalid")
        last_failure = value.get("last_failure")
        if last_failure is not None:
            if (not isinstance(last_failure, dict) or
                    not isinstance(last_failure.get("stage"), str) or
                    not re.fullmatch(r"[a-z_]{1,48}", last_failure["stage"]) or
                    not isinstance(last_failure.get("message"), str) or len(last_failure["message"]) > 500 or
                    not isinstance(last_failure.get("at"), (int, float))):
                raise OSError("intelligence_bootstrap_status_invalid")
            last_failure = {"stage": last_failure["stage"], "message": last_failure["message"],
                            "at": last_failure["at"]}
        checkpoint_fields = {"completed_stages": completed_stages,
                             "last_completed_stage": last_completed,
                             "resume_from": resume_from,
                             "last_failure": last_failure}
    # Ollama pulls use a long idle-read deadline and the local model smoke test
    # has a 10-minute inference deadline without progress events. Keep both
    # bounded operations marked running until their actual limits have passed.
    stale_after = 960 if stage == "downloading_model" else 660 if stage == "model_smoke_test" else 180
    if value["state"] == "running" and time.time() - updated_at > stale_after:
        return {"state": "stale", "stage": stage, "message": "A instalação deixou de atualizar o estado.",
                "percent": percent, "downloaded_bytes": byte_values[0], "total_bytes": byte_values[1],
                "updated_at": updated_at, **checkpoint_fields}
    return {"state": value["state"], "stage": stage, "message": message, "percent": percent,
            "downloaded_bytes": byte_values[0], "total_bytes": byte_values[1], "updated_at": updated_at,
            **checkpoint_fields}


@app.post("/api/v1/intelligence/ask")
def intelligence_ask(
    request: Request,
    payload: IntelligenceAskRequest,
    session: dict[str, Any] = Depends(require_permission("read")),
) -> dict[str, Any]:
    """Forward an authenticated Gateway request to the local OpenClaude process."""
    raw_diagnostic_id = request.headers.get("X-SolarMiner-Diagnostic-ID") or request.query_params.get("diagnostic_id")
    try:
        diagnostic_id = str(uuid.UUID(raw_diagnostic_id)) if raw_diagnostic_id else None
    except (ValueError, AttributeError):
        diagnostic_id = None
    _provider_diagnostic_update(diagnostic_id, stage="owner_authenticated", state="running")
    if diagnostic_id:
        if os.environ.get("SOLARMINER_INTELLIGENCE_TRACE_CONTENT") == "1":
            LOG.info("Intelligence trace diagnostic_id=%s stage=gateway_prompt_received prompt_chars=%d prompt_preview=%r",
                     diagnostic_id, len(payload.prompt), _safe_intelligence_content_preview(payload.prompt))
        else:
            LOG.info("Intelligence trace diagnostic_id=%s stage=gateway_prompt_received prompt_chars=%d",
                     diagnostic_id, len(payload.prompt))
    # Persisted per-user hourly limit bounds accidental loops and cloud spend.
    _provider_diagnostic_update(diagnostic_id, stage="rate_limit_check", state="running")
    window_start = int(time.time()) // 3600 * 3600
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO intelligence_request_limits(user_id,window_start,request_count) VALUES(?,?,0)",
                     (session["user_id"], window_start))
        updated = conn.execute("UPDATE intelligence_request_limits SET request_count=request_count+1 "
                               "WHERE user_id=? AND window_start=? AND request_count<30",
                               (session["user_id"], window_start))
        if updated.rowcount != 1:
            audit(conn, session["user_id"], "intelligence.ask", "openclaude", "rate_limited",
                  {"window_seconds": 3600, "limit": 30})
            raise HTTPException(429, "intelligence_hourly_limit_reached")
    try:
        _provider_diagnostic_update(diagnostic_id, stage="agent_credential_read", state="running")
        local_token = _read_intelligence_local_token()
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", local_token):
            raise OSError("local_agent_credential_invalid")
        if payload.provider == "openai":
            with db() as conn:
                _require_owner(session, conn)
                actor = _revalidate_actor(conn, session, "manage_gateway")
                if actor["role"] != "owner":
                    raise HTTPException(403, "owner_required_for_cloud_provider")
        connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=305)
        try:
            _provider_diagnostic_update(diagnostic_id, stage="agent_connect", state="running")
            connection.connect()
            _provider_diagnostic_update(diagnostic_id, stage="agent_connected", state="running")
            connection.request("POST", "/v1/analyze", body=json.dumps({
                "prompt": payload.prompt, "provider": payload.provider,
            }),
                               headers={"Authorization": f"Bearer {local_token}",
                                        "Content-Type": "application/json", "Accept": "application/json",
                                        **({"X-SolarMiner-Diagnostic-ID": diagnostic_id} if diagnostic_id else {})})
            _provider_diagnostic_update(diagnostic_id, stage="agent_request_sent", state="running")
            response = connection.getresponse()
            _provider_diagnostic_update(diagnostic_id, stage="agent_response_headers", state="running",
                                        http_status=response.status)
            response_payload = json.loads(response.read(20000).decode("utf-8"))
            _provider_diagnostic_update(diagnostic_id, stage="agent_response_body", state="running")
        finally:
            connection.close()
    except (OSError, ValueError, TypeError, TimeoutError, http.client.HTTPException) as exc:
        error_type = type(exc).__name__
        reason = "intelligence_agent_type_error" if isinstance(exc, TypeError) else "intelligence_agent_request_failed"
        _provider_diagnostic_update(diagnostic_id,
                                    stage="openclaude_agent", state="failed", error_type=error_type,
                                    error_reason=reason, http_status=503)
        with db() as conn:
            audit(conn, session["user_id"], "intelligence.ask", "openclaude", "failed",
                  {"error_type": error_type, "error_reason": reason,
                   "prompt_characters": len(payload.prompt)})
        LOG.warning("Intelligence ask failed stage=openclaude_agent error_type=%s reason=%s", error_type, reason)
        raise HTTPException(503, reason) from exc
    if response.status != 200 or not isinstance(response_payload, dict) or not isinstance(response_payload.get("answer"), str):
        agent_reason = response_payload.get("error") if isinstance(response_payload, dict) else None
        safe_reasons = {"openai_credential_not_configured", "openai_model_not_configured",
                        "solarminer_service_credential_not_configured", "ollama_runtime_unavailable",
                        "ollama_model_not_installed", "analysis_timeout", "analysis_busy",
                        "analysis_hourly_limit_reached", "request_too_large", "analysis_returned_no_text",
                        "development_workspace_unavailable", "intelligence_permission_denied",
                        "provider_or_agent_request_failed"}
        diagnostic_reason = agent_reason if isinstance(agent_reason, str) and agent_reason in safe_reasons else "provider_or_agent_request_failed"
        agent_error_type = response_payload.get("error_type") if isinstance(response_payload, dict) else None
        if not isinstance(agent_error_type, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", agent_error_type):
            agent_error_type = None
        _provider_diagnostic_update(diagnostic_id,
                                    stage="openclaude_agent", state="failed",
                                    error_type=agent_error_type, error_reason=diagnostic_reason,
                                    http_status=response.status)
        with db() as conn:
            audit(conn, session["user_id"], "intelligence.ask", "openclaude", "failed",
                  {"agent_status": response.status, "prompt_characters": len(payload.prompt),
                   "agent_error_type": agent_error_type, "agent_error_reason": diagnostic_reason})
        reason = diagnostic_reason
        if reason in {"openai_credential_not_configured", "openai_model_not_configured",
                      "solarminer_service_credential_not_configured"}:
            raise HTTPException(503, "intelligence_credentials_not_configured")
        if reason in {"ollama_runtime_unavailable", "ollama_model_not_installed"}:
            raise HTTPException(503, reason)
        if reason == "analysis_timeout":
            raise HTTPException(504, "intelligence_analysis_timeout")
        if reason == "intelligence_permission_denied":
            raise HTTPException(503, "intelligence_permission_denied")
        if reason == "analysis_busy":
            raise HTTPException(429, "intelligence_agent_busy")
        raise HTTPException(503, "intelligence_analysis_failed")
    _provider_diagnostic_update(diagnostic_id,
                                stage="openclaude_agent", state="completed", http_status=200)
    with db() as conn:
        audit(conn, session["user_id"], "intelligence.ask", "openclaude", "success",
              {"provider": payload.provider, "prompt_characters": len(payload.prompt),
               "answer_characters": len(response_payload["answer"])})
    return {"status": "ok", "answer": response_payload["answer"], "agent": "SolarMiner Intelligence",
            "provider": payload.provider, "source": "SolarMiner MCP read-only tools"}


@app.get("/api/v1/energy/categories")
def energy_categories(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    return {"categories": [{"id": key, "label": label, "api_category": key, "profile_path": "/api/v1/energy/equipment"} for key, label in energy_registry.CATEGORIES.items()], "pwa_source_available": True, "integration_state": "API_READY_PWA_V0_5_7_SAME_ORIGIN"}


def _validate_user_automation_capability(rule: dict[str, Any]) -> None:
    caps = _user_automation_capabilities()
    trigger, actions = rule["trigger"], rule["actions"]

    def condition_leaves(node: dict[str, Any]):
        if node.get("type") in {"and", "or"}:
            for child in node.get("conditions", []):
                yield from condition_leaves(child)
        elif node.get("type") == "not":
            yield from condition_leaves(node.get("condition", {}))
        else:
            yield node

    def action_leaves(items: list[dict[str, Any]]):
        for action in items:
            if action.get("type") == "if":
                yield from condition_leaves(action["condition"])
                yield from action_leaves(action["then"])
                yield from action_leaves(action["else"])
            elif action.get("type") in {"repeat", "parallel"}:
                yield from action_leaves(action["actions"])
            elif action.get("type") == "wait":
                yield from condition_leaves(action["condition"])
            else:
                yield action
    for item in rule.get("triggers", [trigger]):
        if item["type"] in {"tuya_state", "shelly_state"} and not any(cap["device_id"] == item["device_id"] and cap["code"] == item["code"] and cap.get("trigger_type", "tuya_state") == item["type"] for cap in caps["triggers"]):
            raise HTTPException(422, "automation_trigger_not_available_locally")
        if item["type"] == "schedule" and item.get("event") in {"sunrise", "sunset"} and not caps.get("solar_schedule_supported"):
            raise HTTPException(422, "automation_solar_schedule_not_available")
        if item["type"] == "weather_state" and not caps.get("weather_supported"):
            raise HTTPException(422, "automation_weather_not_available")
    conditions = [*rule.get("conditions", []), *rule.get("validity", {}).get("conditions", [])]
    for item in (leaf for condition in conditions for leaf in condition_leaves(condition)):
        if item["type"] in {"tuya_state", "shelly_state"} and not any(cap["device_id"] == item["device_id"] and cap["code"] == item["code"] and cap.get("trigger_type", "tuya_state") == item["type"] for cap in caps["triggers"]):
            raise HTTPException(422, "automation_condition_not_available_locally")
        if item["type"] == "weather_state" and not caps.get("weather_supported"):
            raise HTTPException(422, "automation_weather_not_available")
    for action in action_leaves(actions):
        if action.get("type") in {"delay", "notification"}:
            continue
        if action.get("type") == "automation":
            with db() as conn:
                exists = conn.execute("SELECT 1 FROM user_automation_rules WHERE id=?", (action["automation_id"],)).fetchone()
            if not exists:
                raise HTTPException(422, "automation_rule_action_not_found")
            continue
        expected_type = "tuya" if action["target_type"] == "tuya" else "shelly_light" if action["operation"] == "brightness" else "shelly"
        if not any(item["type"] == expected_type and item["device_id"] == action["device_id"]
                   and action["operation"] in item.get("operations", [])
                   and (item.get("code") == action.get("code") if expected_type == "tuya" else
                        item.get("channel") == action.get("channel") and
                        (expected_type != "shelly_light" or item.get("component") == action.get("component")))
                   for item in caps["targets"]):
            raise HTTPException(422, "automation_action_not_available_locally")


@app.get("/api/v1/automations")
def read_user_automations(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    with db() as conn:
        rules = user_automation.list_rules(conn)
        events = user_automation.history(conn, 50)
    return {"rules": rules, "history": events, "capabilities": _user_automation_capabilities(),
            "engine": {"state": "running", "evaluation_interval_seconds": 1, "local_only": True,
                       "measurement_validity_policy": "five_times_device_latency",
                       "per_rule_execution": "single",
                       "max_parallel_sequences": 8,
                       "max_queued_sequences": user_automation.MAX_RULES}}


@app.post("/api/v1/automations")
def create_user_automation(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        rule = user_automation.validate_rule(payload)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _validate_user_automation_capability(rule)
    rule_id, stamp = str(uuid.uuid4()), utcnow()
    with db() as conn:
        _require_owner(session, conn)
        count = conn.execute("SELECT COUNT(*) FROM user_automation_rules").fetchone()[0]
        if count >= user_automation.MAX_RULES:
            raise HTTPException(409, "automation_limit_reached")
        logic = {key: rule[key] for key in ("triggers", "trigger_mode", "conditions", "condition_mode", "validity", "error_policy")}
        conn.execute("INSERT INTO user_automation_rules(id,name,enabled,trigger_json,action_json,runtime_json,created_by,created_at,updated_at,logic_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (rule_id, rule["name"], int(rule["enabled"]), json.dumps(rule["trigger"], ensure_ascii=False),
             json.dumps(rule["actions"], ensure_ascii=False), "{}", session["user_id"], stamp, stamp,
             json.dumps(logic, ensure_ascii=False)))
        audit(conn, session["user_id"], "user_automation.create", rule_id, "success", {"enabled": rule["enabled"]})
        conn.commit()
        created = next(item for item in user_automation.list_rules(conn) if item["id"] == rule_id)
    return {"rule": created}


@app.put("/api/v1/automations/{rule_id}")
def update_user_automation(rule_id: str, payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f-]{36}", rule_id):
        raise HTTPException(404, "automation_not_found")
    try:
        rule = user_automation.validate_rule(payload)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _validate_user_automation_capability(rule)
    with db() as conn:
        _require_owner(session, conn)
        old = conn.execute("SELECT runtime_json FROM user_automation_rules WHERE id=?", (rule_id,)).fetchone()
        if not old:
            raise HTTPException(404, "automation_not_found")
        old_runtime = user_automation._json(old["runtime_json"])
        if rule["enabled"] and isinstance(old_runtime, dict) and old_runtime.get("pending_action") is True:
            raise HTTPException(409, "automation_run_in_progress")
        logic = {key: rule[key] for key in ("triggers", "trigger_mode", "conditions", "condition_mode", "validity", "error_policy")}
        conn.execute("UPDATE user_automation_rules SET name=?,enabled=?,trigger_json=?,action_json=?,runtime_json=?,updated_at=?,logic_json=? WHERE id=?",
            (rule["name"], int(rule["enabled"]), json.dumps(rule["trigger"], ensure_ascii=False),
             json.dumps(rule["actions"], ensure_ascii=False), "{}", utcnow(), json.dumps(logic, ensure_ascii=False), rule_id))
        audit(conn, session["user_id"], "user_automation.update", rule_id, "success", {"enabled": rule["enabled"]})
        conn.commit()
        saved = next(item for item in user_automation.list_rules(conn) if item["id"] == rule_id)
    return {"rule": saved}


@app.delete("/api/v1/automations/{rule_id}")
def delete_user_automation(rule_id: str, session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        cursor = conn.execute("DELETE FROM user_automation_rules WHERE id=?", (rule_id,))
        if not cursor.rowcount:
            raise HTTPException(404, "automation_not_found")
        audit(conn, session["user_id"], "user_automation.delete", rule_id, "success", {})
        conn.commit()
    return {"deleted": True, "id": rule_id}


@app.post("/api/v1/automations/{rule_id}/run")
def run_user_automation(rule_id: str, session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Queue one manual automation run; device actions still use the normal local engine."""
    if not re.fullmatch(r"[0-9a-f-]{36}", rule_id):
        raise HTTPException(404, "automation_not_found")
    with db() as conn:
        _require_owner(session, conn)
        row = conn.execute("SELECT name,enabled,trigger_json,action_json,logic_json,runtime_json FROM user_automation_rules WHERE id=?", (rule_id,)).fetchone()
        if not row:
            raise HTTPException(404, "automation_not_found")
        if not row["enabled"]:
            raise HTTPException(409, "automation_disabled")
        trigger = user_automation._json(row["trigger_json"])
        logic = user_automation._json(row["logic_json"])
        if not isinstance(trigger, dict) or trigger.get("type") != "manual":
            raise HTTPException(409, "automation_not_manual")
        runtime = user_automation._json(row["runtime_json"])
        if not isinstance(runtime, dict):
            runtime = {}
        if runtime.get("pending_action") is True:
            raise HTTPException(409, "automation_run_in_progress")
        actions = user_automation._json(row["action_json"])
        if not isinstance(actions, list) or not actions:
            raise HTTPException(409, "automation_actions_missing")
        conditions = logic.get("conditions") if isinstance(logic, dict) and isinstance(logic.get("conditions"), list) else []
        if conditions and not user_automation.evaluate_group(
                conditions, logic.get("condition_mode", "all"),
                _user_automation_telemetry(), datetime.now().astimezone()):
            raise HTTPException(409, "automation_conditions_not_met")
        validity = logic.get("validity") if isinstance(logic, dict) else None
        if isinstance(validity, dict) and (validity.get("window", "all_day") != "all_day" or validity.get("conditions")):
            if not user_automation.evaluate_validity(
                    validity, _user_automation_telemetry(), datetime.now().astimezone()):
                raise HTTPException(409, "automation_validity_not_met")
        try:
            telemetry = _user_automation_telemetry()
            actions, branch_decisions = user_automation.resolve_action_plan(actions, telemetry, datetime.now().astimezone())
            actions = _resolve_user_automation_toggles(actions, telemetry)
        except RuntimeError as exc:
            raise HTTPException(409, "automation_toggle_state_unavailable") from exc
        except ValueError as exc:
            raise HTTPException(409, "automation_condition_evaluation_failed") from exc
        previous_runtime = row["runtime_json"]
        runtime.update({"pending_action": True, "pending_action_payload": actions,
                        "pending_action_branches": branch_decisions,
                        "pending_action_index": 0, "pending_action_results": [],
                        "attempts": 0, "retry_after": 0, "last_outcome": "queued",
                        "last_reason": "Execução manual colocada na fila", "last_run_at": utcnow()})
        cursor = conn.execute("UPDATE user_automation_rules SET runtime_json=? WHERE id=? AND enabled=1 AND runtime_json=?",
                              (json.dumps(runtime, ensure_ascii=False, separators=(",", ":")), rule_id, previous_runtime))
        if cursor.rowcount != 1:
            raise HTTPException(409, "automation_run_state_changed")
        audit(conn, session["user_id"], "user_automation.run", rule_id, "queued",
              {"action_count": len(actions), "conditional_branches": branch_decisions})
        conn.commit()
    return {"queued": True, "rule_id": rule_id}


@app.post("/api/v1/automations/dry-run")
def dry_run_user_automation(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Evaluate a rule against the latest local state; this endpoint never sends commands."""
    try:
        rule = user_automation.validate_rule({**payload, "enabled": False})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _validate_user_automation_capability(rule)
    with db() as conn:
        _require_owner(session, conn)
    telemetry = _user_automation_telemetry()
    now = datetime.now().astimezone()
    mode = rule.get("trigger_mode", "any")
    triggered, trigger_results = user_automation.evaluate_trigger_group(rule.get("triggers", [rule["trigger"]]), mode, telemetry, now)
    conditions = rule.get("conditions", [])
    conditions_match = user_automation.evaluate_group(conditions, rule.get("condition_mode", "all"), telemetry, now)
    valid = user_automation.evaluate_validity(rule.get("validity", {"window": "all_day", "conditions": []}), telemetry, now)
    return {"matched": triggered and conditions_match and valid,
            "reason": "Iniciador, condições e âmbito de validade compatíveis" if triggered and conditions_match and valid else
                      "As condições adicionais não estão cumpridas" if triggered and not conditions_match else
                      "A condição não cruza com o âmbito de validade" if triggered and conditions_match else
                      next((item[1] for item in trigger_results if not item[0]), "Iniciador não confirmado"),
            "trigger_matched": triggered, "conditions_matched": conditions_match,
            "validity_matched": valid, "command_sent": False}


@app.get("/api/v1/site/profile")
def read_site_profile(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    with db() as conn:
        return site_profile.get_profile(conn)


@app.put("/api/v1/site/profile")
def write_site_profile(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        try:
            result = site_profile.save_profile(conn, payload)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        audit(conn, session["user_id"], "site.profile.configure", "site-profile", "success", {
            "photo_configured": bool(result.get("photo_data_url")),
            "floor_count": len(result["floors"]),
            "room_count": sum(len(floor["rooms"]) for floor in result["floors"]),
        })
        return result


@app.put("/api/v1/site/profile/photo")
def write_site_profile_photo(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        if not isinstance(payload, dict) or set(payload) != {"kind", "floor_id", "room_id", "photo_data_url"}:
            raise HTTPException(422, "invalid_site_photo_request")
        kind, floor_id, room_id = payload["kind"], payload["floor_id"], payload["room_id"]
        if kind not in {"house", "floor", "plan", "room"} or not isinstance(floor_id, str):
            raise HTTPException(422, "invalid_site_photo_target")
        profile = site_profile.get_profile(conn)
        if kind == "house":
            if floor_id or room_id:
                raise HTTPException(422, "invalid_site_photo_target")
            profile["photo_data_url"] = payload["photo_data_url"]
        else:
            floor = next((item for item in profile["floors"] if item["id"] == floor_id), None)
            if floor is None:
                raise HTTPException(404, "site_floor_not_found")
            if kind == "room":
                room = next((item for item in floor["rooms"] if item["id"] == room_id), None)
                if room is None:
                    raise HTTPException(404, "site_room_not_found")
                room["photo_data_url"] = payload["photo_data_url"]
            elif kind == "plan":
                floor["plan_data_url"] = payload["photo_data_url"]
            else:
                floor["photo_data_url"] = payload["photo_data_url"]
        try:
            result = site_profile.save_profile(conn, profile)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        audit(conn, session["user_id"], "site.profile.photo_configure", f"{kind}:{floor_id or 'property'}", "success", {})
        return result


@app.get("/api/v1/energy/engine")
def energy_engine_summary(history_hours: int = 24, history_until: datetime | None = None,
                          session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    if isinstance(history_hours, bool) or not 1 <= history_hours <= 168:
        raise HTTPException(422, "history_hours_must_be_1_to_168")
    if history_until is not None:
        if history_until.tzinfo is None:
            raise HTTPException(422, "history_until_requires_timezone")
        history_until_utc = history_until.astimezone(timezone.utc)
        now_utc = datetime.now(timezone.utc)
        if history_until_utc > now_utc + timedelta(minutes=2) or history_until_utc < now_utc - timedelta(days=90):
            raise HTTPException(422, "history_until_outside_retention_window")
    else:
        history_until_utc = None
    with db() as conn:
        with _energy_sample_lock:
            latest_sample = dict(_latest_deye_sample) if _latest_deye_sample else None
            recent_samples = [dict(item) for item in _recent_deye_samples]
        result = energy_engine.build_summary(conn, history_hours, latest_sample=latest_sample,
                                             history_until=history_until_utc, recent_samples=recent_samples)
        result["sampling_interval_seconds"] = _energy_sample_interval_seconds()
        result["persistence_interval_seconds"] = 60
        result["live_sample_at"] = latest_sample.get("sampled_at") if latest_sample else None
        if latest_sample and result["live_sample_at"]:
            try:
                stamp = datetime.fromisoformat(result["live_sample_at"].replace("Z", "+00:00"))
                result["live_sample_age_seconds"] = max(0, int((datetime.now(timezone.utc) - stamp).total_seconds()))
                result["live_sample_state"] = "LIVE" if result["live_sample_age_seconds"] <= 90 else "STALE"
            except (TypeError, ValueError):
                result["live_sample_age_seconds"] = None
                result["live_sample_state"] = "UNKNOWN"
        else:
            result["live_sample_age_seconds"] = None
            result["live_sample_state"] = "WAITING_FOR_SAMPLE"
        return result


@app.put("/api/v1/energy/engine/config")
def energy_engine_configure(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        try:
            current_integrations = hardware_integrations.load_config()
            configured_tuya = current_integrations.get("tuya", {}).get("devices", [])
            configured_antminer = current_integrations.get("antminer", {})
            proposed_loads = payload.get("loads", energy_engine.get_config(conn).get("loads", []))
            config_payload = dict(payload)
            if "site_location_name" in config_payload:
                config_payload.update(energy_engine.resolve_site_location(config_payload.pop("site_location_name")))
            tuya_by_id = {item.get("device_id"): item for item in configured_tuya if isinstance(item, dict)}
            if not isinstance(proposed_loads, list):
                raise ValueError("invalid_flexible_loads")
            _sync_gateway_device_inventory(conn, current_integrations)
            for load in proposed_loads:
                if not isinstance(load, dict):
                    raise ValueError("invalid_flexible_load")
                if load.get("control_type") in {"tuya_smart", "tuya_breaker"}:
                    device = tuya_by_id.get(load.get("tuya_device_id"))
                    specs = [entry for entry in [*(device or {}).get("functions", []), *(device or {}).get("status_spec", [])] if isinstance(entry, dict)]
                    allowed_codes = {entry.get("code") for entry in specs if str(entry.get("type", "")).lower() in {"bool", "boolean"}}
                    if device and device.get("switch_code"):
                        allowed_codes.add(device["switch_code"])
                    if not device or load.get("tuya_switch_code") not in allowed_codes:
                        raise ValueError("load_tuya_device_or_switch_code_not_configured")
                    measurement_codes = load.get("tuya_measurement_codes", {})
                    schema_codes = {entry.get("code") for entry in specs if isinstance(entry.get("code"), str)}
                    if not isinstance(measurement_codes, dict) or any(code not in schema_codes for code in measurement_codes.values()):
                        raise ValueError("load_tuya_measurement_code_not_configured")
                    mac = _inventory_mac(device.get("local_mac") or device.get("mac") or device.get("mac_address") or "") if device else ""
                    if mac:
                        linked = conn.execute("SELECT device_key FROM gateway_device_inventory WHERE mac=?", (mac,)).fetchall()
                        if len(linked) == 1:
                            load["control_device_key"] = linked[0]["device_key"]
            conn.execute("BEGIN IMMEDIATE")
            antminer_config = current_integrations.get("antminer", {}) if isinstance(current_integrations, dict) else {}
            antminer_host = antminer_config.get("host") if isinstance(antminer_config, dict) else None
            antminer_equipment_id = (f"braiins-antminer-{hashlib.sha256(antminer_host.encode('utf-8')).hexdigest()[:16]}"
                                     if isinstance(antminer_host, str) and antminer_host else None)
            for load in proposed_loads:
                if not isinstance(load, dict) or load.get("kind") != "miner" or load.get("control_type") != "antminer_braiins":
                    continue
                if load.get("device_key"):
                    identity = conn.execute("SELECT mac FROM gateway_device_inventory WHERE device_key=?", (load["device_key"],)).fetchone()
                    if not identity or not identity["mac"]:
                        raise ValueError("miner_mac_identity_not_found")
                if antminer_equipment_id:
                    load.setdefault("equipment_id", antminer_equipment_id)
                if not load.get("device_key"):
                    local_mac = _inventory_mac(antminer_config.get("local_mac") or antminer_config.get("mac") or "")
                    if local_mac:
                        identity = conn.execute("SELECT device_key FROM gateway_device_inventory WHERE mac=?", (local_mac,)).fetchone()
                    else:
                        candidates = conn.execute("SELECT device_key FROM gateway_device_inventory WHERE mac<>'' AND (source_provider='antminer' OR device_type='miner')").fetchall()
                        identity = candidates[0] if len(candidates) == 1 else None
                    if identity:
                        load["device_key"] = identity["device_key"]
            config_payload["loads"] = proposed_loads
            result = energy_engine.save_config(conn, config_payload)
            # Keep the flexible-load settings attached to the canonical miner
            # equipment record, so its display name and characteristics do not
            # diverge between Energy and the miner management page.
            energy_registry.ensure_schema(conn)
            antminer_host = configured_antminer.get("host") if isinstance(configured_antminer, dict) else None
            miner_equipment_id = (f"braiins-antminer-{hashlib.sha256(antminer_host.encode('utf-8')).hexdigest()[:16]}"
                                  if isinstance(antminer_host, str) and antminer_host else None)
            for load in result.get("loads", []):
                if load.get("kind") != "miner" or load.get("control_type") != "antminer_braiins":
                    continue
                equipment_id = load.get("equipment_id") or miner_equipment_id
                if not equipment_id:
                    continue
                equipment = conn.execute("SELECT id,category,config_json FROM energy_equipment WHERE id=?", (equipment_id,)).fetchone()
                if not equipment or equipment["category"] != "mineradoras":
                    continue
                try:
                    equipment_config = json.loads(equipment["config_json"] or "{}")
                except (TypeError, ValueError):
                    equipment_config = {}
                if not isinstance(equipment_config, dict):
                    equipment_config = {}
                equipment_config["load_characteristics"] = {
                    "rated_power_w": load["rated_power_w"],
                    "minimum_power_w": load["minimum_power_w"],
                    "maximum_power_w": load["maximum_power_w"],
                    "priority": load["priority"],
                    "automatic": load["automatic"],
                }
                conn.execute("UPDATE energy_equipment SET name=?,config_json=?,updated_at=? WHERE id=?",
                             (load["name"], json.dumps(equipment_config, separators=(",", ":")), utcnow(), equipment_id))
                # Update the physical identity by its stable inventory key/MAC.
                if load.get("device_key"):
                    identity = conn.execute("SELECT device_key,mac FROM gateway_device_inventory WHERE device_key=?", (load["device_key"],)).fetchone()
                    if identity and identity["mac"]:
                        conn.execute("UPDATE gateway_device_inventory SET name=?,name_source='owner',updated_at=? WHERE device_key=?",
                                     (load["name"], utcnow(), identity["device_key"]))
            audit(conn, session["user_id"], "energy.engine.configure", "energy-engine", "success", {
                "battery_capacity_kwh_configured": result["battery_capacity_kwh"] is not None,
                "minimum_soc_percent": result["minimum_soc_percent"],
                "maximum_soc_percent": result["maximum_soc_percent"],
            })
            conn.commit()
            return result
        except ValueError as exc:
            if conn.in_transaction:
                conn.rollback()
            raise HTTPException(422, str(exc)) from exc


@app.get("/api/v1/energy/engine/config")
def energy_engine_configuration(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    """Return saved Engine settings only to the Owner who can edit them."""
    with db() as conn:
        _require_owner(session, conn)
        return energy_engine.get_config(conn)


@app.get("/api/v1/energy/equipment")
def energy_equipment_list(category: str | None = None, session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    try:
        with db() as conn:
            return {"equipment": energy_registry.list_equipment(conn, category), "categories": energy_registry.CATEGORIES, "trust_classes": sorted(energy_registry.TRUST)}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/v1/energy/equipment", status_code=201)
def energy_equipment_create(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = energy_registry.upsert_equipment(conn, payload)
            audit(conn, session["user_id"], "energy.equipment.create", result["id"], "success", {"category": result["category"], "status": result["status"]})
            return result
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/v1/integrations/hardware")
def hardware_integrations_status(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner": raise HTTPException(403, "owner_required")
    try:
        result = hardware_integrations.public_config()
        engine_snapshot = _smart_engine_snapshot()
        engine_now = time.time()
        result["smart_device_engine"] = engine_snapshot
        with db() as conn:
            feature_rows = conn.execute("SELECT canonical_key,display_name,canonical_type,units_json FROM tuya_canonical_features ORDER BY category,display_name COLLATE NOCASE").fetchall()
        normalized = []
        for feature in feature_rows:
            try:
                units = json.loads(feature["units_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                units = []
            normalized.append({"code": feature["canonical_key"], "label": feature["display_name"],
                               "data_type": feature["canonical_type"], "units": units if isinstance(units, list) else []})
        result.setdefault("tuya", {})["normalized_characteristics"] = normalized
        for product in result.get("tuya", {}).get("product_catalog", {}).values():
            if isinstance(product, dict):
                profile = product.get("dps_profile")
                if not isinstance(profile, dict):
                    profile = {}
                    product["dps_profile"] = profile
                profile["normalized_characteristics"] = normalized
        for device in result.get("tuya", {}).get("devices", []):
            if not isinstance(device, dict):
                continue
            device_id = str(device.get("device_id") or "")
            engine_row = engine_snapshot.get("devices", {}).get(f"tuya:{device_id}", {})
            view = _smart_engine_device_view("tuya", device_id, now=engine_now)
            age = view.get("age_seconds")
            latency_ms = max(1.0, float(view.get("latency_ms") or 500.0))
            engine_online = bool(view.get("lan_online"))
            device["current_status"] = view.get("status", []) if isinstance(view.get("status"), list) else []
            device["measurement_valid"] = bool(view.get("measurement_valid"))
            device["last_status_at"] = engine_row.get("observed_at") if isinstance(engine_row, dict) else None
            device["last_latency_ms"] = engine_row.get("latency_ms") if isinstance(engine_row, dict) else None
            device["last_attempt_latency_ms"] = engine_row.get("last_attempt_latency_ms") if isinstance(engine_row, dict) else None
            device["last_read_attempt_at"] = engine_row.get("last_attempt_at") if isinstance(engine_row, dict) else None
            attempt_epoch = _smart_engine_timestamp_epoch(engine_row.get("last_attempt_at")) if isinstance(engine_row, dict) else None
            device["last_read_attempt_age_seconds"] = max(0.0, engine_now - attempt_epoch) if attempt_epoch is not None else None
            device["last_read_error"] = engine_row.get("last_attempt_error") if isinstance(engine_row, dict) else None
            device["local_control_state"] = "ready" if engine_online else "unavailable"
            device["local_verified"] = engine_online
            device["current_connection_state"] = "local_responded" if engine_online else "offline"
            device["current_status_reason"] = None if engine_online else (engine_row.get("last_attempt_error") if isinstance(engine_row, dict) else "no_device_engine_sample")
            device["cloud_availability"] = view.get("cloud_availability")
            device["device_engine"] = {"online": bool(view.get("online")), "measurement_valid": bool(view.get("measurement_valid")), "latency_ms": latency_ms,
                "last_success_at": engine_row.get("last_success_at") if isinstance(engine_row, dict) else None, "age_seconds": age,
                "offline_after_seconds": 5.0 * latency_ms / 1000.0, "source": "gateway_device_engine"}
            device["last_read_attempt_state"] = (engine_row.get("last_attempt_state") or ("success" if engine_online else "failed")) if isinstance(engine_row, dict) else "waiting_for_device_engine"
        return result
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(500, "integration_config_unavailable") from exc


@app.put("/api/v1/integrations/hardware")
def hardware_integrations_configure(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner": raise HTTPException(403, "owner_required")
        try:
            old = hardware_integrations.load_config()
            updated = hardware_integrations.validate_config(payload, old)
            result = hardware_integrations.save_config(updated)
            audit(conn, session["user_id"], "hardware.integrations.configure", "gateway", "success", {
                "providers": sorted(k for k in ("deye", "deye_cloud", "antminer", "tuya") if k in payload),
                "provider_secrets_returned": False,
            })
            return result
        except ValueError as exc:
            audit(conn, session["user_id"], "hardware.integrations.configure", "gateway", "rejected", {"reason": str(exc)[:120]})
            raise HTTPException(422, str(exc)) from exc
        except (OSError, json.JSONDecodeError) as exc:
            LOG.error("Hardware integration configuration save failed (%s)", type(exc).__name__)
            raise HTTPException(500, "integration_config_save_failed") from exc


def _require_deye_cloud_config() -> dict[str, Any]:
    config = hardware_integrations.load_config().get("deye_cloud", {})
    if not isinstance(config, dict) or not config.get("app_id") or not config.get("app_secret") or not config.get("email") or not config.get("password"):
        raise HTTPException(409, "deye_cloud_not_configured")
    return config


@app.post("/api/v1/integrations/deye-cloud/stations")
def deye_cloud_stations(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    try:
        stations = hardware_integrations.deye_cloud_list_stations(_require_deye_cloud_config())
        with db() as conn:
            audit(conn, session["user_id"], "hardware.deye_cloud.stations", "deye-cloud", "success", {"station_count": len(stations)})
        return {"stations": stations, "secrets_returned": False}
    except HTTPException:
        raise
    except (RuntimeError, ValueError, OSError) as exc:
        reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "deye_cloud_connection_failed"
        raise HTTPException(502, reason) from exc


@app.post("/api/v1/integrations/deye-cloud/history/import")
def deye_cloud_history_import(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    station_id = payload.get("station_id") if isinstance(payload, dict) else None
    if isinstance(station_id, bool) or not str(station_id or "").isdigit() or len(str(station_id)) > 32:
        raise HTTPException(422, "invalid_deye_cloud_station_id")
    job_id = secrets.token_urlsafe(18)
    with _deye_history_jobs_lock:
        for existing_id, existing in _deye_history_jobs.items():
            if existing.get("owner_id") == session["user_id"] and existing.get("status") in {"queued", "running"}:
                return {"job_id": existing_id, "status": existing["status"], "progress": existing["progress"],
                        "phase": existing["phase"], "message": existing["message"]}
        _deye_history_jobs[job_id] = {"owner_id": session["user_id"], "status": "queued", "progress": 0,
                                      "phase": "queued", "message": "Importação na fila…", "updated_at": time.time()}
    threading.Thread(target=_run_deye_cloud_history_import,
                     args=(job_id, session["user_id"], str(station_id)), daemon=True,
                     name="deye-cloud-history-import").start()
    return {"job_id": job_id, "status": "queued", "progress": 0, "phase": "queued", "message": "Importação na fila…"}


def _set_deye_history_job(job_id: str, **updates: Any) -> None:
    with _deye_history_jobs_lock:
        job = _deye_history_jobs.get(job_id)
        if job is not None:
            job.update(updates, updated_at=time.time())


def _run_deye_cloud_history_import(job_id: str, owner_id: str, station_id: str) -> None:
    try:
        _set_deye_history_job(job_id, status="running", phase="connecting", progress=1,
                              message="A autenticar e a ligar à Deye Cloud…")
        rows = hardware_integrations.deye_cloud_history(
            _require_deye_cloud_config(), station_id, days=90,
            progress_callback=lambda value, message: _set_deye_history_job(
                job_id, status="running", phase="downloading", progress=max(1, min(78, value)), message=message))
        total_rows = len(rows)
        _set_deye_history_job(job_id, phase="saving", progress=80,
                              message=f"A gravar {total_rows} amostras no histórico local…", source_rows=total_rows)
        now_text = datetime.now(timezone.utc).isoformat(timespec="seconds")
        hardware_config = hardware_integrations.load_config()
        deye_lan = hardware_config.get("deye", {}) if isinstance(hardware_config.get("deye", {}), dict) else {}
        identity_source = (f"{deye_lan.get('host', '')}|{deye_lan.get('unit_id', 1)}" if deye_lan.get("host")
                           else f"deye-cloud|{station_id}")
        identity = hashlib.sha256(identity_source.encode("utf-8")).hexdigest()[:16]
        inverter_equipment_id = f"deye-inverter-{identity}"
        battery_equipment_id = f"deye-battery-{identity}"
        with db() as conn:
            energy_registry.ensure_schema(conn)
            if not conn.execute("SELECT 1 FROM energy_equipment WHERE id=?", (inverter_equipment_id,)).fetchone():
                energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye Inversor",
                    "manufacturer": "Deye", "model": "Cloud history", "protocol": "Deye Cloud OpenAPI",
                    "connection_state": "CONNECTED", "declared_capabilities": ["pv_power", "load_power"],
                    "implemented_capabilities": ["historical_readings"], "verified_capabilities": [], "config": {}, "limitations": []},
                    equipment_id=inverter_equipment_id)
            if not conn.execute("SELECT 1 FROM energy_equipment WHERE id=?", (battery_equipment_id,)).fetchone():
                energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Deye Bateria",
                    "manufacturer": "Deye", "model": "Cloud history", "protocol": "Deye Cloud OpenAPI",
                    "connection_state": "CONNECTED", "declared_capabilities": ["battery_power", "battery_soc"],
                    "implemented_capabilities": ["historical_readings"], "verified_capabilities": [], "config": {}, "limitations": []},
                    equipment_id=battery_equipment_id)
            inserted = 0
            mapped = {"generationPower": (inverter_equipment_id, "pv_total_power", "W"),
                      "consumptionPower": (inverter_equipment_id, "load_total_power", "W"),
                      "gridPower": (inverter_equipment_id, "grid_power", "W"),
                      "batterySOC": (battery_equipment_id, "battery_soc", "%"),
                      "batteryVoltage": (battery_equipment_id, "battery_voltage", "V"),
                      "chargePower": (battery_equipment_id, "battery_charge_power", "W"),
                      "dischargePower": (battery_equipment_id, "battery_discharge_power", "W")}
            for index, item in enumerate(rows, start=1):
                observed = hardware_integrations._deye_cloud_timestamp(item.get("timeStamp", item.get("dateTime", item.get("timestamp"))))
                if not observed:
                    continue
                values = dict(item)
                charge, discharge = values.get("chargePower"), values.get("dischargePower")
                if isinstance(charge, (int, float)) and not isinstance(charge, bool) and isinstance(discharge, (int, float)) and not isinstance(discharge, bool):
                    values["batteryOutputPower"] = float(discharge) - float(charge)
                mapped["batteryOutputPower"] = (battery_equipment_id, "battery_output_power", "W")
                for source_field, (equipment_id, field, unit) in mapped.items():
                    value = values.get(source_field)
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                        continue
                    cur = conn.execute("INSERT OR IGNORE INTO energy_readings VALUES(?,?,?,?,?,?,?,?,?)",
                        (str(uuid.uuid4()), equipment_id, field, json.dumps(float(value)), unit, observed,
                         "DEYE_CLOUD_HISTORY", "LIVE_UNVERIFIED", json.dumps({"station_id": str(station_id), "origin": "Deye Cloud OpenAPI"})))
                    inserted += cur.rowcount
                if index == total_rows or index % 100 == 0:
                    progress = 80 + round(18 * index / max(1, total_rows))
                    _set_deye_history_job(job_id, phase="saving", progress=progress,
                                          message=f"A gravar amostras: {index} de {total_rows} processadas…",
                                          processed_rows=index, readings_added=inserted)
            audit(conn, owner_id, "hardware.deye_cloud.history_import", "deye-cloud", "success",
                  {"station_id": str(station_id), "source_rows": len(rows), "readings_added": inserted, "days": 90})
            result = {"status": "imported", "station_id": str(station_id), "source_rows": len(rows),
                      "readings_added": inserted, "range_days": 90, "source": "DEYE_CLOUD_HISTORY",
                      "local_history_preserved": True, "secrets_returned": False, "completed_at": now_text}
            _set_deye_history_job(job_id, status="completed", phase="completed", progress=100,
                                  message=f"Importação concluída: {inserted} leituras novas.", result=result)

    except HTTPException as exc:
        _set_deye_history_job(job_id, status="failed", phase="failed", error={"status": exc.status_code,
                              "message": str(exc.detail)})
    except ValueError as exc:
        _set_deye_history_job(job_id, status="failed", phase="failed", error={"status": 422, "message": str(exc)})
    except (RuntimeError, OSError) as exc:
        reason = str(exc) if isinstance(exc, RuntimeError) else "deye_cloud_connection_failed"
        _set_deye_history_job(job_id, status="failed", phase="failed", error={"status": 502, "message": reason})
    except Exception as exc:
        LOG.exception("Deye Cloud history import failed (%s)", type(exc).__name__)
        _set_deye_history_job(job_id, status="failed", phase="failed",
                              error={"status": 500, "message": "deye_cloud_history_import_failed"})


@app.get("/api/v1/integrations/deye-cloud/history/import/{job_id}")
def deye_cloud_history_import_status(job_id: str, session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    with _deye_history_jobs_lock:
        job = _deye_history_jobs.get(job_id)
        if not job or job.get("owner_id") != session["user_id"]:
            raise HTTPException(404, "deye_cloud_history_job_not_found")
        return {key: value for key, value in job.items() if key != "owner_id"}


@app.post("/api/v1/integrations/tuya/sync")
async def tuya_devices_sync(request: Request, session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Run a cancellable sync and stop it if the Owner cancels the request."""
    cancelled = threading.Event()
    work = asyncio.create_task(asyncio.to_thread(_tuya_devices_sync_work, session, cancelled))
    while not work.done():
        if await request.is_disconnected():
            cancelled.set()
        await asyncio.sleep(0.2)
    return await work


def _tuya_devices_sync_work(session: dict[str, Any], cancelled: threading.Event) -> dict[str, Any]:
    """Owner-triggered Tuya inventory sync; local keys remain Gateway-only."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        try:
            config = hardware_integrations.load_config()
            tuya = config.get("tuya", {})
            if not tuya.get("client_id") or not tuya.get("client_secret"):
                raise HTTPException(409, "tuya_not_configured")
            if not tuya.get("uid"):
                raise HTTPException(409, "tuya_uid_required")
            synced = hardware_integrations.synchronize_tuya_devices(tuya, cancelled=cancelled)
            current = {item.get("device_id"): item for item in tuya.get("devices", [])
                       if isinstance(item, dict) and isinstance(item.get("device_id"), str)}
            imported = {item["device_id"]: item for item in synced["devices"]}
            # Keep locally managed items and previously cached disconnected
            # entries. Mark cloud-missing entries rather than silently deleting
            # their private keys or user mappings.
            for device_id, item in current.items():
                if device_id not in imported:
                    if item.get("cloud_source") == "TUYA_PROJECT":
                        imported[device_id] = {**item, "cloud_missing": True}
                    else:
                        imported[device_id] = item
            tuya["devices"] = list(imported.values())
            tuya["product_schemas"] = synced.get("product_schemas", tuya.get("product_schemas", {}))
            tuya["category_schemas"] = synced.get("category_schemas", tuya.get("category_schemas", {}))
            tuya["product_dps_maps"] = synced.get("product_dps_maps", tuya.get("product_dps_maps", {}))
            config["tuya"] = tuya
            hardware_integrations.save_config(config)
            _sync_gateway_device_inventory(conn, config)
            dps_maps_saved = _persist_tuya_product_dps_map(conn, tuya.get("product_schemas"))
            capabilities_saved = _persist_tuya_pid_capabilities(conn, tuya.get("product_schemas"))
            audit(conn, session["user_id"], "hardware.tuya.sync", "gateway", "success", {
                "device_count": synced["device_count"],
                "product_dps_maps": dps_maps_saved,
                "product_capabilities": capabilities_saved,
                "local_keys_available": synced["local_keys_available"],
                "schema_failures": synced["schema_failures"],
                "cloud_pages": synced["pages"],
                "secrets_returned": False,
            })
            conn.commit()
            return {"inventory": hardware_integrations.public_config(config)["tuya"],
                    "device_count": synced["device_count"],
                    "local_keys_available": synced["local_keys_available"],
                    "schema_failures": synced["schema_failures"],
                    "secrets_returned": False}
        except HTTPException:
            raise
        except hardware_integrations.TuyaSyncCancelled:
            audit(conn, session["user_id"], "hardware.tuya.sync", "gateway", "cancelled", {
                "secrets_returned": False,
            })
            conn.commit()
            raise HTTPException(409, "tuya_sync_cancelled") from None
        except (ValueError, RuntimeError) as exc:
            reason = str(exc)[:120]
            audit(conn, session["user_id"], "hardware.tuya.sync", "gateway", "failed", {
                "reason": reason, "secrets_returned": False,
            })
            conn.commit()
            raise HTTPException(502, reason) from exc
        except (OSError, json.JSONDecodeError, sqlite3.Error) as exc:
            conn.rollback()
            LOG.error("Tuya device sync failed (%s)", type(exc).__name__)
            raise HTTPException(503, "tuya_sync_unavailable") from exc


@app.post("/api/v1/integrations/tuya/devices/{gateway_id}/sub-devices/sync")
def tuya_gateway_subdevices_sync(gateway_id: str,
                                 session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Discover Zigbee children of one selected Tuya gateway without writes."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", gateway_id):
        raise HTTPException(422, "tuya_gateway_id_invalid")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        config = hardware_integrations.load_config()
        tuya = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
        try:
            result = hardware_integrations.discover_tuya_subdevices(tuya, gateway_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)[:120]) from exc
        except (RuntimeError, OSError) as exc:
            reason = str(exc)[:120]
            audit(conn, session["user_id"], "hardware.tuya.subdevice_discovery", gateway_id, "failed", {
                "reason": reason, "cloud_requested": True, "commands_sent": False,
                "secrets_returned": False,
            })
            conn.commit()
            raise HTTPException(502, reason) from exc
        current = {item.get("device_id"): item for item in tuya.get("devices", [])
                   if isinstance(item, dict) and isinstance(item.get("device_id"), str)}
        parent = current.get(gateway_id)
        if not parent:
            raise HTTPException(404, "tuya_gateway_not_configured")
        parent["is_gateway"] = True
        for child in result["devices"]:
            current[child["device_id"]] = child
        tuya["devices"] = list(current.values())
        tuya["product_schemas"] = result.get("product_schemas", tuya.get("product_schemas", {}))
        config["tuya"] = tuya
        hardware_integrations.save_config(config)
        _sync_gateway_device_inventory(conn, config)
        _persist_tuya_product_dps_map(conn, tuya.get("product_schemas"))
        _persist_tuya_pid_capabilities(conn, tuya.get("product_schemas"))
        audit(conn, session["user_id"], "hardware.tuya.subdevice_discovery", gateway_id, "success", {
            "device_count": result["device_count"],
            "cloud_subdevice_count": result["cloud_subdevice_count"],
            "node_ids_missing": result["node_ids_missing"],
            "schema_failures": result["schema_failures"],
            "cloud_requested": True, "commands_sent": False,
            "secrets_returned": False,
        })
        conn.commit()
        return {**result,
                "inventory": hardware_integrations.public_config(config)["tuya"]["devices"],
                "cloud_requested": True, "commands_sent": False, "secrets_returned": False}


def _deye_energy_identity(conn: sqlite3.Connection, deye: dict[str, Any]) -> tuple[str, str | None]:
    """Prefer the inventoried network MAC over an IP that may change.

    The gateway inventory can have more than one inverter. Use a MAC only when
    the snapshot carries it or exactly one applicable Deye/inverter MAC can be
    resolved; otherwise retain the host-based identity rather than merging
    potentially different physical equipment.
    """
    unit_id = deye.get("unit_id", 1)
    mac = _inventory_mac(deye.get("inventory_mac") or deye.get("local_mac") or deye.get("mac") or "")
    if not mac:
        host = str(deye.get("host") or "")
        try:
            rows = conn.execute("""SELECT mac,last_ip FROM gateway_device_inventory
                WHERE mac<>'' AND (device_type='inverter' OR source_provider='deye')""").fetchall()
        except sqlite3.Error:
            rows = []
        matching = {_inventory_mac(row["mac"]) for row in rows
                    if _inventory_mac(row["mac"]) and str(row["last_ip"] or "") == host}
        if len(matching) == 1:
            mac = next(iter(matching))
        else:
            unique = {_inventory_mac(row["mac"]) for row in rows if _inventory_mac(row["mac"])}
            if len(unique) == 1:
                mac = next(iter(unique))
    if mac:
        identity_source = f"deye-mac|{mac}|{unit_id}"
        return hashlib.sha256(identity_source.encode("utf-8")).hexdigest()[:16], mac
    identity_source = f"{deye.get('host', '')}|{unit_id}"
    return hashlib.sha256(identity_source.encode("utf-8")).hexdigest()[:16], None


def _merge_legacy_deye_energy_history(conn: sqlite3.Connection, *, category: str,
                                      equipment_id: str, model: str | None,
                                      unit_id: Any, identity_mac: str | None) -> int:
    """Reattach old IP-keyed Deye samples only when the installation is unambiguous.

    Older releases keyed the equipment row by IP and did not retain that IP in
    its metadata. Require a unique inventoried inverter MAC plus exact model
    and Modbus unit matches before moving samples; keep the old equipment row
    as an archived reference for any associated evidence.
    """
    if not identity_mac or not model:
        return 0
    try:
        inventory_macs = {_inventory_mac(row[0]) for row in conn.execute(
            "SELECT DISTINCT mac FROM gateway_device_inventory WHERE mac<>'' AND (device_type='inverter' OR source_provider='deye')")
            if _inventory_mac(row[0])}
    except sqlite3.Error:
        return 0
    if inventory_macs != {identity_mac}:
        return 0
    canonical_model = str(model).strip().casefold()
    try:
        canonical_unit = int(unit_id)
    except (TypeError, ValueError):
        return 0
    prefix = "deye-inverter-" if category == "inversores" else "deye-battery-"
    candidates = conn.execute("""SELECT id,model,config_json FROM energy_equipment
        WHERE category=? AND protocol='Modbus TCP FC03' AND id LIKE ? AND id<>?""",
                              (category, prefix + "%", equipment_id)).fetchall()
    moved = 0
    for row in candidates:
        if str(row["model"] or "").strip().casefold() != canonical_model:
            continue
        try:
            legacy_config = json.loads(row["config_json"] or "{}")
            legacy_unit = int(legacy_config.get("unit_id", 1))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        legacy_mac = _inventory_mac(legacy_config.get("identity_mac") or "")
        if legacy_unit != canonical_unit or (legacy_mac and legacy_mac != identity_mac):
            continue
        old_id = row["id"]
        conn.execute("""DELETE FROM energy_readings AS old WHERE old.equipment_id=? AND EXISTS(
            SELECT 1 FROM energy_readings AS current WHERE current.equipment_id=?
              AND current.field=old.field AND current.observed_at=old.observed_at
              AND current.source=old.source)""", (old_id, equipment_id))
        cursor = conn.execute("UPDATE energy_readings SET equipment_id=? WHERE equipment_id=?",
                              (equipment_id, old_id))
        moved += max(0, cursor.rowcount)
        archived_config = {**legacy_config, "identity_mac": identity_mac,
                           "historical_identity_merged_into": equipment_id}
        archived_name = "Inversor Deye · identidade antiga" if category == "inversores" else "Bateria Deye · identidade antiga"
        conn.execute("""UPDATE energy_equipment SET name=?,protocol=?,connection_state='UNKNOWN',
            config_json=?,status='ARCHIVED',updated_at=? WHERE id=?""",
            (archived_name, "Modbus TCP FC03 (histórico associado)",
             json.dumps(archived_config, sort_keys=True, separators=(",", ":")), utcnow(), old_id))
    return moved


def _persist_deye_telemetry(conn: sqlite3.Connection, deye: dict[str, Any] | None) -> int:
    """Store a successful Deye FC03 snapshot in the canonical energy registry."""
    if not isinstance(deye, dict) or deye.get("connection_state") != "mapped_registers_response":
        return 0
    metrics = deye.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        return 0
    identity, identity_mac = _deye_energy_identity(conn, deye)
    equipment_by_category = {
        "inversores": (f"deye-inverter-{identity}", "Inversor Deye"),
        "baterias": (f"deye-battery-{identity}", "Bateria Deye"),
    }
    observed_at = datetime.now(timezone.utc)
    latest = conn.execute(
        "SELECT MAX(observed_at) FROM energy_readings WHERE equipment_id=? AND source=?",
        (equipment_by_category["inversores"][0], "DEYE_MODBUS_FC03_CANDIDATE_MAP"),
    ).fetchone()[0]
    if latest:
        try:
            latest_at = datetime.fromisoformat(str(latest).replace("Z", "+00:00"))
            if observed_at <= latest_at:
                observed_at = latest_at + timedelta(microseconds=1)
        except ValueError:
            pass
    observed_at = observed_at.isoformat(timespec="microseconds")
    register_map = deye.get("register_map", {})
    persisted = 0
    for category, (equipment_id, name) in equipment_by_category.items():
        category_metrics = [item for item in metrics if isinstance(item, dict) and item.get("category") == category
                            and isinstance(item.get("field"), str) and isinstance(item.get("value"), (int, float))
                            and not isinstance(item.get("value"), bool)]
        if not category_metrics:
            continue
        energy_registry.upsert_equipment(conn, {
            "category": category, "name": name, "manufacturer": "Deye",
            "model": deye.get("model"), "protocol": "Modbus TCP FC03",
            "connection_state": "CONNECTED",
            "declared_capabilities": ["read-only telemetry"],
            "implemented_capabilities": ["FC03 register-map telemetry"],
            "verified_capabilities": [],
            "limitations": ["Candidate register map; exact device firmware and meter/CT semantics are not manufacturer-validated."],
            "config": {"unit_id": deye.get("unit_id", 1), "trust": "LIVE_UNVERIFIED",
                       "identity_mac": identity_mac, "last_communicated_ip": deye.get("host")},
        }, equipment_id=equipment_id)
        if category in {"inversores", "baterias"}:
            _merge_legacy_deye_energy_history(conn, category=category, equipment_id=equipment_id,
                model=deye.get("model"), unit_id=deye.get("unit_id", 1), identity_mac=identity_mac)
        for item in category_metrics:
            energy_registry.add_reading(conn, equipment_id, {
                "field": item["field"], "value": item["value"], "unit": item.get("unit"),
                "observed_at": observed_at, "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP",
                "trust": "LIVE_UNVERIFIED",
                "evidence": {"register": item.get("register"), "registers": item.get("registers"),
                             "raw_value": item.get("raw_value"),
                             "label": item.get("label"), "derived": item.get("derived", False),
                             "register_map_source": register_map.get("source"),
                             "register_map_supplement": register_map.get("supplement"),
                             "register_map_sha256": register_map.get("sha256"),
                             "protocol_reference": register_map.get("protocol_reference")},
            })
            persisted += 1
    # Keep detected battery inputs as first-class records in the same energy
    # database. A configured inverter input is not enough to create a bank:
    # integrations.read_deye only reports a channel after its voltage is in
    # the supported low-voltage range.
    detected = {int(item["channel"]): item for item in deye.get("battery_banks_detected", [])
                if isinstance(item, dict) and item.get("channel") in (1, 2)}
    for channel in (1, 2):
        equipment_id = f"deye-battery-{identity}-bank-{channel}"
        if channel not in detected:
            conn.execute("UPDATE energy_equipment SET connection_state='DISCONNECTED',updated_at=? WHERE id=?",
                         (observed_at, equipment_id))
            continue
        prefix = f"battery_{channel}_"
        channel_metrics = [item for item in metrics if isinstance(item, dict)
                           and isinstance(item.get("field"), str)
                           and item["field"].startswith(prefix)
                           and isinstance(item.get("value"), (int, float))
                           and not isinstance(item.get("value"), bool)]
        energy_registry.upsert_equipment(conn, {
            "category": "baterias", "name": f"Banco {channel} · Deye",
            "manufacturer": "Deye", "model": deye.get("model"),
            "protocol": "Modbus TCP FC03 · entrada de bateria",
            "connection_state": "CONNECTED", "status": "CONFIGURED",
            "declared_capabilities": ["battery input telemetry"],
            "implemented_capabilities": ["SOC, voltage, current, power and temperature when reported"],
            "verified_capabilities": [],
            "limitations": ["Tipo e capacidade individual não são reportados com segurança pelo mapa atual."],
            "config": {"deye_battery_channel": channel, "deye_identity": identity,
                       "online_detection": detected[channel], "trust": "LIVE_UNVERIFIED"},
        }, equipment_id=equipment_id)
        conn.execute("UPDATE energy_equipment SET connection_state='CONNECTED',updated_at=? WHERE id=?",
                     (observed_at, equipment_id))
        for item in channel_metrics:
            energy_registry.add_reading(conn, equipment_id, {
                "field": item["field"], "value": item["value"], "unit": item.get("unit"),
                "observed_at": observed_at, "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP",
                "trust": "LIVE_UNVERIFIED",
                "evidence": {"register": item.get("register"), "raw_value": item.get("raw_value"),
                             "label": item.get("label"), "derived": item.get("derived", False),
                             "detection": detected[channel], "register_map_source": register_map.get("source"),
                             "protocol_reference": register_map.get("protocol_reference")},
            })
            persisted += 1
    return persisted


def _persist_antminer_telemetry(conn: sqlite3.Connection, miner: dict[str, Any] | None) -> int:
    """Store only documented, read-only Braiins/CGMiner measurements."""
    host = miner.get("host") if isinstance(miner, dict) else None
    if not isinstance(host, str) or not host:
        return 0
    equipment_id = f"braiins-antminer-{hashlib.sha256(host.encode('utf-8')).hexdigest()[:16]}"
    if miner.get("connection_state") != "api_responded":
        conn.execute("UPDATE energy_equipment SET connection_state='DISCONNECTED',updated_at=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(timespec="microseconds"), equipment_id))
        return 0
    data = miner.get("data") if isinstance(miner.get("data"), dict) else {}
    summary_rows = (data.get("summary") or {}).get("SUMMARY", []) if isinstance(data.get("summary"), dict) else []
    tuner_rows = (data.get("tunerstatus") or {}).get("TUNERSTATUS", []) if isinstance(data.get("tunerstatus"), dict) else []
    summary = summary_rows[0] if isinstance(summary_rows, list) and summary_rows and isinstance(summary_rows[0], dict) else {}
    tuner = tuner_rows[0] if isinstance(tuner_rows, list) and tuner_rows and isinstance(tuner_rows[0], dict) else {}
    metrics: list[tuple[str, Any, str | None, str]] = []

    def numeric(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return None
        return float(value)

    power = numeric(tuner.get("ApproximateMinerPowerConsumption"))
    if power is not None and power >= 0:
        metrics.append(("miner_power_w", round(power, 1), "W", "TUNERSTATUS.ApproximateMinerPowerConsumption"))
    limit = numeric(tuner.get("PowerLimit"))
    if limit is not None and limit >= 0:
        metrics.append(("miner_power_limit_w", round(limit, 1), "W", "TUNERSTATUS.PowerLimit"))
    for suffix, keys in (("avg", ("GHS av", "MHS av")), ("5s", ("GHS 5s", "MHS 5s"))):
        gh_value = numeric(summary.get(keys[0]))
        source_field = keys[0]
        if gh_value is None:
            mh_value = numeric(summary.get(keys[1]))
            gh_value = mh_value / 1000 if mh_value is not None else None
            source_field = keys[1]
        if gh_value is not None and gh_value >= 0:
            metrics.append((f"miner_hashrate_{suffix}_ghs", round(gh_value, 3), "GH/s", f"SUMMARY.{source_field}"))

    observed_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    try:
        timestamp = miner.get("observed_at")
        if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool) and math.isfinite(float(timestamp)):
            observed_at = datetime.fromtimestamp(float(timestamp), timezone.utc).isoformat(timespec="microseconds")
    except (OverflowError, OSError, ValueError):
        pass
    # A user-assigned equipment name is canonical; periodic telemetry must not
    # replace it with the connector's model label.
    saved_identity = conn.execute("SELECT name,config_json FROM energy_equipment WHERE id=? AND category='mineradoras'",
                                  (equipment_id,)).fetchone()
    owner_identity = conn.execute("SELECT name FROM gateway_device_inventory WHERE mac<>'' AND source_provider='antminer' AND name_source='owner' ORDER BY updated_at DESC LIMIT 1").fetchone()
    display_name = (owner_identity["name"] if owner_identity else
                    saved_identity["name"] if saved_identity else "Antminer S19K Pro")
    try:
        equipment_config = json.loads(saved_identity["config_json"] or "{}") if saved_identity else {}
    except (TypeError, ValueError):
        equipment_config = {}
    if not isinstance(equipment_config, dict):
        equipment_config = {}
    equipment_config.update({"host": host, "port": miner.get("port", 4028), "trust": "LIVE_UNVERIFIED"})
    energy_registry.upsert_equipment(conn, {
        "category": "mineradoras", "name": display_name, "manufacturer": "Bitmain",
        "model": "S19K Pro", "protocol": "Braiins OS · telemetria CGMiner + controlo REST",
        "connection_state": "CONNECTED", "status": "CONFIGURED",
        "declared_capabilities": ["mining telemetry", "mining control via Braiins OS REST"],
        "implemented_capabilities": ["CGMiner summary/stats/devs telemetry", "Braiins REST start/pause/stop/power target", "Braiins tuner status when available"],
        "verified_capabilities": [], "limitations": ["Model identity is configured, not verified by the API response."],
        "config": equipment_config,
    }, equipment_id=equipment_id)
    for field, value, unit, api_field in metrics:
        energy_registry.add_reading(conn, equipment_id, {
            "field": field, "value": value, "unit": unit, "observed_at": observed_at,
            "source": "BRAIINS_CGMINER_READ_ONLY", "trust": "LIVE_UNVERIFIED",
            "evidence": {"api_field": api_field, "control_commands_sent": False},
        })
    return len(metrics)


def _mark_antminer_disconnected(conn: sqlite3.Connection, config: dict[str, Any]) -> None:
    """Do not leave a stale successful miner read labelled as currently connected."""
    host = config.get("host") if isinstance(config, dict) else None
    if isinstance(host, str) and host:
        equipment_id = f"braiins-antminer-{hashlib.sha256(host.encode('utf-8')).hexdigest()[:16]}"
        conn.execute("UPDATE energy_equipment SET connection_state='DISCONNECTED',updated_at=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(timespec="microseconds"), equipment_id))


def _persist_antminer_braiins_tuner(conn: sqlite3.Connection, config: dict[str, Any],
                                    result: dict[str, Any] | None) -> int:
    """Feed authenticated Braiins tuner readings into the same live equipment card."""
    if (not isinstance(result, dict) or result.get("operation") != "tuner"
            or result.get("state") not in {"read", "read_data"}):
        return 0
    host = config.get("host") if isinstance(config, dict) else None
    data = result.get("data")
    if not isinstance(host, str) or not host or not isinstance(data, dict):
        return 0
    mode = data.get("mode_state", data.get("modeState", {}))
    if not isinstance(mode, dict):
        mode = {}
    power_state = (mode.get("powertargetmodestate") or mode.get("power_target_mode_state")
                   or mode.get("powerTargetModeState") or {})
    if not isinstance(power_state, dict):
        power_state = {}
    profile = power_state.get("profile") or {}
    if not isinstance(profile, dict):
        profile = {}
    current = power_state.get("current_target", power_state.get("currentTarget")) or {}
    if not isinstance(current, dict):
        current = {}
    measured = profile.get("measured_hashrate", profile.get("measuredHashrate")) or {}
    estimated = profile.get("estimated_power_consumption", profile.get("estimatedPowerConsumption")) or {}
    profile_target = profile.get("target", profile.get("power_target")) or {}
    if not isinstance(measured, dict):
        measured = {}
    if not isinstance(estimated, dict):
        estimated = {}
    if not isinstance(profile_target, dict):
        profile_target = {}

    metrics: list[tuple[str, float, str, str]] = []

    def add_metric(field: str, value: Any, unit: str, api_field: str) -> None:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) and value >= 0:
            metrics.append((field, round(float(value), 3), unit, api_field))

    add_metric("miner_hashrate_avg_ghs", measured.get("gigahash_per_second", measured.get("gigahashPerSecond")),
               "GH/s", "tuner_state.profile.measured_hashrate.gigahash_per_second")
    add_metric("miner_power_w", estimated.get("watt"), "W",
               "tuner_state.profile.estimated_power_consumption.watt")
    add_metric("miner_power_limit_w", current.get("watt"), "W",
               "tuner_state.current_target.watt")
    add_metric("miner_power_profile_w", profile_target.get("watt"), "W",
               "tuner_state.profile.target.watt")
    if not metrics:
        return 0

    identity = hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]
    equipment_id = f"braiins-antminer-{identity}"
    observed_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    energy_registry.upsert_equipment(conn, {
        "category": "mineradoras", "name": "Antminer S19K Pro", "manufacturer": "Bitmain",
        "model": "S19K Pro", "protocol": "Braiins OS REST · tuner",
        "connection_state": "CONNECTED", "status": "CONFIGURED",
        "declared_capabilities": ["Braiins tuner telemetry", "mining control via Braiins OS REST"],
        "implemented_capabilities": ["Braiins REST tuner state", "CGMiner summary/stats/devs telemetry"],
        "verified_capabilities": [], "limitations": ["Model identity is configured, not verified by the API response."],
        "config": {"host": host, "trust": "LIVE_UNVERIFIED"},
    }, equipment_id=equipment_id)
    for field, value, unit, api_field in metrics:
        energy_registry.add_reading(conn, equipment_id, {
            "field": field, "value": value, "unit": unit, "observed_at": observed_at,
            "source": "BRAIINS_REST_TUNER", "trust": "LIVE_UNVERIFIED",
            "evidence": {"api_field": api_field, "control_commands_sent": False},
        })
    return len(metrics)


@app.post("/api/v1/integrations/hardware/read")
def hardware_integrations_read(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner": raise HTTPException(403, "owner_required")
        try:
            integration_config = hardware_integrations.load_config()
            # Tuya and Shelly are exclusively polled by the continuously running
            # per-device engine. This request remains responsive and only reads
            # its persisted snapshot; Deye/Antminer retain their own collectors.
            collection_config = {**integration_config,
                "tuya": {**(integration_config.get("tuya") or {}), "devices": []},
                "shelly": {**(integration_config.get("shelly") or {}), "devices": []}}
            result = hardware_integrations.collect(collection_config)
            engine_now = time.time()
            tuya_rows = []
            for device in integration_config.get("tuya", {}).get("devices", []):
                if not isinstance(device, dict) or not device.get("device_id"):
                    continue
                view = _smart_engine_device_view("tuya", str(device["device_id"]), now=engine_now)
                age = view.get("age_seconds")
                latency_ms = max(1.0, float(view.get("latency_ms") or 500.0))
                lan_online = bool(view.get("lan_online"))
                cloud = view.get("cloud_availability")
                cloud_fresh = view.get("availability_source") == "TUYA_CLOUD"
                current_status = view.get("status", [])
                configured_host = device.get("local_ip") or device.get("ip")
                private_host = _is_private_lan_target(configured_host)
                tuya_rows.append({**device, "manufacturer": "Tuya", "current_status": current_status,
                    "measurement_valid": bool(view.get("measurement_valid")),
                    "last_status_at": view.get("observed_at"), "last_latency_ms": view.get("latency_ms"),
                    "last_read_attempt_at": view.get("last_attempt_at"),
                    "last_read_error": view.get("last_attempt_error"),
                    "last_read_attempt_state": view.get("last_attempt_state") or ("success" if lan_online else "failed"),
                    "current_status_reason": None if lan_online else (view.get("last_attempt_error") or
                        ("private_lan_target_required" if not private_host else "no_lan_response")),
                    "current_connection_state": "local_responded" if lan_online else "offline" if cloud_fresh and cloud.get("online") is False else "unavailable",
                    "local_control_state": "ready" if lan_online else "unavailable",
                    "cloud_availability": cloud,
                    "device_engine": {"online": view.get("online"), "lan_online": lan_online,
                        "measurement_valid": bool(view.get("measurement_valid")),
                        "availability_source": view.get("availability_source"),
                        "latency_ms": view.get("latency_ms"), "last_success_at": view.get("last_success_at"),
                        "age_seconds": age, "offline_after_seconds": view.get("offline_after_seconds")}})
            shelly_rows = []
            for device in conn.execute("SELECT device_id,name,room,host,mac,model,generation,protocol,firmware,device_type FROM shelly_devices WHERE enabled=1"):
                device = dict(device)
                view = _smart_engine_device_view("shelly", str(device["device_id"]), now=engine_now)
                age = view.get("age_seconds")
                lan_online = bool(view.get("lan_online"))
                cached_status = view.get("status") if isinstance(view.get("status"), dict) else {}
                shelly_rows.append({**cached_status, **device, "manufacturer": "Shelly",
                    "connection_state": "connected" if lan_online else "failed",
                    "measurement_valid": bool(view.get("measurement_valid")),
                    "reason": None if lan_online else view.get("last_attempt_error") or "device_engine_waiting_for_lan",
                    "observed_at": view.get("observed_at"), "latency_ms": view.get("latency_ms"),
                    "age_seconds": age, "device_engine": {"online": view.get("online"),
                    "lan_online": lan_online, "measurement_valid": bool(view.get("measurement_valid")),
                    "latency_ms": view.get("latency_ms"), "last_success_at": view.get("last_success_at"),
                    "age_seconds": age, "offline_after_seconds": view.get("offline_after_seconds")}})
            result["tuya"] = tuya_rows
            result["shelly"] = shelly_rows
            result["configuration"]["tuya"] = "configured" if tuya_rows else "not_configured"
            result["configuration"]["shelly"] = "configured" if shelly_rows else "not_configured"
            result["device_engine"] = {"name": "gateway_smart_device_engine", "continuous": True,
                "providers": ["tuya", "shelly"], "device_count": len(tuya_rows) + len(shelly_rows),
                "device_io_started_by_request": False}
            conn.execute("BEGIN")
            result["energy_readings_persisted"] = _persist_deye_telemetry(conn, result.get("deye"))
            result["antminer_energy_readings_persisted"] = _persist_antminer_telemetry(conn, result.get("antminer"))
            if result.get("antminer") is None:
                _mark_antminer_disconnected(conn, hardware_integrations.load_config().get("antminer", {}))
            for item in result.get("errors", []):
                LOG.error("Hardware integration failure provider=%s reason=%s",
                          item.get("provider", "unknown"), item.get("reason", "unknown"))
            audit(conn, session["user_id"], "hardware.integrations.read", "gateway", "partial" if result["errors"] else "success", {
                "deye_connected": result["deye"] is not None,
                "antminer_connected": result["antminer"] is not None,
                "tuya_device_count": len(result["tuya"]),
                "deye_energy_readings_persisted": result["energy_readings_persisted"],
                "errors": [{"provider": e["provider"], "reason": e["reason"]} for e in result["errors"]],
                "control_commands_sent": False,
            })
            conn.commit()
            return result
        except (OSError, ValueError, json.JSONDecodeError, sqlite3.Error) as exc:
            conn.rollback()
            LOG.error("Hardware integration read failed (%s)", type(exc).__name__)
            raise HTTPException(503, "integration_read_unavailable") from exc


@app.get("/api/v1/integrations/smart-devices/snapshot")
def smart_device_engine_snapshot(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    snapshot = _smart_engine_snapshot()
    now = time.time()
    devices = []
    for key, raw in snapshot.get("devices", {}).items():
        if not isinstance(raw, dict):
            continue
        provider, separator, device_id = key.partition(":")
        if not separator:
            continue
        item = _smart_engine_device_view(provider, device_id, now=now)
        item["engine_key"] = key
        devices.append(item)
    return {"engine": "gateway_smart_device_engine", "managed_providers": ["tuya", "shelly"],
            "devices": devices, "device_count": len(devices), "observed_at": now}


def _persist_tuya_device_events(conn: sqlite3.Connection, readings: list[dict[str, Any]]) -> int:
    """Persist observed Tuya state/availability transitions from LAN polls."""
    recorded = 0
    for reading in readings:
        device_id = reading.get("device_id")
        if not isinstance(device_id, str):
            continue
        name = str(reading.get("name") or "Tuya device")[:120]
        raw_observed_at = reading.get("observed_at")
        try:
            observed_at = (datetime.fromtimestamp(float(raw_observed_at), timezone.utc).isoformat()
                           if isinstance(raw_observed_at, (int, float)) else
                           datetime.fromisoformat(str(raw_observed_at).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat())
        except (TypeError, ValueError, OSError, OverflowError):
            observed_at = datetime.now(timezone.utc).isoformat()
        latest = conn.execute("SELECT observed_at FROM device_observations WHERE device_id=? AND observation_key='__availability'",
                              (device_id,)).fetchone()
        if latest:
            try:
                latest_at = datetime.fromisoformat(latest["observed_at"].replace("Z", "+00:00"))
                observed = datetime.fromisoformat(observed_at)
                if latest_at > observed:
                    continue
                if latest_at == observed:
                    # Several device transitions may be observed within one
                    # clock tick; keep their order instead of dropping the
                    # later state as a duplicate timestamp.
                    observed_at = (latest_at + timedelta(microseconds=1)).isoformat()
            except (TypeError, ValueError):
                pass
        available = reading.get("connection_state") in {"local_responded", "local_responded_no_properties"}
        observations: list[tuple[str, Any, str]] = [("__availability", available, "availability")]
        if available:
            for row in reading.get("status", []):
                if isinstance(row, dict) and isinstance(row.get("code"), str) and isinstance(row.get("value"), bool):
                    observations.append((row["code"], row["value"], "switch_state"))
        for key, value, event_type in observations:
            new_json = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
            previous = conn.execute("SELECT value_json FROM device_observations WHERE device_id=? AND observation_key=?",
                                    (device_id, key)).fetchone()
            old_json = previous["value_json"] if previous else None
            conn.execute("INSERT INTO device_observations(device_id,observation_key,value_json,observed_at) VALUES(?,?,?,?) "
                         "ON CONFLICT(device_id,observation_key) DO UPDATE SET value_json=excluded.value_json,observed_at=excluded.observed_at",
                         (device_id, key, new_json, observed_at))
            if old_json != new_json:
                conn.execute("INSERT INTO device_events(occurred_at,device_id,device_name,event_type,channel_code,old_value_json,new_value_json,source) VALUES(?,?,?,?,?,?,?,?)",
                             (observed_at, device_id, name, event_type, "" if key == "__availability" else key,
                              old_json, new_json, "TUYA_LAN"))
                recorded += 1
    return recorded


def _merge_tuya_lan_dps_discoveries(config: dict[str, Any], readings: Any,
                                   conn: sqlite3.Connection | None = None) -> bool:
    """Merge LAN-discovered DPS IDs into the existing exact-PID profiles."""
    tuya = config.get("tuya") if isinstance(config.get("tuya"), dict) else None
    if not tuya:
        return False
    changed = hardware_integrations.merge_tuya_lan_dps_discoveries(tuya, readings)
    if changed:
        if conn is not None:
            _persist_tuya_product_dps_map(conn, tuya.get("product_schemas"))
        else:
            with db() as persist_conn:
                _persist_tuya_product_dps_map(persist_conn, tuya.get("product_schemas"))
                persist_conn.commit()
    return changed


def _update_tuya_device_records(config: dict[str, Any], readings: list[dict[str, Any]], *,
                                record_status: bool = True) -> bool:
    """Persist device availability and, when requested, the last valid status."""
    tuya = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
    by_id = {item.get("device_id"): item for item in readings if isinstance(item, dict)}
    changed = False
    for device in tuya.get("devices", []):
        if not isinstance(device, dict):
            continue
        reading = by_id.get(device.get("device_id"))
        if reading is None:
            continue
        valid = (reading.get("connection_state") == "local_responded"
                 and isinstance(reading.get("status"), list) and bool(reading.get("status")))
        state = ("transport_ready_no_properties" if reading.get("connection_state") == "local_responded_no_properties"
                 else "ready" if valid else "unavailable")
        if device.get("local_control_state") != state:
            device["local_control_state"] = state
            changed = True
        if record_status:
            was_verified = bool(device.get("local_verified"))
            device["local_verified"] = bool(was_verified or valid)
            changed = changed or device["local_verified"] != was_verified
        if valid and record_status:
            device["current_status"] = reading["status"]
            device["last_status_at"] = int(time.time())
            changed = True
    return changed


def _append_tuya_command_event(conn: sqlite3.Connection, device_id: str, code: str, requested_on: bool,
                              *, confirmed: bool, automatic: bool = False, source: str = "TUYA_LAN") -> None:
    config = hardware_integrations.load_config().get("tuya", {})
    device = next((item for item in config.get("devices", []) if isinstance(item, dict) and item.get("device_id") == device_id), {})
    conn.execute("INSERT INTO device_events(occurred_at,device_id,device_name,event_type,channel_code,old_value_json,new_value_json,source) VALUES(?,?,?,?,?,?,?,?)",
                 (datetime.now(timezone.utc).isoformat(), device_id, str(device.get("name") or "Tuya device")[:120],
                  ("automation_action" if automatic else "command_confirmed" if confirmed else "command_unconfirmed"),
                  code, None, json.dumps(requested_on),
                  "TUYA_LAN_AUTOMATION" if automatic else source))


@app.get("/api/v1/integrations/tuya/{device_id}/events")
def tuya_device_events(device_id: str, limit: int = 100,
                       session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device_id) or not 1 <= limit <= 500:
        raise HTTPException(422, "tuya_event_query_invalid")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        configured = hardware_integrations.load_config().get("tuya", {}).get("devices", [])
        if not any(isinstance(item, dict) and item.get("device_id") == device_id for item in configured):
            raise HTTPException(404, "tuya_device_not_configured")
        rows = conn.execute("SELECT id,occurred_at,device_name,event_type,channel_code,old_value_json,new_value_json,source "
                            "FROM device_events WHERE device_id=? ORDER BY id DESC LIMIT ?", (device_id, limit)).fetchall()
        return {"device_id": device_id, "events": [{"id": row["id"], "occurred_at": row["occurred_at"],
                "device_name": row["device_name"], "event_type": row["event_type"], "channel_code": row["channel_code"],
                "old_value": json.loads(row["old_value_json"]) if row["old_value_json"] is not None else None,
                "new_value": json.loads(row["new_value_json"]) if row["new_value_json"] is not None else None,
                "source": row["source"]} for row in rows]}


@app.post("/api/v1/integrations/tuya/lan-diagnostics")
def tuya_lan_diagnostics(payload: dict[str, Any] | None = None,
                         session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Report the Device Engine's stored diagnostics without initiating device I/O."""
    payload = payload or {}
    if set(payload) - {"rounds", "device_id"}:
        raise HTTPException(422, "tuya_diagnostic_payload_invalid")
    rounds = payload.get("rounds", 3)
    if isinstance(rounds, bool) or not isinstance(rounds, int) or not 1 <= rounds <= 5:
        raise HTTPException(422, "tuya_diagnostic_rounds_must_be_1_to_5")
    selected = payload.get("device_id")
    if selected is not None and (not isinstance(selected, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", selected)):
        raise HTTPException(422, "tuya_diagnostic_device_id_invalid")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        config = hardware_integrations.load_config().get("tuya", {})
        devices = [item for item in config.get("devices", []) if isinstance(item, dict)
                   and isinstance(item.get("device_id"), str)]
        if selected is not None:
            devices = [item for item in devices if item.get("device_id") == selected]
            if not devices:
                raise HTTPException(404, "tuya_device_not_configured")
        result = []
        for device in devices:
            view = _smart_engine_device_view("tuya", device["device_id"])
            successful = bool(view.get("last_success_at"))
            result.append({"device_id": device["device_id"], "name": str(device.get("name") or device["device_id"])[:120],
                "local_ip": device.get("local_ip", ""), "local_key_configured": bool(device.get("local_key")),
                "success_count": int(successful), "rounds": rounds, "failure_count": int(not view.get("lan_online")),
                "average_latency_ms": view.get("latency_ms") if successful else None,
                "worst_latency_ms": view.get("latency_ms") if successful else None,
                "connection_state": "local_responded" if view.get("lan_online") else "offline",
                "status": view.get("status", []), "measurement_valid": bool(view.get("measurement_valid")),
                "last_success_at": view.get("last_success_at"), "age_seconds": view.get("age_seconds"),
                "local_protocol": device.get("local_protocol"), "reason": view.get("last_attempt_error") or
                    ("private_lan_target_required" if not _is_private_lan_target(device.get("local_ip")) else None),
                "power_telemetry_configured": any(re.search(r"power|watt|cur_power|active_power",
                    str(entry.get("code", "")) + " " + str(entry.get("name", "")), re.I)
                    for entry in device.get("status_spec", []) if isinstance(entry, dict))})
        return {"rounds": rounds, "configured_count": len(devices),
                "lan_testable_count": sum(1 for item in devices if item.get("local_key") and item.get("local_ip")),
                "confirmed_device_count": sum(1 for item in result if item["measurement_valid"]),
                "elapsed_ms": 0, "devices": result, "control_commands_sent": False,
                "device_io_started": False, "source": "gateway_smart_device_engine_snapshot"}


@app.post("/api/v1/integrations/tuya/lan-reachability")
def tuya_lan_reachability(payload: dict[str, Any],
                          session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Test only the selected configured device's LAN TCP reachability; no Tuya status or cloud calls."""
    device_id = payload.get("device_id") if isinstance(payload, dict) else None
    if not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device_id):
        raise HTTPException(422, "tuya_device_id_invalid")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        configured = hardware_integrations.load_config().get("tuya", {}).get("devices", [])
        devices = configured if isinstance(configured, list) else []
        device = next((item for item in devices if isinstance(item, dict) and item.get("device_id") == device_id), None)
        if device is None:
            raise HTTPException(404, "tuya_device_not_configured")
        parent = next((item for item in devices if isinstance(item, dict)
                       and item.get("device_id") == device.get("parent_device_id")), None) if device.get("transport") == "tuya_gateway" else None
        host = (parent or device).get("local_ip")
        if not host:
            return {"device_id": device_id, "connection_state": "failed", "reason": "private_lan_target_required",
                    "local_mac": (parent or device).get("local_mac", ""), "parent_device_id": device.get("parent_device_id"),
                    "status_read": False, "cloud_requested": False}
        try:
            probe = hardware_integrations.probe_tuya_lan_reachability(host)
        except ValueError as exc:
            return {"device_id": device_id, "connection_state": "failed", "reason": str(exc),
                "local_mac": (parent or device).get("local_mac", ""), "parent_device_id": device.get("parent_device_id"),
                "status_read": False, "cloud_requested": False}
        state = probe["state"]
        return {"device_id": device_id, "connection_state": state, "reason": probe.get("reason"),
                "local_ip": probe.get("host", host), "local_mac": (parent or device).get("local_mac", ""),
                "parent_device_id": device.get("parent_device_id"),
                "port": probe.get("port"), "latency_ms": probe.get("latency_ms"),
                "status_read": False, "dps_read": False, "cloud_requested": False}


@app.post("/api/v1/integrations/tuya/lan-discovery")
def tuya_lan_discovery(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Discover Tuya LAN addresses and save only matches to configured device IDs."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        try:
            config = hardware_integrations.load_config()
            tuya = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
            devices = [item for item in tuya.get("devices", [])
                       if isinstance(item, dict) and isinstance(item.get("device_id"), str)]
            if not devices:
                return {"scanned_count": 0, "matched_count": 0, "devices": [],
                        "cloud_used": False, "commands_sent": False}
            scan_error = None
            try:
                if hardware_integrations.tinytuya is None:
                    raise RuntimeError("driver_unavailable")
                discovered = hardware_integrations.discover_tuya_lan_devices(devices, scan_seconds=10)
            except Exception as exc:
                # Broadcast discovery can be blocked by Wi-Fi isolation; still try configured MACs.
                scan_error = type(exc).__name__[:64]
                LOG.exception("Tuya LAN discovery failed (%s); trying neighbor cache", scan_error)
                discovered = {}
            if not isinstance(discovered, dict):
                raise HTTPException(502, "tuya_lan_discovery_invalid_result")
            discovered_by_id: dict[str, dict[str, Any]] = {}
            discovered_by_mac: dict[str, dict[str, Any]] = {}
            arp_by_mac = local_arp_entries()
            for key, value in discovered.items():
                if not isinstance(value, dict):
                    continue
                device_id = value.get("gwId") or value.get("id") or key
                host = value.get("ip") or (key if isinstance(key, str) else None)
                if isinstance(device_id, str) and isinstance(host, str):
                    try:
                        host = hardware_integrations._private_ip(host)
                    except ValueError:
                        continue
                    found = {"ip": host, "version": value.get("version"), "mac": value.get("mac")}
                    try:
                        if value.get("mac"):
                            found["mac"] = normalize_mac(str(value["mac"]))
                            discovered_by_mac[found["mac"]] = found
                    except HTTPException:
                        pass
                    discovered_by_id[device_id] = found
            matched = []
            for device in devices:
                found = discovered_by_id.get(device["device_id"])
                matched_by = "device_id"
                saved_mac = ""
                try:
                    saved_mac = normalize_mac(str(device.get("local_mac") or "")) if device.get("local_mac") else ""
                except HTTPException:
                    saved_mac = ""
                # The device ID may be reported by a scan through an extender.
                # Do not replace a configured hardware identity or bind its IP
                # to a different MAC observed on that address.
                if found and saved_mac and found.get("mac") and found["mac"] != saved_mac:
                    found = None
                if not found and device.get("local_mac"):
                    try:
                        mac = normalize_mac(str(device["local_mac"]))
                    except HTTPException:
                        mac = ""
                    found = discovered_by_mac.get(mac)
                    if not found and mac in arp_by_mac:
                        found = {"ip": arp_by_mac[mac], "version": None, "mac": mac}
                    matched_by = "mac"
                if not found:
                    continue
                device["local_ip"] = found["ip"]
                device["local_mac"] = saved_mac or found.get("mac") or device.get("local_mac", "")
                try:
                    version = str(found.get("version") or "")
                    if version in {"3.1", "3.2", "3.3", "3.4", "3.5"}:
                        device["local_protocol"] = version
                except (TypeError, ValueError):
                    pass
                matched.append({"device_id": device["device_id"],
                                "name": str(device.get("name") or "Tuya device")[:120],
                                "ip": found["ip"], "mac": device.get("local_mac", ""),
                                "matched_by": matched_by,
                                "local_key_available": bool(device.get("local_key"))})
            if scan_error and not matched:
                raise HTTPException(502, f"tuya_lan_discovery_failed:{scan_error};neighbor_cache_empty")
            if matched:
                config["tuya"] = tuya
                hardware_integrations.save_config(config)
            audit(conn, session["user_id"], "hardware.tuya.lan_discovery", "tuya_devices", "success", {
                "scanned_count": len(discovered_by_id), "matched_count": len(matched),
                "cloud_used": False, "commands_sent": False,
            })
            conn.commit()
            return {"scanned_count": len(discovered_by_id), "matched_count": len(matched),
                    "devices": matched, "scan_error": scan_error,
                    "discovery_method": "neighbor_cache" if scan_error else "lan_broadcast",
                    "cloud_used": False, "commands_sent": False}
        except HTTPException:
            raise
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            LOG.warning("Tuya LAN discovery could not be saved (%s)", type(exc).__name__)
            raise HTTPException(500, "tuya_lan_discovery_save_failed") from exc


@app.get("/api/v1/device-inventory")
def read_gateway_device_inventory(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Read the shared inventory, including cloud-synced and manually named devices."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        _sync_gateway_device_inventory(conn, hardware_integrations.load_config())
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM gateway_device_inventory ORDER BY CASE confirmation_status WHEN 'pending' THEN 0 ELSE 1 END, name COLLATE NOCASE")]
        conn.commit()
        return {"devices": rows, "device_count": len(rows)}


@app.get("/api/v1/smart-products/catalog")
def read_smart_product_catalog(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Return product identities and protocol capabilities known to the local catalog."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        # Keep legacy Tuya/Shelly clients light; the complete Zigbee catalog is
        # available through the paginated protocol-specific endpoint below.
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM smart_product_catalog WHERE protocol<>'zigbee2mqtt' ORDER BY manufacturer COLLATE NOCASE, product_name COLLATE NOCASE, product_code")]
        config = hardware_integrations.load_config()
        tuya = config.get("tuya") if isinstance(config.get("tuya"), dict) else {}
        schemas = hardware_integrations._bounded_tuya_product_schemas(tuya.get("product_schemas"))
        catalog_schemas = hardware_integrations._bounded_tuya_product_schemas(tuya.get("product_catalog"))
        for product_id, product_schema in catalog_schemas.items():
            current = schemas.get(product_id, {})
            schemas[product_id] = {**current, **product_schema}
            for key in ("functions", "status_spec"):
                if not schemas[product_id].get(key) and current.get(key): schemas[product_id][key] = current[key]
            if not isinstance(schemas[product_id].get("dps_profile"), dict) or not schemas[product_id]["dps_profile"].get("dps"):
                if isinstance(current.get("dps_profile"), dict): schemas[product_id]["dps_profile"] = current["dps_profile"]
        # The local capability index is the durable, PID-scoped copy of what
        # Tuya declared during the last successful cloud synchronization.
        for row in conn.execute("SELECT product_id,source_kind,code,payload_json FROM tuya_pid_capabilities ORDER BY code"):
            product_id, source_kind = str(row["product_id"]), str(row["source_kind"])
            schema = schemas.setdefault(product_id, {"product_id": product_id, "dps_profile": {"dps": []}})
            key = "functions" if source_kind == "function" else "status_spec"
            try: capability = json.loads(row["payload_json"])
            except (TypeError, json.JSONDecodeError): continue
            if not isinstance(capability, dict): continue
            entries = schema.setdefault(key, [])
            if not isinstance(entries, list): entries = []; schema[key] = entries
            if not any(isinstance(item, dict) and item.get("code") == row["code"] for item in entries):
                entries.append(capability)
        scoped = tuya.get("product_dps_maps") if isinstance(tuya.get("product_dps_maps"), dict) else {}
        owner_rows: dict[str, dict[int, dict[str, Any]]] = {}
        for row in conn.execute("SELECT product_id,dps_id,payload_json FROM tuya_pid_dps_editor"):
            try: value = json.loads(row["payload_json"])
            except (TypeError, json.JSONDecodeError): continue
            if isinstance(value, dict): owner_rows.setdefault(str(row["product_id"]), {})[int(row["dps_id"])] = value
        profiles = []
        product_ids = set(schemas)
        # Older imported Tuya reference profiles are persisted canonically in
        # tuya_product_dps_map. Include these rows in the product editor even
        # when the integration config has no product_schemas entry.
        product_ids.update(str(row["product_id"]) for row in conn.execute(
            "SELECT DISTINCT product_id FROM tuya_product_dps_map WHERE protocol='tuya'"))
        product_ids.update(str(row["product_id"]) for row in conn.execute("SELECT DISTINCT product_id FROM tuya_product_dps_map_scoped"))
        product_ids.update(owner_rows)
        for product_id in sorted(product_ids):
            schema = schemas.get(product_id) if isinstance(schemas.get(product_id), dict) else {}
            merged: dict[int, dict[str, Any]] = {}
            def add_rows(source_rows: Any, origin: str) -> None:
                if isinstance(source_rows, dict): source_rows = list(source_rows.values())
                if not isinstance(source_rows, list): return
                for item in source_rows:
                    if not isinstance(item, dict): continue
                    raw_id = item.get("dps_id", item.get("dp_id", item.get("dpId", item.get("id"))))
                    try: dps_id = int(raw_id)
                    except (TypeError, ValueError): continue
                    if not 1 <= dps_id <= 65535: continue
                    current = merged.setdefault(dps_id, {"dps_id": dps_id, "origin": origin})
                    current.update({key: value for key, value in item.items() if value is not None})
                    current["dps_id"] = dps_id
                    current.setdefault("origin", origin)
            add_rows(schema.get("functions"), "function")
            add_rows(schema.get("status_spec"), "status")
            profile = schema.get("dps_profile") if isinstance(schema.get("dps_profile"), dict) else {}
            add_rows(profile.get("dps"), "schema")
            add_rows(profile.get("reference_dps"), "reference")
            for mapping in scoped.values():
                if isinstance(mapping, dict) and str(mapping.get("product_id") or "") == product_id:
                    scoped_profile = mapping.get("dps_profile") if isinstance(mapping.get("dps_profile"), dict) else {}
                    add_rows(scoped_profile.get("dps"), "owner_map")
            for row in conn.execute("""SELECT dps_id,dps_code,semantic_code,description,data_type,unit,scale,
                confidence,source,read_supported,write_supported FROM tuya_product_dps_map
                WHERE protocol='tuya' AND product_id=?""", (product_id,)):
                add_rows([{**dict(row), "dps_id": row["dps_id"], "display_name": row["description"],
                           "code": row["dps_code"]}], "reference")
            for row in conn.execute("SELECT dps_id,dps_code,semantic_code,description,data_type,unit,scale,write_supported FROM tuya_product_dps_map_scoped WHERE product_id=?", (product_id,)):
                add_rows([{**dict(row), "dps_id": row["dps_id"], "display_name": row["description"], "code": row["dps_code"]}], "owner_map")
            for dps_id, override in owner_rows.get(product_id, {}).items():
                merged.setdefault(dps_id, {"dps_id": dps_id}).update(override)
            for item in merged.values():
                explicit_source = item.get("source_kind") or item.get("source")
                item["origin"] = explicit_source if explicit_source in {"function", "status", "unknown"} else item.get("origin") or ("function" if item.get("type") in {"function", "function_point"} else "status")
                item["read_supported"] = bool(item.get("read_supported", item["origin"] == "status"))
                item["write_supported"] = bool(item.get("write_supported", item["origin"] == "function"))
            profiles.append({"product_id": product_id, "product_name": schema.get("product_name") or "",
                "product_name_pt": ((tuya.get("product_metadata") or {}).get(product_id) or {}).get("product_name_pt", "") if isinstance(tuya.get("product_metadata"), dict) else "",
                "category": schema.get("category") or "", "device_kind": schema.get("device_kind") or "unknown",
                "schema_source": schema.get("schema_source") or "Gateway / mapa DPS", "dps": sorted(merged.values(), key=lambda item: item["dps_id"]),
                "functions": schema.get("functions") if isinstance(schema.get("functions"), list) else [],
                "status_spec": schema.get("status_spec") if isinstance(schema.get("status_spec"), list) else []})
        return {"products": rows, "product_count": len(rows), "tuya_profiles": profiles,
                "tuya_profile_count": len(profiles), "source": "gateway_sqlite_and_product_schema"}


@app.get("/api/v1/smart-products/zigbee2mqtt-catalog")
def read_zigbee2mqtt_device_catalog(request: Request, session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Search protocol-specific profiles from the shared catalog without mixing them into Tuya DPS data."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        # Import on explicit Owner catalog use, not on Gateway startup. This
        # keeps normal device polling and startup independent from the 16 MB dataset.
        _sync_zigbee2mqtt_catalog(conn)
    query = request.query_params.get("q", "").strip().casefold()[:120]
    try:
        limit = max(1, min(100, int(request.query_params.get("limit", "50"))))
        offset = max(0, min(100000, int(request.query_params.get("offset", "0"))))
    except ValueError as exc:
        raise HTTPException(422, "zigbee2mqtt_catalog_pagination_invalid") from exc
    with db() as conn:
        where = "WHERE c.protocol='zigbee2mqtt'"
        params: list[Any] = []
        if query:
            where += " AND (lower(c.manufacturer) LIKE ? OR lower(c.product_code) LIKE ? OR lower(c.product_name) LIKE ?)"
            term = f"%{query}%"
            params.extend((term, term, term))
        total = int(conn.execute(f"SELECT COUNT(*) FROM smart_product_catalog c {where}", params).fetchone()[0])
        rows = conn.execute(f"""SELECT c.manufacturer,c.protocol,c.product_code,c.product_name,c.device_kind,c.capabilities_json,
            c.source,c.confidence,d.profile_json,d.source_url,d.source_revision FROM smart_product_catalog c
            LEFT JOIN smart_product_profile_details d USING(manufacturer,protocol,product_code) {where}
            ORDER BY c.manufacturer COLLATE NOCASE,c.product_code LIMIT ? OFFSET ?""", [*params, limit, offset]).fetchall()
        source = conn.execute("SELECT source_revision FROM smart_product_catalog_sources WHERE source_key='zigbee2mqtt-device-catalog'").fetchone()
    profiles = []
    for row in rows:
        item = dict(row)
        # Keep product identifiers consistent with Tuya's Product ID and the card-template API.
        item["product_id"] = item["product_code"]
        try: item["capabilities"] = json.loads(item.pop("capabilities_json") or "[]")
        except (TypeError, json.JSONDecodeError): item["capabilities"] = []
        try: item["profile"] = json.loads(item.pop("profile_json")) if item.get("profile_json") else None
        except (TypeError, json.JSONDecodeError): item["profile"] = None
        profiles.append(item)
    return {"protocol": "zigbee2mqtt", "profiles": profiles, "total": total,
            "limit": limit, "offset": offset,
            "source_revision": source["source_revision"] if source else None,
            "source_url": "https://github.com/Koenkk/zigbee2mqtt.io",
            "tuya_dps_merged": False}


@app.put("/api/v1/integrations/tuya/product-dps-map")
def save_tuya_pid_dps_map(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Save editable DPS metadata under the exact Product ID; command semantics remain schema-bound."""
    with db() as conn:
        _require_owner(session, conn)
        if not isinstance(payload, dict) or set(payload) not in ({"product_id", "rows"}, {"product_id", "rows", "partial"}) or ("partial" in payload and not isinstance(payload.get("partial"), bool)):
            raise HTTPException(422, "tuya_pid_dps_map_invalid")
        product_id, rows, partial = payload.get("product_id"), payload.get("rows"), payload.get("partial", False)
        if not isinstance(product_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", product_id) or not isinstance(rows, list) or len(rows) > 128:
            raise HTTPException(422, "tuya_pid_dps_map_invalid")
        type_aliases = {"booleano": "bool", "boolean": "bool", "valor numérico": "value", "valor numerico": "value", "numérico": "value", "numerico": "value", "integer": "value", "number": "value", "numeric": "value", "numérico inteiro": "value", "enumeração": "enum", "enumeracao": "enum", "enumeration": "enum", "falha": "fault", "texto": "string", "dados binários": "raw", "dados binarios": "raw", "desconhecido": "unknown"}
        allowed_types = {"bool", "value", "enum", "fault", "string", "raw", "unknown"}
        accepted = []
        seen = set()
        seen_codes = set()
        config = hardware_integrations.load_config()
        tuya_config = config.get("tuya") if isinstance(config.get("tuya"), dict) else {}
        product_schemas = tuya_config.get("product_schemas") if isinstance(tuya_config.get("product_schemas"), dict) else {}
        cloud_schema = product_schemas.get(product_id) if isinstance(product_schemas.get(product_id), dict) else {}
        declared_functions = {str(item.get("code")) for item in cloud_schema.get("functions", []) if isinstance(item, dict) and isinstance(item.get("code"), str)}
        declared_statuses = {str(item.get("code")) for item in cloud_schema.get("status_spec", []) if isinstance(item, dict) and isinstance(item.get("code"), str)}
        for item in conn.execute("SELECT source_kind,code FROM tuya_pid_capabilities WHERE product_id=?", (product_id,)):
            (declared_functions if item["source_kind"] == "function" else declared_statuses).add(str(item["code"]))
        seen_code_rows = {}
        existing_by_id: dict[int, dict[str, Any]] = {}
        updated_ids = {row.get("dps_id") for row in rows if isinstance(row, dict) and isinstance(row.get("dps_id"), int) and not isinstance(row.get("dps_id"), bool)} if partial else set()
        if partial:
            profile = cloud_schema.get("dps_profile") if isinstance(cloud_schema.get("dps_profile"), dict) else {}
            for item in profile.get("dps", []) if isinstance(profile.get("dps"), list) else []:
                if not isinstance(item, dict): continue
                try: dps_id = int(item.get("dps_id", item.get("dp_id", item.get("id"))))
                except (TypeError, ValueError): continue
                if not 1 <= dps_id <= 65535: continue
                source = item.get("source_kind") or item.get("source") or "unknown"
                if source not in {"function", "status", "unknown"}: source = "unknown"
                raw_type = str(item.get("data_type") or item.get("type") or "unknown").strip().lower()
                scale = item.get("scale")
                if isinstance(scale, str):
                    try: scale = float(scale) if scale.strip() else None
                    except ValueError: scale = None
                code = item.get("function_code") or (item.get("code") if source in {"function", "status"} else "") or ""
                existing_by_id[dps_id] = {"dps_id": dps_id, "code": str(code)[:96], "label_pt": str(item.get("label_pt") or item.get("display_name") or item.get("name") or f"DPS {dps_id}")[:120], "source": source, "data_type": type_aliases.get(raw_type, raw_type) if type_aliases.get(raw_type, raw_type) in allowed_types else "unknown", "unit": str(item.get("unit") or "")[:24], "scale": scale, "details": str(item.get("details") or "")[:512], "semantic_code": item.get("semantic_code") if item.get("semantic_code") in {"unknown", "voltage", "current", "power", "daily_accumulated_energy", "total_energy", "switch", "countdown", "child_lock", "relay_status", "power_on_state", "custom_label", "brightness", "color_temperature"} else "unknown", "write_supported": bool(item.get("write_supported", False))}
            for stored in conn.execute("SELECT dps_id,payload_json FROM tuya_pid_dps_editor WHERE product_id=?", (product_id,)):
                try: item = json.loads(stored["payload_json"])
                except (TypeError, json.JSONDecodeError): continue
                if isinstance(item, dict): existing_by_id[int(stored["dps_id"])] = item
            for dps_id in updated_ids: existing_by_id.pop(dps_id, None)
            for item in existing_by_id.values():
                source, code = item.get("source"), str(item.get("code") or "").strip()
                if source in {"function", "status"} and code:
                    identity = (source, code)
                    seen_codes.add(identity)
                    seen_code_rows[identity] = f"existing_dps_{item.get('dps_id')}"
        for row_index, row in enumerate(rows, start=1):
            def row_error(code: str, field: str, reason: str, dps: Any = None) -> HTTPException:
                return HTTPException(422, f"{code}|row={row_index}|dps={dps if dps is not None else '?'}|field={field}|reason={reason}")
            if not isinstance(row, dict):
                raise row_error("tuya_pid_dps_row_invalid", "linha", "object_expected")
            extra_fields = sorted(set(row) - {"dps_id", "code", "label_pt", "source", "data_type", "unit", "scale", "details", "semantic_code", "write_supported"})
            if extra_fields:
                raise row_error("tuya_pid_dps_row_invalid", ",".join(extra_fields), "unexpected_field", row.get("dps_id"))
            dps_id = row.get("dps_id")
            if isinstance(dps_id, bool) or not isinstance(dps_id, int) or not 1 <= dps_id <= 65535 or dps_id in seen:
                raise row_error("tuya_pid_dps_id_invalid", "dps_id", "invalid_or_repeated", dps_id)
            seen.add(dps_id)
            code, label = row.get("code", ""), row.get("label_pt", "")
            source, data_type = row.get("source", "status"), row.get("data_type", "unknown")
            if isinstance(data_type, str):
                data_type = type_aliases.get(data_type.strip().lower(), data_type.strip().lower())
            if not isinstance(code, str) or len(code) > 96:
                raise row_error("tuya_pid_dps_row_invalid", "code", "must_be_text_up_to_96_chars", dps_id)
            if not isinstance(label, str) or len(label.strip()) > 120:
                raise row_error("tuya_pid_dps_row_invalid", "label_pt", "must_be_text_up_to_120_chars", dps_id)
            if not isinstance(source, str) or source not in {"function", "status", "unknown"}:
                raise row_error("tuya_pid_dps_row_invalid", "source", "unsupported_value", dps_id)
            if not isinstance(data_type, str) or data_type not in allowed_types:
                raise row_error("tuya_pid_dps_row_invalid", "data_type", "unsupported_value", dps_id)
            unit, scale = row.get("unit", ""), row.get("scale")
            if not isinstance(unit, str) or len(unit) > 24:
                raise row_error("tuya_pid_dps_row_invalid", "unit", "must_be_text_up_to_24_chars", dps_id)
            if scale is not None and (isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(float(scale)) or abs(float(scale)) > 1e12):
                raise row_error("tuya_pid_dps_row_invalid", "scale", "must_be_finite_number_or_empty", dps_id)
            semantic = row.get("semantic_code", "unknown")
            if not isinstance(semantic, str) or semantic not in {"unknown", "voltage", "current", "power", "daily_accumulated_energy", "total_energy", "switch", "countdown", "child_lock", "relay_status", "power_on_state", "custom_label", "brightness", "color_temperature"}:
                raise row_error("tuya_pid_dps_semantic_invalid", "semantic_code", "unsupported_value", dps_id)
            if source == "function" and (not code.strip() or code.strip() not in declared_functions):
                raise row_error("tuya_pid_dps_function_not_in_cloud_schema", "code", "function_not_declared_for_pid", dps_id)
            if source == "status" and (not code.strip() or code.strip() not in declared_statuses):
                raise row_error("tuya_pid_dps_status_not_in_cloud_schema", "code", "status_not_declared_for_pid", dps_id)
            code_identity = (source, code.strip())
            if source in {"function", "status"} and code_identity in seen_codes:
                raise row_error("tuya_pid_dps_cloud_code_mapped_more_than_once", "code", f"already_used_on_row_{seen_code_rows[code_identity]}", dps_id)
            if source in {"function", "status"}:
                seen_codes.add(code_identity)
                seen_code_rows[code_identity] = row_index
            # An order is recognized only when its code exists in the exact PID
            # cloud function list; status codes remain read-only.
            accepted.append({"dps_id": dps_id, "code": code.strip(), "label_pt": label.strip(), "source": source,
                "data_type": data_type, "unit": unit.strip(), "scale": scale, "details": str(row.get("details") or "")[:512],
                "semantic_code": semantic, "read_supported": source in {"status", "unknown"},
                "write_supported": source == "function" and code.strip() in declared_functions})
        if partial:
            existing_by_id.update({row["dps_id"]: row for row in accepted})
            accepted = [existing_by_id[key] for key in sorted(existing_by_id)]
        stamp = utcnow()
        conn.execute("DELETE FROM tuya_pid_dps_editor WHERE product_id=?", (product_id,))
        conn.executemany("INSERT INTO tuya_pid_dps_editor(product_id,dps_id,payload_json,updated_at) VALUES(?,?,?,?)",
            [(product_id, row["dps_id"], json.dumps(row, ensure_ascii=False, separators=(",", ":")), stamp) for row in accepted])
        tuya = config.setdefault("tuya", {})
        schemas = tuya.setdefault("product_schemas", {})
        if not isinstance(schemas, dict): schemas = {}; tuya["product_schemas"] = schemas
        schema = schemas.setdefault(product_id, {"protocol": "tuya", "manufacturer": "Tuya", "product_name": "", "device_kind": "unknown", "dps_profile": {"dps": []}})
        if not isinstance(schema, dict): schema = {"protocol": "tuya", "manufacturer": "Tuya", "dps_profile": {"dps": []}}; schemas[product_id] = schema
        old_profile = schema.get("dps_profile") if isinstance(schema.get("dps_profile"), dict) else {}
        old_rows = old_profile.get("dps") if isinstance(old_profile.get("dps"), list) else []
        old_by_id = {int(row.get("dps_id")): row for row in old_rows if isinstance(row, dict) and isinstance(row.get("dps_id"), int) and not isinstance(row.get("dps_id"), bool)}
        profile_rows = []
        for row in accepted:
            base = old_by_id.get(row["dps_id"], {})
            profile_rows.append({**base, "dps_id": row["dps_id"], "dp_id": row["dps_id"],
                "code": row["code"] or str(base.get("code") or f"dps_{row['dps_id']}"),
                "function_code": row["code"] or str(base.get("function_code") or ""),
                "display_name": row["label_pt"] or str(base.get("display_name") or base.get("name") or f"DPS {row['dps_id']}"),
                "semantic_code": row["semantic_code"], "data_type": row["data_type"], "unit": row["unit"] or None,
                "scale": row["scale"], "source_kind": row["source"], "details": row["details"],
                "confidence": "OWNER_CUSTOM", "source": "Gateway PID DPS editor",
                "read_supported": row["read_supported"], "write_supported": row["write_supported"]})
        schema["dps_profile"] = {**old_profile, "dps": profile_rows}
        maps = tuya.setdefault("product_dps_maps", {})
        if not isinstance(maps, dict): maps = {}; tuya["product_dps_maps"] = maps
        matching_devices = [device for device in tuya.get("devices", []) if isinstance(device, dict) and str(device.get("product_id") or "") == product_id]
        identities = {hardware_integrations.tuya_product_identity_key(device): hardware_integrations.tuya_product_identity(device) for device in matching_devices}
        for identity_key, identity in identities.items():
            mapping = maps.get(identity_key)
            if not isinstance(mapping, dict): mapping = {"product_id": identity[0], "product": identity[1], "category": identity[2], "device_kind": identity[3]}
            mapping["dps_profile"] = {"dps": profile_rows}
            maps[identity_key] = mapping
        config["tuya"] = tuya
        try:
            hardware_integrations.save_config(config)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(500, "tuya_pid_dps_map_save_failed") from exc
        _persist_tuya_product_dps_map(conn, schemas)
        _persist_tuya_pid_capabilities(conn, schemas)
        _persist_tuya_product_dps_maps_scoped(conn, maps)
        audit(conn, session["user_id"], "hardware.tuya.product_dps_map", product_id, "success", {"dps_count": len(accepted)})
        return {"saved": True, "product_id": product_id, "dps_count": len(accepted), "write_commands_enabled": False}


@app.get("/api/v1/device-cards")
def list_device_cards(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        config = hardware_integrations.load_config()
        integrations = config if isinstance(config, dict) else {}
        candidates = []
        tuya = integrations.get("tuya") if isinstance(integrations.get("tuya"), dict) else {}
        for device in tuya.get("devices", []) if isinstance(tuya.get("devices"), list) else []:
            if isinstance(device, dict) and device.get("device_id") and device.get("product_id"):
                candidates.append((str(device["device_id"]), "Tuya", "tuya", str(device["product_id"]), str(device.get("product_name_pt") or device.get("product_name") or device.get("name") or "Tuya")))
        for device in conn.execute("SELECT device_id,name,model,protocol,device_type FROM shelly_devices WHERE enabled=1").fetchall():
            model = str(device["model"] or device["device_type"] or "")
            product_id = model or str(device["device_id"])
            protocol = "shelly_blu" if "blu" in str(device["protocol"] or "").casefold() or "blu" in str(device["device_type"] or "").casefold() else "shelly"
            candidates.append((str(device["device_id"]), "Shelly", protocol, product_id, str(device["name"] or model or "Shelly")))
        for device_id, manufacturer, protocol, product_id, product_name in candidates:
            existing = conn.execute("SELECT card_code FROM device_card_assignments WHERE device_id=?", (device_id,)).fetchone()
            if existing: continue
            digest = hashlib.sha256(f"{protocol}:{product_id}".encode("utf-8")).hexdigest()[:8].upper()
            prefix = {"tuya": "T", "zigbee2mqtt": "Z"}.get(protocol, "S")
            kind = "D" if any(word in (product_name + " " + product_id).casefold() for word in ("breaker", "switch", "disjuntor", "interruptor", "dlq")) else "E"
            card_code = f"{prefix}{kind}-{digest}"
            layout = {"version": 1, "width": 360, "height": 520, "items": [
                {"id": "title", "type": "text", "label": product_name, "x": 16, "y": 16, "width": 328, "height": 48, "font_size": 20, "color": "#f3f0e8", "visible": True},
                {"id": "status", "type": "status", "label": "Estado", "x": 16, "y": 72, "width": 328, "height": 32, "font_size": 14, "color": "#d6c17c", "visible": True},
                {"id": "metrics", "type": "metrics", "label": "Leituras", "x": 16, "y": 120, "width": 328, "height": 96, "font_size": 14, "color": "#e9e6df", "visible": True},
                {"id": "controls", "type": "controls", "label": "Controlos", "x": 16, "y": 240, "width": 328, "height": 160, "font_size": 16, "color": "#e9e6df", "visible": True}
            ]}
            conn.execute("INSERT OR IGNORE INTO device_card_templates(card_code,manufacturer,protocol,product_id,product_name,available,layout_json,updated_at) VALUES(?,?,?,?,?,1,?,?)",
                (card_code, manufacturer, protocol, product_id, product_name[:160], json.dumps(layout, ensure_ascii=False, separators=(",", ":")), utcnow()))
            conn.execute("INSERT OR IGNORE INTO device_card_assignments(device_id,card_code,updated_at) VALUES(?,?,?)", (device_id, card_code, utcnow()))
        rows = [dict(row) for row in conn.execute("SELECT * FROM device_card_templates ORDER BY manufacturer COLLATE NOCASE,card_code COLLATE NOCASE")]
        for row in rows:
            try: row["layout"] = json.loads(row.pop("layout_json") or "{}")
            except (TypeError, json.JSONDecodeError): row["layout"] = {}
        bindings = {row["device_id"]: row["card_code"] for row in conn.execute("SELECT device_id,card_code FROM device_card_assignments")}
        return {"cards": rows, "assignments": bindings}


@app.put("/api/v1/device-cards/{card_code}")
def save_device_card(card_code: str, payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", card_code) or not isinstance(payload, dict) or set(payload) != {"code", "manufacturer", "protocol", "product_id", "product_name", "available", "layout"}:
            raise HTTPException(422, "device_card_invalid")
        new_code = payload.get("code")
        manufacturer, protocol, product_id, product_name = (payload.get(key) for key in ("manufacturer", "protocol", "product_id", "product_name"))
        layout = payload.get("layout")
        if not isinstance(new_code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", new_code) or any(not isinstance(value, str) for value in (manufacturer, protocol, product_id, product_name)) or len(manufacturer) > 80 or protocol not in {"tuya", "shelly", "shelly_blu", "zigbee2mqtt", "other"} or len(product_id) > 128 or len(product_name) > 160 or not isinstance(payload.get("available"), bool) or not isinstance(layout, dict) or len(json.dumps(layout)) > 20000:
            raise HTTPException(422, "device_card_invalid")
        stamp = utcnow()
        if new_code != card_code:
            if conn.execute("SELECT 1 FROM device_card_templates WHERE card_code=?", (new_code,)).fetchone():
                raise HTTPException(409, "device_card_code_exists")
            old = conn.execute("SELECT manufacturer,protocol,product_id,product_name,available,layout_json FROM device_card_templates WHERE card_code=?", (card_code,)).fetchone()
            if old:
                conn.execute("INSERT INTO device_card_templates(card_code,manufacturer,protocol,product_id,product_name,available,layout_json,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (new_code, *tuple(old), utcnow()))
            conn.execute("UPDATE device_card_assignments SET card_code=?,updated_at=? WHERE card_code=?", (new_code, stamp, card_code))
            conn.execute("DELETE FROM device_card_templates WHERE card_code=?", (card_code,))
            card_code = new_code
        conn.execute("""INSERT INTO device_card_templates(card_code,manufacturer,protocol,product_id,product_name,available,layout_json,updated_at)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(card_code) DO UPDATE SET manufacturer=excluded.manufacturer,protocol=excluded.protocol,
            product_id=excluded.product_id,product_name=excluded.product_name,available=excluded.available,layout_json=excluded.layout_json,updated_at=excluded.updated_at""",
            (card_code, manufacturer.strip(), protocol, product_id.strip(), product_name.strip(), int(payload["available"]), json.dumps(layout, ensure_ascii=False, separators=(",", ":")), stamp))
        audit(conn, session["user_id"], "device.card.save", card_code, "success", {"protocol": protocol, "product_id": product_id})
        return {"saved": True, "card_code": card_code, "updated_at": stamp}


@app.get("/api/v1/smart-products/shelly-profiles")
def read_shelly_product_profiles(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Return versioned, source-linked Shelly product capabilities and settings groups."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        shelly_product_registry.ensure_schema(conn)
        profiles = shelly_product_registry.list_profiles(conn)
        return {"profiles": profiles, "profile_count": len(profiles), "source": "gateway_sqlite"}


class _ProductTableParser(HTMLParser):
    """Extract simple HTML tables without executing or rendering source markup."""
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._table = False
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._table = True
            self.tables.append([])
        elif self._table and tag == "tr":
            self._row = []
        elif self._table and self._row is not None and tag in {"td", "th"}:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._table and tag in {"td", "th"} and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif self._table and tag == "tr" and self._row is not None:
            if self._row:
                self.tables[-1].append(self._row)
            self._row = None
        elif tag == "table" and self._table:
            self._table = False


def _product_import_json_value(value: Any) -> dict[str, dict[str, Any]]:
    """Normalize explicitly structured product schemas; never infer DPS meaning."""
    if isinstance(value, dict):
        for key in ("product_schemas", "products", "items", "results", "data"):
            nested = value.get(key)
            if isinstance(nested, (dict, list)):
                value = nested
                break
    rows: list[tuple[str, Any]] = []
    if isinstance(value, dict):
        rows = [(str(key), profile) for key, profile in value.items() if isinstance(profile, dict)]
    elif isinstance(value, list):
        for row in value:
            if isinstance(row, dict):
                product_id = row.get("product_id") or row.get("productId") or row.get("product_code") or row.get("code")
                if product_id:
                    rows.append((str(product_id), row))
    result: dict[str, dict[str, Any]] = {}
    for product_id, row in rows[:1000]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", product_id):
            continue
        if not isinstance(row, dict):
            continue
        profile = {key: row[key] for key in ("product_name", "productName", "name", "category", "device_kind", "channel_count", "functions", "status_spec", "dps_profile") if key in row}
        profile["product_name"] = str(profile.get("product_name") or profile.get("productName") or profile.get("name") or "")[:120]
        profile.pop("productName", None)
        profile.pop("name", None)
        if "dps" in row and "dps_profile" not in profile and isinstance(row["dps"], (list, dict)):
            profile["dps_profile"] = row["dps"] if isinstance(row["dps"], dict) else {"dps": row["dps"]}
        profile.update({"protocol": "tuya", "manufacturer": str(row.get("manufacturer") or "Tuya")[:64],
                        "schema_source": "EXTERNAL_REFERENCE", "cached_at": int(time.time())})
        if not profile.get("functions") and not profile.get("status_spec") and not (profile.get("dps_profile") or {}).get("dps"):
            continue
        result[product_id] = profile
    return result


def _product_import_csv_value(text: str, *, html_source: bool = False) -> dict[str, dict[str, Any]]:
    if html_source:
        parser = _ProductTableParser()
        parser.feed(text)
        table = next((rows for rows in parser.tables if len(rows) > 1), [])
        if not table:
            raise ValueError("product_import_no_html_table")
        text = "\n".join("\t".join(cell.replace("\t", " ") for cell in row) for row in table)
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        raise ValueError("product_import_headers_required")
    normalize = lambda key: re.sub(r"[^a-z0-9]+", "_", str(key or "").strip().casefold()).strip("_")
    headers = {normalize(key): key for key in reader.fieldnames}
    pid_key = next((headers[key] for key in ("product_id", "productid", "product_code", "productcode", "code", "id") if key in headers), None)
    if not pid_key:
        raise ValueError("product_import_product_id_column_required")
    result: dict[str, dict[str, Any]] = {}
    for raw in reader:
        if not isinstance(raw, dict):
            continue
        product_id = str(raw.get(pid_key) or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", product_id):
            continue
        name_key = next((headers[key] for key in ("product_name", "productname", "name", "model", "description") if key in headers), None)
        category_key = next((headers[key] for key in ("category", "device_kind", "type") if key in headers), None)
        profile = result.setdefault(product_id, {"protocol": "tuya", "manufacturer": "Tuya", "schema_source": "EXTERNAL_REFERENCE", "cached_at": int(time.time()), "functions": [], "status_spec": [], "dps_profile": {"dps": []}})
        if name_key and raw.get(name_key): profile["product_name"] = str(raw[name_key]).strip()[:120]
        if category_key and raw.get(category_key): profile["category"] = str(raw[category_key]).strip()[:64]
        for field_name, target in (("functions", "functions"), ("status_spec", "status_spec"), ("dps", "dps"), ("dps_profile", "dps_profile")):
            key = headers.get(field_name)
            if key and raw.get(key):
                try: parsed = json.loads(raw[key])
                except (ValueError, TypeError): continue
                if target == "dps_profile" and isinstance(parsed, dict): profile[target] = parsed
                elif target == "dps" and isinstance(parsed, list): profile["dps_profile"] = {"dps": parsed}
                elif target in {"functions", "status_spec"} and isinstance(parsed, list): profile[target] = parsed
        dps_key = headers.get("dps_id") or headers.get("dpsid") or headers.get("dp_id")
        if dps_key and raw.get(dps_key):
            try: dps_id = int(str(raw[dps_key]).strip())
            except (ValueError, TypeError): dps_id = 0
            if 1 <= dps_id <= 65535:
                profile["dps_profile"]["dps"].append({"dps_id": dps_id, "display_name": str(raw.get(headers.get("dps_name", "")) or f"DPS {dps_id}")[:80], "semantic_code": "unknown", "data_type": "unknown", "confidence": "REFERENCE_ONLY", "source": "external_reference", "read_supported": True, "write_supported": False})
        elif not any(profile.get(key) for key in ("functions", "status_spec")) and not profile["dps_profile"]["dps"]:
            # Common product tables put one datapoint per column (for example,
            # “DPS 1”, “DPS 2”) instead of one datapoint per row.
            for normalized, source_header in headers.items():
                match = re.fullmatch(r"dps_(\d{1,5})", normalized)
                value = str(raw.get(source_header) or "").strip()
                if not match or not value:
                    continue
                try:
                    parsed = json.loads(value) if value[:1] in "{[\"" else value
                except (ValueError, TypeError):
                    parsed = value
                if isinstance(parsed, dict):
                    entry = dict(parsed)
                    entry.setdefault("dps_id", int(match.group(1)))
                    entry.setdefault("display_name", entry.get("name") or f"DPS {match.group(1)}")
                    entry.setdefault("semantic_code", "unknown")
                    entry.setdefault("confidence", "REFERENCE_ONLY")
                    entry.setdefault("source", "external_reference")
                    entry.setdefault("read_supported", True)
                    entry["write_supported"] = False
                elif isinstance(parsed, list):
                    continue
                else:
                    entry = {"dps_id": int(match.group(1)), "display_name": str(parsed)[:80], "semantic_code": "unknown", "data_type": "unknown", "confidence": "REFERENCE_ONLY", "source": "external_reference", "read_supported": True, "write_supported": False}
                profile["dps_profile"]["dps"].append(entry)
    return {key: value for key, value in result.items() if value.get("functions") or value.get("status_spec") or value.get("dps_profile", {}).get("dps")}


def _read_public_product_url(url: str) -> tuple[str | bytes, str]:
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
            or parsed.port not in (None, 80, 443) or len(url) > 2048):
        raise ValueError("product_import_url_invalid")
    host = parsed.hostname.rstrip(".")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = sorted({entry[4][0] for entry in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})
    except OSError as exc:
        raise ValueError("product_import_url_dns_failed") from exc
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise ValueError("product_import_url_host_not_public")
    # Connect to the already-validated address to prevent DNS rebinding between
    # validation and request. Redirects are deliberately not followed.
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    connection = http.client.HTTPSConnection(host, port, timeout=8) if parsed.scheme == "https" else http.client.HTTPConnection(host, port, timeout=8)
    try:
        raw_socket = socket.create_connection((addresses[0], port), timeout=8)
        if parsed.scheme == "https":
            connection.sock = ssl.create_default_context().wrap_socket(raw_socket, server_hostname=host)
        else:
            connection.sock = raw_socket
        connection.request("GET", path, headers={"Host": parsed.netloc, "User-Agent": "SolarMiner-ProductCatalog/1.0", "Accept": "application/json,text/csv,text/tab-separated-values,text/html,text/plain", "Connection": "close"})
        response = connection.getresponse()
        if 300 <= response.status < 400:
            raise ValueError("product_import_url_redirect_not_supported")
        if response.status < 200 or response.status >= 300:
            raise ValueError("product_import_url_fetch_failed")
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("product_import_source_too_large")
        content_type = response.headers.get_content_type()
        return (raw if "spreadsheet" in content_type or "excel" in content_type else raw.decode("utf-8-sig")), content_type
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("product_import_url_fetch_failed") from exc
    finally:
        connection.close()


def _xlsx_product_rows(raw: bytes) -> str:
    if len(raw) > 2_000_000:
        raise ValueError("product_import_source_too_large")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            if len(infos) > 64 or sum(item.file_size for item in infos) > 12_000_000 or any(item.file_size > 4_000_000 for item in infos):
                raise ValueError("product_import_spreadsheet_too_large")
            names = {item.filename for item in infos}
            workbook_xml = ET.fromstring(archive.read("xl/workbook.xml"))
            rels_xml = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
            package_rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
            sheet = workbook_xml.find(".//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheet")
            if sheet is None:
                raise ValueError("product_import_spreadsheet_has_no_sheet")
            rel_id = sheet.attrib.get(rel_ns + "id")
            relationship = next((item for item in rels_xml.findall(package_rel_ns + "Relationship") if item.attrib.get("Id") == rel_id), None)
            if relationship is None:
                raise ValueError("product_import_spreadsheet_sheet_invalid")
            target = relationship.attrib.get("Target", "").lstrip("/")
            sheet_path = target if target.startswith("xl/") else "xl/" + target
            if ".." in sheet_path.split("/") or sheet_path not in names:
                raise ValueError("product_import_spreadsheet_sheet_invalid")
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                strings_xml = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                shared = ["".join(node.itertext()) for node in strings_xml.findall("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si")]
            sheet_xml = ET.fromstring(archive.read(sheet_path))
    except ValueError:
        raise
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise ValueError("product_import_spreadsheet_invalid") from exc
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    output = io.StringIO()
    writer = csv.writer(output, delimiter="\t", lineterminator="\n")
    for row in sheet_xml.findall(".//" + ns + "row")[:5000]:
        values: dict[int, str] = {}
        for cell in row.findall(ns + "c"):
            reference = cell.attrib.get("r", "")
            letters = re.match(r"([A-Z]+)", reference.upper())
            if not letters:
                continue
            column = 0
            for char in letters.group(1):
                column = column * 26 + ord(char) - 64
            column -= 1
            cell_type = cell.attrib.get("t")
            value = cell.findtext(ns + "v", default="")
            if cell_type == "s":
                try: value = shared[int(value)]
                except (ValueError, IndexError): value = ""
            elif cell_type == "inlineStr":
                inline = cell.find(ns + "is")
                value = "".join(inline.itertext()) if inline is not None else ""
            values[column] = value
        if values:
            writer.writerow([values.get(index, "") for index in range(max(values) + 1)])
    return output.getvalue()


def _parse_tuya_product_import(text: str | bytes, filename: str = "") -> dict[str, dict[str, Any]]:
    if isinstance(text, bytes):
        if not filename.lower().endswith(".xlsx"):
            raise ValueError("product_import_binary_format_unsupported")
        text = _xlsx_product_rows(text)
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 2_000_000:
        raise ValueError("product_import_source_empty_or_too_large")
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        parsed = None
    if parsed is not None:
        profiles = _product_import_json_value(parsed)
    else:
        profiles = _product_import_csv_value(text, html_source=filename.lower().endswith((".html", ".htm")) or "<table" in text[:2048].lower())
    bounded = hardware_integrations._bounded_tuya_product_schemas(profiles)
    if not bounded:
        raise ValueError("product_import_no_supported_product_schemas")
    return bounded


def _tuya_product_import_equal(current: Any, proposed: Any) -> bool:
    if not isinstance(current, dict) or not isinstance(proposed, dict):
        return False
    def canonical(profile: dict[str, Any]) -> str:
        content = {key: profile.get(key) for key in ("product_name", "category", "device_kind", "channel_count", "functions", "status_spec")}
        dps_profile = profile.get("dps_profile") if isinstance(profile.get("dps_profile"), dict) else {}
        content["dps_profile"] = dps_profile
        return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return canonical(current) == canonical(proposed)


@app.post("/api/v1/integrations/tuya/product-catalog/preview")
def preview_tuya_product_catalog_import(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Read a bounded public URL or uploaded text and return a non-persistent diff."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner": raise HTTPException(403, "owner_required")
    if set(payload) - {"url", "content", "content_base64", "filename"}:
        raise HTTPException(422, "product_import_payload_invalid")
    try:
        if payload.get("url"):
            text, content_type = _read_public_product_url(str(payload.get("url")))
            filename = ".html" if "html" in content_type else ".csv" if "csv" in content_type or "tab-separated" in content_type else ".xlsx" if "spreadsheet" in content_type or "excel" in content_type else ".json" if "json" in content_type else ""
        else:
            filename = str(payload.get("filename") or "")[:128]
            if payload.get("content_base64") is not None:
                encoded = payload.get("content_base64")
                if not isinstance(encoded, str) or len(encoded) > 2_700_000:
                    raise ValueError("product_import_source_too_large")
                try: text = base64.b64decode(encoded, validate=True)
                except (ValueError, base64.binascii.Error) as exc: raise ValueError("product_import_file_encoding_invalid") from exc
            else:
                text = payload.get("content")
        proposed = _parse_tuya_product_import(text, filename)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    current = hardware_integrations.public_config().get("tuya", {}).get("product_catalog", {})
    with db() as conn:
        known_rows = {str(row["product_code"]): dict(row) for row in conn.execute(
            "SELECT * FROM smart_product_catalog WHERE protocol='tuya'")}
    changes = []
    for product_id, profile in proposed.items():
        old = current.get(product_id)
        known = known_rows.get(product_id)
        status_value = "added" if old is None and known is None else "unchanged" if _tuya_product_import_equal(old, profile) else "changed"
        changes.append({"product_id": product_id, "status": status_value,
                        "current_name": (old.get("product_name") if isinstance(old, dict) else known.get("product_name", "") if known else ""),
                        "proposed_name": profile.get("product_name", ""),
                        "current_dps_count": (len(old.get("functions", []) + old.get("status_spec", [])) + len((old.get("dps_profile") or {}).get("dps", []))) if isinstance(old, dict) else 0,
                        "proposed_dps_count": len(profile.get("functions", []) + profile.get("status_spec", [])) + len((profile.get("dps_profile") or {}).get("dps", []))})
    return {"changes": changes, "profiles": proposed, "source_count": len(proposed), "unchanged_count": sum(1 for row in changes if row["status"] == "unchanged"), "persisted": False}


@app.post("/api/v1/integrations/tuya/product-catalog/apply")
def apply_tuya_product_catalog_import(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Apply only the accepted rows from an Owner-reviewed preview."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner": raise HTTPException(403, "owner_required")
        if set(payload) - {"profiles", "excluded_product_ids"} or not isinstance(payload.get("profiles"), dict) or not isinstance(payload.get("excluded_product_ids", []), list):
            raise HTTPException(422, "product_import_apply_payload_invalid")
        profiles = hardware_integrations._bounded_tuya_product_schemas(payload["profiles"])
        excluded = {str(value) for value in payload.get("excluded_product_ids", []) if isinstance(value, str)}
        accepted = {product_id: profile for product_id, profile in profiles.items() if product_id not in excluded}
        config = hardware_integrations.load_config()
        tuya = config.setdefault("tuya", {})
        existing = hardware_integrations._bounded_tuya_product_schemas(tuya.get("product_schemas"))
        existing.update(accepted)
        tuya["product_schemas"] = existing
        try:
            saved = hardware_integrations.save_config(config)
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "product_import_save_failed") from exc
        _persist_tuya_product_dps_map(conn, tuya.get("product_schemas", {}))
        _persist_tuya_pid_capabilities(conn, tuya.get("product_schemas", {}))
        audit(conn, session["user_id"], "hardware.tuya.product_catalog.import", "product-catalog", "success",
              {"accepted_count": len(accepted), "excluded_count": len(excluded)})
        return {"applied_count": len(accepted), "excluded_count": len(excluded), "product_schema_count": len(existing)}


@app.post("/api/v1/integrations/tuya/product-metadata")
def save_tuya_product_metadata(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Save owner-curated display name and functional kind for one immutable PID."""
    with db() as conn:
        _require_owner(session, conn)
        if not isinstance(payload, dict) or set(payload) != {"product_id", "product_name_pt", "device_kind"}:
            raise HTTPException(422, "tuya_product_metadata_invalid")
        product_id = payload.get("product_id")
        product_name = payload.get("product_name_pt")
        device_kind = payload.get("device_kind")
        if (not isinstance(product_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", product_id)
                or not isinstance(product_name, str) or len(product_name.strip()) > 160
                or not isinstance(device_kind, str) or device_kind not in hardware_integrations.TUYA_DEVICE_KINDS):
            raise HTTPException(422, "tuya_product_metadata_invalid")
        config = hardware_integrations.load_config()
        tuya = config.setdefault("tuya", {})
        metadata = tuya.setdefault("product_metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
            tuya["product_metadata"] = metadata
        metadata[product_id] = {"product_name_pt": product_name.strip(), "device_kind": device_kind}
        try:
            hardware_integrations.save_config(config)
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "tuya_product_metadata_save_failed") from exc
        affected = sum(1 for item in tuya.get("devices", []) if isinstance(item, dict)
                       and str(item.get("product_id") or "") == product_id)
        audit(conn, session["user_id"], "hardware.tuya.product_metadata", product_id, "success",
              {"device_kind": device_kind, "affected_devices": affected})
        return {"saved": True, "product_id": product_id, "product_name_pt": product_name.strip(),
                "device_kind": device_kind, "affected_device_count": affected}


@app.post("/api/v1/integrations/shelly/register")
def register_shelly_device(payload: dict[str, Any],
                           session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Identify a Shelly locally, verify its MAC, and add it to the shared inventory."""
    if set(payload) - {"name", "host", "mac", "username", "password", "device_type"}:
        raise HTTPException(422, "shelly_registration_payload_invalid")
    name = str(payload.get("name") or "").strip()
    device_type = str(payload.get("device_type") or "smart").strip().lower()[:64]
    if not name or len(name) > 120:
        raise HTTPException(422, "shelly_name_required")
    try:
        host = hardware_integrations._private_ip(payload.get("host"))
    except ValueError as exc:
        raise HTTPException(422, "shelly_private_ip_required") from exc
    if payload.get("mac") is not None:
        expected_mac = _inventory_mac(payload.get("mac"))
        if not expected_mac:
            raise HTTPException(422, "shelly_mac_invalid")
    else:
        expected_mac = ""
    username, password = payload.get("username", ""), payload.get("password", "")
    if (not isinstance(username, str) or not isinstance(password, str)
            or len(username) > 128 or len(password) > 256):
        raise HTTPException(422, "shelly_credentials_invalid")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    try:
        engine_key = _shelly_engine_key(host, expected_mac)
        reading = _smart_device_engine_command("shelly", engine_key,
            lambda: hardware_integrations.shelly_integration.identify_and_read(
                host, username=username, password=password))
    except (RuntimeError, OSError) as exc:
        raise HTTPException(502, "shelly_identification_failed") from exc
    mac = _inventory_mac(reading.get("mac"))
    if not mac:
        raise HTTPException(502, "shelly_mac_not_returned_by_device")
    if expected_mac and expected_mac != mac:
        raise HTTPException(409, "shelly_mac_does_not_match_device")
    shelly_device_id = f"shelly:{mac}"
    try:
        with db() as conn:
            actor = _revalidate_actor(conn, session, "manage_gateway")
            if actor["role"] != "owner":
                raise HTTPException(403, "owner_required")
            existing = conn.execute("SELECT device_id FROM shelly_devices WHERE mac=?", (mac,)).fetchone()
            if existing is None and conn.execute("SELECT COUNT(*) FROM shelly_devices").fetchone()[0] >= 100:
                raise HTTPException(409, "shelly_device_limit_reached")
            now = utcnow()
            capabilities = json.dumps(reading.get("capabilities", []), separators=(",", ":"))
            auth_ciphertext = shelly_credentials.seal(DATA_DIR, username, password)
            conn.execute("""INSERT INTO shelly_devices
                (device_id,mac,name,host,model,generation,device_type,protocol,firmware,capabilities_json,room,auth_ciphertext,enabled,created_at,updated_at,last_seen_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,'',?,1,?,?,?)
                ON CONFLICT(mac) DO UPDATE SET name=excluded.name,host=excluded.host,model=excluded.model,
                generation=excluded.generation,device_type=excluded.device_type,protocol=excluded.protocol,firmware=excluded.firmware,
                capabilities_json=excluded.capabilities_json,
                auth_ciphertext=CASE WHEN length(excluded.auth_ciphertext)>0 THEN excluded.auth_ciphertext ELSE shelly_devices.auth_ciphertext END,
                enabled=1,updated_at=excluded.updated_at,last_seen_at=excluded.last_seen_at""",
                (shelly_device_id, mac, name, host, str(reading.get("model") or "")[:120],
                 int(reading.get("generation") or 1), device_type, str(reading.get("protocol") or "")[:40],
                 str(reading.get("firmware") or "")[:80], capabilities, auth_ciphertext, now, now, now))
            central = _upsert_gateway_inventory_device(conn, provider="shelly", source_device_id=shelly_device_id,
                name=name, device_type=device_type, mac=mac, ip=host, manufacturer="Shelly",
                model=str(reading.get("model") or ""), status="confirmed", name_source="owner", replace_ip=True)
            _upsert_smart_product_catalog(conn, manufacturer="Shelly", protocol=str(reading.get("protocol") or "shelly"),
                product_code=str(reading.get("model") or ""), product_name=str(reading.get("model") or ""),
                device_kind=device_type, capabilities=reading.get("capabilities", []),
                source="shelly_device_identification", confidence="device_reported")
            audit(conn, session["user_id"], "smart_device.shelly.register", mac, "success", {
                "generation": reading.get("generation"), "protocol": reading.get("protocol"), "model": reading.get("model")})
            conn.commit()
    except HTTPException:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        LOG.warning("Shelly inventory registration failed (%s)", type(exc).__name__)
        raise HTTPException(500, "shelly_registration_failed") from exc
    return {"device": central, "reading": reading}


@app.post("/api/v1/integrations/shelly/name")
def rename_shelly_device(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Rename a Shelly device in the Gateway inventory without contacting hardware."""
    if not isinstance(payload, dict) or set(payload) not in ({"device_id", "name"}, {"device_id", "name", "room"}):
        raise HTTPException(422, "shelly_name_payload_invalid")
    device_id, name, room = payload.get("device_id"), payload.get("name"), payload.get("room")
    if (not isinstance(device_id, str) or len(device_id) > 140
            or not isinstance(name, str) or not name.strip() or len(name.strip()) > 120
            or (room is not None and (not isinstance(room, str) or len(room.strip()) > 120))):
        raise HTTPException(422, "shelly_name_invalid")
    with db() as conn:
        _require_owner(session, conn)
        if device_id.startswith("shelly-blu:"):
            mac = _inventory_mac(device_id.removeprefix("shelly-blu:"))
            cursor = conn.execute("UPDATE shelly_blu_devices SET name=?,updated_at=? WHERE mac=? AND enabled=1",
                                  (name.strip(), utcnow(), mac))
            provider, source_id = "shelly", f"shelly-blu:{mac}"
        else:
            if room is None:
                cursor = conn.execute("UPDATE shelly_devices SET name=?,updated_at=? WHERE device_id=? AND enabled=1",
                                      (name.strip(), utcnow(), device_id))
            else:
                cursor = conn.execute("UPDATE shelly_devices SET name=?,room=?,updated_at=? WHERE device_id=? AND enabled=1",
                                      (name.strip(), room.strip(), utcnow(), device_id))
            provider, source_id = "shelly", device_id
        if not cursor.rowcount:
            raise HTTPException(404, "shelly_device_not_found")
        conn.execute("UPDATE gateway_device_inventory SET name=?,name_source='owner',updated_at=? WHERE source_provider=? AND source_device_id=?",
                     (name.strip(), utcnow(), provider, source_id))
        audit(conn, session["user_id"], "hardware.shelly.rename", device_id, "success", {})
    return {"saved": True, "device_id": device_id, "name": name.strip(), **({"room": room.strip()} if room is not None else {})}


@app.post("/api/v1/integrations/shelly/read")
def read_shelly_devices(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Return Gateway-engine snapshots; this API never initiates device I/O."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        shelly_rows = [dict(row) for row in conn.execute(
            "SELECT device_id,name,room,host,mac,model,generation,protocol,firmware,device_type FROM shelly_devices WHERE enabled=1 ORDER BY name COLLATE NOCASE")]
        blu_rows = [dict(row) for row in conn.execute(
            "SELECT mac,name,model,device_type,bridge_mac,bridge_host,last_rssi,values_json,last_seen_at FROM shelly_blu_devices WHERE enabled=1 ORDER BY name COLLATE NOCASE")]
        _sync_gateway_device_inventory(conn, hardware_integrations.load_config())
        audit(conn, session["user_id"], "smart_device.shelly.read", "shelly_devices", "success",
              {"device_count": len(shelly_rows) + len(blu_rows), "source": "gateway_device_engine",
               "device_io_started": False, "commands_sent": False})
        conn.commit()

    snapshot = _smart_engine_snapshot().get("devices", {})
    now = time.time()
    readings: list[dict[str, Any]] = []
    for device in shelly_rows:
        engine = snapshot.get(f"shelly:{device['device_id']}", {})
        if not isinstance(engine, dict):
            engine = {}
        status = engine.get("status")
        status = status if isinstance(status, dict) else {}
        last_success = engine.get("last_success_at")
        try:
            age = max(0.0, now - float(last_success)) if last_success is not None else None
            latency_ms = max(1.0, float(engine.get("latency_ms") or 500.0))
        except (TypeError, ValueError):
            age, latency_ms = None, 500.0
        online = age is not None and age <= 5.0 * latency_ms / 1000.0
        reading = {**status, **device,
                   "manufacturer": "Shelly", "device_id": device["device_id"],
                   "connection_state": "connected" if online else ("pending" if age is None else "failed"),
                   "reason": None if online else (engine.get("last_attempt_error") or "device_engine_waiting_for_lan"),
                   "observed_at": engine.get("observed_at", last_success),
                   "latency_ms": engine.get("latency_ms"), "age_seconds": age,
                   "source": engine.get("source", "SHELLY_LAN"), "device_engine": True,
                   "command_sent": False}
        readings.append(reading)

    # Shelly BLU sensors are passive Bluetooth advertisements, not independent
    # LAN endpoints. Serve their last Gateway-persisted observations without
    # scanning bridges as a side effect of opening this API.
    for item in blu_rows:
        try:
            values = json.loads(item.get("values_json") or "[]")
            if not isinstance(values, list):
                values = []
        except (TypeError, ValueError):
            values = []
        readings.append({"device_id": f"shelly-blu:{_inventory_mac(item.get('mac'))}",
                         "name": item.get("name"), "model": item.get("model"),
                         "mac": _inventory_mac(item.get("mac")), "host": item.get("bridge_host"),
                         "manufacturer": "Shelly", "protocol": "shelly_blu_bthome",
                         "connection_state": "connected" if item.get("last_seen_at") else "pending",
                         "bthome_values": values, "rssi": item.get("last_rssi"),
                         "bridge_mac": item.get("bridge_mac"), "observed_at": item.get("last_seen_at"),
                         "source": "gateway_cached_bluetooth", "device_engine": True,
                         "command_sent": False})
    connected = sum(item.get("connection_state") == "connected" for item in readings)
    return {"devices": readings, "device_count": len(readings), "connected_count": connected,
            "observed_at": now, "source": "gateway_device_engine", "cloud_used": False,
            "device_io_started": False, "commands_sent": False}


def _vintage_device_credentials(device_id: str, session: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        row = conn.execute("SELECT * FROM shelly_devices WHERE device_id=? AND enabled=1", (device_id,)).fetchone()
    if not row:
        raise HTTPException(404, "shelly_device_not_found")
    device = dict(row)
    identity = " ".join(str(device.get(key) or "") for key in ("model", "device_type")).lower()
    if int(device.get("generation") or 0) != 1 or not ("vintage" in identity or "shvin-1" in identity):
        raise HTTPException(422, "shelly_vintage_gen1_required")
    try:
        credentials = shelly_credentials.open_credentials(DATA_DIR, device.get("auth_ciphertext"))
        device["host"] = hardware_integrations._private_ip(device.get("host"))
    except ValueError as exc:
        raise HTTPException(409, "shelly_credentials_or_host_unavailable") from exc
    return device, credentials


@app.get("/api/v1/integrations/shelly/{device_id}/settings")
def read_shelly_vintage_settings(device_id: str, section: str,
                                session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    device, credentials = _vintage_device_credentials(device_id, session)
    try:
        settings = hardware_integrations.shelly_integration.read_vintage_settings(
            device["host"], section, username=credentials.get("username", ""), password=credentials.get("password", ""))
    except (RuntimeError, OSError, ValueError) as exc:
        raise HTTPException(502, str(exc)[:100]) from exc
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        audit(conn, actor["user_id"], "smart_device.shelly.settings.read", device_id, "success", {"section": section})
        conn.commit()
    return {"device_id": device_id, "section": section, "settings": settings}


@app.post("/api/v1/integrations/shelly/{device_id}/settings")
def write_shelly_vintage_settings(device_id: str, payload: dict[str, Any],
                                  session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != {"section", "values"} or not isinstance(payload.get("section"), str) or not isinstance(payload.get("values"), dict):
        raise HTTPException(422, "shelly_settings_payload_invalid")
    device, credentials = _vintage_device_credentials(device_id, session)
    try:
        result = hardware_integrations.shelly_integration.update_vintage_settings(
            device["host"], payload["section"], payload["values"],
            username=credentials.get("username", ""), password=credentials.get("password", ""))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(502, str(exc)[:100]) from exc
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        audit(conn, actor["user_id"], "smart_device.shelly.settings.write", device_id, "success",
              {"section": payload["section"], "fields": sorted(payload["values"].keys())})
        conn.commit()
    return {"device_id": device_id, "section": payload["section"], "saved": True, "device_response": result}


@app.post("/api/v1/integrations/shelly/discover")
def discover_shelly_devices(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Return Shelly devices found by the existing attached-LAN scanner, without persisting them."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
    try:
        report = network_scanner.scan_attached_networks()
        _enrich_shelly_scan(report)
    except Exception as exc:
        LOG.warning("Shelly LAN discovery failed (%s)", type(exc).__name__)
        raise HTTPException(502, "shelly_discovery_failed") from exc
    found = []
    for item in report.get("hosts", []):
        evidence = " ".join(str(item.get(key) or "") for key in ("manufacturer", "model", "friendly_name", "hostname"))
        if not re.search(r"shelly", evidence, re.I) or not item.get("ip"):
            continue
        found.append({key: item.get(key) for key in ("ip", "mac", "mac_source", "manufacturer", "model",
                      "friendly_name", "hostname", "shelly_generation", "protocol", "shelly_firmware",
                      "discovery_methods", "identity_conflict") if item.get(key) is not None})
    found.sort(key=lambda item: str(item.get("ip") or ""))
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        for item in found:
            if str(item.get("manufacturer") or "").casefold() == "shelly" and item.get("model"):
                _upsert_smart_product_catalog(conn, manufacturer="Shelly", protocol=str(item.get("protocol") or "shelly"),
                    product_code=str(item["model"]), product_name=str(item["model"]),
                    device_kind="smart", capabilities=[], source="shelly_lan_discovery", confidence="discovered_unverified")
        audit(conn, session["user_id"], "smart_device.shelly.discover", "lan", "success", {
            "scanned_count": report.get("scanned_count", 0), "found_count": len(found),
            "cloud_used": False, "devices_registered": False})
        conn.commit()
        return {"devices": found, "device_count": len(found), "scanned_count": report.get("scanned_count", 0),
                "networks": report.get("networks", []), "source": "attached_lan_scanner", "cloud_used": False,
                "registered": False}


@app.post("/api/v1/integrations/shelly/{device_id}/switch")
def command_shelly_switch(device_id: str, payload: dict[str, Any],
                          session: dict[str, Any] = Depends(require_permission("operate"))) -> dict[str, Any]:
    """Send one idempotent relay target state and verify it with a fresh local read."""
    if set(payload) - {"channel", "on"} or not isinstance(payload.get("on"), bool):
        raise HTTPException(422, "shelly_switch_command_invalid")
    channel = payload.get("channel", 0)
    if isinstance(channel, bool) or not isinstance(channel, int) or not 0 <= channel <= 31:
        raise HTTPException(422, "shelly_switch_channel_invalid")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "operate")
        if actor["role"] not in {"owner", "admin", "operator"}:
            raise HTTPException(403, "permission_denied")
        config = hardware_integrations.load_config()
        device = conn.execute("SELECT * FROM shelly_devices WHERE device_id=? AND enabled=1", (device_id,)).fetchone()
        if not device:
            raise HTTPException(404, "shelly_device_not_found")
        device = dict(device)
        try:
            device.update(shelly_credentials.open_credentials(DATA_DIR, device.get("auth_ciphertext")))
        except ValueError as exc:
            raise HTTPException(409, "shelly_credentials_unavailable") from exc
        host = str(device.get("host") or "")
        try:
            host = hardware_integrations._private_ip(host)
        except ValueError as exc:
            raise HTTPException(422, "shelly_private_ip_required") from exc
        command_id = str(uuid.uuid4())
        occurred_at = utcnow()
        conn.execute("INSERT INTO shelly_command_history(command_id,device_id,channel_id,requested_on,command_state,occurred_at) VALUES(?,?,?,?,?,?)",
                     (command_id, device_id, channel, int(payload["on"]), "PENDING", occurred_at))
        conn.commit()
        try:
            result = _smart_device_engine_command("shelly", device_id, lambda: hardware_integrations.shelly_integration.control_switch(
                host, int(device.get("generation") or 0), channel, payload["on"],
                username=str(device.get("username") or ""), password=str(device.get("password") or "")))
            state = str(result.get("command_state") or "UNKNOWN")
            observed = result.get("observed_on")
            completed_at = utcnow()
            conn.execute("UPDATE shelly_command_history SET command_state=?,observed_on=?,completed_at=? WHERE command_id=?",
                         (state, int(observed) if isinstance(observed, bool) else None, completed_at, command_id))
            audit(conn, session["user_id"], "smart_device.shelly.switch", device_id,
                  "confirmed" if state == "CONFIRMED" else "accepted_unconfirmed",
                  {"command_id": command_id, "channel": channel, "requested_on": payload["on"],
                   "observed_on": observed if isinstance(observed, bool) else None})
            conn.commit()
            return {"command_id": command_id, "command_state": state,
                    "command_accepted": bool(result.get("command_accepted")),
                    "command_confirmed": state == "CONFIRMED", "requested_on": payload["on"],
                    "observed_on": observed if isinstance(observed, bool) else None,
                    "device_command_latency_ms": result.get("device_command_latency_ms"),
                    "observed_at": result.get("observed_at")}
        except (RuntimeError, OSError, ValueError) as exc:
            conn.execute("UPDATE shelly_command_history SET command_state='FAILED',completed_at=? WHERE command_id=?",
                         (utcnow(), command_id))
            audit(conn, session["user_id"], "smart_device.shelly.switch", device_id, "failed",
                  {"command_id": command_id, "channel": channel, "reason": str(exc)[:100]})
            conn.commit()
            raise HTTPException(502, "shelly_command_failed") from exc


@app.post("/api/v1/integrations/shelly/{device_id}/light")
def command_shelly_light(device_id: str, payload: dict[str, Any],
                          session: dict[str, Any] = Depends(require_permission("operate"))) -> dict[str, Any]:
    """Set a Shelly light property; the device engine confirms it on its next sample."""
    allowed = {"component", "channel", "on", "brightness", "rgb", "white", "color_temperature"}
    if not isinstance(payload, dict) or set(payload) - allowed or not payload.get("component"):
        raise HTTPException(422, "shelly_light_command_invalid")
    component, channel = payload.get("component"), payload.get("channel", 0)
    if component not in {"light", "rgb", "rgbw", "cct", "color"}:
        raise HTTPException(422, "shelly_light_component_invalid")
    if isinstance(channel, bool) or not isinstance(channel, int) or not 0 <= channel <= 31:
        raise HTTPException(422, "shelly_light_channel_invalid")
    values = {key: payload[key] for key in ("on", "brightness", "rgb", "white", "color_temperature") if key in payload}
    if not values:
        raise HTTPException(422, "shelly_light_command_empty")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "operate")
        if actor["role"] not in {"owner", "admin", "operator"}:
            raise HTTPException(403, "permission_denied")
        row = conn.execute("SELECT * FROM shelly_devices WHERE device_id=? AND enabled=1", (device_id,)).fetchone()
    if not row:
        raise HTTPException(404, "shelly_device_not_found")
    device = dict(row)
    try:
        credentials = shelly_credentials.open_credentials(DATA_DIR, device.get("auth_ciphertext"))
        host = hardware_integrations._private_ip(device.get("host"))
        result = _smart_device_engine_command("shelly", device_id, lambda: hardware_integrations.shelly_integration.control_light(
            host, int(device.get("generation") or 0), str(component), channel,
            username=str(credentials.get("username") or ""), password=str(credentials.get("password") or ""), **values))
    except (RuntimeError, OSError, ValueError) as exc:
        with db() as conn:
            actor = _revalidate_actor(conn, session, "operate")
            audit(conn, session["user_id"], "smart_device.shelly.light", device_id, "failed",
                  {"component": component, "channel": channel, "reason": str(exc)[:100]})
            conn.commit()
        raise HTTPException(502, "shelly_light_command_failed") from exc
    with db() as conn:
        actor = _revalidate_actor(conn, session, "operate")
        audit(conn, session["user_id"], "smart_device.shelly.light", device_id,
              "confirmed" if result.get("command_confirmed") else "accepted_unconfirmed",
              {"component": component, "channel": channel, "requested": values,
               "command_state": result.get("command_state")})
        conn.commit()
    return {"device_id": device_id, "component": component, "channel": channel,
            "command_accepted": result.get("command_accepted", False),
            "command_confirmed": result.get("command_confirmed", False),
            "command_state": result.get("command_state", "UNKNOWN"),
            "device_command_latency_ms": result.get("device_command_latency_ms"),
            "observed_at": None}


@app.post("/api/v1/network/scan")
def scan_local_network(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Scan attached private networks and refresh saved Tuya IPs for unique MAC/IP matches."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        try:
            report = network_scanner.scan_attached_networks(include_nmap=True)
            _enrich_shelly_scan(report)
            # The general LAN scan must not wait on BLE bridge scans. Those can
            # take up to 30 seconds per bridge; explicit bridge discovery owns
            # that work. Show only observations collected by a recent explicit scan.
            report["blu_devices"] = _recent_shelly_blu_scan_observations(conn)
            report["blu_bridges"] = []
            report["blu_scan_source"] = "recent_observations_only"
            report.setdefault("networks", [])
            report.setdefault("skipped_networks", [])
            report.setdefault("scanned_count", 0)
            report.setdefault("responsive_count", len(report.get("hosts", [])))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            LOG.warning("Local network scan failed (%s)", type(exc).__name__)
            raise HTTPException(502, "local_network_scan_failed") from exc
        except Exception as exc:
            LOG.exception("Unexpected local network scan failure")
            raise HTTPException(502, "local_network_scan_failed") from exc
        config = hardware_integrations.load_config()
        identities: dict[str, list[dict[str, str]]] = {}
        tuya = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
        for device in tuya.get("devices", []):
            if not isinstance(device, dict) or not isinstance(device.get("device_id"), str):
                continue
            mac = hardware_integrations._tuya_normalize_mac(device.get("local_mac"))
            mac = ":".join(mac[index:index + 2] for index in range(0, 12, 2)) if mac else ""
            if re.fullmatch(MAC_RE, mac):
                identities.setdefault(mac, []).append({"device_id": device["device_id"],
                    "name": str(device.get("name") or "Tuya")[:120], "provider": "tuya",
                    "device_type": (str(device.get("device_kind") or "tuya") if str(device.get("device_kind") or "unknown") in hardware_integrations.TUYA_DEVICE_KINDS and device.get("device_kind") != "unknown" else "tuya")[:48],
                    "manufacturer": str(device.get("manufacturer") or "")[:120],
                    "model": str(device.get("model") or device.get("product_name") or "")[:120]})
        for provider, device_type, default_name in (("deye", "inverter", "Deye inverter"),
                                                     ("antminer", "miner", "Antminer"),
                                                     ("tesla", "vehicle", "Tesla")):
            item = config.get(provider, {}) if isinstance(config.get(provider), dict) else {}
            compact_mac = hardware_integrations._tuya_normalize_mac(item.get("local_mac"))
            mac = ":".join(compact_mac[index:index + 2] for index in range(0, 12, 2)) if compact_mac else ""
            if re.fullmatch(MAC_RE, mac):
                identities.setdefault(mac, []).append({"device_id": f"{provider}:main",
                    "name": str(item.get("name") or item.get("model") or default_name)[:120],
                    "provider": provider, "device_type": device_type,
                    "manufacturer": str(item.get("manufacturer") or "")[:120],
                    "model": str(item.get("model") or "")[:120]})
        shelly_devices = [dict(row) for row in conn.execute("SELECT * FROM shelly_devices WHERE enabled=1")]
        shelly_by_mac = {_inventory_mac(item.get("mac")): item for item in shelly_devices if _inventory_mac(item.get("mac"))}
        conflicted_macs = {_inventory_mac(item.get("mac"))
                           for item in report.get("mac_ip_conflicts", []) if isinstance(item, dict)}
        ips_by_mac: dict[str, set[str]] = {}
        for host in report.get("hosts", []):
            mac = _inventory_mac(host.get("mac"))
            dhcp_mac = _inventory_mac(host.get("dhcp_mac"))
            ip = str(host.get("ip") or "").strip()
            if ip and dhcp_mac:
                ips_by_mac.setdefault(dhcp_mac, set()).add(ip)
            if mac:
                if ip and not host.get("mac_ip_conflict"):
                    ips_by_mac.setdefault(mac, set()).add(ip)
                for candidate in host.get("ip_candidates", []):
                    if isinstance(candidate, str) and candidate:
                        ips_by_mac.setdefault(mac, set()).add(candidate)
        for item in shelly_devices:
            mac = _inventory_mac(item.get("mac"))
            if mac:
                identities.setdefault(mac, []).append({"device_id": str(item.get("device_id") or "")[:128],
                    "name": str(item.get("name") or "Smart device")[:120], "provider": "shelly",
                    "device_type": "smart", "manufacturer": "Shelly", "model": str(item.get("model") or "")[:120]})
        now = utcnow()
        for mac, refs in identities.items():
            preferred = refs[0]
            conn.execute("""INSERT INTO network_device_inventory
                (mac,name,device_type,source_provider,source_device_id,created_at,updated_at,last_seen_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(mac) DO UPDATE SET
                source_provider=CASE WHEN network_device_inventory.source_provider='' THEN excluded.source_provider ELSE network_device_inventory.source_provider END,
                source_device_id=CASE WHEN network_device_inventory.source_device_id='' THEN excluded.source_device_id ELSE network_device_inventory.source_device_id END,
                device_type=CASE WHEN network_device_inventory.device_type='unknown' THEN excluded.device_type ELSE network_device_inventory.device_type END,
                name=CASE WHEN network_device_inventory.name='' THEN excluded.name ELSE network_device_inventory.name END,
                updated_at=excluded.updated_at""",
                (mac, preferred["name"], preferred["device_type"], preferred["provider"],
                 preferred["device_id"], now, now, ""))
        for mac, device in shelly_by_mac.items():
            candidates = ips_by_mac.get(mac, set())
            if mac not in conflicted_macs and len(candidates) == 1:
                current_ip = next(iter(candidates))
                try:
                    current_ip = hardware_integrations._private_ip(current_ip)
                except ValueError:
                    continue
                if current_ip != device.get("host"):
                    conn.execute("UPDATE shelly_devices SET host=?,updated_at=?,last_seen_at=? WHERE mac=? AND enabled=1",
                                 (current_ip, now, now, mac))
                    conn.execute("UPDATE gateway_device_inventory SET last_ip=?,updated_at=?,last_seen_at=? WHERE mac=? AND source_provider='shelly'",
                                 (current_ip, now, now, mac))
        _sync_gateway_device_inventory(conn, config)
        stored = {row["mac"]: dict(row) for row in conn.execute("SELECT * FROM network_device_inventory")}
        tuya_devices = tuya.get("devices", []) if isinstance(tuya.get("devices"), list) else []
        tuya_by_mac: dict[str, list[dict[str, Any]]] = {}
        for device in tuya_devices:
            if not isinstance(device, dict):
                continue
            mac = _inventory_mac(device.get("local_mac") or device.get("mac") or device.get("mac_address"))
            if mac:
                tuya_by_mac.setdefault(mac, []).append(device)
        configured_ip_updates = 0
        ambiguous_configured_macs = 0
        for mac, devices_for_mac in tuya_by_mac.items():
            candidates = ips_by_mac.get(mac, set())
            if mac in conflicted_macs or len(candidates) != 1 or len(devices_for_mac) != 1:
                if mac in ips_by_mac and (mac in conflicted_macs or len(candidates) != 1 or len(devices_for_mac) != 1):
                    ambiguous_configured_macs += 1
                continue
            observed_ip = next(iter(candidates))
            try:
                observed_ip = hardware_integrations._private_ip(observed_ip)
            except ValueError:
                continue
            if devices_for_mac[0].get("local_ip") != observed_ip:
                devices_for_mac[0]["local_ip"] = observed_ip
                configured_ip_updates += 1
        if configured_ip_updates:
            hardware_integrations.save_config(config)
        report["configured_ip_update_count"] = configured_ip_updates
        report["ambiguous_configured_mac_count"] = ambiguous_configured_macs
        for host in report["hosts"]:
            mac = _inventory_mac(host.get("mac"))
            candidates = sorted(ips_by_mac.get(mac, set()))
            if mac and (len(candidates) > 1 or mac in conflicted_macs):
                host["mac_ip_conflict"] = True
                host["ip_candidates"] = candidates or list(host.get("ip_candidates", []))
                host["mac_ip_shared"] = True
        for host in report["hosts"]:
            mac = _inventory_mac(host.get("dhcp_mac") or host.get("mac"))
            inventory = stored.get(mac)
            refs = identities.get(mac, [])
            central = conn.execute("SELECT * FROM gateway_device_inventory WHERE mac=? LIMIT 1", (mac,)).fetchone() if mac else None
            if central:
                matches = [{"name": central["name"], "device_id": central["source_device_id"] or None,
                            "provider": central["source_provider"] or "local", "device_type": central["device_type"],
                            "manufacturer": central["manufacturer"], "model": central["model"], "local_mac": mac,
                            "inventory_key": central["device_key"], "confirmation_status": central["confirmation_status"]}]
            elif refs:
                # Configured cloud-synced devices are the canonical labels when
                # their saved MAC matches. Preserve multiple references rather
                # than silently selecting the first configured device.
                matches = [{**item, "local_mac": mac} for item in refs]
            elif inventory:
                matches = [{"name": inventory["name"], "device_id": inventory["source_device_id"] or None,
                            "provider": inventory["source_provider"] or "local",
                            "device_type": inventory["device_type"],
                            "manufacturer": inventory["manufacturer"], "model": inventory["model"],
                            "local_mac": mac}]
            else:
                matches = []
            host["matched_devices"] = matches
            if matches:
                primary = matches[0]
                if not host.get("friendly_name"):
                    host["friendly_name"] = primary.get("name") or ""
                if not host.get("manufacturer"):
                    host["manufacturer"] = primary.get("manufacturer") or ""
                if not host.get("model"):
                    host["model"] = primary.get("model") or ""
            if inventory and mac:
                if host.get("mac_ip_conflict"):
                    conn.execute("UPDATE network_device_inventory SET last_seen_at=?,updated_at=? WHERE mac=?",
                                 (now, now, mac))
                else:
                    try:
                        observed_ip = hardware_integrations._private_ip(str(host.get("ip") or ""))
                    except ValueError:
                        observed_ip = ""
                    conn.execute("UPDATE network_device_inventory SET last_seen_at=?,last_ip=CASE WHEN ?<>'' THEN ? ELSE last_ip END,updated_at=? WHERE mac=?",
                                 (now, observed_ip, observed_ip, now, mac))
            if central and mac:
                if host.get("mac_ip_conflict"):
                    conn.execute("UPDATE gateway_device_inventory SET last_seen_at=?,updated_at=? WHERE device_key=?",
                                 (now, now, central["device_key"]))
                else:
                    try:
                        observed_ip = hardware_integrations._private_ip(str(host.get("ip") or ""))
                    except ValueError:
                        observed_ip = ""
                    if observed_ip:
                        conn.execute("UPDATE gateway_device_inventory SET last_ip=?,last_seen_at=?,updated_at=? WHERE device_key=?",
                                     (observed_ip, now, now, central["device_key"]))
        audit(conn, session["user_id"], "network.local_scan", "local_network", "success", {
            "scanned_count": report["scanned_count"], "responsive_count": report["responsive_count"],
            "network_count": len(report["networks"]), "skipped_network_count": len(report["skipped_networks"]),
            "blu_device_count": len(report.get("blu_devices", [])), "blu_bridge_count": len(report.get("blu_bridges", [])),
        })
        conn.commit()
        return report


def _tuya_auto_link_by_local_key(tuya: dict[str, Any], *, ip: str, mac: str, name: str,
                                product_id: str, model: str = "") -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    """Associate a discovered LAN endpoint to one synced Tuya identity by read-only DPS authentication.

    Tuya local keys never leave Gateway config. A candidate is accepted only when
    its device ID/key pair returns a non-empty DPS status from this exact IP.
    """
    devices = [item for item in tuya.get("devices", []) if isinstance(item, dict)
               and isinstance(item.get("device_id"), str) and item.get("local_key")]
    if not devices:
        return "no_local_key", None, None
    norm = lambda value: "".join(ch.casefold() for ch in str(value or "") if ch.isalnum())
    ip_matches = [item for item in devices if str(item.get("local_ip") or item.get("ip") or "") == ip]
    pid_matches = [item for item in devices if product_id and str(item.get("product_id") or "") == product_id]
    model_key = norm(model)
    model_matches = [item for item in devices if model_key and model_key in norm(item.get("product_name") or item.get("name"))]
    # Never test a random home's other local keys against this endpoint. Use
    # only inventory rows with an exact product ID, IP, or model association.
    strong_matches = pid_matches or ip_matches or model_matches
    if not strong_matches:
        return "no_matching_cloud_device", None, None
    ordered = list(dict.fromkeys(item["device_id"] for item in strong_matches))
    if len(ordered) > 12:
        return "too_many_cloud_candidates", None, None
    by_id = {item["device_id"]: item for item in devices}
    candidates = [by_id[device_id] for device_id in ordered]
    matched: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    saw_protocol_response = False
    for original in candidates:
        candidate = {**original, "local_ip": ip, "local_mac": mac}
        try:
            reading = hardware_integrations._tuya_local_status(candidate)
        except (RuntimeError, ValueError, OSError, TypeError):
            continue
        if reading.get("connection_state") == "local_responded" and reading.get("status"):
            saw_protocol_response = True
            matched.append((original, candidate, reading))
            if len(matched) > 1:
                return "ambiguous_key_match", None, None
    if len(matched) != 1:
        return ("ambiguous_key_match" if saw_protocol_response else "no_matching_cloud_device",
                None, None)
    original, candidate, reading = matched[0]
    original.update({
        "local_ip": ip,
        "local_mac": mac,
        "local_protocol": candidate.get("local_protocol") or reading.get("local_protocol"),
        "local_control_state": "ready",
        "local_verified": True,
        "name": name,
        "name_source": "local",
        "local_name": name,
        "current_status": reading["status"],
        "last_status_at": int(time.time()),
    })
    if product_id and not original.get("product_id"):
        original["product_id"] = product_id
    return "verified", original, reading


@app.post("/api/v1/network/devices/save")
def save_local_network_device(payload: dict[str, Any],
                              session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Verify a fresh IP/MAC pair and add or update its shared inventory identity."""
    allowed = {"mac", "name", "device_type", "manufacturer", "model", "product_id", "ip"}
    if not isinstance(payload, dict) or set(payload) - allowed or not {"mac", "name", "device_type"}.issubset(payload):
        raise HTTPException(422, "network_device_payload_invalid")
    mac = str(payload.get("mac") or "").strip().upper()
    name = str(payload.get("name") or "").strip()
    device_type = str(payload.get("device_type") or "unknown").strip().lower()
    manufacturer = str(payload.get("manufacturer") or "").strip()[:120]
    model = str(payload.get("model") or "").strip()[:120]
    product_id = str(payload.get("product_id") or "").strip()[:128]
    requested_ip = str(payload.get("ip") or "").strip()
    if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", mac):
        raise HTTPException(422, "network_device_mac_invalid")
    if not name or len(name) > 120 or len(device_type) > 64:
        raise HTTPException(422, "network_device_name_or_type_invalid")
    if requested_ip:
        try:
            requested_ip = hardware_integrations._private_ip(requested_ip)
        except ValueError as exc:
            raise HTTPException(422, "network_device_ip_invalid") from exc
    if not manufacturer:
        manufacturer = "Não identificado"
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        try:
            report = network_scanner.scan_attached_networks()
            _enrich_shelly_scan(report)
        except Exception as exc:
            LOG.warning("Network device verification failed (%s)", type(exc).__name__)
            raise HTTPException(502, "network_device_verification_failed") from exc
        matching_hosts = [item for item in report.get("hosts", [])
                          if mac in {str(item.get("mac") or "").strip().upper(),
                                     str(item.get("dhcp_mac") or "").strip().upper()}]
        if not matching_hosts:
            raise HTTPException(409, "network_device_not_seen_in_current_scan")
        if requested_ip and not any(str(item.get("ip") or "") == requested_ip for item in matching_hosts):
            raise HTTPException(409, "network_device_ip_mac_not_confirmed")
        host = matching_hosts[0]
        observed_ips = {str(item.get("ip") or "").strip() for item in matching_hosts if item.get("ip")}
        for item in matching_hosts:
            if str(item.get("dhcp_mac") or "").strip().upper() != mac:
                observed_ips.update(value for value in item.get("ip_candidates", []) if isinstance(value, str) and value)
        conflicted_macs = {str(item.get("mac") or "").strip().upper()
                           for item in report.get("mac_ip_conflicts", []) if isinstance(item, dict)}
        dhcp_identity_confirmed = any(str(item.get("dhcp_mac") or "").strip().upper() == mac for item in matching_hosts)
        ambiguous_ip = (not dhcp_identity_confirmed and (mac in conflicted_macs or any(item.get("mac_ip_conflict") for item in matching_hosts))) or len(observed_ips) > 1
        # Persist the identity/name even if the active scan reports more than
        # one candidate IP. Never pick one implicitly; a later unique scan may
        # refresh the address. An explicit IP still has to match this scan.
        current_ip = ""
        if not ambiguous_ip and host.get("ip"):
            try:
                current_ip = hardware_integrations._private_ip(str(host["ip"]))
            except ValueError:
                current_ip = ""
        config = hardware_integrations.load_config()
        tuya = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
        matching_tuya = [item for item in tuya.get("devices", []) if isinstance(item, dict)
                         and str(item.get("local_mac") or "").strip().upper() == mac]
        known_product_ids = {str(item.get("product_id") or "").strip() for item in matching_tuya if item.get("product_id")}
        if len(known_product_ids) > 1 or (product_id and known_product_ids and product_id not in known_product_ids):
            raise HTTPException(409, "tuya_product_id_conflicts_with_mac_inventory")
        if not product_id and len(known_product_ids) == 1:
            product_id = next(iter(known_product_ids))
        tuya_association = None
        tuya_device_id = ""
        if manufacturer.casefold() in {"tuya", "moes"} and current_ip:
            if not any(isinstance(item.get("local_key"), str) and len(item.get("local_key", "")) >= 8
                       for item in matching_tuya):
                # Refresh the configured Tuya cloud inventory on save so a
                # synced local key can be tested automatically. Failure leaves
                # the network identity saved with a clear connection status.
                if tuya.get("client_id") and tuya.get("client_secret") and tuya.get("uid"):
                    try:
                        synced = hardware_integrations.synchronize_tuya_devices(tuya)
                        old_by_id = {item.get("device_id"): item for item in tuya.get("devices", [])
                                     if isinstance(item, dict) and item.get("device_id")}
                        imported = {item["device_id"]: {**old_by_id.get(item["device_id"], {}), **item}
                                    for item in synced.get("devices", [])
                                    if isinstance(item, dict) and item.get("device_id")}
                        # Cloud sync is an enrichment step, never a destructive
                        # replacement of local keys or local DPS overrides.
                        for device_id, old in old_by_id.items():
                            if device_id not in imported:
                                imported[device_id] = old
                            else:
                                for field in ("local_key", "local_mac", "local_ip", "local_protocol",
                                              "local_dps_map", "handler_value_mappings",
                                              "handler_initial_status_mappings", "handler_type_overrides"):
                                    if old.get(field) and not imported[device_id].get(field):
                                        imported[device_id][field] = old[field]
                        tuya["devices"] = list(imported.values())
                        tuya["product_schemas"] = synced.get("product_schemas", tuya.get("product_schemas", {}))
                        tuya["category_schemas"] = synced.get("category_schemas", tuya.get("category_schemas", {}))
                        config["tuya"] = tuya
                        hardware_integrations.save_config(config)
                        matching_tuya = [item for item in tuya.get("devices", []) if isinstance(item, dict)
                                         and str(item.get("local_mac") or "").strip().upper() == mac]
                    except (ValueError, RuntimeError, OSError) as exc:
                        tuya_association = {"state": "cloud_sync_unavailable", "reason": str(exc)[:80]}
            if not any(isinstance(item.get("local_key"), str) and len(item.get("local_key", "")) >= 8
                       for item in matching_tuya):
                if tuya_association is None:
                    association_state, matched_tuya, matched_reading = _tuya_auto_link_by_local_key(
                        tuya, ip=current_ip, mac=mac, name=name, product_id=product_id, model=model)
                    if association_state == "verified" and matched_tuya:
                        matching_tuya = [matched_tuya]
                        tuya_device_id = str(matched_tuya.get("device_id") or "")
                        if matched_tuya.get("product_id"):
                            product_id = str(matched_tuya["product_id"])
                        tuya_association = {"state": "verified", "device_id": tuya_device_id,
                                            "reading": matched_reading}
                    else:
                        tuya_association = {"state": association_state}
            elif len(matching_tuya) == 1:
                # A direct MAC match still needs a real DPS read before control
                # readiness is reported; this never sends a command.
                matched_tuya = matching_tuya[0]
                probe_device = {**matched_tuya, "local_ip": current_ip, "local_mac": mac}
                try:
                    matched_reading = hardware_integrations._tuya_local_status(probe_device)
                except (RuntimeError, ValueError, OSError, TypeError):
                    matched_reading = None
                if matched_reading and matched_reading.get("status"):
                    matched_tuya.update({"local_ip": current_ip, "local_mac": mac,
                                         "local_protocol": probe_device.get("local_protocol"),
                                         "local_control_state": "ready", "local_verified": True,
                                         "name": name, "name_source": "local", "local_name": name,
                                         "current_status": matched_reading["status"],
                                         "last_status_at": int(time.time())})
                    tuya_device_id = str(matched_tuya.get("device_id") or "")
                    tuya_association = {"state": "verified", "device_id": tuya_device_id,
                                        "reading": matched_reading}
                else:
                    tuya_association = {"state": "dps_read_failed"}
        shelly_detected = str(host.get("manufacturer") or "").casefold() == "shelly" and host.get("protocol") in {"shelly_rpc", "shelly_http_gen1"}
        provider = "tuya" if len(matching_tuya) == 1 else "shelly" if shelly_detected else ""
        provider_device_id = str(matching_tuya[0].get("device_id") or "") if provider == "tuya" else f"shelly:{mac}" if provider == "shelly" else ""
        tuya_probe = None
        if manufacturer.casefold() in {"tuya", "moes"} and current_ip:
            # Read-only TCP check: confirms local Tuya service reachability,
            # but does not claim that DPS authentication/read succeeded.
            try:
                tuya_probe = hardware_integrations.probe_tuya_lan_reachability(current_ip)
            except Exception as exc:
                tuya_probe = {"state": "failed", "host": current_ip,
                              "reason": f"tuya_lan_probe_failed:{type(exc).__name__}"}
        now = utcnow()
        previous = conn.execute("SELECT last_ip,created_at FROM network_device_inventory WHERE mac=?", (mac,)).fetchone()
        last_ip = current_ip or (str(previous["last_ip"]) if previous else "")
        created_at = str(previous["created_at"]) if previous else now
        conn.execute("""INSERT INTO network_device_inventory
            (mac,name,device_type,manufacturer,model,last_ip,product_id,source_provider,source_device_id,created_at,updated_at,last_seen_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(mac) DO UPDATE SET
            name=excluded.name,device_type=excluded.device_type,
            manufacturer=CASE WHEN excluded.manufacturer<>'' THEN excluded.manufacturer ELSE network_device_inventory.manufacturer END,
            model=CASE WHEN excluded.model<>'' THEN excluded.model ELSE network_device_inventory.model END,
            last_ip=CASE WHEN excluded.last_ip<>'' THEN excluded.last_ip ELSE network_device_inventory.last_ip END,
            product_id=CASE WHEN excluded.product_id<>'' THEN excluded.product_id ELSE network_device_inventory.product_id END,
            source_provider=CASE WHEN excluded.source_provider<>'' THEN excluded.source_provider ELSE network_device_inventory.source_provider END,
            source_device_id=CASE WHEN excluded.source_device_id<>'' THEN excluded.source_device_id ELSE network_device_inventory.source_device_id END,
            updated_at=excluded.updated_at,last_seen_at=excluded.last_seen_at""",
            (mac, name, device_type, manufacturer or str(host.get("manufacturer") or "")[:120], model or str(host.get("model") or "")[:120],
             last_ip, product_id, provider, provider_device_id, created_at, now, now))
        if product_id and manufacturer.casefold() in {"tuya", "moes"}:
            _upsert_smart_product_catalog(conn, manufacturer=manufacturer, protocol="tuya", product_code=product_id,
                product_name=model, device_kind=device_type, source="owner_identified_product", confidence="user_declared")
        if provider:
            for item in matching_tuya:
                item["name"] = name
                item["name_source"] = "local"
                item["local_name"] = name
                if current_ip:
                    item["local_ip"] = current_ip
            if provider == "tuya":
                hardware_integrations.save_config(config)
            else:
                shelly_generation = int(host.get("shelly_generation") or 1)
                now = utcnow()
                conn.execute("""INSERT INTO shelly_devices
                    (device_id,mac,name,host,model,generation,protocol,firmware,capabilities_json,room,enabled,created_at,updated_at,last_seen_at)
                    VALUES(?,?,?,?,?,?,?,?,'[]','',1,?,?,?)
                    ON CONFLICT(mac) DO UPDATE SET name=excluded.name,host=excluded.host,model=excluded.model,
                    generation=excluded.generation,protocol=excluded.protocol,firmware=excluded.firmware,
                    enabled=1,updated_at=excluded.updated_at,last_seen_at=excluded.last_seen_at""",
                    (provider_device_id, mac, name, current_ip or str(host.get("ip") or ""),
                     str(host.get("model") or "")[:120], shelly_generation,
                     str(host.get("protocol") or "")[:40], str(host.get("shelly_firmware") or "")[:80], now, now, now))
        central_saved = _upsert_gateway_inventory_device(conn, provider=provider or "network",
            source_device_id=provider_device_id or mac, name=name, device_type=device_type, mac=mac,
            ip=current_ip or last_ip, manufacturer=manufacturer or str(host.get("manufacturer") or ""),
            model=model or str(host.get("model") or ""),
                product_id=product_id,
            # Saving a device from a fresh scan confirms its network identity
            # (MAC, and IP when unique). Connector readiness is tracked
            # separately by the provider integration and must not keep a
            # positively identified device in the generic "pending" list.
            status="confirmed" if current_ip and not ambiguous_ip else "pending",
            name_source="owner", replace_ip=bool(current_ip))
        saved_integrations = hardware_integrations.load_config()
        _sync_gateway_device_inventory(conn, saved_integrations)
        central_saved = dict(conn.execute("SELECT * FROM gateway_device_inventory WHERE device_key=?",
                                         (central_saved["device_key"],)).fetchone())
        if central_saved.get("mac") and central_saved.get("device_type") in {"miner", "mineradora", "antminer"}:
            _sync_miner_name_from_inventory(conn, central_saved["device_key"], central_saved["name"])
        audit(conn, session["user_id"], "network.device.save", mac, "success", {
            "device_type": device_type, "has_current_ip": bool(current_ip), "ambiguous_ip": ambiguous_ip})
        conn.commit()
        return {"device": central_saved, "ambiguous_ip": ambiguous_ip,
                "tuya_lan_probe": tuya_probe,
                "tuya_association": {key: value for key, value in (tuya_association or {}).items()
                                     if key != "reading"},
                "tuya_reading": tuya_association.get("reading") if tuya_association else None}


@app.post("/api/v1/network/scan/apply")
def apply_local_network_matches(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Rescan and persist IPs only where the observed MAC matches a configured device."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        try:
            report = network_scanner.scan_attached_networks()
            config = hardware_integrations.load_config()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            LOG.warning("Local network rescan failed (%s)", type(exc).__name__)
            raise HTTPException(502, "local_network_scan_failed") from exc
        except Exception as exc:
            LOG.exception("Unexpected local network rescan failure")
            raise HTTPException(502, "local_network_scan_failed") from exc
        tuya = config.get("tuya", {}) if isinstance(config.get("tuya"), dict) else {}
        devices = tuya.get("devices", [])
        if not isinstance(devices, list):
            devices = []
        by_mac: dict[str, list[str]] = {}
        for item in devices:
            if isinstance(item, dict) and isinstance(item.get("device_id"), str):
                mac = str(item.get("local_mac") or "").strip().upper()
                if re.fullmatch(MAC_RE, mac):
                    by_mac.setdefault(mac, []).append(item["device_id"])
        ips_by_mac: dict[str, set[str]] = {}
        for host in report.get("hosts", []):
            mac = str(host.get("mac") or "").strip().upper()
            ip = str(host.get("ip") or "").strip()
            candidates = host.get("ip_candidates") if isinstance(host.get("ip_candidates"), list) else []
            observed_ips = {str(candidate).strip() for candidate in candidates if str(candidate).strip()}
            if ip:
                observed_ips.add(ip)
            if mac and observed_ips:
                ips_by_mac.setdefault(mac, set()).update(observed_ips)
        ambiguous_macs = {mac for mac, ips in ips_by_mac.items() if len(ips) != 1}
        ambiguous_macs.update(str(item.get("mac") or "").strip().upper()
                              for item in report.get("mac_ip_conflicts", []) if isinstance(item, dict))
        ambiguous_macs.update(mac for mac, device_ids in by_mac.items() if len(set(device_ids)) != 1)
        updates = []
        for mac, ips in ips_by_mac.items():
            device_ids = list(dict.fromkeys(by_mac.get(mac, [])))
            if mac in ambiguous_macs or len(device_ids) != 1:
                continue
            try:
                valid_ip = hardware_integrations._private_ip(next(iter(ips)))
            except ValueError:
                continue
            for item in devices:
                if isinstance(item, dict) and item.get("device_id") == device_ids[0] and item.get("local_ip") != valid_ip:
                    item["local_ip"] = valid_ip
                    updates.append({"device_id": item["device_id"], "name": str(item.get("name") or "Tuya"),
                                    "mac": mac, "ip": valid_ip})
        if updates:
            hardware_integrations.save_config(config)
        audit(conn, session["user_id"], "network.local_scan.apply", "tuya_devices", "success", {
            "updated_device_count": len(updates), "scanned_count": report["scanned_count"],
        })
        conn.commit()
        return {"updated_count": len(updates), "matched_count": sum(1 for mac in ips_by_mac if by_mac.get(mac)),
                "ambiguous_mac_count": len(ambiguous_macs.intersection(by_mac)), "updated_devices": updates,
                "message": "Only devices matched by their configured MAC address were updated."}


@app.post("/api/v1/integrations/hardware/{provider}/read")
def hardware_provider_read(provider: str, payload: dict[str, Any] | None = None,
                           session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Read exactly one configured provider (and optionally one Tuya device)."""
    if provider not in {"deye", "antminer", "tuya"}:
        raise HTTPException(404, "hardware_provider_not_found")
    payload = payload or {}
    if set(payload) - {"device_id"}:
        raise HTTPException(422, "hardware_provider_read_payload_invalid")
    if provider != "tuya" and payload.get("device_id") is not None:
        raise HTTPException(422, "hardware_provider_read_payload_invalid")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_required")
        config = hardware_integrations.load_config()
        item = config.get(provider, {})
        try:
            if provider == "deye":
                if not item.get("host"):
                    raise HTTPException(409, "deye_not_configured")
                deye_result = _read_deye_with_inventory_recovery(item)
                if deye_result.get("connection_state") == "read_in_progress":
                    raise HTTPException(409, "deye_read_already_in_progress")
                result: dict[str, Any] = {"deye": deye_result}
                metrics_saved = _persist_deye_telemetry(conn, result["deye"])
                result["energy_readings_persisted"] = metrics_saved
            elif provider == "antminer":
                if not item.get("host"):
                    raise HTTPException(409, "antminer_not_configured")
                result = {"antminer": hardware_integrations.read_antminer(item["host"], item.get("port", 4028))}
                result["energy_readings_persisted"] = _persist_antminer_telemetry(conn, result["antminer"])
            else:
                if not item.get("devices"):
                    raise HTTPException(409, "tuya_not_configured")
                device_id = payload.get("device_id")
                tuya_config = item
                if device_id is not None:
                    if not isinstance(device_id, str) or not any(d.get("device_id") == device_id for d in item["devices"]):
                        raise HTTPException(404, "tuya_device_not_configured")
                    selected_devices = [next(d for d in item["devices"] if d.get("device_id") == device_id)]
                else:
                    selected_devices = [d for d in item["devices"] if isinstance(d, dict)]
                result = {"tuya": [{**device, **_smart_engine_device_view("tuya", str(device["device_id"]))}
                                    for device in selected_devices if isinstance(device.get("device_id"), str)],
                          "device_io_started": False, "source": "gateway_smart_device_engine_snapshot"}
            result["provider"] = provider
            result["collected_at"] = datetime.now(timezone.utc).isoformat()
            audit(conn, session["user_id"], f"hardware.{provider}.read", "gateway", "success", {
                "device_id": payload.get("device_id") if provider == "tuya" else None,
                "control_commands_sent": False,
            })
            conn.commit()
            return result
        except HTTPException:
            raise
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError, sqlite3.Error) as exc:
            conn.rollback()
            if provider == "antminer":
                try:
                    with db() as offline_conn:
                        _mark_antminer_disconnected(offline_conn, item)
                        offline_conn.commit()
                except sqlite3.Error:
                    pass
            LOG.error("Hardware provider read failed provider=%s (%s)", provider, type(exc).__name__)
            raise HTTPException(503, f"{provider}_read_unavailable") from exc


@app.post("/api/v1/integrations/antminer/control")
def antminer_control(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Owner-only, single-action Braiins OS control endpoint."""
    with db() as conn:
        _require_owner(session, conn)
        action = payload.get("action") if isinstance(payload, dict) else None
        watt = payload.get("watt") if isinstance(payload, dict) else None
        if set(payload) - {"action", "watt"}:
            raise HTTPException(422, "antminer_control_payload_invalid")
        if action not in {"set_power_target", "pause", "stop", "start"}:
            raise HTTPException(422, "unsupported_antminer_control_action")
        if action == "set_power_target":
            if isinstance(watt, bool) or not isinstance(watt, int) or not 1 <= watt <= 100000:
                raise HTTPException(422, "power_target_out_of_range_1_100000_watts")
        elif watt is not None:
            raise HTTPException(422, "antminer_control_payload_invalid")
        try:
            config = hardware_integrations.load_config().get("antminer", {})
            result = hardware_integrations.control_antminer(config, action, watt)
            _activate_energy_manual_override(conn, session["user_id"], f"antminer:{action}")
            audit(conn, session["user_id"], "hardware.antminer.control", "antminer", "success", {
                "action": action, "requested_watt": watt if action == "set_power_target" else None,
                "applied_watt": result.get("applied_watt"), "control_command_sent": True,
            })
            return result
        except ValueError as exc:
            audit(conn, session["user_id"], "hardware.antminer.control", "antminer", "rejected", {"reason": str(exc)[:120]})
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            reason = str(exc)[:120]
            LOG.error("Antminer control failed reason=%s", reason)
            audit(conn, session["user_id"], "hardware.antminer.control", "antminer", "failed", {"action": action, "reason": reason, "control_command_sent": False})
            raise HTTPException(502, reason) from exc
        except (OSError, json.JSONDecodeError) as exc:
            LOG.error("Antminer control failed (%s)", type(exc).__name__)
            audit(conn, session["user_id"], "hardware.antminer.control", "antminer", "failed", {"action": action, "reason": type(exc).__name__, "control_command_sent": False})
            raise HTTPException(502, "antminer_control_failed") from exc


@app.post("/api/v1/integrations/antminer/test-control")
def antminer_test_control(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Prove control without pausing or stopping: resend the current target unchanged."""
    with db() as conn:
        _require_owner(session, conn)
        try:
            config = hardware_integrations.load_config().get("antminer", {})
            result = hardware_integrations.test_antminer_control(config)
            outcome = "success" if result.get("connection_state") == "control_verified" else "failed"
            audit(conn, session["user_id"], "hardware.antminer.test_control", "antminer", outcome, {
                "previous_target_watt": result.get("previous_target_watt"),
                "applied_watt": result.get("applied_watt"), "control_command_sent": True,
                "mining_state_changed": False,
            })
            return result
        except RuntimeError as exc:
            reason = str(exc)[:120]
            LOG.error("Antminer control probe failed reason=%s", reason)
            audit(conn, session["user_id"], "hardware.antminer.test_control", "antminer", "failed", {
                "reason": reason, "control_command_sent": reason != "antminer_control_probe_target_unavailable",
                "mining_state_changed": False,
            })
            raise HTTPException(502, reason) from exc
        except (OSError, json.JSONDecodeError) as exc:
            LOG.error("Antminer control probe failed (%s)", type(exc).__name__)
            audit(conn, session["user_id"], "hardware.antminer.test_control", "antminer", "failed", {
                "reason": type(exc).__name__, "control_command_sent": False, "mining_state_changed": False,
            })
            raise HTTPException(502, "antminer_control_probe_failed") from exc


@app.post("/api/v1/integrations/antminer/management")
def antminer_management(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Owner-only bridge to the documented Braiins OS management operations."""
    with db() as conn:
        _require_owner(session, conn)
        if not isinstance(payload, dict) or set(payload) - {"operation", "payload", "resource_id"}:
            raise HTTPException(422, "antminer_management_payload_invalid")
        operation = payload.get("operation")
        body = payload.get("payload")
        resource_id = payload.get("resource_id")
        if not isinstance(operation, str) or (resource_id is not None and not isinstance(resource_id, str)):
            raise HTTPException(422, "antminer_management_payload_invalid")
        try:
            config = hardware_integrations.load_config().get("antminer", {})
            result = hardware_integrations.antminer_management(config, operation, payload=body,
                                                                resource_id=resource_id)
            if operation == "tuner":
                result["energy_readings_persisted"] = _persist_antminer_braiins_tuner(conn, config, result)
            if result.get("command_sent"):
                _activate_energy_manual_override(conn, session["user_id"], f"antminer-management:{operation}")
            audit(conn, session["user_id"], f"hardware.antminer.{operation}", "antminer",
                  "success", {"operation": operation, "command_sent": result.get("command_sent", False)})
            conn.commit()
            return result
        except ValueError as exc:
            audit(conn, session["user_id"], f"hardware.antminer.{operation}", "antminer", "rejected",
                  {"reason": str(exc)[:120]})
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            reason = str(exc)[:120]
            LOG.error("Antminer management operation failed operation=%s reason=%s", operation, reason)
            audit(conn, session["user_id"], f"hardware.antminer.{operation}", "antminer", "failed",
                  {"reason": reason, "command_sent": False})
            raise HTTPException(502, reason) from exc
        except (OSError, json.JSONDecodeError) as exc:
            LOG.error("Antminer management operation failed operation=%s (%s)", operation, type(exc).__name__)
            audit(conn, session["user_id"], f"hardware.antminer.{operation}", "antminer", "failed",
                  {"reason": type(exc).__name__, "command_sent": False})
            raise HTTPException(502, "antminer_management_failed") from exc


@app.post("/api/v1/integrations/tuya/switch")
def tuya_switch_control(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Owner-only explicit Tuya switch command for an already configured device."""
    with db() as conn:
        _require_owner(session, conn)
        if not isinstance(payload, dict) or not {"device_id", "on"}.issubset(payload) or set(payload) - {"device_id", "on", "code"}:
            raise HTTPException(422, "tuya_switch_payload_invalid")
        device_id, requested_on, code = payload.get("device_id"), payload.get("on"), payload.get("code")
        if not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device_id) or not isinstance(requested_on, bool) or (code is not None and (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code))):
            raise HTTPException(422, "tuya_switch_payload_invalid")
        try:
            config = hardware_integrations.load_config().get("tuya", {})
            result = _smart_device_engine_command("tuya", device_id,
                lambda: hardware_integrations.control_tuya_switch(config, device_id, requested_on, code=code))
            _activate_energy_manual_override(conn, session["user_id"], f"tuya:{device_id}")
            _append_tuya_command_event(conn, device_id, code or result.get("switch_code", ""), requested_on,
                                       confirmed=bool(result.get("state_confirmed")))
            outcome = "success" if result.get("state_confirmed") else "unconfirmed"
            audit(conn, session["user_id"], "hardware.tuya.switch", device_id, outcome, {
                "requested_on": requested_on, "channel_code": code or result.get("switch_code"), "state_confirmed": bool(result.get("state_confirmed")),
                "control_command_sent": True,
            })
            return result
        except ValueError as exc:
            audit(conn, session["user_id"], "hardware.tuya.switch", device_id, "rejected", {"reason": str(exc)[:120]})
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            reason = str(exc)[:120]
            audit(conn, session["user_id"], "hardware.tuya.switch", device_id, "failed", {"reason": reason, "control_command_sent": False})
            raise HTTPException(502, reason) from exc
        except (OSError, json.JSONDecodeError) as exc:
            LOG.error("Tuya switch control failed (%s)", type(exc).__name__)
            audit(conn, session["user_id"], "hardware.tuya.switch", device_id, "failed", {"reason": type(exc).__name__, "control_command_sent": False})
            raise HTTPException(502, "tuya_switch_control_failed") from exc


@app.post("/api/v1/integrations/tuya/level")
def tuya_level_control(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Owner-only percentage command for a configured Tuya level datapoint."""
    with db() as conn:
        _require_owner(session, conn)
        if not isinstance(payload, dict) or set(payload) != {"device_id", "percent"}:
            raise HTTPException(422, "tuya_level_payload_invalid")
        device_id, percent = payload.get("device_id"), payload.get("percent")
        if not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device_id) or isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
            raise HTTPException(422, "tuya_level_payload_invalid")
        try:
            config = hardware_integrations.load_config().get("tuya", {})
            result = _smart_device_engine_command("tuya", device_id,
                lambda: hardware_integrations.control_tuya_level(config, device_id, percent))
            _activate_energy_manual_override(conn, session["user_id"], f"tuya-level:{device_id}")
            audit(conn, session["user_id"], "hardware.tuya.level", device_id, "accepted", {
                "requested_percent": percent, "control_command_sent": True, "state_confirmed": False,
            })
            return result
        except ValueError as exc:
            audit(conn, session["user_id"], "hardware.tuya.level", device_id, "rejected", {"reason": str(exc)[:120]})
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            reason = str(exc)[:120]
            audit(conn, session["user_id"], "hardware.tuya.level", device_id, "failed", {"reason": reason, "control_command_sent": False})
            raise HTTPException(502, reason) from exc
        except (OSError, json.JSONDecodeError) as exc:
            LOG.error("Tuya level control failed (%s)", type(exc).__name__)
            audit(conn, session["user_id"], "hardware.tuya.level", device_id, "failed", {"reason": type(exc).__name__, "control_command_sent": False})
            raise HTTPException(502, "tuya_level_control_failed") from exc


@app.post("/api/v1/integrations/tuya/setting")
def tuya_setting_control(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Owner-only setting command limited to declared, supported DPS functions."""
    with db() as conn:
        _require_owner(session, conn)
        if not isinstance(payload, dict) or set(payload) != {"device_id", "code", "value"}:
            raise HTTPException(422, "tuya_setting_payload_invalid")
        device_id, code, value = payload.get("device_id"), payload.get("code"), payload.get("value")
        if (not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device_id)
                or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code)
                or isinstance(value, (dict, list, float)) or not isinstance(value, (bool, int, str))):
            raise HTTPException(422, "tuya_setting_payload_invalid")
        try:
            config = hardware_integrations.load_config().get("tuya", {})
            result = _smart_device_engine_command("tuya", device_id,
                lambda: hardware_integrations.control_tuya_setting(config, device_id, code, value))
            audit(conn, session["user_id"], "hardware.tuya.setting", device_id,
                  "success" if result.get("state_confirmed") else "unconfirmed",
                  {"setting_code": code, "state_confirmed": bool(result.get("state_confirmed")), "control_command_sent": True})
            return result
        except ValueError as exc:
            audit(conn, session["user_id"], "hardware.tuya.setting", device_id, "rejected", {"reason": str(exc)[:120]})
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            reason = str(exc)[:120]
            audit(conn, session["user_id"], "hardware.tuya.setting", device_id, "failed", {"reason": reason, "control_command_sent": False})
            raise HTTPException(502, reason) from exc
        except (OSError, json.JSONDecodeError) as exc:
            LOG.error("Tuya setting control failed (%s)", type(exc).__name__)
            audit(conn, session["user_id"], "hardware.tuya.setting", device_id, "failed", {"reason": type(exc).__name__, "control_command_sent": False})
            raise HTTPException(502, "tuya_setting_control_failed") from exc


@app.post("/api/v1/integrations/tuya/product-dps-description")
def tuya_product_dps_description(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Save an Owner DPS meaning for devices with one exact Tuya product identity."""
    with db() as conn:
        _require_owner(session, conn)
        allowed_payload = {"device_id", "dps_id", "description", "semantic_code", "unit", "scale"}
        if not isinstance(payload, dict) or set(payload) - allowed_payload or not {"device_id", "dps_id", "description"}.issubset(payload):
            raise HTTPException(422, "tuya_dps_description_payload_invalid")
        device_id, dps_id, description = payload.get("device_id"), payload.get("dps_id"), payload.get("description")
        requested_semantic, requested_unit, requested_scale = payload.get("semantic_code"), payload.get("unit"), payload.get("scale")
        if (not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device_id)
                or isinstance(dps_id, bool) or not isinstance(dps_id, int) or not 1 <= dps_id <= 65535
                or not isinstance(description, str) or not 1 <= len(description.strip()) <= 80
                or requested_semantic is not None and requested_semantic not in {item["code"] for item in tuya_dps_registry.NORMALIZED_CHARACTERISTICS}
                or requested_unit is not None and (not isinstance(requested_unit, str) or len(requested_unit) > 16)
                or requested_scale is not None and (isinstance(requested_scale, bool) or not isinstance(requested_scale, (int, float)) or not 1 <= requested_scale <= 1_000_000_000)):
            raise HTTPException(422, "tuya_dps_description_payload_invalid")
        characteristics = {item["code"]: item for item in tuya_dps_registry.NORMALIZED_CHARACTERISTICS}
        accepted_units = {key: set(item.get("units", [])) for key, item in characteristics.items()}
        config = hardware_integrations.load_config()
        tuya = config.get("tuya") if isinstance(config.get("tuya"), dict) else {}
        device = next((item for item in tuya.get("devices", []) if isinstance(item, dict) and item.get("device_id") == device_id), None)
        if not device:
            raise HTTPException(404, "tuya_device_not_configured")
        product_id = str(device.get("product_id") or "")
        if not product_id:
            raise HTTPException(422, "tuya_product_id_required_for_shared_dps_description")
        profiles = hardware_integrations._bounded_tuya_product_schemas(tuya.get("product_schemas"))
        product = profiles.get(product_id)
        if not isinstance(product, dict):
            product = {"category": str(device.get("category") or "")[:64],
                       "product_name": str(device.get("product_name") or "")[:120],
                       "device_kind": str(device.get("device_kind") or "unknown")[:32],
                       "channel_count": int(device.get("channel_count") or 0),
                       "schema_source": str(device.get("schema_source") or "TUYA_DEVICE_SPEC")[:48],
                       "functions": device.get("functions", []) if isinstance(device.get("functions"), list) else [],
                       "status_spec": device.get("status_spec", []) if isinstance(device.get("status_spec"), list) else [],
                       "dps_profile": tuya_dps_registry.product_profile(device), "custom_dps_overrides": {},
                       "cached_at": int(time.time())}
            profiles[product_id] = product
        identity = hardware_integrations.tuya_product_identity(device)
        identity_key = hardware_integrations.tuya_product_identity_key(device)
        if not all(identity):
            raise HTTPException(422, "tuya_product_identity_incomplete")
        scoped_maps = tuya.get("product_dps_maps") if isinstance(tuya.get("product_dps_maps"), dict) else {}
        scoped_map = scoped_maps.get(identity_key)
        if not isinstance(scoped_map, dict):
            scoped_map = {"product_id": identity[0], "product": identity[1], "category": identity[2],
                          "device_kind": identity[3], "custom_dps_overrides": {}, "dps_profile": {"dps": []}}
        product.setdefault("protocol", "tuya")
        product.setdefault("manufacturer", "Tuya")
        product.setdefault("device_kind", str(device.get("device_kind") or device.get("category") or "unknown")[:32])
        recognized: set[int] = set()
        # The periodic reader stores the latest successful LAN DPS snapshot in
        # SQLite. The config file can lag behind it, so include only a fresh,
        # successful observation for this exact device when validating an
        # Owner's Product ID scoped mapping.
        engine_view = _smart_engine_device_view("tuya", device_id)
        observed_status = (engine_view.get("status", [])
                           if engine_view.get("measurement_valid") and engine_view.get("lan_online")
                           else [])
        for rows in (observed_status, device.get("current_status"), device.get("functions"), device.get("status_spec")):
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                value = row.get("dps_id", row.get("dp_id", row.get("dpId")))
                if value is None and isinstance(row.get("code"), str) and re.fullmatch(r"dps_\d+", row["code"]):
                    value = row["code"][4:]
                try:
                    parsed = int(value)
                except (TypeError, ValueError):
                    continue
                if parsed > 0:
                    recognized.add(parsed)
        profile = tuya_dps_registry.product_profile(device)
        profile_dps = profile.get("dps") if isinstance(profile.get("dps"), list) else []
        reference = next((row for row in profile_dps if isinstance(row, dict) and row.get("dps_id") == dps_id), None)
        if reference:
            recognized.add(dps_id)
        if dps_id not in recognized:
            raise HTTPException(422, "tuya_dps_not_in_product_schema")

        label = description.strip()
        decomposed = unicodedata.normalize("NFKD", label.casefold())
        folded = re.sub(r"[^a-z0-9]+", " ", "".join(char for char in decomposed if not unicodedata.combining(char))).strip()
        aliases = {
            "switch": ({"switch", "interruptor", "relay", "rele", "on off", "on off switch", "estado do disjuntor", "estado do interruptor", "estado ligado desligado"}, ""),
            "voltage": ({"voltage", "volt", "volts", "tensao", "tensao eletrica", "voltagem"}, "V"),
            "current": ({"current", "corrente", "corrente eletrica", "amperagem", "ampere", "amperes"}, "A"),
            "power": ({"power", "potencia", "potencia atual", "potencia ativa", "potencia instantanea", "potencia instantanea atual", "watt", "watts"}, "W"),
            "total_energy": ({"energia total", "energia acumulada", "total energy", "accumulated energy", "energy total"}, "kWh"),
            "daily_accumulated_energy": ({"energia diaria", "consumo diario", "daily energy", "today energy"}, "kWh"),
            "countdown": ({"countdown", "temporizador", "contagem decrescente"}, "s"),
            "child_lock": ({"child lock", "maintenance lock", "bloqueio infantil", "bloqueio de manutencao"}, ""),
            "light_mode": ({"light mode", "modo de iluminacao"}, ""),
            "relay_status": ({"relay status", "estado do rele"}, ""),
            "power_on_state": ({"power on state", "comportamento apos falha de energia"}, ""),
        }
        inferred_semantic, inferred_unit = next(((key, value[1]) for key, value in aliases.items() if folded in value[0]), ("custom_label", ""))
        # An explicit standard characteristic wins. If the editor is left on
        # its descriptive default, recognized labels still become usable
        # metrics (for example, “Potência instantânea” -> power).
        semantic = (inferred_semantic if requested_semantic in {None, "custom_label"}
                    else requested_semantic)
        unit = requested_unit if requested_unit is not None else inferred_unit
        data_type = str(characteristics.get(semantic, {}).get("data_type") or "unknown")
        if unit is not None and unit not in accepted_units.get(semantic, set()):
            raise HTTPException(422, "tuya_dps_unit_not_valid_for_characteristic")
        scale = requested_scale if requested_scale is not None else (reference.get("scale") if isinstance(reference, dict) and isinstance(reference.get("scale"), (int, float)) and not isinstance(reference.get("scale"), bool) else None)
        if scale is None:
            schema_rows = [*(device.get("functions", []) if isinstance(device.get("functions"), list) else []),
                           *(device.get("status_spec", []) if isinstance(device.get("status_spec"), list) else [])]
            spec = next((row for row in schema_rows if isinstance(row, dict) and row.get("dp_id", row.get("dpId")) == dps_id), None)
            values = spec.get("values", {}) if isinstance(spec, dict) else {}
            if isinstance(values, str):
                try: values = json.loads(values)
                except json.JSONDecodeError: values = {}
            if isinstance(values, dict) and isinstance(values.get("scale"), int) and not isinstance(values.get("scale"), bool) and 0 <= values["scale"] <= 9:
                scale = 10 ** values["scale"]
        if characteristics.get(semantic, {}).get("data_type") == "number" and (unit not in accepted_units.get(semantic, set()) or scale is None):
            raise HTTPException(422, "tuya_dps_measurement_requires_unit_and_scale")
        scoped_map.setdefault("custom_dps_overrides", {})[str(dps_id)] = {
            "label": label, "semantic_code": semantic, "unit": unit or None,
            "data_type": data_type, "scale": scale,
            "write_enabled": semantic in {"switch", "countdown", "child_lock"},
        }
        scoped_profile = scoped_map.get("dps_profile") if isinstance(scoped_map.get("dps_profile"), dict) else {"dps": []}
        scoped_rows = scoped_profile.get("dps") if isinstance(scoped_profile.get("dps"), list) else []
        scoped_reference = next((row for row in scoped_rows if isinstance(row, dict) and row.get("dps_id") == dps_id), None)
        if scoped_reference is None:
            scoped_reference = {"dps_id": dps_id, "confidence": "OWNER_CUSTOM", "source": "Gateway scoped Product mapping"}
            scoped_rows.append(scoped_reference)
        scoped_reference.update({"display_name": label, "semantic_code": semantic,
                          "unit": unit or (reference.get("unit") if isinstance(reference, dict) else None), "data_type": data_type,
                          "scale": scale if scale is not None else (reference.get("scale") if isinstance(reference, dict) else None),
                          "confidence": "OWNER_CUSTOM", "source": "Gateway scoped Product mapping",
                          "write_supported": semantic in {"switch", "countdown", "child_lock"}})
        scoped_profile["dps"] = scoped_rows
        scoped_map["dps_profile"] = scoped_profile
        scoped_maps[identity_key] = scoped_map
        tuya["product_schemas"] = profiles
        tuya["product_dps_maps"] = scoped_maps
        config["tuya"] = tuya
        try:
            saved = hardware_integrations.save_config(config)
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "tuya_product_dps_description_save_failed") from exc
        conn.execute("""INSERT INTO tuya_product_identity(product_id,product,category,device_kind,product_name_pt,updated_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(product_id,product,category,device_kind) DO UPDATE SET
            product_name_pt=CASE WHEN excluded.product_name_pt<>'' THEN excluded.product_name_pt ELSE tuya_product_identity.product_name_pt END,
            updated_at=excluded.updated_at""",
            (identity[0][:128], identity[1][:160], identity[2][:64], identity[3][:32],
             str(device.get("product_name_pt") or "")[:160], utcnow()))
        # save_config returns a public view that deliberately omits private
        # schema internals; persist from the validated in-memory profiles.
        _persist_tuya_product_dps_map(conn, profiles)
        _persist_tuya_pid_capabilities(conn, profiles)
        _persist_tuya_product_dps_maps_scoped(conn, scoped_maps)
        audit(conn, session["user_id"], "hardware.tuya.dps_description", f"{product_id}:{dps_id}", "success",
              {"device_id": device_id, "product_id": product_id, "dps_id": dps_id, "semantic_code": semantic})
        affected = sum(1 for item in tuya.get("devices", []) if isinstance(item, dict)
                       and hardware_integrations.tuya_product_identity_key(item) == identity_key)
        return {"saved": True, "product_id": product_id, "product": identity[1],
                "category": identity[2], "device_kind": identity[3], "dps_id": dps_id,
                "description": label, "semantic_code": semantic,
                "unit": unit or None, "scale": scale, "data_type": data_type,
                "affected_device_count": affected,
                "product_profile": scoped_profile}


def _require_owner(session: dict[str, Any], conn) -> None:
    actor = _revalidate_actor(conn, session, "manage_gateway")
    if actor["role"] != "owner": raise HTTPException(403, "owner_required")


def _normalize_tesla_oauth_relay_config(raw_origin: Any, api_key: Any) -> dict[str, str]:
    if not isinstance(raw_origin, str) or not isinstance(api_key, str):
        raise HTTPException(422, "tesla_oauth_relay_invalid_config")
    raw_origin = raw_origin.strip().rstrip("/")
    api_key = api_key.strip()
    try:
        parsed = urlsplit(raw_origin)
        _ = parsed.port
        valid = (parsed.scheme == "https" and bool(parsed.hostname) and parsed.port in (None, 443) and not parsed.username and
                 not parsed.password and not parsed.path and not parsed.query and not parsed.fragment and
                 raw_origin == f"https://{parsed.netloc}")
        if parsed.hostname:
            ipaddress.ip_address(parsed.hostname)
            valid = False
    except ValueError:
        # A normal DNS hostname is expected; IP literal parsing raises ValueError.
        try:
            parsed = urlsplit(raw_origin)
            host = parsed.hostname or ""
            valid = (parsed.scheme == "https" and "." in host and not host.endswith((".local", ".localhost"))
                     and parsed.port in (None, 443)
                     and not parsed.username and not parsed.password and not parsed.path and not parsed.query
                     and not parsed.fragment and raw_origin == f"https://{parsed.netloc}")
        except ValueError:
            valid = False
    if not valid or len(api_key) < 32:
        raise HTTPException(422, "tesla_oauth_relay_invalid_config")
    return {"origin": raw_origin, "api_key": api_key,
            "callback": f"{raw_origin}/oauth/callback"}


def _tesla_oauth_relay_config() -> dict[str, str] | None:
    """Return the outbound-only public callback relay configuration, if installed."""
    raw_origin = os.environ.get("SOLARMINER_TESLA_RELAY_URL", "").strip()
    api_key = os.environ.get("SOLARMINER_TESLA_RELAY_API_KEY", "")
    if raw_origin or api_key:
        try:
            return _normalize_tesla_oauth_relay_config(raw_origin, api_key)
        except HTTPException as exc:
            raise HTTPException(503, "tesla_oauth_relay_not_configured") from exc
    configured = hardware_integrations.load_config().get("tesla_oauth_relay", {})
    if not isinstance(configured, dict) or not configured.get("origin") or not configured.get("api_key"):
        return None
    try:
        return _normalize_tesla_oauth_relay_config(configured.get("origin"), configured.get("api_key"))
    except HTTPException as exc:
        raise HTTPException(503, "tesla_oauth_relay_not_configured") from exc


def _tesla_oauth_relay_request(relay: dict[str, str], method: str, path: str,
                               payload: dict[str, Any] | None = None,
                               bearer: str | None = None) -> dict[str, Any]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", "Authorization": f"Bearer {bearer or relay['api_key']}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = URLRequest(relay["origin"] + path, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=8) as response:
            raw = response.read(16_384)
        decoded = json.loads(raw.decode("utf-8")) if raw else {}
    except (HTTPError, URLError, OSError, TimeoutError, UnicodeError, json.JSONDecodeError) as exc:
        raise HTTPException(502, "tesla_oauth_relay_unavailable") from exc
    if not isinstance(decoded, dict):
        raise HTTPException(502, "tesla_oauth_relay_invalid_response")
    return decoded


def _tesla_oauth_exchange_and_list(pending: dict[str, Any], state: str, code: str) -> dict[str, Any]:
    result: dict[str, Any] = {"type": "solarminer-tesla-oauth-result", "state": state, "ok": False,
                              "message": "A autorização Tesla não foi concluída.", "vehicles": []}
    try:
        with db() as conn:
            owner = conn.execute("SELECT role,status FROM users WHERE id=?", (pending["owner_id"],)).fetchone()
        if not owner or owner["role"] != "owner" or owner["status"] != "active":
            result["message"] = "A sessão Owner deixou de estar ativa. Inicia novamente a ligação na PWA."
            return result
        token_payload = hardware_integrations._tesla_http(hardware_integrations.TESLA_AUTH_URL, form={
            "grant_type": "authorization_code", "client_id": pending["client_id"],
            "client_secret": pending["client_secret"], "code": code,
            "audience": hardware_integrations.TESLA_API_BASES[pending["region"]],
            "redirect_uri": pending["redirect_uri"],
            "scope": "openid offline_access vehicle_device_data",
        })
        access_token, refresh_token = token_payload.get("access_token"), token_payload.get("refresh_token")
        if not isinstance(access_token, str) or not access_token or not isinstance(refresh_token, str) or not refresh_token:
            raise RuntimeError("tesla_oauth_tokens_missing")
        config = hardware_integrations.load_config()
        config["tesla"] = {"region": pending["region"], "client_id": pending["client_id"],
                           "refresh_token": refresh_token, "vehicle_ids": [], "local_mac": pending["local_mac"]}
        hardware_integrations.save_config(config)
        vehicle_payload = hardware_integrations._tesla_http(
            hardware_integrations.TESLA_API_BASES[pending["region"]] + "/api/1/vehicles", token=access_token)
        vehicles = vehicle_payload.get("response")
        if not isinstance(vehicles, list):
            raise RuntimeError("tesla_vehicle_list_invalid")
        safe_vehicles = []
        for vehicle in vehicles:
            if not isinstance(vehicle, dict):
                continue
            vehicle_id = str(vehicle.get("id_s") or vehicle.get("id") or "")
            vin = vehicle.get("vin")
            if vehicle_id.isdigit():
                safe_vehicles.append({"id": vehicle_id, "name": str(vehicle.get("display_name") or "Tesla")[:80],
                                      "vin_suffix": vin[-4:] if isinstance(vin, str) and len(vin) >= 4 else ""})
        result.update({"ok": True, "message": "Conta Tesla autorizada. Escolhe o veículo na PWA.",
                       "vehicles": safe_vehicles})
    except Exception:
        # Never reflect OAuth codes, secrets, tokens, or upstream details into the browser.
        result["message"] = "A Tesla não concluiu a autorização. Confirma Client ID, Client Secret, região e callback registado."
    return result


@app.post("/api/v1/energy/ev/tesla/oauth/start")
def ev_tesla_oauth_start(payload: dict[str, Any], request: Request,
                         session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Start Tesla owner authorization; the app secret remains transient in Gateway memory."""
    with db() as conn:
        _require_owner(session, conn)
        client_id, client_secret = payload.get("client_id"), payload.get("client_secret")
        region = payload.get("region", "europe")
        local_mac = str(payload.get("local_mac") or "").strip().upper()
        origin = request.headers.get("origin", "")
        try:
            parsed = urlsplit(origin)
            _ = parsed.port  # Force validation of a malformed port before constructing the callback.
            valid_origin = parsed.scheme == "https" and bool(parsed.hostname)
        except ValueError:
            valid_origin = False
        if not isinstance(client_id, str) or not 1 <= len(client_id.strip()) <= 256:
            raise HTTPException(422, "tesla_client_id_required")
        if not isinstance(client_secret, str) or not 1 <= len(client_secret) <= 512:
            raise HTTPException(422, "tesla_client_secret_required")
        if region not in hardware_integrations.TESLA_API_BASES:
            raise HTTPException(422, "invalid_tesla_region")
        if not valid_origin or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            raise HTTPException(400, "tesla_oauth_requires_https_pwa_origin")
        gateway_url = request.url
        gateway_origin = f"{gateway_url.scheme}://{gateway_url.netloc}"
        relay = _tesla_oauth_relay_config()
        try:
            parsed_gateway = urlsplit(gateway_origin)
            _ = parsed_gateway.port
            valid_gateway_origin = (parsed_gateway.scheme == "https" and bool(parsed_gateway.hostname)
                                    and not parsed_gateway.username and not parsed_gateway.password
                                    and not parsed_gateway.path and not parsed_gateway.query and not parsed_gateway.fragment)
        except ValueError:
            valid_gateway_origin = False
        if not relay and not valid_gateway_origin:
            raise HTTPException(400, "tesla_oauth_requires_public_https_gateway_origin")
        if local_mac and not MAC_RE.fullmatch(local_mac):
            raise HTTPException(422, "invalid_tesla_local_mac")
        callback = relay["callback"] if relay else f"{gateway_origin}/api/integration/tesla/callback"
        state = secrets.token_urlsafe(32)
        poll_token = secrets.token_urlsafe(48) if relay else ""
        if relay:
            _tesla_oauth_relay_request(relay, "POST", "/v1/sessions", {
                "state": state, "poll_token": poll_token, "origin": origin,
            })
        with _tesla_oauth_pending_lock:
            now = time.time()
            for key in [key for key, value in _tesla_oauth_pending.items() if value.get("expires_at", 0) < now]:
                _tesla_oauth_pending.pop(key, None)
            _tesla_oauth_pending[state] = {
                "owner_id": session["user_id"], "client_id": client_id.strip(),
                "client_secret": client_secret, "region": region, "local_mac": local_mac,
                "origin": origin, "redirect_uri": callback, "expires_at": now + 600,
                "relay": relay, "poll_token": poll_token, "completing": False,
            }
        expiry_timer = threading.Timer(600, _expire_tesla_oauth_pending, args=(state,))
        expiry_timer.daemon = True
        expiry_timer.start()
        authorize_url = "https://auth.tesla.com/oauth2/v3/authorize?" + urlencode({
            "response_type": "code", "client_id": client_id.strip(), "redirect_uri": callback,
            "scope": "openid offline_access vehicle_device_data", "state": state,
            "prompt_missing_scopes": "true", "require_requested_scopes": "true",
        })
        audit(conn, session["user_id"], "energy.ev.tesla.oauth.start", "ev", "success", {
            "region": region, "redirect_origin": origin, "client_secret_returned": False,
        })
        return {"authorize_url": authorize_url, "state": state, "redirect_uri": callback,
                "allowed_origin": origin, "relay_mode": bool(relay)}


@app.get("/api/integration/tesla/callback", response_class=HTMLResponse)
def ev_tesla_oauth_callback(request: Request) -> HTMLResponse:
    state = request.query_params.get("state", "")
    with _tesla_oauth_pending_lock:
        pending = _tesla_oauth_pending.get(state) if state else None
        if pending and not pending.get("relay"):
            _tesla_oauth_pending.pop(state, None)
    if not pending or pending.get("expires_at", 0) < time.time():
        return HTMLResponse("<!doctype html><meta charset=utf-8><title>Tesla Fleet</title><p>Pedido de autorização expirado ou inválido. Fecha esta janela e inicia novamente na PWA.</p>", status_code=400,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    if pending.get("relay"):
        return HTMLResponse("<!doctype html><meta charset=utf-8><title>Tesla Fleet</title><p>Este fluxo usa o relay público. Fecha esta janela e volta à PWA.</p>", status_code=400,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    if request.query_params.get("error") or not request.query_params.get("code"):
        result = {"type": "solarminer-tesla-oauth-result", "state": state, "ok": False,
                  "message": "A autorização foi cancelada ou recusada na Tesla.", "vehicles": []}
    else:
        result = _tesla_oauth_exchange_and_list(pending, state, request.query_params["code"])
    encoded = json.dumps(result).replace("<", "\\u003c")
    target_origin = json.dumps(pending["origin"])
    page = ("<!doctype html><html lang=pt><meta charset=utf-8><meta name=referrer content=no-referrer>"
            "<title>Tesla Fleet</title><p>Regresso à PWA…</p><script>"
            f"const result={encoded};const origin={target_origin};"
            "if(window.opener){window.opener.postMessage(result,origin);window.close();}"
            "else{document.querySelector('p').textContent=result.message;}"
            "</script></html>")
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.post("/api/v1/energy/ev/tesla/oauth/complete")
def ev_tesla_oauth_complete(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Let the authenticated PWA ask the Gateway to retrieve and exchange a code from its public relay."""
    state = payload.get("state") if isinstance(payload, dict) else None
    if not isinstance(state, str) or not 32 <= len(state) <= 256:
        raise HTTPException(422, "tesla_oauth_state_invalid")
    with db() as conn:
        _require_owner(session, conn)
    with _tesla_oauth_pending_lock:
        pending = _tesla_oauth_pending.get(state)
        if (not pending or pending.get("owner_id") != session["user_id"] or
                pending.get("expires_at", 0) < time.time() or not pending.get("relay")):
            raise HTTPException(404, "tesla_oauth_session_not_found")
        if pending.get("completing"):
            return {"ready": False}
        pending["completing"] = True
    relay = pending["relay"]
    try:
        relay_result = _tesla_oauth_relay_request(relay, "GET", f"/v1/sessions/{state}", bearer=pending["poll_token"])
    except HTTPException:
        with _tesla_oauth_pending_lock:
            if _tesla_oauth_pending.get(state) is pending:
                pending["completing"] = False
        raise
    if relay_result.get("ready") is not True:
        with _tesla_oauth_pending_lock:
            if _tesla_oauth_pending.get(state) is pending:
                pending["completing"] = False
        return {"ready": False}
    if relay_result.get("error"):
        result = {"type": "solarminer-tesla-oauth-result", "state": state, "ok": False,
                  "message": "A autorização foi cancelada ou recusada na Tesla.", "vehicles": []}
    else:
        code = relay_result.get("code")
        if not isinstance(code, str) or not code or len(code) > 4096:
            with _tesla_oauth_pending_lock:
                if _tesla_oauth_pending.get(state) is pending:
                    pending["completing"] = False
            raise HTTPException(502, "tesla_oauth_relay_result_invalid")
        result = _tesla_oauth_exchange_and_list(pending, state, code)
    with _tesla_oauth_pending_lock:
        _tesla_oauth_pending.pop(state, None)
    try:
        _tesla_oauth_relay_request(relay, "DELETE", f"/v1/sessions/{state}", bearer=pending["poll_token"])
    except HTTPException:
        pass
    return result


@app.get("/api/v1/energy/ev/tesla")
def ev_tesla_config(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        try:
            result = hardware_integrations.public_tesla_config()
            relay = _tesla_oauth_relay_config()
            result["oauth_redirect_uri"] = relay["callback"] if relay else ""
            result["relay_url"] = relay["origin"] if relay else ""
            result["relay_configured"] = bool(relay)
            row = conn.execute("SELECT value FROM system_state WHERE key='energy_tesla_presence'").fetchone()
            if row:
                try: result["local_presence"] = json.loads(row["value"])
                except (TypeError, json.JSONDecodeError): pass
            return result
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(500, "ev_tesla_config_unavailable") from exc


@app.put("/api/v1/energy/ev/tesla/relay")
def ev_tesla_relay_configure(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Set and verify the public callback relay; never return its shared API key."""
    with db() as conn:
        _require_owner(session, conn)
        if os.environ.get("SOLARMINER_TESLA_RELAY_URL") or os.environ.get("SOLARMINER_TESLA_RELAY_API_KEY"):
            raise HTTPException(409, "tesla_oauth_relay_managed_by_gateway_environment")
        if payload.get("enabled") is False:
            config = hardware_integrations.load_config()
            config.pop("tesla_oauth_relay", None)
            hardware_integrations.save_config(config)
            audit(conn, session["user_id"], "energy.ev.tesla.relay.configure", "ev", "success", {"enabled": False})
            return {"configured": False, "relay_url": "", "oauth_redirect_uri": "", "secrets_returned": False}
        relay = _normalize_tesla_oauth_relay_config(payload.get("relay_url"), payload.get("api_key"))
        try:
            health = _tesla_oauth_relay_request(relay, "GET", "/v1/health")
        except HTTPException as exc:
            audit(conn, session["user_id"], "energy.ev.tesla.relay.configure", "ev", "failed", {"reason": "relay_unreachable"})
            raise HTTPException(502, "tesla_oauth_relay_unreachable") from exc
        if health.get("status") != "ok":
            audit(conn, session["user_id"], "energy.ev.tesla.relay.configure", "ev", "failed", {"reason": "relay_health_invalid"})
            raise HTTPException(502, "tesla_oauth_relay_health_invalid")
        config = hardware_integrations.load_config()
        config["tesla_oauth_relay"] = {"origin": relay["origin"], "api_key": relay["api_key"]}
        hardware_integrations.save_config(config)
        audit(conn, session["user_id"], "energy.ev.tesla.relay.configure", "ev", "success", {
            "enabled": True, "relay_origin": relay["origin"], "secret_returned": False})
        return {"configured": True, "relay_url": relay["origin"],
                "oauth_redirect_uri": relay["callback"], "secrets_returned": False}


@app.post("/api/v1/energy/ev/tesla/presence")
def ev_tesla_local_presence(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        try:
            snapshot = _read_tesla_local_presence()
            _persist_tesla_presence(snapshot)
            audit(conn, session["user_id"], "energy.ev.tesla.presence", "ev", "success", {
                "state": snapshot["state"], "source": "gateway_neighbour_cache"})
            return snapshot
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            audit(conn, session["user_id"], "energy.ev.tesla.presence", "ev", "failed", {"reason": type(exc).__name__})
            raise HTTPException(502, "ev_tesla_presence_read_failed") from exc


@app.put("/api/v1/energy/ev/tesla")
def ev_tesla_configure(payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        try:
            config = hardware_integrations.load_config()
            config["tesla"] = hardware_integrations.validate_tesla_config(payload, config)
            hardware_integrations.save_config(config)
            audit(conn, session["user_id"], "energy.ev.tesla.configure", "ev", "success", {"credentials_returned": False})
            return hardware_integrations.public_tesla_config({**config, "tesla": config["tesla"]})
        except ValueError as exc:
            audit(conn, session["user_id"], "energy.ev.tesla.configure", "ev", "rejected", {"reason": str(exc)[:120]})
            raise HTTPException(422, str(exc)) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(500, "ev_tesla_config_save_failed") from exc


@app.post("/api/v1/energy/ev/tesla/read")
def ev_tesla_read(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        _require_owner(session, conn)
        try:
            config = hardware_integrations.load_config().get("tesla", {})
            if not config.get("refresh_token"): raise HTTPException(409, "ev_tesla_not_configured")
            result = hardware_integrations.read_tesla_ev(config)
            audit(conn, session["user_id"], "energy.ev.tesla.read", "ev", "success", {
                "vehicle_count": len(result.get("vehicles", [])), "source": result["source"], "control_commands_sent": False,
            })
            return result
        except HTTPException:
            raise
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            audit(conn, session["user_id"], "energy.ev.tesla.read", "ev", "failed", {"reason": str(exc)[:120], "control_commands_sent": False})
            raise HTTPException(502, "ev_tesla_read_failed") from exc


@app.get("/api/v1/energy/equipment/{equipment_id}")
def energy_equipment_detail(equipment_id: str, session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    with db() as conn:
        result = energy_registry.get_equipment(conn, equipment_id)
    if result is None: raise HTTPException(404, "equipment_not_found")
    return result


@app.post("/api/v1/energy/equipment/{equipment_id}/readings", status_code=201)
def energy_equipment_reading(equipment_id: str, payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = energy_registry.add_reading(conn, equipment_id, payload)
            audit(conn, session["user_id"], "energy.reading.record", equipment_id, "success", {"field": payload.get("field"), "trust": payload.get("trust"), "source": payload.get("source")})
            return result
    except LookupError as exc: raise HTTPException(404, str(exc)) from exc
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc


@app.post("/api/v1/energy/equipment/{equipment_id}/physical-tests", status_code=201)
def energy_physical_test_propose(equipment_id: str, payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = energy_registry.propose_test(conn, equipment_id, session["user_id"], payload)
            audit(conn, session["user_id"], "energy.physical_test.propose", result["id"], "blocked" if result["state"] == "BLOCKED" else "success", {"state": result["state"], "hardware_action": False})
            return result
    except LookupError as exc: raise HTTPException(404, str(exc)) from exc
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc


@app.get("/api/v1/energy/physical-tests/{test_id}")
def energy_physical_test_detail(test_id: str, session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    with db() as conn: result = energy_registry.get_test(conn, test_id)
    if result is None: raise HTTPException(404, "physical_test_not_found")
    return result


@app.post("/api/v1/energy/physical-tests/{test_id}/approve")
def energy_physical_test_approve(test_id: str, payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = energy_registry.approve_test(conn, test_id, session["user_id"], payload.get("confirmed") is True)
            audit(conn, session["user_id"], "energy.physical_test.approve", test_id, "success", {"state": result["state"], "hardware_action": False})
            return result
    except LookupError as exc: raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc: raise HTTPException(400, str(exc)) from exc
    except ValueError as exc: raise HTTPException(409, str(exc)) from exc


@app.post("/api/v1/energy/physical-tests/{test_id}/evidence")
def energy_physical_test_evidence(test_id: str, payload: dict[str, Any], session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = energy_registry.record_test_event(conn, test_id, session["user_id"], payload.get("phase"), payload.get("observations", {}), payload.get("notes", ""), payload.get("result"))
            audit(conn, session["user_id"], "energy.physical_test.evidence", test_id, "success", {"state": result["state"], "phase": payload.get("phase"), "result": payload.get("result"), "hardware_action": False})
            return result
    except LookupError as exc: raise HTTPException(404, str(exc)) from exc
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc


@app.get("/api/v1/connectors/catalog")
def connectors_catalog(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    try:
        return connector_manager.public_catalog()
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/v1/connectors")
def connectors_list(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    with db() as conn:
        return {"connectors": connector_manager.list_installed(conn)}


@app.post("/api/v1/connectors/{connector_id}/install", status_code=201)
def connectors_install(connector_id: str, payload: ConnectorInstallRequest,
                       session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = connector_manager.install(conn, connector_id, session["user_id"], payload.confirmed, revalidate=lambda active_conn: _revalidate_actor(active_conn, session, "manage_gateway"))
        return result
    except PermissionError as exc:
        raise HTTPException(400, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'")) from exc
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/v1/connectors/{connector_id}/update")
def connectors_update(connector_id: str, payload: ConnectorInstallRequest,
                      session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = connector_manager.update(conn, connector_id, session["user_id"], payload.confirmed, revalidate=lambda active_conn: _revalidate_actor(active_conn, session, "manage_gateway"))
        return result
    except PermissionError as exc:
        raise HTTPException(400, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'")) from exc
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.patch("/api/v1/connectors/{connector_id}/config")
def connectors_configure(connector_id: str, payload: ConnectorConfigRequest,
                         session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = connector_manager.configure(conn, connector_id, session["user_id"], payload.config, revalidate=lambda active_conn: _revalidate_actor(active_conn, session, "manage_gateway"))
        return result
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'")) from exc
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/v1/connectors/{connector_id}/test")
def connectors_test(connector_id: str, payload: ConnectorTestRequest,
                    session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = connector_manager.test_connection(conn, connector_id, session["user_id"], payload.host, payload.port, revalidate=lambda active_conn: _revalidate_actor(active_conn, session, "manage_gateway"))
        return result
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.delete("/api/v1/connectors/{connector_id}/remove")
def connectors_remove(connector_id: str, payload: ConnectorRemoveRequest,
                      session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = connector_manager.remove(conn, connector_id, session["user_id"], payload.confirmed, revalidate=lambda active_conn: _revalidate_actor(active_conn, session, "manage_gateway"))
        return result
    except PermissionError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/v1/devices/discover")
def devices_discover(payload: DeviceDiscoveryRequest,
                     session: dict[str, Any] = Depends(require_permission("manage_devices"))) -> dict[str, Any]:
    try:
        with db() as conn:
            result = connector_manager.discover(conn, session["user_id"], payload.cidr, payload.ports, payload.timeout_seconds, revalidate=lambda active_conn: _revalidate_actor(active_conn, session, "manage_devices"))
        return result
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/v1/devices/discovered")
def devices_discovered(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    with db() as conn:
        return {"devices": connector_manager.list_discovered(conn)}


@app.get("/api/v1/devices/{discovered_id}/capabilities")
def devices_discovered_capabilities(discovered_id: str,
                                    session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    with db() as conn:
        try:
            return connector_manager.capabilities(conn, discovered_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc


@app.get("/api/v1/bootstrap/status")
def bootstrap_status() -> dict[str, str]:
    with db() as conn:
        row = conn.execute("SELECT value FROM system_state WHERE key='bootstrap_state'").fetchone()
    return {"state": row[0] if row else "RECOVERY_REQUIRED"}


@app.post("/api/v1/bootstrap/owner", status_code=201)
def bootstrap_owner(payload: BootstrapOwner, request: Request) -> dict[str, Any]:
    # Remote bootstrap is allowed only from an exact, administratively
    # configured HTTPS origin and requires the password provisioned at the
    # Gateway console (or a legacy one-time token) plus fresh device proof.
    remote = request_source_ip(request)
    origin = request.headers.get("origin", "").rstrip("/")
    same_origin = origin == f"{request.url.scheme}://{request.url.netloc}"
    if remote not in {"127.0.0.1", "::1", "testclient"} and not (same_origin or origin in _CORS_ORIGINS):
        raise HTTPException(403, "bootstrap_origin_not_allowed")
    username = payload.username.strip()
    if not username or any(ord(char) < 32 or ord(char) == 127 for char in username):
        raise HTTPException(422, "invalid_owner_name")
    # Browsers cannot reliably read an iPhone's private/randomized MAC. Keep a
    # neutral sentinel for the new console-password flow. Preserve metadata
    # submitted by older clients that still use the legacy token protocol.
    mac = normalize_mac(payload.mac) if payload.bootstrap_token else "unknown"
    verify_fresh(payload.timestamp, payload.nonce)
    key = load_public_key(payload.public_key_pem)
    canonical = (f"BOOTSTRAP\n{username}\n{mac}\n{payload.timestamp}\n{payload.nonce}" if payload.bootstrap_token
                else f"BOOTSTRAP\n{username}\n{payload.timestamp}\n{payload.nonce}").encode()
    try:
        key.verify(bytes.fromhex(payload.signature), canonical)
    except (ValueError, InvalidSignature) as exc:
        raise HTTPException(401, "device_signature_invalid") from exc
    pub_der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    pub_hash = hashlib.sha256(pub_der).hexdigest()
    from .recovery import generate_recovery_key, recovery_verifier
    recovery_key, recovery_raw = generate_recovery_key()
    now = int(time.time())
    remote_hash = hashlib.sha256((remote or "unknown").encode("utf-8")).hexdigest()
    with db() as attempts:
        attempts.execute("BEGIN IMMEDIATE")
        attempts.execute("DELETE FROM bootstrap_attempts WHERE attempted_at<?", (now - 15 * 60,))
        recent = attempts.execute("SELECT COUNT(*) FROM bootstrap_attempts WHERE ip_hash=?", (remote_hash,)).fetchone()[0]
        if recent >= 5:
            attempts.rollback()
            raise HTTPException(429, "bootstrap_attempts_limited")
        attempts.execute("INSERT INTO bootstrap_attempts(ip_hash,attempted_at) VALUES(?,?)", (remote_hash, now))
        attempts.commit()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = conn.execute("SELECT value FROM system_state WHERE key='bootstrap_state'").fetchone()
        token = conn.execute("SELECT * FROM bootstrap WHERE id=1").fetchone()
        owner = conn.execute("SELECT 1 FROM users WHERE role='owner' AND status='active' LIMIT 1").fetchone()
        if owner or not state or state[0] not in {"BOOTSTRAP_PENDING", "OWNER_SETUP_REQUIRED"} or not token or token["consumed_at"] is not None:
            conn.rollback(); raise HTTPException(409, "bootstrap_unavailable")
        setup_hash = token["setup_password_hash"] if "setup_password_hash" in token.keys() else None
        setup_ok = False
        if setup_hash:
            try:
                setup_ok = PASSWORDS.verify(setup_hash, payload.password)
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                setup_ok = False
        else:
            setup_ok = bool(payload.bootstrap_token and token["expires_at"] >= int(time.time())
                            and secrets.compare_digest(token["token_sha256"], token_hash(payload.bootstrap_token)))
        if not setup_ok:
            conn.rollback(); raise HTTPException(401, "bootstrap_password_invalid")
        try:
            uid, did = str(uuid.uuid4()), str(uuid.uuid4())
            conn.execute("INSERT INTO devices(id,public_key_pem,public_key_sha256,mac_declared,mac_status,status,created_at) VALUES(?,?,?,?,?,'active',?)",
                         (did, payload.public_key_pem, pub_hash, mac, "declared", utcnow()))
            consume_nonce(conn, did, payload.nonce, payload.timestamp)
            conn.execute("INSERT INTO users(id,account_id,username,password_hash,role,status,created_at) VALUES(?,?,?,?, 'owner','active',?)",
                         (uid, str(uuid.uuid4()), username, PASSWORDS.hash(payload.password), utcnow()))
            conn.execute("INSERT INTO user_devices(user_id,device_id,status,created_at) VALUES(?,?,'active',?)", (uid, did, utcnow()))
            conn.execute("INSERT INTO owner_recovery_keys(id,owner_user_id,verifier_sha256,generation,status,created_at,consumed_at) VALUES(?,?,?,?, 'active', ?, NULL)",
                         (str(uuid.uuid4()), uid, recovery_verifier(recovery_raw), 1, utcnow()))
            audit(conn, uid, "owner.recovery_key_issued", uid, "success", {"generation": 1, "source": "bootstrap"})
            conn.execute("UPDATE bootstrap SET consumed_at=?,state='consumed',setup_password_hash=NULL WHERE id=1 AND consumed_at IS NULL", (now,))
            conn.execute("UPDATE system_state SET value='OWNER_ACTIVE' WHERE key='bootstrap_state'")
            audit(conn, uid, "bootstrap.owner_created", uid, "success", {"device_id": did, "mac_status": "unknown"})
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    try:
        BOOTSTRAP_PATH.unlink(missing_ok=True)
    except OSError:
        LOG.error("Bootstrap token file cleanup failed after committed owner creation")
    return {"user_id": uid, "device_id": did, "role": "owner", "mac_status": "unknown", "message": "owner_created",
            "recovery_key": recovery_key, "recovery_key_display": "one_time_only_store_offline"}


@app.post("/api/v1/auth/login")
def login(payload: LoginRequest) -> dict[str, Any]:
    verify_fresh(payload.timestamp, payload.nonce)
    with db() as conn:
        user = conn.execute("SELECT * FROM users WHERE username=?", (payload.username,)).fetchone()
        device = conn.execute("SELECT * FROM devices WHERE id=? AND status='active'", (payload.device_id,)).fetchone()
        if not user or user["status"] != "active" or not device:
            raise HTTPException(401, "invalid_credentials_or_device")
        associated = conn.execute("SELECT 1 FROM user_devices WHERE user_id=? AND device_id=? AND status='active'", (user["id"], device["id"])).fetchone()
        if not associated:
            raise HTTPException(401, "device_not_associated")
        try:
            PASSWORDS.verify(user["password_hash"], payload.password)
        except (VerifyMismatchError, VerificationError):
            audit(conn, user["id"], "auth.login", user["id"], "denied", {"reason": "invalid_credentials"})
            raise HTTPException(401, "invalid_credentials_or_device")
        message = f"LOGIN\n{user['username']}\n{device['id']}\n{payload.timestamp}\n{payload.nonce}".encode()
        verify_signature(device["public_key_pem"], message, payload.signature)
        # Password hashing/verification and signature verification are complete before
        # taking SQLite's write lock. Recheck mutable identity state after the lock.
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("""SELECT u.id,u.username,u.role,u.status,u.credential_version,
                    d.status AS device_status,
                    EXISTS(SELECT 1 FROM user_devices ud WHERE ud.user_id=u.id AND ud.device_id=d.id AND ud.status='active') AS association_active
                FROM users u JOIN devices d ON d.id=? WHERE u.id=?""", (payload.device_id, user["id"])).fetchone()
            if (not current or current["status"] != "active" or current["device_status"] != "active"
                    or not current["association_active"]
                    or current["credential_version"] != user["credential_version"]):
                conn.rollback()
                raise HTTPException(401, "invalid_credentials_or_device")
            consume_nonce(conn, payload.device_id, payload.nonce, payload.timestamp)
            bearer = secrets.token_urlsafe(48)
            now = int(time.time())
            conn.execute("INSERT INTO sessions(token_sha256,user_id,device_id,created_at,expires_at,revoked_at,credential_version) VALUES(?,?,?,?,?,NULL,?)",
                         (token_hash(bearer), current["id"], payload.device_id, now, now + SESSION_TTL, current["credential_version"]))
            audit(conn, current["id"], "auth.login", current["id"], "success", {"device_id": payload.device_id})
            conn.commit()
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {"access_token": bearer, "token_type": "Bearer", "expires_in": SESSION_TTL, "device_id": payload.device_id, "user": {"id": current["id"], "username": current["username"], "role": current["role"]}}


@app.post("/api/v1/auth/password-device-login", status_code=201)
def password_device_login(payload: PasswordDeviceLoginRequest, request: Request) -> dict[str, Any]:
    """Register this browser's Ed25519 identity after the account password proves authority.

    This is intentionally the user-visible recovery/login path for a new device.
    TLS protects the password in transit; only a key proof and a password hash
    are included in the signed canonical message. The password is never logged.
    """
    verify_fresh(payload.timestamp, payload.nonce)
    username = payload.username.strip()
    if not username or any(ord(char) < 32 or ord(char) == 127 for char in username):
        raise HTTPException(401, "invalid_credentials_or_device")
    key = load_public_key(payload.public_key_pem)
    public_der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    public_hash = hashlib.sha256(public_der).hexdigest()
    password_hash = hashlib.sha256(payload.password.encode("utf-8")).hexdigest()
    canonical = (f"PASSWORD-DEVICE-LOGIN\n{username}\n{payload.timestamp}\n{payload.nonce}\n"
                 f"{password_hash}\n{public_hash}").encode("utf-8")
    try:
        key.verify(bytes.fromhex(payload.signature), canonical)
    except (ValueError, InvalidSignature) as exc:
        raise HTTPException(401, "invalid_credentials_or_device") from exc

    now = int(time.time())
    source_hash = token_hash(request_source_ip(request))
    account_hash = token_hash(username.casefold())
    with db() as conn:
        conn.execute("DELETE FROM password_device_attempts WHERE attempted_at < ?", (now - 3600,))
        recent = conn.execute("SELECT COUNT(*) FROM password_device_attempts WHERE ip_hash=? AND attempted_at>=?",
                              (source_hash, now - 300)).fetchone()[0]
        account_recent = conn.execute("SELECT COUNT(*) FROM password_device_attempts WHERE account_hash=? AND attempted_at>=?",
                                      (account_hash, now - 300)).fetchone()[0]
        if recent >= 10 or account_recent >= 10:
            raise HTTPException(429, "login_attempts_limited")
        conn.execute("INSERT INTO password_device_attempts(ip_hash,account_hash,attempted_at) VALUES(?,?,?)",
                     (source_hash, account_hash, now))
        user = conn.execute("SELECT * FROM users WHERE username=? AND status='active'", (username,)).fetchone()
        try:
            password_ok = bool(user and PASSWORDS.verify(user["password_hash"], payload.password))
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            password_ok = False
        if not password_ok:
            if user:
                audit(conn, user["id"], "auth.password_device_login", None, "denied", {"reason": "invalid_credentials"})
            raise HTTPException(401, "invalid_credentials_or_device")

        try:
            conn.execute("BEGIN IMMEDIATE")
            current_user = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
            if not current_user or current_user["status"] != "active" or current_user["credential_version"] != user["credential_version"]:
                conn.rollback()
                raise HTTPException(401, "invalid_credentials_or_device")
            device = conn.execute("SELECT * FROM devices WHERE public_key_sha256=?", (public_hash,)).fetchone()
            if device:
                association = conn.execute("SELECT status FROM user_devices WHERE user_id=? AND device_id=?",
                                           (current_user["id"], device["id"])).fetchone()
                if device["status"] != "active" or not association or association["status"] != "active":
                    conn.rollback()
                    raise HTTPException(401, "invalid_credentials_or_device")
                device_id = device["id"]
            else:
                device_id = str(uuid.uuid4())
                conn.execute("INSERT INTO devices(id,public_key_pem,public_key_sha256,mac_declared,mac_status,status,created_at) VALUES(?,?,?,?,?,'active',?)",
                             (device_id, payload.public_key_pem, public_hash, "unknown", "declared", utcnow()))
                conn.execute("INSERT INTO user_devices(user_id,device_id,status,created_at) VALUES(?,?,'active',?)",
                             (current_user["id"], device_id, utcnow()))
            consume_nonce(conn, device_id, payload.nonce, payload.timestamp)
            bearer = secrets.token_urlsafe(48)
            conn.execute("INSERT INTO sessions(token_sha256,user_id,device_id,created_at,expires_at,revoked_at,credential_version) VALUES(?,?,?,?,?,NULL,?)",
                         (token_hash(bearer), current_user["id"], device_id, now, now + SESSION_TTL, current_user["credential_version"]))
            audit(conn, current_user["id"], "auth.password_device_login", device_id, "success", {"device_id": device_id})
            conn.commit()
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {"access_token": bearer, "token_type": "Bearer", "expires_in": SESSION_TTL,
            "device_id": device_id, "user": {"id": current_user["id"], "username": current_user["username"], "role": current_user["role"]}}


@app.post("/api/v1/auth/device-login")
def device_login(payload: DeviceLoginRequest) -> dict[str, Any]:
    """Issue a session to an already-associated device after a fresh key proof."""
    verify_fresh(payload.timestamp, payload.nonce)
    with db() as conn:
        device = conn.execute("SELECT * FROM devices WHERE id=? AND status='active'", (payload.device_id,)).fetchone()
        if not device:
            raise HTTPException(401, "invalid_device")
        message = (f"DEVICE-LOGIN\n{payload.user_id}\n{device['id']}\n{payload.timestamp}\n{payload.nonce}"
                   if payload.user_id else f"DEVICE-LOGIN\n{device['id']}\n{payload.timestamp}\n{payload.nonce}").encode()
        verify_signature(device["public_key_pem"], message, payload.signature)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if payload.user_id:
                actor = conn.execute("""SELECT u.id,u.username,u.role,u.status,u.credential_version,d.status AS device_status
                    FROM users u JOIN user_devices ud ON ud.user_id=u.id JOIN devices d ON d.id=ud.device_id
                    WHERE d.id=? AND u.id=? AND ud.status='active' AND u.status='active'""", (device["id"], payload.user_id)).fetchone()
            else:
                matches = conn.execute("""SELECT u.id,u.username,u.role,u.status,u.credential_version,d.status AS device_status
                    FROM users u JOIN user_devices ud ON ud.user_id=u.id JOIN devices d ON d.id=ud.device_id
                    WHERE d.id=? AND ud.status='active' AND u.status='active' LIMIT 2""", (device["id"],)).fetchall()
                actor = matches[0] if len(matches) == 1 else None
            if not actor or actor["device_status"] != "active":
                conn.rollback()
                raise HTTPException(401, "invalid_device")
            consume_nonce(conn, device["id"], payload.nonce, payload.timestamp)
            bearer = secrets.token_urlsafe(48)
            now = int(time.time())
            conn.execute("INSERT INTO sessions(token_sha256,user_id,device_id,created_at,expires_at,revoked_at,credential_version) VALUES(?,?,?,?,?,NULL,?)",
                         (token_hash(bearer), actor["id"], device["id"], now, now + SESSION_TTL, actor["credential_version"]))
            audit(conn, actor["id"], "auth.device_login", actor["id"], "success", {"device_id": device["id"]})
            conn.commit()
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {"access_token": bearer, "token_type": "Bearer", "expires_in": SESSION_TTL,
            "device_id": device["id"], "user": {"id": actor["id"], "username": actor["username"], "role": actor["role"]}}


@app.post("/api/v1/auth/logout")
def logout(session: dict[str, Any] = Depends(current_session), authorization: str | None = Header(default=None)) -> dict[str, str]:
    with db() as conn:
        conn.execute("UPDATE sessions SET revoked_at=? WHERE token_sha256=? AND revoked_at IS NULL", (int(time.time()), token_hash(authorization[7:].strip())))
        deleted = conn.execute("DELETE FROM user_presence WHERE user_id=? AND device_id=?", (session["user_id"], session["device_id"])).rowcount
        if deleted:
            audit(conn, session["user_id"], "presence.logout_invalidation", session["device_id"], "success")
        audit(conn, session["user_id"], "auth.logout", session["user_id"], "success")
    return {"status": "revoked"}


def _presence_response(row: sqlite3.Row | None, now: int) -> dict[str, Any]:
    if row is None:
        return {"state": "unknown", "last_seen_at": None, "expires_at": None, "connection_method": "unknown"}
    state = "online" if int(row["expires_at"]) > now else "offline"
    iso = lambda value: datetime.fromtimestamp(int(value), timezone.utc).isoformat(timespec="seconds")
    return {"state": state, "last_seen_at": iso(row["last_seen"]), "expires_at": iso(row["expires_at"]), "connection_method": "unknown"}


@app.post("/api/v1/presence/heartbeat")
def presence_heartbeat(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    """Refresh this authenticated session's device presence; no target identity is accepted."""
    now = int(time.time())
    with db() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            actor = _revalidate_actor(conn, session, "read")
            previous = conn.execute("SELECT last_seen,expires_at FROM user_presence WHERE user_id=? AND device_id=?", (actor["user_id"], actor["device_id"])).fetchone()
            if previous and int(previous["expires_at"]) > now and now - int(previous["last_seen"]) < PRESENCE_MIN_INTERVAL_SECONDS:
                conn.commit()
                return {"state": "online", "last_seen_at": datetime.fromtimestamp(int(previous["last_seen"]), timezone.utc).isoformat(timespec="seconds"), "expires_at": datetime.fromtimestamp(int(previous["expires_at"]), timezone.utc).isoformat(timespec="seconds"), "connection_method": "unknown", "ttl_seconds": PRESENCE_TTL_SECONDS, "throttled": True}
            conn.execute("""INSERT INTO user_presence(user_id,device_id,last_seen,expires_at,connection_method)
                VALUES(?,?,?,?, 'unknown') ON CONFLICT(user_id,device_id) DO UPDATE SET
                last_seen=excluded.last_seen, expires_at=excluded.expires_at, connection_method='unknown'""",
                (actor["user_id"], actor["device_id"], now, now + PRESENCE_TTL_SECONDS))
            if not previous or int(previous["expires_at"]) <= now:
                audit(conn, actor["user_id"], "presence.online", actor["device_id"], "success", {"ttl_seconds": PRESENCE_TTL_SECONDS})
            conn.commit()
        except HTTPException:
            if conn.in_transaction: conn.rollback()
            raise
        except Exception:
            if conn.in_transaction: conn.rollback()
            raise
    return {"state": "online", "last_seen_at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"), "expires_at": datetime.fromtimestamp(now + PRESENCE_TTL_SECONDS, timezone.utc).isoformat(timespec="seconds"), "connection_method": "unknown", "ttl_seconds": PRESENCE_TTL_SECONDS, "throttled": False}


@app.get("/api/v1/presence/me")
def presence_me(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    """Read presence for the caller's own user/device pair only."""
    now = int(time.time())
    with db() as conn:
        _revalidate_actor(conn, session, "read")
        row = conn.execute("SELECT last_seen,expires_at,connection_method FROM user_presence WHERE user_id=? AND device_id=?", (session["user_id"], session["device_id"])).fetchone()
    return _presence_response(row, now)


@app.post("/api/v1/users", status_code=201)
def create_user(payload: CreateUser, session: dict[str, Any] = Depends(require_permission("manage_users"))) -> dict[str, Any]:
    if payload.role not in ROLES:
        raise HTTPException(422, "invalid_role")
    if payload.role == "owner":
        with db() as conn:
            audit(conn, session["user_id"], "user.owner_creation_attempt", payload.username, "denied",
                  {"reason": "owner_creation_requires_bootstrap_or_local_recovery"})
        raise HTTPException(403, "owner_creation_requires_bootstrap_or_local_recovery")
    # Argon2 hashing is deliberately completed before acquiring the SQLite write lock.
    password_hash = PASSWORDS.hash(payload.password)
    with db() as conn:
        uid = str(uuid.uuid4())
        try:
            conn.execute("BEGIN IMMEDIATE")
            actor = _revalidate_actor(conn, session, "manage_users")
            device = conn.execute("SELECT id FROM devices WHERE id=? AND status='active'", (payload.device_id,)).fetchone()
            if not device:
                raise HTTPException(422, "active_device_required")
            try:
                conn.execute("INSERT INTO users(id,account_id,username,password_hash,role,status,created_at) VALUES(?,?,?,?,?,'active',?)",
                             (uid, str(uuid.uuid4()), payload.username, password_hash, payload.role, utcnow()))
                conn.execute("INSERT INTO user_devices(user_id,device_id,status,created_at) VALUES(?,?,'active',?)", (uid, payload.device_id, utcnow()))
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise HTTPException(409, "username_or_association_conflict") from exc
            audit(conn, actor["user_id"], "user.created", uid, "success", {"role": payload.role, "device_id": payload.device_id})
            conn.commit()
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {"id": uid, "username": payload.username, "role": payload.role, "device_id": payload.device_id}


@app.get("/api/v1/users")
def list_users(session: dict[str, Any] = Depends(require_permission("manage_users"))) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute("SELECT id,username,role,status,created_at FROM users ORDER BY created_at").fetchall()
    return {"users": [dict(r) for r in rows]}


def _record_denial(conn: sqlite3.Connection, actor_id: str | None, action: str,
                   target_id: str, reason: str, status_code: int, error: str,
                   extra_details: dict | None = None) -> None:
    """Persist a denial before returning its HTTP error; never include secrets."""
    details = {"reason": reason, **(extra_details or {})}
    audit(conn, actor_id, action, target_id, "denied", details)
    conn.commit()
    raise HTTPException(status_code, error)


def _reauthenticated_owner(conn: sqlite3.Connection, session: dict[str, Any],
                           current_password: str, action: str, target_id: str) -> sqlite3.Row:
    actor = conn.execute("SELECT id,username,password_hash,role,status,credential_version FROM users WHERE id=?",
                         (session["user_id"],)).fetchone()
    if not actor or actor["status"] != "active" or actor["role"] != "owner":
        _record_denial(conn, session.get("user_id"), action, target_id,
                       "actor_not_active_owner", 403, "permission_denied")
    live_session = conn.execute("""SELECT s.revoked_at,s.expires_at,s.credential_version,d.status AS device_status
        FROM sessions s JOIN devices d ON d.id=s.device_id
        WHERE s.token_sha256=? AND s.user_id=?""",
        (session["token_sha256"], actor["id"])).fetchone()
    if (not live_session or live_session["revoked_at"] is not None
            or live_session["expires_at"] < int(time.time())
            or live_session["device_status"] != "active"
            or live_session["credential_version"] != actor["credential_version"]):
        _record_denial(conn, actor["id"], action, target_id,
                       "session_no_longer_valid", 401, "session_invalid_or_expired")
    try:
        password_ok = PASSWORDS.verify(actor["password_hash"], current_password)
    except (InvalidHashError, VerifyMismatchError, VerificationError, TypeError, ValueError):
        password_ok = False
    if not password_ok:
        _record_denial(conn, actor["id"], action, target_id,
                       "reauthentication_failed", 401, "reauthentication_failed")
    return actor


@app.patch("/api/v1/users/{user_id}/role")
def change_user_role(user_id: str, payload: ChangeUserRole,
                     session: dict[str, Any] = Depends(current_session)) -> dict[str, str]:
    action = "user.role_changed"
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        actor = _reauthenticated_owner(conn, session, payload.current_password, action, user_id)
        if payload.role not in ROLES:
            _record_denial(conn, actor["id"], action, user_id,
                           "invalid_role", 400, "invalid_role")
        if user_id == actor["id"]:
            extra = {}
            if actor["role"] == "owner" and actor["status"] == "active" and payload.role != "owner":
                count = conn.execute("SELECT COUNT(*) FROM users WHERE role='owner' AND status='active'").fetchone()[0]
                if count <= 1:
                    extra["invariant"] = "last_active_owner_protected"
            _record_denial(conn, actor["id"], action, user_id,
                           "self_role_change_forbidden", 403, "self_role_change_forbidden", extra)
        target = conn.execute("SELECT id,role,status FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            _record_denial(conn, actor["id"], action, user_id,
                           "user_not_found", 404, "user_not_found")
        if target["role"] == "owner" and target["status"] == "active" and payload.role != "owner":
            active_owners = conn.execute("SELECT COUNT(*) FROM users WHERE role='owner' AND status='active'").fetchone()[0]
            if active_owners <= 1:
                _record_denial(conn, actor["id"], action, user_id,
                               "last_active_owner_protected", 409, "last_active_owner_protected")
        old_role = target["role"]
        try:
            conn.execute("UPDATE users SET role=? WHERE id=?", (payload.role, user_id))
            if old_role == "owner" and payload.role != "owner":
                invalidated = conn.execute("UPDATE owner_recovery_keys SET status='consumed',consumed_at=? WHERE owner_user_id=? AND status='active'",
                                           (utcnow(), user_id)).rowcount
                if invalidated:
                    audit(conn, actor["id"], "owner.recovery_key_invalidated", user_id, "success", {"reason": "owner_role_removed"})
            audit(conn, actor["id"], action, user_id, "success",
                  {"previous_role": old_role, "new_role": payload.role})
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            if "last_active_owner_protected" in str(exc):
                conn.execute("BEGIN IMMEDIATE")
                _record_denial(conn, actor["id"], action, user_id,
                               "last_active_owner_protected", 409, "last_active_owner_protected")
            # Best-effort operational audit after rollback. If audit storage itself
            # is unavailable, the role change remains rolled back and the API fails closed.
            try:
                conn.execute("BEGIN IMMEDIATE")
                audit(conn, actor["id"], "user.role_change_failed", user_id, "failed",
                      {"reason": "database_operation_or_audit_failure"})
                conn.commit()
            except sqlite3.Error:
                conn.rollback()
            raise
    return {"id": user_id, "role": payload.role, "status": "updated"}


@app.patch("/api/v1/users/{user_id}/status")
def change_user_status(user_id: str, payload: ChangeUserStatus,
                       session: dict[str, Any] = Depends(current_session)) -> dict[str, str]:
    action = "user.status_changed"
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        actor = _reauthenticated_owner(conn, session, payload.current_password, action, user_id)
        if payload.status not in {"active", "revoked"}:
            _record_denial(conn, actor["id"], action, user_id,
                           "invalid_status", 400, "invalid_status")
        if user_id == actor["id"] and payload.status != "active":
            extra = {}
            if actor["role"] == "owner" and actor["status"] == "active":
                count = conn.execute("SELECT COUNT(*) FROM users WHERE role='owner' AND status='active'").fetchone()[0]
                if count <= 1:
                    extra["invariant"] = "last_active_owner_protected"
            _record_denial(conn, actor["id"], action, user_id,
                           "self_deactivation_forbidden", 403, "self_deactivation_forbidden", extra)
        target = conn.execute("SELECT id,role,status FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            _record_denial(conn, actor["id"], action, user_id,
                           "user_not_found", 404, "user_not_found")
        if target["role"] == "owner" and target["status"] == "active" and payload.status != "active":
            active_owners = conn.execute("SELECT COUNT(*) FROM users WHERE role='owner' AND status='active'").fetchone()[0]
            if active_owners <= 1:
                _record_denial(conn, actor["id"], action, user_id,
                               "last_active_owner_protected", 409, "last_active_owner_protected")
        old_status = target["status"]
        try:
            if old_status != payload.status:
                # Advance the generation on every real status transition. In particular,
                # a login begun before deactivation cannot survive a later reactivation,
                # including if deactivation used the legacy owner-only revoke route.
                conn.execute("UPDATE users SET status=?,credential_version=credential_version+1 WHERE id=?", (payload.status, user_id))
            else:
                conn.execute("UPDATE users SET status=? WHERE id=?", (payload.status, user_id))
            if payload.status != "active":
                invalidated = conn.execute("UPDATE owner_recovery_keys SET status='consumed',consumed_at=? WHERE owner_user_id=? AND status='active'",
                                           (utcnow(), user_id)).rowcount
                if invalidated:
                    audit(conn, actor["id"], "owner.recovery_key_invalidated", user_id, "success", {"reason": "account_deactivated"})
                now = int(time.time())
                conn.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                             (now, user_id))
                conn.execute("UPDATE user_devices SET status='revoked' WHERE user_id=?", (user_id,))
            elif old_status != "active":
                # Reactivation restores eligible device associations, but never old sessions.
                conn.execute("UPDATE user_devices SET status='active' WHERE user_id=? AND EXISTS "
                             "(SELECT 1 FROM devices WHERE devices.id=user_devices.device_id AND devices.status='active')",
                             (user_id,))
            audit(conn, actor["id"], action, user_id, "success",
                  {"previous_status": old_status, "new_status": payload.status})
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            if "last_active_owner_protected" in str(exc):
                conn.execute("BEGIN IMMEDIATE")
                _record_denial(conn, actor["id"], action, user_id,
                               "last_active_owner_protected", 409, "last_active_owner_protected")
            try:
                conn.execute("BEGIN IMMEDIATE")
                audit(conn, actor["id"], "user.status_change_failed", user_id, "failed",
                      {"reason": "database_operation_or_audit_failure"})
                conn.commit()
            except sqlite3.Error:
                conn.rollback()
            raise
    return {"id": user_id, "status": payload.status, "updated": "true"}


def _gateway_identity() -> tuple[Ed25519PrivateKey, str, str]:
    """Load a pre-provisioned Gateway Ed25519 identity; never auto-create or rotate it."""
    private_path = Path(os.environ.get("SOLARMINER_GATEWAY_IDENTITY_PRIVATE_KEY", "/var/lib/solarminer/gateway-identity.key"))
    public_path = Path(os.environ.get("SOLARMINER_GATEWAY_IDENTITY_PUBLIC_KEY", "/etc/solarminer/gateway-identity.pub.pem"))
    try:
        if os.name == "posix" and private_path.exists() and (private_path.stat().st_mode & 0o077):
            raise HTTPException(503, "gateway_identity_private_key_permissions_invalid")
        private = serialization.load_pem_private_key(private_path.read_bytes(), password=None)
        public = serialization.load_pem_public_key(public_path.read_bytes())
    except Exception as exc:
        raise HTTPException(503, "gateway_identity_not_configured; invite_creation_disabled") from exc
    if not isinstance(private, Ed25519PrivateKey) or not isinstance(public, Ed25519PublicKey):
        raise HTTPException(503, "gateway_ed25519_identity_required")
    derived = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    configured = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if not secrets.compare_digest(derived, configured):
        raise HTTPException(503, "gateway_identity_key_mismatch")
    fp = hashlib.sha256(configured).hexdigest()
    return private, public_path.read_text(encoding="utf-8"), fp


def _gateway_qr_fingerprint() -> str:
    """Fingerprint of a provisioned Gateway identity key, not a /health response."""
    return _gateway_identity()[2]


@app.get("/api/v1/gateway/identity")
def gateway_identity_challenge(timestamp: int, nonce: str) -> dict[str, Any]:
    verify_fresh(timestamp, nonce)
    private, public_pem, fp = _gateway_identity()
    canonical = f"GET\n/api/v1/gateway/identity\n{timestamp}\n{nonce}".encode()
    return {"public_key_pem": public_pem, "fingerprint_sha256": fp, "timestamp": timestamp,
            "nonce": nonce, "signature": private.sign(canonical).hex(), "signature_algorithm": "Ed25519"}


@app.post("/api/v1/invites", status_code=201)
def create_invite(payload: CreateInvite, request: Request,
                  session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    if payload.role not in {"viewer", "operator", "guest"}:
        raise HTTPException(422, "invite_role_not_allowed")
    role = "viewer" if payload.role == "guest" else payload.role
    # The PWA renders the QR locally. The Gateway returns only the short-lived
    # invitation secret and its stable identity fingerprint.
    fp = _gateway_qr_fingerprint()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            conn.rollback()
            raise HTTPException(403, "owner_only")
        token = secrets.token_urlsafe(32)
        invite_id = str(uuid.uuid4())
        now = int(time.time())
        ttl = int(os.environ.get("SOLARMINER_INVITE_TTL_SECONDS", "43200"))
        if not 300 <= ttl <= 604800:
            conn.rollback()
            raise HTTPException(503, "invite_ttl_configuration_invalid")
        expires = now + ttl
        conn.execute("INSERT INTO invites(id,token_hash,owner_id,role,label,created_at,expires_at) VALUES(?,?,?,?,?,?,?)",
                     (invite_id, token_hash(token), actor["user_id"], role, payload.label.strip(), now, expires))
        invite_code = {"token": token, "fp": fp, "exp": expires}
        audit(conn, actor["user_id"], "invite.created", invite_id, "success", {"role": role, "expires_at": expires})
        conn.commit()
    return {"invite_id": invite_id, "invite_code": invite_code,
            "expires_at": expires, "role": role, "label": payload.label.strip()}


@app.get("/api/v1/invites")
def list_invites(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
        now = int(time.time())
        rows = conn.execute("SELECT id,role,label,created_at,expires_at,used_at,revoked_at,owner_id FROM invites ORDER BY created_at DESC LIMIT 500").fetchall()
    items = []
    for row in rows:
        state = "revoked" if row["revoked_at"] else "used" if row["used_at"] else "expired" if row["expires_at"] < now else "pending"
        items.append({"invite_id": row["id"], "role": row["role"], "label": row["label"], "created_at": row["created_at"], "expires_at": row["expires_at"], "used_at": row["used_at"], "revoked_at": row["revoked_at"], "state": state})
    return {"invites": items}


@app.post("/api/v1/invites/{invite_id}/revoke")
def revoke_invite(invite_id: str, session: dict[str, Any] = Depends(current_session)) -> dict[str, str]:
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            conn.rollback()
            raise HTTPException(403, "owner_only")
        row = conn.execute("SELECT * FROM invites WHERE id=?", (invite_id,)).fetchone()
        if not row:
            conn.rollback()
            raise HTTPException(404, "invite_not_found")
        if row["used_at"] is not None or row["revoked_at"] is not None or row["expires_at"] < int(time.time()):
            conn.rollback()
            raise HTTPException(409, "invite_not_pending")
        now = int(time.time())
        conn.execute("UPDATE invites SET revoked_at=?,revoked_by=? WHERE id=? AND used_at IS NULL AND revoked_at IS NULL",
                     (now, actor["user_id"], invite_id))
        audit(conn, actor["user_id"], "invite.revoked", invite_id, "success")
        conn.commit()
    return {"status": "revoked"}


@app.post("/api/v1/invites/redeem", status_code=201)
def redeem_invite(payload: RedeemInvite, request: Request) -> dict[str, Any]:
    now = int(time.time())
    try:
        verify_fresh(payload.timestamp, payload.nonce)
        mac = normalize_mac(payload.mac)
        pubkey = load_public_key(payload.client_pubkey_pem)
    except HTTPException:
        raise
    digest = token_hash(payload.invite_token)
    ip_hash = token_hash(request_source_ip(request))
    # Small local rate limit; only hashes of source IPs are retained.
    with db() as conn:
        conn.execute("DELETE FROM invite_attempts WHERE attempted_at < ?", (now - 3600,))
        attempts = conn.execute("SELECT COUNT(*) FROM invite_attempts WHERE ip_hash=? AND attempted_at>=?", (ip_hash, now - 300)).fetchone()[0]
        if attempts >= 20:
            audit(conn, None, "invite.redeem", None, "denied", {"reason": "rate_limited"})
            raise HTTPException(429, "invite_rate_limited")
        conn.execute("INSERT INTO invite_attempts(ip_hash,attempted_at) VALUES(?,?)", (ip_hash, now))
        invite = conn.execute("SELECT * FROM invites WHERE token_hash=?", (digest,)).fetchone()
        if not invite or invite["used_at"] is not None or invite["revoked_at"] is not None or invite["expires_at"] < now:
            audit(conn, None, "invite.redeem", None, "denied", {"reason": "invalid_or_expired"})
            raise HTTPException(400, "invite_invalid_expired_or_used")
        pub_der = pubkey.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        pub_digest = hashlib.sha256(pub_der).hexdigest()
        canonical = "\n".join(["POST", "/api/v1/invites/redeem", str(payload.timestamp), payload.nonce,
            digest, payload.username, hashlib.sha256(payload.password.encode()).hexdigest(), mac, pub_digest]).encode()
        try:
            pubkey.verify(bytes.fromhex(payload.signature), canonical)
        except (ValueError, InvalidSignature) as exc:
            audit(conn, None, "invite.redeem", invite["id"], "denied", {"reason": "signature_invalid"})
            raise HTTPException(401, "invite_signature_invalid") from exc
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT * FROM invites WHERE id=?", (invite["id"],)).fetchone()
            if not current or current["used_at"] is not None or current["revoked_at"] is not None or current["expires_at"] < int(time.time()):
                conn.rollback()
                raise HTTPException(409, "invite_already_consumed_or_invalid")
            try:
                conn.execute("INSERT INTO invite_nonces(token_hash,nonce,timestamp) VALUES(?,?,?)", (digest, payload.nonce, payload.timestamp))
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise HTTPException(401, "nonce_replayed") from exc
            conn.execute("DELETE FROM invite_nonces WHERE timestamp < ?", (int(time.time()) - NONCE_WINDOW - 60,))
            if conn.execute("SELECT 1 FROM users WHERE username=?", (payload.username,)).fetchone():
                conn.rollback()
                raise HTTPException(409, "username_unavailable")
            user_id, device_id = str(uuid.uuid4()), str(uuid.uuid4())
            account_id = str(uuid.uuid4())
            password_hash = PASSWORDS.hash(payload.password)
            conn.execute("INSERT INTO users(id,account_id,username,password_hash,role,status,created_at) VALUES(?,?,?,?,?,'active',?)",
                         (user_id, account_id, payload.username, password_hash, current["role"], utcnow()))
            conn.execute("INSERT INTO devices(id,public_key_pem,public_key_sha256,mac_declared,mac_status,status,created_at) VALUES(?,?,?,?, 'declared','active',?)",
                         (device_id, payload.client_pubkey_pem, pub_digest, mac, utcnow()))
            conn.execute("INSERT INTO user_devices(user_id,device_id,status,created_at) VALUES(?,?,'active',?)", (user_id, device_id, utcnow()))
            bearer = secrets.token_urlsafe(48)
            conn.execute("INSERT INTO sessions(token_sha256,user_id,device_id,created_at,expires_at,revoked_at,credential_version) VALUES(?,?,?,?,?,NULL,1)",
                         (token_hash(bearer), user_id, device_id, now, now + SESSION_TTL))
            changed = conn.execute("UPDATE invites SET used_at=? WHERE id=? AND used_at IS NULL AND revoked_at IS NULL AND expires_at>=?", (now, current["id"], now)).rowcount
            if changed != 1:
                conn.rollback()
                raise HTTPException(409, "invite_already_consumed_or_invalid")
            audit(conn, user_id, "invite.redeemed", current["id"], "success", {"device_id": device_id, "role": current["role"]})
            conn.commit()
        except HTTPException:
            if conn.in_transaction: conn.rollback()
            raise
        except Exception:
            if conn.in_transaction: conn.rollback()
            raise
    return {"access_token": bearer, "token_type": "Bearer", "expires_in": SESSION_TTL, "device_id": device_id,
            "user": {"id": user_id, "username": payload.username, "role": current["role"]}}


def _update_state_write(conn: sqlite3.Connection, state: str, target_version: str | None, details: dict[str, Any]) -> str:
    now = int(time.time())
    op = str(uuid.uuid4())
    conn.execute("INSERT INTO update_operations(id,state,installed_version,target_version,created_at,updated_at,details_json) VALUES(?,?,?,?,?,?,?)",
                 (op, state, PACKAGE_VERSION, target_version, now, now, json.dumps(details, separators=(",", ":"))))
    return op


def _prune_staged_gateway_packages(package_dir: Path) -> dict[str, Any]:
    """Free only obsolete, verified Gateway packages before downloading a newer one."""
    removed = 0
    if (package_dir.is_symlink() or (package_dir.parent).is_symlink()
            or package_dir.parent.parent.is_symlink()):
        return {"status": "skipped", "reason": "staging_directory_symlink_rejected", "removed": 0}
    package_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        staging_root = package_dir.resolve()
        owner_uid = package_dir.stat().st_uid
        keep: set[Path] = set()
        with db() as conn:
            rows = conn.execute("SELECT state,details_json FROM update_operations "
                                "ORDER BY updated_at DESC,rowid DESC").fetchall()
        committed = 0
        active_states = {"APPLY_QUEUED", "PRECHECK", "BACKUP_CREATED", "STAGED",
                         "SYSTEM_COMPONENTS_UPDATING", "SWITCHED", "SERVICE_RESTARTING",
                         "HEALTH_CHECKING", "ROLLING_BACK"}
        for row in rows:
            if row["state"] == "COMMITTED":
                if committed >= 2:
                    continue
                committed += 1
            elif row["state"] not in active_states:
                continue
            try:
                details = json.loads(row["details_json"] or "{}")
                raw_path = details.get("package_path") if isinstance(details, dict) else None
                candidate = Path(raw_path).resolve() if isinstance(raw_path, str) else None
            except (OSError, ValueError, json.JSONDecodeError):
                candidate = None
            if candidate is not None and candidate.parent == staging_root:
                keep.add(candidate)
        for package in package_dir.glob("*.deb.verified"):
            try:
                metadata = package.lstat()
                sidecar = package.with_suffix(package.suffix + ".manifest.json")
                if (package.is_symlink() or not package.is_file() or metadata.st_uid != owner_uid
                        or package.resolve() in keep or sidecar.is_symlink() or not sidecar.is_file()
                        or sidecar.stat().st_uid != owner_uid):
                    continue
                manifest = json.loads(sidecar.read_text(encoding="utf-8"))
                if (not isinstance(manifest, dict) or manifest.get("package_name") != "solarminer-gateway"
                        or not isinstance(manifest.get("version"), str)):
                    continue
                package.unlink()
                sidecar.unlink()
                removed += 1
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        return {"status": "completed", "retained": len(keep), "removed": removed}
    except (OSError, sqlite3.Error):
        return {"status": "skipped", "reason": "staging_cleanup_failed", "removed": removed}


def _check_system_update_manifest(manifest_url: str, session: dict[str, Any], *,
                                  manifest_origins: set[str] | None = None,
                                  package_origins: set[str] | None = None,
                                  repository_url: str | None = None) -> dict[str, Any]:
    key_path = os.environ.get("SOLARMINER_RELEASE_PUBLIC_KEY", "/etc/solarminer/release-pubkey.pem")
    try:
        parsed = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(manifest_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise update_manager.UpdateValidationError("manifest_url_not_authorized_https")
        manifest_origin = update_manager.normalize_https_origin(
            f"https://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else ""))
        allowed_manifest_origins = manifest_origins or {manifest_origin}
        if manifest_origin not in allowed_manifest_origins:
            raise update_manager.UpdateValidationError("manifest_origin_not_authorized")
        request = __import__("urllib.request", fromlist=["Request"]).Request(
            manifest_url, headers={"Accept": "application/json", "User-Agent": f"SolarMiner-CODE02/{PACKAGE_VERSION}"})
        with update_manager.open_allowed_https_url(request, allowed_manifest_origins, timeout=8) as response:
            final = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(response.geturl())
            final_origin = (update_manager.normalize_https_origin(
                f"https://{final.hostname}" + (f":{final.port}" if final.port else ""))
                if final.scheme == "https" and final.hostname else "")
            if final_origin not in allowed_manifest_origins:
                raise update_manager.UpdateValidationError("manifest_redirect_origin_changed")
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise update_manager.UpdateValidationError("manifest_too_large")
        manifest = json.loads(raw)
        key = update_manager.load_release_key(key_path)
        checked = update_manager.verify_manifest(manifest, key, PACKAGE_VERSION)
        comparison = subprocess.run(
            ["/usr/bin/dpkg", "--compare-versions", manifest["version"], "gt", PACKAGE_VERSION],
            capture_output=True, timeout=3, check=False)
        if comparison.returncode == 1:
            with db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                op = _update_state_write(conn, "CURRENT", manifest["version"],
                    {"latest_version": manifest["version"], "signature_valid": True,
                     "repository_url": repository_url})
                audit(conn, session["user_id"], "system.update.check_current", op, "success",
                      {"latest_version": manifest["version"], "repository_url": repository_url})
                conn.commit()
            return {"status": "current", "operation_id": op,
                    "installed_version": PACKAGE_VERSION, "latest_version": manifest["version"],
                    "signature_valid": True, "compatible": True,
                    "activation_available": False, "message": "gateway_already_at_or_newer_than_release",
                    **({"repository_url": repository_url} if repository_url else {})}
        if comparison.returncode != 0:
            raise update_manager.UpdateValidationError("release_version_comparison_failed")
        package_origin = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(manifest["package_url"])
        package_origin_value = update_manager.normalize_https_origin(
            f"https://{package_origin.hostname}" + (f":{package_origin.port}" if package_origin.port else "")) if package_origin.hostname else ""
        allowed_package_origins = package_origins or {manifest_origin}
        if package_origin_value not in allowed_package_origins:
            raise update_manager.UpdateValidationError("package_origin_not_authorized")
        data_dir = Path(os.environ.get("SOLARMINER_DATA_DIR", "/var/lib/solarminer"))
        package_dir = data_dir / "releases" / "verified"
        staging_cleanup = _prune_staged_gateway_packages(package_dir)
        free = shutil.disk_usage(data_dir if data_dir.exists() else data_dir.parent).free
        needed = int(manifest["package_size"]) * 2 + 64 * 1024 * 1024
        if free < needed:
            raise update_manager.UpdateValidationError("insufficient_disk_space")
        package_path = update_manager.download_and_verify_package(manifest, package_dir, allowed_package_origins)
        manifest_path = package_path.with_suffix(package_path.suffix + ".manifest.json")
        manifest_tmp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
        manifest_tmp.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        os.chmod(manifest_tmp, 0o600)
        with manifest_tmp.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(manifest_tmp, manifest_path)
        try:
            preflight = update_helper_client.request("preflight")
            activation_available = preflight.get("status") == "ready"
            preflight_reason = None if activation_available else "update_preflight_not_ready"
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            activation_available = False
            candidate_reason = str(exc)
            preflight_reason = (candidate_reason if re.fullmatch(r"[A-Za-z0-9_.:-]{1,180}", candidate_reason)
                                else "update_preflight_unavailable")
        details = {"manifest_signature": "valid", "package_sha256": checked["sha256"],
                   "package_path": str(package_path), "manifest_path": str(manifest_path),
                   "space_required": needed, "staging_cleanup": staging_cleanup,
                   "activation_available": activation_available,
                   "preflight_reason": preflight_reason}
        if repository_url:
            details["repository_url"] = repository_url
        with db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            op = _update_state_write(conn, "VERIFIED", manifest["version"], details)
            audit(conn, session["user_id"], "system.update.package_verified", op, "success",
                  {"version": manifest["version"], "sha256": checked["sha256"],
                   "activation_available": activation_available, "repository_url": repository_url})
            conn.commit()
        result = {"status": "verified_staged", "operation_id": op, "installed_version": PACKAGE_VERSION,
                  "available_version": manifest["version"], "changelog": manifest["changelog"],
                  "size": checked["package_size"], "sha256": checked["sha256"],
                  "signature_valid": True, "compatible": True, "space_required": needed,
                  "migration_requirements": manifest["migration_requirements"],
                  "activation_available": activation_available,
                  "preflight_reason": preflight_reason,
                  "message": "signed_package_ready_for_apply" if activation_available else "package_verified_but_independent_recovery_preflight_failed"}
        if repository_url:
            result["repository_url"] = repository_url
        return result
    except (update_manager.UpdateValidationError, ValueError, OSError, sqlite3.Error, TimeoutError, subprocess.TimeoutExpired) as exc:
        reason = str(exc) if isinstance(exc, update_manager.UpdateValidationError) else type(exc).__name__
        LOG.error("Signed Gateway update check failed reason=%s", reason)
        with db() as conn:
            op = _update_state_write(conn, "FAILED", None, {"reason": reason})
            audit(conn, session["user_id"], "system.update.manifest_rejected", op, "denied",
                  {"reason": reason[:120], "repository_url": repository_url})
        return {"status": "rejected", "installed_version": PACKAGE_VERSION, "signature_valid": False,
                "compatible": False, "message": reason, "activation_available": False,
                **({"repository_url": repository_url} if repository_url else {})}


@app.get("/api/v1/system/update/check")
def check_system_update(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    manifest_url = os.environ.get("SOLARMINER_RELEASE_MANIFEST_URL", "").strip()
    if not manifest_url:
        return {"status": "not_configured", "installed_version": PACKAGE_VERSION, "available_version": None,
                "signature_valid": False, "compatible": False, "message": "release_origin_not_configured", "activation_available": False}
    return _check_system_update_manifest(manifest_url, session)


@app.get("/api/v1/system/update/source")
def read_system_update_source(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
        row = conn.execute("SELECT value FROM system_state WHERE key='update_repository_url'").fetchone()
    allowlist_path = os.environ.get("SOLARMINER_UPDATE_SOURCE_ALLOWLIST", update_manager.DEFAULT_UPDATE_SOURCES_PATH)
    try:
        sources = update_manager.list_update_sources(allowlist_path)
    except update_manager.UpdateValidationError:
        sources = []
    allowed = [item["repository_url"] for item in sources]
    selected = row["value"] if row and row["value"] in allowed else (allowed[0] if allowed else "")
    return {"repository_url": selected, "allowed_repositories": allowed,
            "policy": "administrative_allowlist"}


def _read_tailscale_status() -> dict[str, Any]:
    """Read sanitized Tailscale identity through the root-owned broker socket."""
    try:
        status_data = update_helper_client.request("tailscale_status")
    except (OSError, RuntimeError, ValueError):
        return {"installed": False, "connected": False, "dns_name": None, "https_url": None,
                "helper_available": False, "certificate_valid": False, "nginx_config_valid": False,
                "nginx_active": False, "gateway_active": False}
    if not isinstance(status_data, dict):
        return {"installed": False, "connected": False, "dns_name": None, "https_url": None,
                "helper_available": False, "certificate_valid": False, "nginx_config_valid": False,
                "nginx_active": False, "gateway_active": False}
    return {**{key: status_data.get(key) for key in ("installed", "connected", "dns_name", "https_url",
              "certificate_valid", "nginx_config_valid", "nginx_config_error", "nginx_active", "gateway_active")},
            "helper_available": True}


def _start_tailscale_auth() -> dict[str, Any]:
    """Start Tailscale through the root-owned broker and expose only a login URL."""
    try:
        payload = update_helper_client.request("tailscale_connect")
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(503, "tailscale_start_unavailable") from exc
    auth_url = payload.get("auth_url")
    if auth_url is not None and (not isinstance(auth_url, str) or
            not re.fullmatch(r"https://login\.tailscale\.com/a/[A-Za-z0-9_-]{6,128}", auth_url)):
        raise HTTPException(503, "tailscale_start_unavailable")
    return {"started": True, "connected": payload.get("connected") is True, "auth_url": auth_url}


def _normalize_tailscale_endpoint(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 253:
        raise HTTPException(422, "invalid_tailscale_endpoint")
    try:
        parsed = urlsplit(value.strip())
        hostname = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(422, "invalid_tailscale_endpoint") from exc
    if (parsed.scheme.lower() != "https" or not hostname.endswith(".ts.net") or
            parsed.username or parsed.password or port not in (None, 443) or
            parsed.path not in ("", "/") or parsed.query or parsed.fragment or
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.ts\.net", hostname)):
        raise HTTPException(422, "invalid_tailscale_endpoint")
    return f"https://{hostname}"


@app.get("/api/v1/system/tailscale")
def read_tailscale_access(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
        row = conn.execute("SELECT value FROM system_state WHERE key='tailscale_endpoint'").fetchone()
    status_data = _read_tailscale_status()
    detected = status_data.get("https_url") if status_data.get("connected") else None
    configured = row["value"] if row else None
    endpoint = configured or detected
    # The periodic certificate job issues a cert for the live MagicDNS name.
    # Stale files from a previous Tailnet identity must not be reported as ready.
    tls_ready = bool(endpoint and detected and endpoint == detected and
                     status_data.get("certificate_valid") is True and
                     status_data.get("nginx_config_valid") is True and
                     status_data.get("nginx_active") is True and
                     status_data.get("gateway_active") is True)
    return {"installed": bool(status_data.get("installed")), "connected": bool(status_data.get("connected")),
            "dns_name": status_data.get("dns_name"), "detected_endpoint": detected,
            "configured_endpoint": configured, "endpoint": endpoint, "https_ready": tls_ready,
            "checks": {key: status_data.get(key) is True for key in
                       ("certificate_valid", "nginx_config_valid", "nginx_active", "gateway_active")},
            "nginx_config_error": status_data.get("nginx_config_error", ""),
            "helper_available": status_data.get("helper_available") is True,
            "router_ports_required": False,
            "note": "O Gateway tem de ser autorizado no Tailnet; a emissão HTTPS exige MagicDNS e HTTPS Certificates ativos no painel Tailscale."}


@app.get("/api/v1/system/console")
def read_gateway_console(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    try:
        result = update_helper_client.request("diagnostics")
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(503, "gateway_console_unavailable") from exc
    logs = result.get("logs")
    if result.get("status") != "ok" or not isinstance(logs, str):
        raise HTTPException(503, "gateway_console_unavailable")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
        audit(conn, actor["user_id"], "system.console.logs_read", "allowlisted_gateway_services", "success",
              {"characters": len(logs), "truncated": result.get("truncated") is True})
    services = result.get("services")
    resources = result.get("resources")
    return {"state": "available", "captured_at": utcnow(), "logs": logs,
            "services": services if isinstance(services, dict) else {},
            "resources": resources if isinstance(resources, dict) else {},
            "truncated": result.get("truncated") is True,
            "scope": "Allowlisted Gateway service status, CPU/RAM/storage metrics and service logs; recent Tailscale/Nginx setup log tail."}


@app.get("/api/v1/system/diagnostics-upload")
def read_diagnostics_upload(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    """Owner-only status for the private GitHub diagnostics uploader; never return its token."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    return error_reporting.diagnostics_upload_status()


@app.post("/api/v1/system/client-diagnostics")
def receive_client_diagnostics(payload: dict[str, Any],
                               session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Persist only a strict, privacy-safe summary of PWA endpoint checks for later GitHub reports."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    events = payload.get("events") if isinstance(payload, dict) and set(payload) == {"events"} else None
    if not isinstance(events, list) or not events or len(events) > 20:
        raise HTTPException(422, "client_diagnostics_invalid")
    browsers = {"Chrome", "Chrome_iOS", "Safari", "Firefox", "Edge", "Other"}
    endpoints = {"LAN", "Tailscale", "Hosted", "Other"}
    routes = {"/api/v1/health", "/api/v1/info", "/api/v1/bootstrap/status"}
    outcomes = {"success", "auth_required", "http_error", "timeout", "browser_network_error",
                "request_error", "invalid_json", "invalid_response", "gateway_contract_error"}
    safe_events: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict) or set(event) - {"occurred_at", "browser", "endpoint_kind", "route", "outcome", "latency_ms", "http_status", "error_name"}:
            raise HTTPException(422, "client_diagnostics_invalid")
        timestamp, browser, endpoint, route = (event.get("occurred_at"), event.get("browser"),
                                                  event.get("endpoint_kind"), event.get("route"))
        try:
            occurred = datetime.fromisoformat(timestamp.replace("Z", "+00:00")) if isinstance(timestamp, str) else None
        except ValueError:
            occurred = None
        latency = event.get("latency_ms")
        outcome, http_status, error_name = event.get("outcome"), event.get("http_status"), event.get("error_name")
        if (occurred is None or occurred.tzinfo is None or browser not in browsers or endpoint not in endpoints
                or route not in routes or outcome not in outcomes or isinstance(latency, bool)
                or not isinstance(latency, int) or not 0 <= latency <= 120000
                or (http_status is not None and (isinstance(http_status, bool) or not isinstance(http_status, int) or not 100 <= http_status <= 599))
                or (error_name is not None and error_name not in {"AbortError", "TypeError", "Error"})):
            raise HTTPException(422, "client_diagnostics_invalid")
        safe_events.append({"occurred_at": occurred.astimezone(timezone.utc).isoformat(), "browser": browser,
                            "endpoint_kind": endpoint, "route": route, "outcome": outcome,
                            "latency_ms": latency, "http_status": http_status, "error_name": error_name})
    failures = [event for event in safe_events if event["outcome"] not in {"success", "auth_required"}]
    if failures:
        LOG.error("PWA endpoint probe diagnostic events=%s", json.dumps(safe_events, separators=(",", ":")))
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        audit(conn, actor["user_id"], "system.client_diagnostics.submit", "endpoint_probe", "success",
              {"events": len(safe_events), "failures": len(failures)})
    return {"status": "recorded", "events": len(safe_events), "failures": len(failures)}


@app.post("/api/v1/system/diagnostics-upload/send")
def send_manual_diagnostics_report(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Owner-triggered upload of the current timestamped console snapshot to the private diagnostics repo."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    if not error_reporting.diagnostics_upload_status().get("configured"):
        raise HTTPException(409, "github_diagnostics_not_configured")
    try:
        result = error_reporting.flush_reports(force_system_report=True, report_source="owner_manual")
    except (OSError, ValueError, RuntimeError, TimeoutError, json.JSONDecodeError) as exc:
        LOG.error("Owner manual diagnostics report failed reason=%s", type(exc).__name__)
        raise HTTPException(503, "github_diagnostics_report_failed") from exc
    if result.get("status") != "sent":
        raise HTTPException(503, "github_diagnostics_report_not_sent")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        audit(conn, actor["user_id"], "system.diagnostics_upload.manual", "private_github_issues", "success", {})
    return {"status": "sent", "issue_url": result.get("issue_url")}


@app.put("/api/v1/system/watchdog")
def configure_gateway_watchdog(payload: dict[str, Any],
                               session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Allow only the authenticated Owner to manually enable/disable the watchdog timer."""
    if not isinstance(payload, dict) or set(payload) != {"enabled"} or not isinstance(payload["enabled"], bool):
        raise HTTPException(422, "watchdog_state_invalid")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    try:
        result = update_helper_client.request("watchdog_set", enabled=payload["enabled"])
    except (OSError, RuntimeError, ValueError) as exc:
        LOG.error("Owner watchdog control failed enabled=%s reason=%s",
                  payload["enabled"], type(exc).__name__)
        raise HTTPException(503, "watchdog_state_change_failed") from exc
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        audit(conn, actor["user_id"], "system.watchdog.configure", "gateway_watchdog_timer", "success",
              {"enabled": payload["enabled"]})
    return {"status": "ok", "enabled": result.get("enabled") is True,
            "timer": result.get("timer", "unknown")}


@app.put("/api/v1/system/diagnostics-upload")
def configure_diagnostics_upload(payload: dict[str, Any], session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    """Store a private-repo issue token without echoing or logging it."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    token = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(token, str):
        raise HTTPException(422, "github_token_required")
    try:
        error_reporting.configure_diagnostics_upload(token)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        audit(conn, actor["user_id"], "system.diagnostics_upload.configure", "private_github_issues", "success", {})
    return error_reporting.diagnostics_upload_status()


@app.delete("/api/v1/system/diagnostics-upload")
def disable_diagnostics_upload(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    try:
        error_reporting.remove_diagnostics_upload()
    except ValueError as exc:
        raise HTTPException(500, "github_token_path_unsafe") from exc
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        audit(conn, actor["user_id"], "system.diagnostics_upload.disable", "private_github_issues", "success", {})
    return error_reporting.diagnostics_upload_status()


@app.get("/api/v1/system/terminal/diagnostics")
def gateway_terminal_diagnostics(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    """Explain whether the authenticated Gateway runtime can provide a PTY terminal."""
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    try:
        import fcntl  # noqa: F401
        import pty  # noqa: F401
        import termios  # noqa: F401
        pty_available = os.name == "posix"
    except ImportError:
        pty_available = False
    shell_available = Path("/bin/bash").is_file()
    return {
        "available": pty_available and shell_available,
        "pty_available": pty_available,
        "shell_available": shell_available,
        "platform": os.name,
    }


async def _proxy_admin_terminal(websocket: WebSocket, session: dict[str, Any], raw_token: str) -> None:
    """Proxy an Owner-authenticated WebSocket to the separately isolated root PTY broker."""
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection("/run/solarminer/admin-terminal.sock"), timeout=5)
        writer.write(json.dumps({"type": "authenticate", "token": raw_token}, separators=(",", ":")).encode() + b"\n")
        await writer.drain()
        first = await asyncio.wait_for(reader.readline(), timeout=10)
        if not first or len(first) > 16_384:
            await websocket.send_json({"type": "error", "data": "O broker administrativo não respondeu de forma válida."})
            await websocket.close(code=1011)
            return
        ready = json.loads(first.decode("utf-8"))
        if not isinstance(ready, dict) or ready.get("type") != "ready":
            await websocket.send_json(ready if isinstance(ready, dict) else {"type": "error", "data": "Autorização administrativa recusada."})
            await websocket.close(code=4403)
            return
        with db() as conn:
            actor = _revalidate_actor(conn, session, "manage_gateway")
            if actor["role"] != "owner":
                await websocket.close(code=4403)
                return
        await websocket.send_json(ready)

        async def from_browser() -> None:
            while True:
                message = await websocket.receive_json()
                if not isinstance(message, dict):
                    continue
                frame = json.dumps(message, separators=(",", ":")).encode("utf-8")
                if len(frame) > 16_384:
                    await websocket.send_json({"type": "error", "data": "Entrada demasiado longa."})
                    continue
                writer.write(frame + b"\n")
                await writer.drain()
                if message.get("type") == "close":
                    return

        async def to_browser() -> None:
            while True:
                frame = await reader.readline()
                if not frame:
                    return
                if len(frame) > 16_384:
                    await websocket.send_json({"type": "error", "data": "Resposta do terminal demasiado longa."})
                    return
                message = json.loads(frame.decode("utf-8"))
                if isinstance(message, dict):
                    await websocket.send_json(message)
                    if message.get("type") in {"error", "exit"}:
                        return

        browser_task = asyncio.create_task(from_browser())
        broker_task = asyncio.create_task(to_browser())
        try:
            while True:
                done, _ = await asyncio.wait({browser_task, broker_task}, timeout=15,
                                             return_when=asyncio.FIRST_COMPLETED)
                if done:
                    break
                try:
                    with db() as conn:
                        actor = _revalidate_actor(conn, session, "manage_gateway")
                        if actor["role"] != "owner":
                            break
                except HTTPException:
                    break
            for task in (browser_task, broker_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(browser_task, broker_task, return_exceptions=True)
        finally:
            writer.write(b'{"type":"close"}\n')
            try:
                await writer.drain()
            except (ConnectionError, OSError):
                pass
            writer.close()
            await writer.wait_closed()
    except WebSocketDisconnect:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
        return
    except (OSError, asyncio.TimeoutError, json.JSONDecodeError) as exc:
        if isinstance(exc, FileNotFoundError):
            reason, user_message = "socket_missing", "O socket do terminal administrativo não existe; verifica a instalação da unidade."
        elif isinstance(exc, ConnectionRefusedError):
            reason, user_message = "broker_not_listening", "O socket existe, mas o broker administrativo recusou a ligação."
        elif isinstance(exc, PermissionError):
            reason, user_message = "socket_permission_denied", "O Gateway não tem permissão para abrir o socket administrativo."
        elif isinstance(exc, asyncio.TimeoutError):
            reason, user_message = "broker_timeout", "O broker administrativo demorou demasiado tempo a responder."
        elif isinstance(exc, json.JSONDecodeError):
            reason, user_message = "broker_response_invalid", "O broker administrativo devolveu uma resposta inválida."
        else:
            reason, user_message = "broker_io_error", "Ocorreu um erro de comunicação com o broker administrativo."
        LOG.warning("Admin terminal broker proxy failed reason=%s error_type=%s", reason, type(exc).__name__)
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
        try:
            await websocket.send_json({"type": "error", "code": f"admin_terminal_{reason}",
                                       "data": f"{user_message} A shell limitada continua separada."})
            await websocket.close(code=1011)
        except (RuntimeError, WebSocketDisconnect):
            pass


@app.websocket("/api/v1/system/terminal/ws")
async def gateway_terminal(websocket: WebSocket) -> None:
    """Interactive bash PTY, restricted to a freshly authenticated Owner session."""
    origin = websocket.headers.get("origin", "").rstrip("/")
    host = websocket.headers.get("host", "").lower()
    same_host = bool(origin and urlsplit(origin).netloc.lower() == host)
    if not origin or not (same_host or origin in _CORS_ORIGINS):
        await websocket.close(code=4403)
        return
    await websocket.accept()
    try:
        auth_message = await websocket.receive_json()
        raw_token = auth_message.get("token") if isinstance(auth_message, dict) and auth_message.get("type") == "authenticate" else None
        terminal_mode = auth_message.get("mode", "user") if isinstance(auth_message, dict) else "user"
        if not isinstance(raw_token, str) or not raw_token or len(raw_token) > 512:
            await websocket.close(code=4401)
            return
        if terminal_mode not in {"user", "admin"}:
            await websocket.close(code=4403)
            return
        token_digest = token_hash(raw_token)
    except (WebSocketDisconnect, ValueError, TypeError):
        await websocket.close(code=4401)
        return
    try:
        with db() as conn:
            row = conn.execute("""SELECT s.*,u.username,u.role,u.status AS user_status,u.account_id,d.status AS device_status
              FROM sessions s JOIN users u ON u.id=s.user_id JOIN devices d ON d.id=s.device_id
              WHERE s.token_sha256=?""", (token_digest,)).fetchone()
            if not row:
                await websocket.close(code=4401)
                return
            session = dict(row)
            actor = _revalidate_actor(conn, session, "manage_gateway")
            if actor["role"] != "owner":
                await websocket.close(code=4403)
                return
    except HTTPException:
        await websocket.close(code=4401)
        return

    if terminal_mode == "admin":
        await _proxy_admin_terminal(websocket, session, raw_token)
        return

    try:
        import fcntl
        import pty
        import struct
        import termios
        import signal
    except ImportError:
        await websocket.send_json({"type": "error", "data": "Este Gateway não suporta um terminal PTY."})
        await websocket.close(code=1011)
        return

    master_fd = slave_fd = None
    process = None
    reader_task = None
    output_queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=64)
    loop = asyncio.get_running_loop()
    receive_task = output_task = None
    try:
        master_fd, slave_fd = pty.openpty()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
        except OSError:
            pass
        terminal_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "TERM": "xterm-256color",
                        "HOME": str(DATA_DIR), "USER": "solarminer", "SHELL": "/bin/bash"}
        process = subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc", "-i"], stdin=slave_fd, stdout=slave_fd,
            stderr=slave_fd, cwd=str(DATA_DIR), env=terminal_env, close_fds=True, start_new_session=True,
        )
        os.close(slave_fd)
        slave_fd = None

        async def read_terminal_output() -> None:
            normal_eof = False
            try:
                while True:
                    chunk = await loop.run_in_executor(None, os.read, master_fd, 4096)
                    if not chunk:
                        normal_eof = True
                        break
                    await output_queue.put(chunk.decode("utf-8", errors="replace"))
            except (OSError, asyncio.CancelledError):
                pass
            finally:
                if normal_eof:
                    await output_queue.put(None)

        reader_task = asyncio.create_task(read_terminal_output())
        with db() as conn:
            actor = _revalidate_actor(conn, session, "manage_gateway")
            audit(conn, actor["user_id"], "system.terminal.started", "owner_shell", "success", {})
        await websocket.send_json({"type": "ready", "data": "Terminal ligado ao Gateway como utilizador solarminer. Ctrl+C interrompe o comando atual."})
        receive_task = asyncio.create_task(websocket.receive_json())
        output_task = asyncio.create_task(output_queue.get())
        last_session_check = time.monotonic()
        while True:
            done, _ = await asyncio.wait({receive_task, output_task}, timeout=15,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:
                if time.monotonic() - last_session_check >= 30:
                    try:
                        with db() as conn:
                            actor = _revalidate_actor(conn, session, "manage_gateway")
                            if actor["role"] != "owner":
                                break
                    except HTTPException:
                        break
                    last_session_check = time.monotonic()
                continue
            if output_task in done:
                output = output_task.result()
                if output is None:
                    await websocket.send_json({"type": "exit", "code": process.poll()})
                    break
                await websocket.send_json({"type": "output", "data": output})
                output_task = asyncio.create_task(output_queue.get())
            if receive_task in done:
                message = receive_task.result()
                kind = message.get("type") if isinstance(message, dict) else None
                if kind == "close":
                    break
                if kind == "input":
                    data = message.get("data")
                    if not isinstance(data, str) or len(data.encode("utf-8")) > 8192:
                        await websocket.send_json({"type": "error", "data": "Entrada demasiado longa."})
                    else:
                        os.write(master_fd, data.encode("utf-8"))
                elif kind == "resize":
                    rows = max(8, min(100, int(message.get("rows", 24))))
                    cols = max(20, min(240, int(message.get("cols", 100))))
                    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                receive_task = asyncio.create_task(websocket.receive_json())
    except (WebSocketDisconnect, OSError, RuntimeError, ValueError):
        pass
    finally:
        for task in (reader_task, receive_task, output_task):
            if task:
                task.cancel()
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
        for fd in (master_fd, slave_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        pending_tasks = [task for task in (reader_task, receive_task, output_task) if task]
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        try:
            with db() as conn:
                actor = _revalidate_actor(conn, session, "manage_gateway")
                audit(conn, actor["user_id"], "system.terminal.closed", "owner_shell", "success", {})
        except Exception:
            pass


@app.post("/api/v1/system/tailscale/connect")
def start_tailscale_connection(session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    result = _start_tailscale_auth()
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
        audit(conn, actor["user_id"], "system.tailscale.auth_started", "tailscale_up", "success",
              {"connected": result["connected"], "auth_url_present": bool(result["auth_url"])})
    return result


@app.put("/api/v1/system/tailscale")
def configure_tailscale_access(payload: dict[str, Any], session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    if set(payload) != {"endpoint"} or (payload["endpoint"] is not None and not isinstance(payload["endpoint"], str)):
        raise HTTPException(422, "invalid_tailscale_endpoint_request")
    endpoint = _normalize_tailscale_endpoint(payload["endpoint"]) if payload["endpoint"] else None
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            conn.rollback()
            raise HTTPException(403, "owner_only")
        if endpoint is None:
            conn.execute("DELETE FROM system_state WHERE key='tailscale_endpoint'")
        else:
            conn.execute("INSERT INTO system_state(key,value) VALUES('tailscale_endpoint',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (endpoint,))
        audit(conn, actor["user_id"], "system.tailscale.endpoint_configured", endpoint or "automatic", "success",
              {"configured": endpoint is not None})
        conn.commit()
    return read_tailscale_access(session)


@app.post("/api/v1/system/update/check")
def check_system_update_from_repository(payload: dict[str, Any], session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    if payload != {"repository_url": payload.get("repository_url")} or not isinstance(payload.get("repository_url"), str):
        raise HTTPException(422, "invalid_update_source_request")
    with db() as conn:
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            raise HTTPException(403, "owner_only")
    allowlist_path = os.environ.get("SOLARMINER_UPDATE_SOURCE_ALLOWLIST", update_manager.DEFAULT_UPDATE_SOURCES_PATH)
    try:
        source = update_manager.load_update_source(payload["repository_url"], allowlist_path)
        with db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            actor = _revalidate_actor(conn, session, "manage_gateway")
            if actor["role"] != "owner":
                conn.rollback()
                raise HTTPException(403, "owner_only")
            conn.execute("INSERT INTO system_state(key,value) VALUES('update_repository_url',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (source["repository_url"],))
            audit(conn, actor["user_id"], "system.update.source_changed", source["repository_url"], "success")
            conn.commit()
    except update_manager.UpdateValidationError as exc:
        reason = str(exc)
        with db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            op = _update_state_write(conn, "FAILED", None, {"reason": reason})
            audit(conn, session["user_id"], "system.update.source_rejected", op, "denied",
                  {"reason": reason[:120]})
            conn.commit()
        return {"status": "rejected", "installed_version": PACKAGE_VERSION, "signature_valid": False,
                "compatible": False, "message": reason, "activation_available": False}
    return _check_system_update_manifest(source["manifest_url"], session,
        manifest_origins=source["manifest_origins"], package_origins=source["package_origins"],
        repository_url=source["repository_url"])


@app.get("/api/v1/system/update/status")
def system_update_status(session: dict[str, Any] = Depends(require_permission("read"))) -> dict[str, Any]:
    # Timestamps are stored at whole-second precision. Break ties by SQLite
    # insertion order so a fast verify/apply cycle cannot surface an older
    # operation (for example a previous rollback) as the current status.
    with db() as conn:
        row = conn.execute("SELECT * FROM update_operations ORDER BY updated_at DESC, rowid DESC LIMIT 1").fetchone()
        recent_rows = conn.execute("SELECT state,updated_at,details_json FROM update_operations "
                                   "ORDER BY updated_at DESC,rowid DESC LIMIT 20").fetchall()
    if not row:
        return {"status": "IDLE", "installed_version": PACKAGE_VERSION, "activation_available": False}
    latest_pipeline = None
    for recent in recent_rows:
        try:
            recent_details = json.loads(recent["details_json"] or "{}")
        except json.JSONDecodeError:
            continue
        pipeline = recent_details.get("pipeline") if isinstance(recent_details, dict) else None
        if not isinstance(pipeline, dict):
            continue
        safe_pipeline = {key: pipeline[key] for key in
                         ("state", "failure", "rollback_failure", "recovery", "rollback_reason", "finished_at_utc")
                         if isinstance(pipeline.get(key), (str, int, float, bool))}
        diagnostic_fields = {
            "health_diagnostic": ("outcome", "http_status", "proxy_outcome", "error_type", "attempts",
                                  "expected_package_version", "reported_package_version",
                                  "reported_system_components_status", "reported_system_components_protocol",
                                  "reported_system_components_version"),
            "rollback_health_diagnostic": ("outcome", "http_status", "proxy_outcome", "error_type", "attempts",
                                           "expected_package_version", "reported_package_version",
                                           "reported_system_components_status", "reported_system_components_protocol",
                                           "reported_system_components_version"),
            "failed_command": ("executable", "operation", "timeout_seconds", "outcome", "error_type", "exit_code"),
            "rollback_command": ("executable", "operation", "timeout_seconds", "outcome", "error_type", "exit_code"),
            "storage_diagnostic": ("outcome", "available_bytes", "required_bytes", "release_bytes",
                                   "database_snapshot_bytes"),
        }
        for group, allowed in diagnostic_fields.items():
            value = pipeline.get(group)
            if not isinstance(value, dict):
                continue
            safe = {key: value[key] for key in allowed
                    if isinstance(value.get(key), (str, int, float, bool))}
            if safe:
                safe_pipeline[group] = safe
        retention = pipeline.get("retention_cleanup") or pipeline.get("retention_cleanup_before_activation")
        if isinstance(retention, dict):
            safe_retention = {key: retention[key] for key in ("status", "reason")
                              if isinstance(retention.get(key), str)}
            versions = retention.get("retained_versions")
            if isinstance(versions, list) and all(isinstance(item, str) for item in versions):
                safe_retention["retained_versions"] = versions[:3]
            deleted = retention.get("deleted")
            if isinstance(deleted, dict):
                safe_retention["deleted"] = {key: value for key, value in deleted.items()
                                              if key in {"releases", "database_backups", "component_snapshots",
                                                         "verified_packages"} and isinstance(value, int)}
            if safe_retention:
                safe_pipeline["retention_cleanup"] = safe_retention
        if safe_pipeline.get("failure") or safe_pipeline.get("rollback_failure"):
            latest_pipeline = {**safe_pipeline, "updated_at": recent["updated_at"]}
            break
    result = {"operation_id": row["id"], "status": row["state"], "installed_version": row["installed_version"],
            "target_version": row["target_version"], "created_at": row["created_at"], "updated_at": row["updated_at"],
            "details": json.loads(row["details_json"]),
            "activation_available": bool(json.loads(row["details_json"]).get("activation_available", False))}
    if latest_pipeline:
        result["last_pipeline_diagnostic"] = latest_pipeline
    return result


@app.post("/api/v1/system/update/apply", status_code=202)
def apply_system_update(payload: dict[str, Any], session: dict[str, Any] = Depends(current_session)) -> dict[str, Any]:
    if payload != {"version": payload.get("version"), "confirm": True} or not isinstance(payload.get("version"), str):
        raise HTTPException(422, "invalid_update_apply_request")
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        actor = _revalidate_actor(conn, session, "manage_gateway")
        if actor["role"] != "owner":
            conn.rollback()
            raise HTTPException(403, "owner_only")
        row = conn.execute("SELECT id,state,target_version FROM update_operations ORDER BY updated_at DESC, rowid DESC LIMIT 1").fetchone()
        if not row:
            audit(conn, actor["user_id"], "system.update.apply_rejected", payload["version"], "denied", {"reason": "update_activation_disabled_until_independent_recovery_deployment_is_ready"})
            conn.commit()
            raise HTTPException(503, "update_activation_disabled_until_independent_recovery_deployment_is_ready")
        if row["state"] != "VERIFIED" or row["target_version"] != payload["version"]:
            audit(conn, actor["user_id"], "system.update.apply_rejected", payload["version"], "denied", {"reason": "verified_update_operation_not_found"})
            conn.commit()
            raise HTTPException(409, "verified_update_operation_not_found")
        op_id = row["id"]
        audit(conn, actor["user_id"], "system.update.apply_queued", op_id, "success", {"target_version": payload["version"]})
        conn.commit()
    try:
        response = update_helper_client.request("enqueue", op_id)
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        raise HTTPException(503, str(exc)[:180] or "update_helper_unavailable_or_timed_out") from exc
    if not isinstance(response, dict) or response.get("operation_id") != op_id or response.get("status") != "APPLY_QUEUED":
        raise HTTPException(503, "update_helper_did_not_confirm_queue")
    return response


@app.post("/api/v1/devices/pairing-codes", status_code=201)
def create_device_pairing_code(payload: CreatePairingCode,
                               session: dict[str, Any] = Depends(require_permission("manage_devices"))) -> dict[str, Any]:
    """Issue a short-lived, single-use pairing code after administrator authentication."""
    raw_code = secrets.token_urlsafe(32)
    now = int(time.time())
    with db() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            actor = _revalidate_actor(conn, session, "manage_devices")
            target = conn.execute("SELECT id,username,status FROM users WHERE username=?", (payload.username,)).fetchone()
            if not target or target["status"] != "active":
                conn.rollback()
                raise HTTPException(404, "active_target_user_not_found")
            conn.execute("DELETE FROM device_pairing_codes WHERE used_at IS NOT NULL OR expires_at < ?", (now,))
            conn.execute("INSERT INTO device_pairing_codes(token_sha256,created_by_user_id,target_user_id,created_at,expires_at,used_at) VALUES(?,?,?,?,?,NULL)",
                         (token_hash(raw_code), actor["user_id"], target["id"], now, now + payload.expires_in))
            audit(conn, actor["user_id"], "device.pairing_code_issued", target["id"], "success",
                  {"target_username": target["username"], "expires_in": payload.expires_in})
            conn.commit()
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    # The raw code is returned exactly once; only its SHA-256 digest is persisted.
    return {"pairing_code": raw_code, "target_username": payload.username,
            "expires_in": payload.expires_in, "expires_at": now + payload.expires_in,
            "single_use": True}


@app.post("/api/v1/devices/pair", status_code=201)
def pair_device(payload: ConsumePairingCode) -> dict[str, Any]:
    """Consume an administrator-issued code and bind the client's Ed25519 public key."""
    verify_fresh(payload.timestamp, payload.nonce)
    mac = normalize_mac(payload.mac)
    key = load_public_key(payload.public_key_pem)
    public_der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    public_digest = hashlib.sha256(public_der).hexdigest()
    canonical = f"PAIR\n{payload.pairing_code}\n{public_digest}\n{mac}\n{payload.timestamp}\n{payload.nonce}".encode()
    verify_signature(payload.public_key_pem, canonical, payload.signature)
    now = int(time.time())
    with db() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            pairing = conn.execute("""SELECT pc.*,u.username,u.status AS target_status
                FROM device_pairing_codes pc JOIN users u ON u.id=pc.target_user_id
                WHERE pc.token_sha256=?""", (token_hash(payload.pairing_code),)).fetchone()
            if not pairing or pairing["used_at"] is not None or pairing["expires_at"] < now or pairing["target_status"] != "active":
                conn.rollback()
                raise HTTPException(401, "pairing_code_invalid_expired_or_used")
            device_id = str(uuid.uuid4())
            try:
                conn.execute("INSERT INTO devices(id,public_key_pem,public_key_sha256,mac_declared,mac_status,status,created_at) VALUES(?,?,?,?,?,'active',?)",
                             (device_id, payload.public_key_pem, public_digest, mac, "declared", utcnow()))
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise HTTPException(409, "device_public_key_already_registered") from exc
            conn.execute("INSERT INTO user_devices(user_id,device_id,status,created_at) VALUES(?,?, 'active', ?)",
                         (pairing["target_user_id"], device_id, utcnow()))
            consume_nonce(conn, device_id, payload.nonce, payload.timestamp)
            conn.execute("UPDATE device_pairing_codes SET used_at=? WHERE token_sha256=? AND used_at IS NULL",
                         (now, token_hash(payload.pairing_code)))
            audit(conn, pairing["created_by_user_id"], "device.paired", device_id, "success",
                  {"target_user_id": pairing["target_user_id"], "target_username": pairing["username"],
                   "mac_status": "declared", "public_key_sha256": public_digest})
            conn.commit()
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {"device_id": device_id, "username": pairing["username"], "status": "active",
            "association_status": "active", "mac_status": "declared", "public_key_sha256": public_digest}


@app.post("/api/v1/devices", status_code=201)
def create_device(payload: CreateDevice, session: dict[str, Any] = Depends(require_permission("manage_devices"))) -> dict[str, Any]:
    mac = normalize_mac(payload.mac)
    if payload.mac_status not in {"declared", "verified"}:
        raise HTTPException(422, "invalid_mac_status")
    if payload.mac_status == "verified":
        raise HTTPException(403, "independent_mac_verification_procedure_not_implemented")
    key = load_public_key(payload.public_key_pem)
    digest = hashlib.sha256(key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
    did = str(uuid.uuid4())
    with db() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            actor = _revalidate_actor(conn, session, "manage_devices")
            try:
                conn.execute("INSERT INTO devices(id,public_key_pem,public_key_sha256,mac_declared,mac_status,status,created_at) VALUES(?,?,?,?,?,'active',?)",
                             (did, payload.public_key_pem, digest, mac, "declared", utcnow()))
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise HTTPException(409, "device_public_key_already_registered") from exc
            audit(conn, actor["user_id"], "device.created", did, "success", {"mac_status": "declared"})
            conn.commit()
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {"id": did, "mac": mac, "mac_status": "declared", "status": "active", "public_key_sha256": digest}


@app.post("/api/v1/devices/{device_id}/revoke")
def revoke_device(device_id: str, session: dict[str, Any] = Depends(require_permission("manage_devices"))) -> dict[str, str]:
    with db() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            actor = _revalidate_actor(conn, session, "manage_devices")
            row = conn.execute("SELECT id FROM devices WHERE id=?", (device_id,)).fetchone()
            if not row:
                conn.rollback(); raise HTTPException(404, "device_not_found")
            conn.execute("UPDATE devices SET status='revoked' WHERE id=?", (device_id,))
            conn.execute("UPDATE user_devices SET status='revoked' WHERE device_id=?", (device_id,))
            conn.execute("UPDATE sessions SET revoked_at=? WHERE device_id=? AND revoked_at IS NULL", (int(time.time()), device_id))
            audit(conn, actor["user_id"], "device.revoked", device_id, "success")
            conn.commit()
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {"status": "revoked"}


@app.post("/api/v1/users/{user_id}/revoke")
def revoke_user(user_id: str, payload: RevokeUserRequest | None = None,
                session: dict[str, Any] = Depends(current_session)) -> dict[str, str]:
    # This legacy route changes the same account status as PATCH /status. Keep it
    # owner-only and require reauthentication so it cannot bypass A1b safeguards.
    action = "user.revoke"
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        actor = _reauthenticated_owner(conn, session, payload.current_password if payload else "", action, user_id)
        if user_id == actor["id"]:
            extra = {}
            if actor["role"] == "owner" and actor["status"] == "active":
                count = conn.execute("SELECT COUNT(*) FROM users WHERE role='owner' AND status='active'").fetchone()[0]
                if count <= 1:
                    extra["invariant"] = "last_active_owner_protected"
            _record_denial(conn, actor["id"], action, user_id,
                           "self_deactivation_forbidden", 403, "self_deactivation_forbidden", extra)
        user = conn.execute("SELECT role,status FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            _record_denial(conn, actor["id"], action, user_id,
                           "user_not_found", 404, "user_not_found")
        if user["role"] == "owner" and user["status"] == "active":
            count = conn.execute("SELECT COUNT(*) FROM users WHERE role='owner' AND status='active'").fetchone()[0]
            if count <= 1:
                _record_denial(conn, actor["id"], action, user_id,
                              "last_active_owner_protected", 409, "last_active_owner_protected")
        try:
            conn.execute("UPDATE users SET status='revoked' WHERE id=?", (user_id,))
            invalidated = conn.execute("UPDATE owner_recovery_keys SET status='consumed',consumed_at=? WHERE owner_user_id=? AND status='active'",
                                       (utcnow(), user_id)).rowcount
            if invalidated:
                audit(conn, actor["id"], "owner.recovery_key_invalidated", user_id, "success", {"reason": "account_deactivated"})
            conn.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                         (int(time.time()), user_id))
            conn.execute("UPDATE user_devices SET status='revoked' WHERE user_id=?", (user_id,))
            audit(conn, actor["id"], action, user_id, "success",
                  {"previous_status": user["status"], "new_status": "revoked"})
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            if "last_active_owner_protected" in str(exc):
                conn.execute("BEGIN IMMEDIATE")
                _record_denial(conn, actor["id"], action, user_id,
                              "last_active_owner_protected", 409, "last_active_owner_protected")
            try:
                conn.execute("BEGIN IMMEDIATE")
                audit(conn, actor["id"], "user.revoke_failed", user_id, "failed",
                      {"reason": "database_operation_or_audit_failure"})
                conn.commit()
            except sqlite3.Error:
                conn.rollback()
            raise
    return {"status": "revoked"}


@app.get("/api/v1/audit")
def read_audit(session: dict[str, Any] = Depends(require_permission("manage_gateway"))) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute("SELECT id,occurred_at,actor_user_id,action,target,outcome,details_json FROM audit ORDER BY id DESC LIMIT 500").fetchall()
    return {"events": [{**dict(r), "details": json.loads(r["details_json"])} for r in rows]}


# Serve the independent The Solar Miner PWA from the Gateway's own HTTPS origin.
# Exact static routes avoid a catch-all mount changing unknown API paths from 404
# to 405 and keep the existing API/RBAC route semantics intact.
_module_path = Path(__file__).resolve()
_source_pwa_dir = _module_path.parents[2] / "web" / "pwa"
_packaged_pwa_dir = _module_path.parents[3] / "share" / "solarminer" / "pwa"
_installed_pwa_dir = Path(os.environ.get("SOLARMINER_PWA_DIR", "/usr/share/solarminer/pwa"))
_default_pwa_dir = _source_pwa_dir if _source_pwa_dir.is_dir() else (_packaged_pwa_dir if _packaged_pwa_dir.is_dir() else _installed_pwa_dir)
_pwa_dir = Path(os.environ.get("SOLARMINER_PWA_DIR", str(_default_pwa_dir)))

def _pwa_file(asset: str) -> FileResponse:
    allowed = {"index.html", "styles.css", "app.js", "app-core.js", "api-client.js", "manifest.webmanifest", "service-worker.js",
               "assets/icon.svg", "assets/icon-192.png", "assets/icon-512.png", "assets/heic2any-0.0.4.min.js", "auth-client.js"}
    allowed.update({"gateway-connection.js", "gateway-auth.js", "workspace-ui.js", "features-v053.js", "demo-mode.js"})
    if asset not in allowed:
        raise HTTPException(404, "pwa_asset_not_found")
    path = (_pwa_dir / asset).resolve()
    if _pwa_dir.resolve() not in path.parents or not path.is_file():
        raise HTTPException(404, "pwa_asset_not_found")
    media_type = "application/manifest+json" if asset.endswith(".webmanifest") else None
    return FileResponse(path, media_type=media_type)

def _pwa_endpoint(asset: str):
    def endpoint() -> FileResponse:
        return _pwa_file(asset)
    return endpoint

if _pwa_dir.is_dir():
    app.add_api_route("/", _pwa_endpoint("index.html"), methods=["GET"], include_in_schema=False, name="the-solar-miner-pwa")
    for _asset in ("styles.css", "app.js", "app-core.js", "api-client.js", "manifest.webmanifest", "service-worker.js",
                   "assets/icon.svg", "assets/icon-192.png", "assets/icon-512.png", "assets/heic2any-0.0.4.min.js", "auth-client.js",
                   "gateway-connection.js", "gateway-auth.js", "workspace-ui.js", "features-v053.js", "demo-mode.js"):
        app.add_api_route("/" + _asset, _pwa_endpoint(_asset), methods=["GET"], include_in_schema=False, name="pwa-" + _asset.replace("/", "-"))
else:
    LOG.error("The Solar Miner PWA assets are unavailable; static UI routes were not registered")


def main() -> None:
    import uvicorn
    cert = os.environ.get("SOLARMINER_TLS_CERT", str(DATA_DIR / "server.crt"))
    key = os.environ.get("SOLARMINER_TLS_KEY", str(DATA_DIR / "server.key"))
    host = os.environ.get("SOLARMINER_HOST", "127.0.0.1")
    port = int(os.environ.get("SOLARMINER_PORT", "8443"))
    if not Path(cert).is_file() or not Path(key).is_file():
        LOG.critical("TLS certificate/key missing; refusing to start without TLS")
        raise SystemExit(2)
    os.chmod(key, 0o600)
    uvicorn.run(app, host=host, port=port, ssl_certfile=cert, ssl_keyfile=key, log_config=None, access_log=False)


if __name__ == "__main__":
    main()


