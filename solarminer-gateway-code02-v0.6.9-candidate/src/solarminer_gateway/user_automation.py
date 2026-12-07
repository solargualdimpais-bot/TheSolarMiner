"""Persistent, local-first user automations, separate from the energy engine."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

MAX_RULES = 100
MAX_HISTORY = 1000
MAX_NAME = 100
MAX_FOR_SECONDS = 86400
MAX_ACTIONS = 256
MAX_ACTION_DEPTH = 4
MAX_REPEAT_COUNT = 20
MAX_PARALLEL_ACTIONS = 8
MAX_CONDITION_DEPTH = 6
MAX_CONDITION_NODES = 64
OPERATORS = {"eq", "ne", "gt", "gte", "lt", "lte"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_automation_rules(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
 trigger_json TEXT NOT NULL, action_json TEXT NOT NULL, runtime_json TEXT NOT NULL DEFAULT '{}',
 created_by TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, logic_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS user_automation_runs(
 id INTEGER PRIMARY KEY AUTOINCREMENT, rule_id TEXT NOT NULL, rule_name TEXT NOT NULL,
 outcome TEXT NOT NULL, reason TEXT NOT NULL, details_json TEXT NOT NULL DEFAULT '{}',
 occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_automation_runs_time ON user_automation_runs(occurred_at DESC);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(user_automation_rules)")}
    if "logic_json" not in columns:
        conn.execute("ALTER TABLE user_automation_rules ADD COLUMN logic_json TEXT NOT NULL DEFAULT '{}'")


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def validate_rule(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) - {"name", "trigger", "triggers", "trigger_mode", "conditions", "condition_mode", "validity", "action", "actions", "enabled", "error_policy"}:
        raise ValueError("automation_payload_invalid")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME:
        raise ValueError("automation_name_invalid")
    supplied_triggers = payload.get("triggers")
    trigger = payload.get("trigger")
    if trigger is None and isinstance(supplied_triggers, list) and supplied_triggers:
        trigger = supplied_triggers[0]
    action = payload.get("action")
    actions = payload.get("actions")
    if actions is None and isinstance(payload.get("action"), dict):
        actions = [payload["action"]]
    if not isinstance(trigger, dict) or not isinstance(actions, list) or not 1 <= len(actions) <= MAX_ACTIONS:
        raise ValueError("automation_trigger_or_action_invalid")
    kind = trigger.get("type")
    if kind == "manual":
        if set(trigger) != {"type"}:
            raise ValueError("automation_manual_trigger_invalid")
        trigger = {"type": "manual"}
    elif kind in {"tuya_state", "shelly_state"}:
        if set(trigger) - {"type", "device_id", "code", "operator", "value", "for_seconds"}:
            raise ValueError("automation_trigger_fields_invalid")
        if not isinstance(trigger.get("device_id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", trigger["device_id"]):
            raise ValueError("automation_trigger_device_invalid")
        code_pattern = r"[A-Za-z0-9_-]{1,64}" if kind == "tuya_state" else r"[A-Za-z0-9_.:-]{1,96}"
        if not isinstance(trigger.get("code"), str) or not re.fullmatch(code_pattern, trigger["code"]):
            raise ValueError("automation_trigger_code_invalid")
        if trigger.get("operator") not in OPERATORS:
            raise ValueError("automation_trigger_operator_invalid")
        value = trigger.get("value")
        if isinstance(value, (dict, list)) or value is None or (isinstance(value, str) and len(value) > 128) or (isinstance(value, (int, float)) and not isinstance(value, bool) and not math.isfinite(float(value))):
            raise ValueError("automation_trigger_value_invalid")
        if trigger["operator"] not in {"eq", "ne"} and not _finite_number(value):
            raise ValueError("automation_trigger_number_required")
        duration = trigger.get("for_seconds", 0)
        if isinstance(duration, bool) or not isinstance(duration, int) or not 0 <= duration <= MAX_FOR_SECONDS:
            raise ValueError("automation_trigger_duration_invalid")
        trigger = {"type": kind, "device_id": trigger["device_id"], "code": trigger["code"],
                   "operator": trigger["operator"], "value": value, "for_seconds": duration}
    elif kind == "schedule":
        allowed_schedule = {"type", "event", "at", "offset_minutes", "weekdays", "repeat"}
        event = trigger.get("event", "fixed")
        scheduled_at = trigger.get("at")
        if set(trigger) - allowed_schedule or event not in {"fixed", "sunrise", "sunset"}:
            raise ValueError("automation_schedule_invalid")
        if event == "fixed" and (not isinstance(scheduled_at, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", scheduled_at)):
            raise ValueError("automation_schedule_invalid")
        offset = trigger.get("offset_minutes", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or not -1439 <= offset <= 1439:
            raise ValueError("automation_schedule_offset_invalid")
        days = trigger.get("weekdays", list(range(7)))
        if not isinstance(days, list) or not days or len(days) > 7 or any(isinstance(day, bool) or not isinstance(day, int) or day not in range(7) for day in days):
            raise ValueError("automation_schedule_weekdays_invalid")
        repeat = trigger.get("repeat", "custom")
        if repeat not in {"once", "daily", "weekdays", "custom"}:
            raise ValueError("automation_schedule_repeat_invalid")
        trigger = {"type": kind, "event": event, "weekdays": sorted(set(days)), "offset_minutes": offset, "repeat": repeat}
        if event == "fixed": trigger["at"] = scheduled_at
    elif kind == "weather_state":
        trigger = _validate_condition(trigger)
    else:
        raise ValueError("automation_trigger_type_unsupported")

    action_budget, condition_budget = [0], [0]
    normalized_actions = [_validate_action(action, 0, action_budget, condition_budget) for action in actions]
    if _max_expanded_action_count(normalized_actions) > MAX_ACTIONS:
        raise ValueError("automation_action_complexity_exceeded")
    # Conditions are gates evaluated after a starter fires. Older code merged
    # them into the trigger list when callers omitted ``triggers``.
    triggers = supplied_triggers if supplied_triggers is not None else [trigger]
    if not isinstance(triggers, list) or not triggers or len(triggers) > 32:
        raise ValueError("automation_triggers_invalid")
    normalized_triggers = []
    for candidate in triggers:
        if not isinstance(candidate, dict): raise ValueError("automation_triggers_invalid")
        if candidate == trigger: normalized_triggers.append(trigger); continue
        normalized_triggers.append(_validate_trigger(candidate))
    if not normalized_triggers or normalized_triggers[0] != trigger:
        raise ValueError("automation_primary_trigger_mismatch")
    if any(item.get("type") == "manual" for item in normalized_triggers) and normalized_triggers != [{"type": "manual"}]:
        raise ValueError("automation_manual_trigger_exclusive")
    trigger_mode = payload.get("trigger_mode", "any")
    if trigger_mode not in {"all", "any"}: raise ValueError("automation_trigger_mode_invalid")
    conditions = payload.get("conditions", [])
    if not isinstance(conditions, list) or len(conditions) > 32:
        raise ValueError("automation_conditions_invalid")
    normalized_conditions = [_validate_condition(item, 0, condition_budget) for item in conditions]
    condition_mode = payload.get("condition_mode", "all")
    if condition_mode not in {"all", "any"}: raise ValueError("automation_condition_mode_invalid")
    validity = payload.get("validity", {"window": "all_day", "conditions": [], "condition_mode": "all"})
    if not isinstance(validity, dict) or set(validity) - {"window", "start", "end", "conditions", "condition_mode"}:
        raise ValueError("automation_validity_invalid")
    window = validity.get("window", "all_day")
    if window not in {"all_day", "day", "night", "custom"}:
        raise ValueError("automation_validity_window_invalid")
    start, end = validity.get("start"), validity.get("end")
    if window == "custom" and any(not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in (start, end)):
        raise ValueError("automation_validity_custom_invalid")
    validity_conditions = validity.get("conditions", [])
    if not isinstance(validity_conditions, list) or len(validity_conditions) > 32:
        raise ValueError("automation_validity_conditions_invalid")
    validity_mode = validity.get("condition_mode", "all")
    if validity_mode not in {"all", "any"}: raise ValueError("automation_validity_mode_invalid")
    normalized_validity_conditions = [_validate_condition(item, 0, condition_budget) for item in validity_conditions]
    validity = {"window": window, "conditions": normalized_validity_conditions,
                "condition_mode": validity_mode}
    if window == "custom": validity.update({"start": start, "end": end})
    if not isinstance(payload.get("enabled", False), bool):
        raise ValueError("automation_enabled_invalid")
    error_policy = payload.get("error_policy", "stop")
    if error_policy not in {"stop", "continue"}:
        raise ValueError("automation_error_policy_invalid")
    return {"name": name.strip(), "trigger": trigger, "triggers": normalized_triggers,
            "trigger_mode": trigger_mode, "conditions": normalized_conditions,
            "condition_mode": condition_mode, "validity": validity, "actions": normalized_actions,
            "error_policy": error_policy,
            "action": next((item for item in normalized_actions if item.get("type") != "delay"), normalized_actions[0]),
            "enabled": bool(payload.get("enabled", False))}


def _validate_action(action: Any, depth: int, budget: list[int], condition_budget: list[int]) -> dict[str, Any]:
    budget[0] += 1
    if budget[0] > MAX_ACTIONS or depth > MAX_ACTION_DEPTH:
        raise ValueError("automation_action_complexity_exceeded")
    if not isinstance(action, dict):
        raise ValueError("automation_action_invalid")
    if action.get("type") == "if":
        if set(action) != {"type", "condition", "then", "else"}:
            raise ValueError("automation_if_action_invalid")
        condition = _validate_condition(action["condition"], 0, condition_budget)
        then_actions, else_actions = action.get("then"), action.get("else")
        if (not isinstance(then_actions, list) or not then_actions or len(then_actions) > MAX_ACTIONS or
                not isinstance(else_actions, list) or len(else_actions) > MAX_ACTIONS):
            raise ValueError("automation_if_action_invalid")
        return {"type": "if", "condition": condition,
                "then": [_validate_action(item, depth + 1, budget, condition_budget) for item in then_actions],
                "else": [_validate_action(item, depth + 1, budget, condition_budget) for item in else_actions]}
    if action.get("type") == "wait":
        if set(action) != {"type", "condition", "timeout_seconds", "on_timeout"}:
            raise ValueError("automation_wait_invalid")
        timeout = action.get("timeout_seconds")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 86400:
            raise ValueError("automation_wait_invalid")
        on_timeout = action.get("on_timeout", "continue")
        if on_timeout not in {"continue", "stop"}:
            raise ValueError("automation_wait_invalid")
        return {"type": "wait", "condition": _validate_condition(action["condition"], 0, condition_budget),
                "timeout_seconds": timeout, "on_timeout": on_timeout}
    if action.get("type") in {"repeat", "parallel"}:
        kind = action["type"]
        required = {"type", "actions", "count"} if kind == "repeat" else {"type", "actions"}
        nested = action.get("actions")
        if (not isinstance(nested, list) or not nested or
                len(nested) > (MAX_ACTIONS if kind == "repeat" else MAX_PARALLEL_ACTIONS) or
                (kind == "parallel" and len(nested) < 2)):
            raise ValueError(f"automation_{kind}_invalid")
        count = action.get("count", 1)
        if kind == "repeat" and (set(action) != required or isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_REPEAT_COUNT):
            raise ValueError("automation_repeat_invalid")
        if kind == "parallel" and set(action) != required:
            raise ValueError("automation_parallel_invalid")
        children = [_validate_action(item, depth + 1, budget, condition_budget) for item in nested]
        if kind == "parallel" and any(
                item.get("target_type") not in {"tuya", "shelly"} or
                item.get("operation") not in {"switch", "setting", "brightness"}
                for item in children):
            raise ValueError("automation_parallel_requires_idempotent_actions")
        return {"type": kind, "actions": children, **({"count": count} if kind == "repeat" else {})}
    if action.get("type") == "notification":
        if set(action) != {"type", "title", "message"}:
            raise ValueError("automation_notification_invalid")
        title, message = action.get("title"), action.get("message")
        if (not isinstance(title, str) or not title.strip() or len(title.strip()) > 100 or
                not isinstance(message, str) or not message.strip() or len(message.strip()) > 500):
            raise ValueError("automation_notification_invalid")
        return {"type": "notification", "title": title.strip(), "message": message.strip()}
    if action.get("type") == "delay":
        seconds = action.get("seconds")
        if set(action) != {"type", "seconds"} or isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= 86400:
            raise ValueError("automation_delay_invalid")
        return {"type": "delay", "seconds": seconds}
    if action.get("type") == "automation":
        automation_id = action.get("automation_id")
        if (set(action) != {"type", "automation_id", "enabled"} or
                not isinstance(automation_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", automation_id) or
                not isinstance(action.get("enabled"), bool)):
            raise ValueError("automation_rule_action_invalid")
        return {"type": "automation", "automation_id": automation_id,
                "enabled": action["enabled"]}
    target_kind = action.get("target_type")
    operation = action.get("operation")
    if target_kind == "tuya" and operation in {"switch", "toggle"}:
        allowed = {"target_type", "operation", "device_id", "code", "on"} if operation == "switch" else {"target_type", "operation", "device_id", "code"}
        if set(action) != allowed or not isinstance(action.get("device_id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", action["device_id"]):
            raise ValueError("automation_tuya_action_invalid")
        if (not isinstance(action.get("code"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", action["code"]) or
                (operation == "switch" and not isinstance(action.get("on"), bool))):
            raise ValueError("automation_tuya_action_invalid")
    elif target_kind == "tuya" and operation == "setting":
        allowed = {"target_type", "operation", "device_id", "code", "value"}
        value = action.get("value")
        if (set(action) != allowed or not isinstance(action.get("device_id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", action["device_id"]) or
                not isinstance(action.get("code"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", action["code"]) or
                not isinstance(value, (str, int, bool)) or isinstance(value, float)):
            raise ValueError("automation_tuya_setting_action_invalid")
    elif target_kind == "shelly" and operation in {"switch", "toggle"}:
        allowed = {"target_type", "operation", "device_id", "channel", "on"} if operation == "switch" else {"target_type", "operation", "device_id", "channel"}
        if set(action) != allowed or not isinstance(action.get("device_id"), str) or not re.fullmatch(r"shelly:[A-Za-z0-9:_-]{1,128}", action["device_id"]):
            raise ValueError("automation_shelly_action_invalid")
        if (isinstance(action.get("channel"), bool) or not isinstance(action.get("channel"), int) or not 0 <= action["channel"] <= 31 or
                (operation == "switch" and not isinstance(action.get("on"), bool))):
            raise ValueError("automation_shelly_action_invalid")
    elif target_kind == "shelly" and operation == "brightness":
        allowed = {"target_type", "operation", "device_id", "component", "channel", "percent"}
        if set(action) != allowed or not isinstance(action.get("device_id"), str) or not re.fullmatch(r"shelly:[A-Za-z0-9:_-]{1,128}", action["device_id"]):
            raise ValueError("automation_shelly_action_invalid")
        if action.get("component") not in {"light", "rgb", "rgbw", "cct", "color"} or isinstance(action.get("channel"), bool) or not isinstance(action.get("channel"), int) or not 0 <= action["channel"] <= 31 or isinstance(action.get("percent"), bool) or not isinstance(action.get("percent"), int) or not 0 <= action["percent"] <= 100:
            raise ValueError("automation_shelly_action_invalid")
    else:
        raise ValueError("automation_action_unsupported")
    return dict(action)


def _max_expanded_action_count(actions: list[dict[str, Any]]) -> int:
    """Bound the durable queue size before a rule can be saved or triggered."""
    total = 0
    for action in actions:
        kind = action.get("type")
        if kind == "if":
            total += max(_max_expanded_action_count(action["then"]),
                         _max_expanded_action_count(action["else"]))
        elif kind == "repeat":
            total += action["count"] * _max_expanded_action_count(action["actions"])
        else:
            total += 1
        if total > MAX_ACTIONS:
            return total
    return total

def _operator(actual: Any, operator: str, expected: Any) -> bool:
    if operator in {"eq", "ne"}:
        if isinstance(actual, bool) or isinstance(expected, bool):
            equal = type(actual) is type(expected) and actual == expected
        else:
            equal = actual == expected or (isinstance(actual, (int, float)) and
                                            isinstance(expected, (int, float)) and
                                            float(actual) == float(expected))
        return equal if operator == "eq" else not equal
    if not _finite_number(actual) or not _finite_number(expected):
        return False
    return {"gt": actual > expected, "gte": actual >= expected,
            "lt": actual < expected, "lte": actual <= expected}[operator]


def _validate_trigger(trigger: Any) -> dict[str, Any]:
    if not isinstance(trigger, dict):
        raise ValueError("automation_trigger_invalid")
    kind = trigger.get("type")
    if kind == "manual":
        if set(trigger) != {"type"}:
            raise ValueError("automation_manual_trigger_invalid")
        return {"type": "manual"}
    if kind == "schedule":
        event = trigger.get("event", "fixed")
        if set(trigger) - {"type", "event", "at", "offset_minutes", "weekdays", "repeat"} or event not in {"fixed", "sunrise", "sunset"}:
            raise ValueError("automation_schedule_invalid")
        if event == "fixed" and (not isinstance(trigger.get("at"), str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", trigger["at"])):
            raise ValueError("automation_schedule_invalid")
        offset = trigger.get("offset_minutes", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or not -1439 <= offset <= 1439:
            raise ValueError("automation_schedule_offset_invalid")
        days = trigger.get("weekdays", list(range(7)))
        if not isinstance(days, list) or not days or len(days) > 7 or any(isinstance(day, bool) or not isinstance(day, int) or day not in range(7) for day in days):
            raise ValueError("automation_schedule_weekdays_invalid")
        repeat = trigger.get("repeat", "custom")
        if repeat not in {"once", "daily", "weekdays", "custom"}:
            raise ValueError("automation_schedule_repeat_invalid")
        result = {"type": "schedule", "event": event, "offset_minutes": offset, "weekdays": sorted(set(days)), "repeat": repeat}
        if event == "fixed": result["at"] = trigger["at"]
        return result
    if kind in {"tuya_state", "shelly_state"}:
        allowed = {"type", "device_id", "code", "operator", "value", "for_seconds"}
        if set(trigger) - allowed or not isinstance(trigger.get("device_id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", trigger["device_id"]):
            raise ValueError("automation_trigger_device_invalid")
        code_pattern = r"[A-Za-z0-9_-]{1,64}" if kind == "tuya_state" else r"[A-Za-z0-9_.:-]{1,96}"
        if not isinstance(trigger.get("code"), str) or not re.fullmatch(code_pattern, trigger["code"]):
            raise ValueError("automation_trigger_code_invalid")
        if trigger.get("operator") not in OPERATORS: raise ValueError("automation_trigger_operator_invalid")
        value, duration = trigger.get("value"), trigger.get("for_seconds", 0)
        if isinstance(value, (dict, list)) or value is None or (isinstance(value, str) and len(value) > 128) or (isinstance(value, (int, float)) and not isinstance(value, bool) and not math.isfinite(float(value))):
            raise ValueError("automation_trigger_value_invalid")
        if trigger["operator"] not in {"eq", "ne"} and not _finite_number(value): raise ValueError("automation_trigger_number_required")
        if isinstance(duration, bool) or not isinstance(duration, int) or not 0 <= duration <= MAX_FOR_SECONDS: raise ValueError("automation_trigger_duration_invalid")
        return {"type": kind, "device_id": trigger["device_id"], "code": trigger["code"], "operator": trigger["operator"], "value": value, "for_seconds": duration}
    if kind == "weather_state":
        return _validate_condition(trigger)
    raise ValueError("automation_trigger_type_unsupported")


def _validate_condition(condition: Any, depth: int = 0, budget: list[int] | None = None) -> dict[str, Any]:
    if budget is None:
        budget = [0]
    budget[0] += 1
    if depth > MAX_CONDITION_DEPTH or budget[0] > MAX_CONDITION_NODES:
        raise ValueError("automation_condition_complexity_exceeded")
    if not isinstance(condition, dict): raise ValueError("automation_condition_invalid")
    if condition.get("type") in {"and", "or"}:
        if set(condition) != {"type", "conditions"}:
            raise ValueError("automation_condition_group_invalid")
        children = condition.get("conditions")
        if not isinstance(children, list) or not 1 <= len(children) <= 16:
            raise ValueError("automation_condition_group_invalid")
        return {"type": condition["type"],
                "conditions": [_validate_condition(item, depth + 1, budget) for item in children]}
    if condition.get("type") == "not":
        if set(condition) != {"type", "condition"}:
            raise ValueError("automation_condition_group_invalid")
        return {"type": "not", "condition": _validate_condition(condition["condition"], depth + 1, budget)}
    if condition.get("type") in {"tuya_state", "shelly_state"}:
        return _validate_trigger(condition)
    if condition.get("type") == "weather_state":
        if set(condition) != {"type", "field", "operator", "value"} or condition.get("field") not in {"temperature_c", "apparent_temperature_c", "relative_humidity_percent", "cloud_cover_percent", "wind_speed_kmh", "weather_code"} or condition.get("operator") not in OPERATORS:
            raise ValueError("automation_weather_condition_invalid")
        value = condition.get("value")
        if not _finite_number(value): raise ValueError("automation_weather_condition_invalid")
        return {"type": "weather_state", "field": condition["field"], "operator": condition["operator"], "value": float(value)}
    raise ValueError("automation_condition_type_unsupported")


def evaluate_condition(condition: dict[str, Any], telemetry: dict[str, Any], now: datetime) -> bool:
    if condition.get("type") == "and":
        children = condition.get("conditions")
        return isinstance(children, list) and bool(children) and all(evaluate_condition(item, telemetry, now) for item in children)
    if condition.get("type") == "or":
        children = condition.get("conditions")
        return isinstance(children, list) and bool(children) and any(evaluate_condition(item, telemetry, now) for item in children)
    if condition.get("type") == "not":
        child = condition.get("condition")
        # Unknown/stale readings must not become a true condition just because
        # NOT inverted the evaluator's fail-closed False result.
        return (isinstance(child, dict) and _condition_has_evidence(child, telemetry, now)
                and not evaluate_condition(child, telemetry, now))
    if condition.get("type") in {"tuya_state", "shelly_state"}:
        return evaluate_trigger(condition, telemetry, now)[0]
    if condition.get("type") == "weather_state":
        weather = telemetry.get("__weather__")
        if not isinstance(weather, dict): return False
        observed_at = weather.get("observed_at")
        try:
            stamp = datetime.fromisoformat(str(observed_at).replace("Z", "+00:00"))
            if stamp.tzinfo is None: stamp = stamp.astimezone()
            age = (now.astimezone() - stamp.astimezone()).total_seconds()
            if age < 0 or age > 3 * 3600: return False
        except (TypeError, ValueError, OverflowError): return False
        return _operator(weather.get(condition.get("field")), condition.get("operator", "eq"), condition.get("value"))
    return False


def _condition_has_evidence(condition: dict[str, Any], telemetry: dict[str, Any], now: datetime) -> bool:
    kind = condition.get("type")
    if kind in {"and", "or"}:
        children = condition.get("conditions")
        return isinstance(children, list) and bool(children) and all(
            _condition_has_evidence(child, telemetry, now) for child in children)
    if kind == "not":
        child = condition.get("condition")
        return isinstance(child, dict) and _condition_has_evidence(child, telemetry, now)
    if kind in {"tuya_state", "shelly_state"}:
        device = _state_device(condition, telemetry)
        if (not isinstance(device, dict) or device.get("connection_state") != "local_responded"
                or device.get("verified") is not True or device.get("device_engine_managed") is not True
                or device.get("measurement_valid") is not True):
            return False
        return _state_value(device, condition) is not None
    if kind == "weather_state":
        weather = telemetry.get("__weather__")
        if not isinstance(weather, dict) or not _finite_number(weather.get(condition.get("field"))):
            return False
        try:
            stamp = datetime.fromisoformat(str(weather.get("observed_at")).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.astimezone()
            age = (now.astimezone() - stamp.astimezone()).total_seconds()
            return 0 <= age <= 3 * 3600
        except (TypeError, ValueError, OverflowError):
            return False
    return False


def resolve_action_plan(actions: list[dict[str, Any]], telemetry: dict[str, Any], now: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve bounded IF/ELSE blocks into a durable linear action queue.

    The selected branch is snapshotted before any command runs, so retries and
    Gateway restarts cannot switch branches halfway through a sequence.
    """
    resolved: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []

    def visit(items: list[dict[str, Any]], depth: int) -> None:
        if depth > MAX_ACTION_DEPTH:
            raise ValueError("automation_action_complexity_exceeded")
        for item in items:
            if item.get("type") == "if":
                matched = evaluate_condition(item["condition"], telemetry, now)
                decisions.append({"condition_type": item["condition"].get("type", "unknown"),
                                  "matched": matched, "branch": "then" if matched else "else"})
                branch = item["then"] if matched else item["else"]
                visit(branch, depth + 1)
            elif item.get("type") == "repeat":
                for _ in range(item["count"]):
                    visit(item["actions"], depth + 1)
            else:
                resolved.append(item)
                if len(resolved) > MAX_ACTIONS:
                    raise ValueError("automation_action_complexity_exceeded")

    visit(actions, 0)
    return resolved, decisions


def resolve_actions(actions: list[dict[str, Any]], telemetry: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """Compatibility helper returning only the linear queue."""
    return resolve_action_plan(actions, telemetry, now)[0]


def _window_valid(validity: dict[str, Any], telemetry: dict[str, Any], now: datetime) -> bool:
    window = validity.get("window", "all_day")
    if window == "all_day": return True
    minute = now.hour * 60 + now.minute
    if window in {"day", "night"}:
        daily = telemetry.get("__solar__")
        if not isinstance(daily, dict): return False
        try:
            rise = datetime.fromisoformat(str(daily.get("sunrise")).replace("Z", "+00:00")).astimezone(now.tzinfo)
            setting = datetime.fromisoformat(str(daily.get("sunset")).replace("Z", "+00:00")).astimezone(now.tzinfo)
        except (TypeError, ValueError, OverflowError): return False
        is_day = rise <= now < setting
        return is_day if window == "day" else not is_day
    if window == "custom":
        start, end = validity.get("start"), validity.get("end")
        if not start or not end: return False
        start_min = int(start[:2]) * 60 + int(start[3:])
        end_min = int(end[:2]) * 60 + int(end[3:])
        return start_min <= minute < end_min if start_min <= end_min else minute >= start_min or minute < end_min
    return False


def evaluate_group(conditions: list[dict[str, Any]], mode: str, telemetry: dict[str, Any], now: datetime) -> bool:
    if not conditions: return True
    results = [evaluate_condition(item, telemetry, now) for item in conditions]
    return any(results) if mode == "any" else all(results)


def evaluate_validity(validity: dict[str, Any], telemetry: dict[str, Any], now: datetime) -> bool:
    return _window_valid(validity, telemetry, now) and evaluate_group(
        validity.get("conditions", []), validity.get("condition_mode", "all"), telemetry, now)


def evaluate_trigger_group(triggers: list[dict[str, Any]], mode: str,
                           telemetry: dict[str, Any], now: datetime) -> tuple[bool, list[tuple[bool, str]]]:
    """Evaluate starter events independently; conditions are evaluated separately."""
    results = []
    for item in triggers:
        if not isinstance(item, dict):
            results.append((False, "Iniciador inválido"))
            continue
        try:
            results.append(evaluate_trigger(item, telemetry, now))
        except (KeyError, TypeError, ValueError, OverflowError):
            results.append((False, "Iniciador inválido"))
    matched = (all(item[0] for item in results) if mode == "all" else any(item[0] for item in results)) if results else False
    return matched, results


def evaluate_trigger(trigger: dict[str, Any], telemetry: dict[str, Any], now: datetime) -> tuple[bool, str]:
    if trigger.get("type") == "manual":
        return False, "A aguardar execução manual"
    if trigger.get("type") == "weather_state":
        matched = evaluate_condition(trigger, telemetry, now)
        return matched, "Condição meteorológica verdadeira" if matched else "Condição meteorológica não confirmada"
    if trigger["type"] == "schedule":
        target = schedule_occurrence(trigger, telemetry, now)
        if target is None:
            return False, "Fora do horário configurado"
        ready = True
        return ready, "Agendado" if ready else "Fora do horário configurado"
    if trigger.get("type") not in {"tuya_state", "shelly_state"}:
        raise ValueError("automation_trigger_type_unsupported")
    item = _state_device(trigger, telemetry)
    if (not isinstance(item, dict) or item.get("connection_state") != "local_responded"
            or item.get("verified") is not True or item.get("device_engine_managed") is not True
            or item.get("measurement_valid") is not True):
        provider = "Tuya" if trigger.get("type") == "tuya_state" else "Shelly"
        return False, f"Equipamento {provider} sem leitura LAN confirmada"
    stamp = item.get("observed_at") or item.get("last_attempt_at")
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        age = time.time() - parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return False, "Leitura sem data válida"
    # The Device Engine sets measurement_valid from that device's own
    # five-latency deadline. Do not replace that policy with a fixed timeout.
    if age < -5:
        return False, "Leitura Tuya desatualizada"
    value = _state_value(item, trigger)
    if value is None:
        return False, "Código Tuya ainda não foi observado"
    matched = _operator(value, trigger["operator"], trigger["value"])
    return matched, "Condição verdadeira" if matched else "Condição falsa"


def _state_device(trigger: dict[str, Any], telemetry: dict[str, Any]) -> dict[str, Any] | None:
    key = trigger.get("device_id")
    if trigger.get("type") == "shelly_state":
        key = f"__shelly__:{key}"
    device = telemetry.get(key)
    return device if isinstance(device, dict) else None


def _state_value(device: dict[str, Any], trigger: dict[str, Any]) -> Any:
    code = trigger.get("code")
    status = device.get("status")
    if trigger.get("type") == "shelly_state":
        if not isinstance(status, dict):
            return None
        component, separator, field = str(code).partition(".")
        if not separator:
            return None
        source = status.get(component)
        if isinstance(source, dict):
            value = source.get(field)
        elif ":" in component:
            collection, _, raw_index = component.rpartition(":")
            source = status.get(collection)
            if not isinstance(source, list):
                return None
            try:
                index = int(raw_index)
            except ValueError:
                return None
            if index < 0 or index >= len(source) or not isinstance(source[index], dict):
                return None
            value = source[index].get(field)
        else:
            return None
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value if isinstance(value, (bool, str, int, float)) else None
    if isinstance(status, list):
        row = next((entry for entry in status if isinstance(entry, dict) and entry.get("code") == code), None)
        return row.get("value") if row else None
    return None


def schedule_occurrence(trigger: dict[str, Any], telemetry: dict[str, Any], now: datetime,
                        catchup_seconds: int = 60) -> str | None:
    """Return the due local occurrence while it is inside one minute of grace.

    Schedules have minute precision. The grace avoids losing a due run to a
    delayed one-second evaluator, while the caller persists the occurrence ID
    to prevent duplicate execution after subsequent polls or Gateway restarts.
    """
    event = trigger.get("event", "fixed")
    if event == "fixed":
        at = trigger.get("at")
        if not isinstance(at, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", at):
            return None
        target = now.replace(hour=int(at[:2]), minute=int(at[3:]), second=0, microsecond=0)
    else:
        solar = telemetry.get("__solar__")
        try:
            raw = solar.get(event) if isinstance(solar, dict) else None
            target = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(now.tzinfo)
            target = target.replace(second=0, microsecond=0) + timedelta(minutes=int(trigger.get("offset_minutes", 0)))
        except (TypeError, ValueError, OverflowError, AttributeError):
            return None
    if target.weekday() not in trigger.get("weekdays", list(range(7))):
        return None
    age = (now - target).total_seconds()
    if age < 0 or age >= max(1, int(catchup_seconds)):
        return None
    return target.isoformat(timespec="minutes")


def _json(value: Any) -> Any:
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}


def list_rules(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    result = []
    for row in conn.execute("SELECT * FROM user_automation_rules ORDER BY created_at DESC"):
        runtime = _json(row["runtime_json"])
        logic = _json(row["logic_json"]) if "logic_json" in row.keys() else {}
        trigger = _json(row["trigger_json"])
        result.append({"id": row["id"], "name": row["name"], "enabled": bool(row["enabled"]),
                       "trigger": trigger, "triggers": logic.get("triggers", [trigger]),
                       "trigger_mode": logic.get("trigger_mode", "any"),
                       "conditions": logic.get("conditions", []),
                       "condition_mode": logic.get("condition_mode", "all"),
                       "error_policy": logic.get("error_policy", "stop"),
                       "validity": logic.get("validity", {"window": "all_day", "conditions": [], "condition_mode": "all"}),
                       "actions": _json(row["action_json"]),
                       "last_outcome": runtime.get("last_outcome"), "last_reason": runtime.get("last_reason"),
                       "last_run_at": runtime.get("last_run_at"),
                       "last_evaluation": runtime.get("last_evaluation") if isinstance(runtime.get("last_evaluation"), dict) else None,
                       "updated_at": row["updated_at"]})
    return result


def history(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM user_automation_runs ORDER BY id DESC LIMIT ?", (max(1, min(200, limit)),)).fetchall()
    return [{"id": row["id"], "rule_id": row["rule_id"], "rule_name": row["rule_name"],
             "outcome": row["outcome"], "reason": row["reason"], "details": _json(row["details_json"]),
             "occurred_at": row["occurred_at"]} for row in rows]

