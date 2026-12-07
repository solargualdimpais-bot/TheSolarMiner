import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from solarminer_gateway import user_automation


def valid_rule(**overrides):
    payload = {
        "name": "Luz de presença",
        "trigger": {
            "type": "tuya_state",
            "device_id": "device-1",
            "code": "switch",
            "operator": "eq",
            "value": True,
            "for_seconds": 15,
        },
        "actions": [
            {"target_type": "tuya", "operation": "switch", "device_id": "device-2", "code": "switch", "on": True},
            {"target_type": "shelly", "operation": "switch", "device_id": "shelly:AA:BB:CC:DD:EE:FF", "channel": 0, "on": False},
        ],
        "enabled": True,
    }
    payload.update(overrides)
    return payload


def fresh_telemetry(value=True, *, code="switch", observed_at=None, verified=True,
                    connection_state="local_responded", measurement_valid=True,
                    device_engine_managed=True):
    return {
        "device-1": {
            "connection_state": connection_state,
            "verified": verified,
            "measurement_valid": measurement_valid,
            "device_engine_managed": device_engine_managed,
            "observed_at": observed_at or datetime.now(timezone.utc).isoformat(),
            "status": [{"code": code, "value": value}],
        }
    }


def test_validate_rule_normalizes_multiple_ordered_actions():
    normalized = user_automation.validate_rule(valid_rule())
    assert normalized["enabled"] is True
    assert normalized["actions"] == valid_rule()["actions"]
    assert normalized["action"] == valid_rule()["actions"][0]


def test_validate_rule_accepts_legacy_single_action():
    payload = valid_rule()
    payload["action"] = payload["actions"][0]
    del payload["actions"]
    assert user_automation.validate_rule(payload)["actions"] == [payload["action"]]


@pytest.mark.parametrize("duration", [-1, 86401, True, 1.5])
def test_validate_rule_rejects_invalid_stability_duration(duration):
    payload = valid_rule()
    payload["trigger"]["for_seconds"] = duration
    with pytest.raises(ValueError, match="automation_trigger_duration_invalid"):
        user_automation.validate_rule(payload)


def test_validate_rule_accepts_many_actions_and_rejects_unsupported_actions():
    payload = valid_rule()
    payload["actions"] *= 5
    assert len(user_automation.validate_rule(payload)["actions"]) == 10
    payload["actions"] *= 26
    with pytest.raises(ValueError, match="automation_trigger_or_action_invalid"):
        user_automation.validate_rule(payload)

    payload = valid_rule()
    payload["actions"][0]["operation"] = "toggle"
    payload["actions"][0].pop("on")
    assert user_automation.validate_rule(payload)["actions"][0]["operation"] == "toggle"

    payload = valid_rule(actions=[{"target_type": "tuya", "operation": "setting", "device_id": "device-2", "code": "brightness_1", "value": 75}])
    assert user_automation.validate_rule(payload)["actions"][0]["value"] == 75
    payload["actions"][0]["value"] = 75.5
    with pytest.raises(ValueError, match="automation_tuya_setting_action_invalid"):
        user_automation.validate_rule(payload)


def test_validate_rule_accepts_delay_and_automation_actions():
    payload = valid_rule(actions=[
        {"type": "delay", "seconds": 60},
        {"type": "automation", "automation_id": "12345678-1234-4234-8234-123456789abc", "enabled": False},
    ])
    normalized = user_automation.validate_rule(payload)
    assert normalized["actions"] == payload["actions"]


def test_compound_conditions_support_nested_and_or_not_with_fail_closed_values():
    condition = {"type": "or", "conditions": [
        {"type": "tuya_state", "device_id": "device-1", "code": "switch", "operator": "eq", "value": True},
        {"type": "not", "condition": {"type": "weather_state", "field": "temperature_c", "operator": "lt", "value": 0}},
    ]}
    normalized = user_automation.validate_rule(valid_rule(conditions=[condition]))
    assert user_automation.evaluate_condition(normalized["conditions"][0], fresh_telemetry(), datetime.now().astimezone()) is True
    assert user_automation.evaluate_condition(normalized["conditions"][0], {}, datetime.now().astimezone()) is False


def test_if_else_action_is_resolved_once_into_linear_persistable_branch():
    branch = {"type": "if",
              "condition": {"type": "tuya_state", "device_id": "device-1", "code": "switch", "operator": "eq", "value": True},
              "then": [{"type": "delay", "seconds": 15}],
              "else": [{"target_type": "tuya", "operation": "switch", "device_id": "device-2", "code": "switch", "on": False}]}
    rule = user_automation.validate_rule(valid_rule(actions=[branch]))
    resolved, decisions = user_automation.resolve_action_plan(rule["actions"], fresh_telemetry(), datetime.now().astimezone())
    assert resolved == [{"type": "delay", "seconds": 15}]
    assert decisions == [{"condition_type": "tuya_state", "matched": True, "branch": "then"}]
    # The queue contains no branch expression, so a retry/restart keeps its choice.
    assert all(item.get("type") != "if" for item in resolved)
    else_queue, else_decisions = user_automation.resolve_action_plan(
        rule["actions"], fresh_telemetry(False), datetime.now().astimezone())
    assert else_queue == branch["else"]
    assert else_decisions[0]["branch"] == "else"


def test_if_else_actions_reject_unbounded_or_unsupported_branches():
    payload = valid_rule(actions=[{"type": "if", "condition": {"type": "weather_state", "field": "temperature_c", "operator": "gt", "value": 10},
                                  "then": [{"type": "unsupported"}], "else": []}])
    with pytest.raises(ValueError, match="automation_action_unsupported|automation_if_action_invalid"):
        user_automation.validate_rule(payload)


def test_compound_condition_depth_is_bounded():
    condition = {"type": "tuya_state", "device_id": "device-1", "code": "switch", "operator": "eq", "value": True}
    for _ in range(user_automation.MAX_CONDITION_DEPTH + 1):
        condition = {"type": "not", "condition": condition}
    with pytest.raises(ValueError, match="automation_condition_complexity_exceeded"):
        user_automation.validate_rule(valid_rule(conditions=[condition]))


def test_condition_node_budget_is_shared_across_conditional_actions():
    condition = {"type": "weather_state", "field": "temperature_c", "operator": "gt", "value": 10}
    action = {"type": "if", "condition": condition,
              "then": [{"type": "delay", "seconds": 1}], "else": []}
    with pytest.raises(ValueError, match="automation_condition_complexity_exceeded"):
        user_automation.validate_rule(valid_rule(actions=[action] * (user_automation.MAX_CONDITION_NODES + 1)))


def test_wait_action_requires_bounded_timeout_and_supported_condition():
    condition = {"type": "weather_state", "field": "temperature_c", "operator": "gt", "value": 10}
    normalized = user_automation.validate_rule(valid_rule(actions=[{
        "type": "wait", "condition": condition, "timeout_seconds": 300, "on_timeout": "continue"}]))
    assert normalized["actions"][0]["timeout_seconds"] == 300
    with pytest.raises(ValueError, match="automation_wait_invalid"):
        user_automation.validate_rule(valid_rule(actions=[{
            "type": "wait", "condition": condition, "timeout_seconds": 0, "on_timeout": "continue"}]))


def test_repeat_action_is_bounded_and_expands_to_durable_linear_queue():
    action = {"type": "delay", "seconds": 1}
    rule = user_automation.validate_rule(valid_rule(actions=[{"type": "repeat", "count": 3, "actions": [action]}]))
    resolved, _ = user_automation.resolve_action_plan(rule["actions"], {}, datetime.now().astimezone())
    assert resolved == [action, action, action]
    with pytest.raises(ValueError, match="automation_repeat_invalid"):
        user_automation.validate_rule(valid_rule(actions=[{"type": "repeat", "count": 21, "actions": [action]}]))


def test_repeat_expansion_is_rejected_at_save_when_durable_queue_would_exceed_limit():
    actions = [{"type": "delay", "seconds": 1} for _ in range(13)]
    with pytest.raises(ValueError, match="automation_action_complexity_exceeded"):
        user_automation.validate_rule(valid_rule(actions=[{"type": "repeat", "count": 20, "actions": actions}]))
    accepted = user_automation.validate_rule(valid_rule(actions=[{
        "type": "repeat", "count": 20,
        "actions": [{"type": "delay", "seconds": 1} for _ in range(12)],
    }]))
    expanded, _ = user_automation.resolve_action_plan(accepted["actions"], {}, datetime.now().astimezone())
    assert len(expanded) == 240


def test_parallel_action_rejects_toggle_and_unbounded_branches():
    switch = {"target_type": "tuya", "operation": "switch", "device_id": "device-a", "code": "switch", "on": True}
    toggle = {"target_type": "tuya", "operation": "toggle", "device_id": "device-b", "code": "switch"}
    with pytest.raises(ValueError, match="automation_parallel_requires_idempotent_actions"):
        user_automation.validate_rule(valid_rule(actions=[{"type": "parallel", "actions": [switch, toggle]}]))
    with pytest.raises(ValueError, match="automation_parallel_invalid"):
        user_automation.validate_rule(valid_rule(actions=[{"type": "parallel", "actions": [switch]}]))


def test_local_notification_and_rule_error_policy_are_validated():
    rule = user_automation.validate_rule(valid_rule(actions=[{
        "type": "notification", "title": "Alerta", "message": "Temperatura elevada"}], error_policy="continue"))
    assert rule["error_policy"] == "continue"
    assert rule["actions"][0]["message"] == "Temperatura elevada"
    with pytest.raises(ValueError, match="automation_error_policy_invalid"):
        user_automation.validate_rule(valid_rule(error_policy="ignore"))


def test_validate_rule_persists_multiple_triggers_and_validity_scope():
    trigger = {"type": "tuya_state", "device_id": "device-3", "code": "presence", "operator": "eq", "value": True}
    payload = valid_rule(
        triggers=[valid_rule()["trigger"], trigger], trigger_mode="all",
        validity={"window": "night", "conditions": [], "condition_mode": "all"},
    )
    normalized = user_automation.validate_rule(payload)
    assert normalized["trigger_mode"] == "all"
    assert normalized["triggers"] == [valid_rule()["trigger"], {**trigger, "for_seconds": 0}]
    assert normalized["validity"]["window"] == "night"


def test_conditions_are_not_promoted_to_triggers_when_triggers_are_omitted():
    condition = {"type": "weather_state", "field": "temperature_c", "operator": "lt", "value": 12}
    normalized = user_automation.validate_rule(valid_rule(conditions=[condition], condition_mode="all"))
    assert normalized["triggers"] == [normalized["trigger"]]
    assert normalized["conditions"] == [condition]


def test_trigger_group_keeps_result_positions_for_invalid_persisted_entries():
    triggers = [valid_rule()["trigger"], None, {"type": "unsupported"}]
    matched, results = user_automation.evaluate_trigger_group(
        triggers, "any", fresh_telemetry(), datetime.now().astimezone())
    assert matched is True
    assert len(results) == len(triggers)
    assert results[1] == (False, "Iniciador inválido")
    assert results[2] == (False, "Iniciador inválido")


def test_validate_rule_accepts_weather_as_an_additional_trigger():
    weather = {"type": "weather_state", "field": "relative_humidity_percent", "operator": "gte", "value": 80}
    normalized = user_automation.validate_rule(valid_rule(triggers=[valid_rule()["trigger"], weather], trigger_mode="all"))
    assert normalized["triggers"][1] == {**weather, "value": 80.0}


def test_shelly_local_state_can_trigger_and_gate_automation():
    trigger = {"type": "shelly_state", "device_id": "shelly-device-1",
               "code": "switch:0.output", "operator": "eq", "value": True, "for_seconds": 0}
    rule = user_automation.validate_rule(valid_rule(trigger=trigger, conditions=[trigger]))
    telemetry = {"__shelly__:shelly-device-1": {
        "connection_state": "local_responded", "verified": True,
        "device_engine_managed": True, "measurement_valid": True,
        "observed_at": datetime.now().astimezone().isoformat(),
        "status": {"switch:0": {"output": True, "apower": 12.5}},
    }}
    now = datetime.now().astimezone()
    assert user_automation.evaluate_trigger(rule["trigger"], telemetry, now)[0] is True
    assert user_automation.evaluate_condition(rule["conditions"][0], telemetry, now) is True


def test_shelly_state_fails_closed_for_missing_or_stale_local_sample():
    trigger = {"type": "shelly_state", "device_id": "shelly-device-1",
               "code": "switch:0.output", "operator": "eq", "value": True}
    now = datetime.now().astimezone()
    assert user_automation.evaluate_trigger(trigger, {}, now)[0] is False
    telemetry = {"__shelly__:shelly-device-1": {
        "connection_state": "offline", "verified": False,
        "device_engine_managed": True, "measurement_valid": False,
        "observed_at": (now - timedelta(minutes=10)).isoformat(),
        "status": {"switch:0": {"output": True}},
    }}
    assert user_automation.evaluate_trigger(trigger, telemetry, now)[0] is False


def test_shelly_gen1_array_state_is_read_by_component_index():
    trigger = {"type": "shelly_state", "device_id": "shelly-gen1",
               "code": "relays:0.ison", "operator": "eq", "value": True}
    telemetry = {"__shelly__:shelly-gen1": {
        "connection_state": "local_responded", "verified": True,
        "device_engine_managed": True, "measurement_valid": True,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "status": {"relays": [{"ison": True}], "meters": [{"power": 24.0}]},
    }}
    assert user_automation.evaluate_trigger(trigger, telemetry, datetime.now().astimezone())[0] is True


def test_validate_rule_accepts_starter_list_without_legacy_single_trigger_field():
    payload = valid_rule()
    payload["triggers"] = [payload.pop("trigger")]
    normalized = user_automation.validate_rule(payload)
    assert normalized["trigger"] == normalized["triggers"][0]


def test_validate_rule_rejects_legacy_trigger_that_disagrees_with_starter_list():
    payload = valid_rule()
    payload["triggers"] = [{"type": "schedule", "event": "fixed", "at": "12:00"}]
    with pytest.raises(ValueError, match="automation_primary_trigger_mismatch"):
        user_automation.validate_rule(payload)


def test_validate_rule_accepts_manual_trigger_but_never_evaluates_it_automatically():
    payload = valid_rule(trigger={"type": "manual"})
    normalized = user_automation.validate_rule(payload)
    assert normalized["trigger"] == {"type": "manual"}
    assert normalized["triggers"] == [{"type": "manual"}]
    assert user_automation.evaluate_trigger(normalized["trigger"], {}, datetime.now().astimezone()) == (False, "A aguardar execução manual")


def test_validate_rule_rejects_manual_trigger_mixed_with_automatic_triggers():
    payload = valid_rule(trigger={"type": "manual"}, triggers=[{"type": "manual"}, valid_rule()["trigger"]])
    with pytest.raises(ValueError, match="automation_manual_trigger_exclusive"):
        user_automation.validate_rule(payload)


def test_validate_rule_rejects_manual_trigger_fields_that_could_be_misinterpreted():
    payload = valid_rule(trigger={"type": "manual", "device_id": "device-1"})
    with pytest.raises(ValueError, match="automation_manual_trigger_invalid"):
        user_automation.validate_rule(payload)


def test_validity_window_rejects_a_sunset_trigger_outside_daytime_scope():
    now = datetime(2026, 11, 9, 19, 0, tzinfo=timezone.utc)
    solar = {"__solar__": {"sunrise": "2026-11-09T07:00:00+00:00", "sunset": "2026-11-09T19:00:00+00:00"}}
    daylight = {"window": "day", "conditions": [], "condition_mode": "all"}
    assert user_automation.evaluate_validity(daylight, solar, now) is False


def test_schedule_solar_offset_applies_before_or_after_solar_event():
    now = datetime(2026, 11, 9, 18, 45, tzinfo=timezone.utc)
    solar = {"__solar__": {"sunset": "2026-11-09T19:00:00+00:00"}}
    trigger = {"type": "schedule", "event": "sunset", "offset_minutes": -15, "weekdays": [0]}
    assert user_automation.evaluate_trigger(trigger, solar, now) == (True, "Agendado")


def test_validate_rule_rejects_non_finite_thresholds():
    payload = valid_rule()
    payload["trigger"].update(operator="gt", value=float("inf"))
    with pytest.raises(ValueError, match="automation_trigger_value_invalid"):
        user_automation.validate_rule(payload)


def test_evaluate_trigger_accepts_only_recent_verified_lan_state():
    trigger = user_automation.validate_rule(valid_rule())["trigger"]
    assert user_automation.evaluate_trigger(trigger, fresh_telemetry(), datetime.now().astimezone()) == (True, "Condição verdadeira")

    assert user_automation.evaluate_trigger(trigger, fresh_telemetry(verified=False), datetime.now().astimezone())[0] is False
    assert user_automation.evaluate_trigger(trigger, fresh_telemetry(connection_state="failed"), datetime.now().astimezone())[0] is False


def test_evaluate_trigger_uses_device_engine_validity_instead_of_fixed_age_limit():
    trigger = user_automation.validate_rule(valid_rule())["trigger"]
    old_but_engine_valid = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - 120, timezone.utc).isoformat()
    assert user_automation.evaluate_trigger(trigger, fresh_telemetry(observed_at=old_but_engine_valid), datetime.now().astimezone()) == (True, "Condição verdadeira")
    assert user_automation.evaluate_trigger(trigger, fresh_telemetry(measurement_valid=False), datetime.now().astimezone()) == (False, "Equipamento Tuya sem leitura LAN confirmada")
    assert user_automation.evaluate_trigger(trigger, fresh_telemetry(device_engine_managed=False), datetime.now().astimezone()) == (False, "Equipamento Tuya sem leitura LAN confirmada")
    assert user_automation.evaluate_trigger(trigger, {}, datetime.now().astimezone()) == (False, "Equipamento Tuya sem leitura LAN confirmada")
    assert user_automation.evaluate_trigger(trigger, fresh_telemetry(False), datetime.now().astimezone()) == (False, "Condição falsa")


def test_evaluate_trigger_numeric_comparison_requires_numbers():
    trigger = {"type": "tuya_state", "device_id": "device-1", "code": "power", "operator": "gt", "value": 10, "for_seconds": 0}
    assert user_automation.evaluate_trigger(trigger, fresh_telemetry(11, code="power"), datetime.now().astimezone())[0] is True
    assert user_automation.evaluate_trigger(trigger, fresh_telemetry("eleven", code="power"), datetime.now().astimezone())[0] is False


def test_evaluate_schedule_uses_gateway_local_weekday_and_time():
    trigger = {"type": "schedule", "at": "20:15", "weekdays": [0, 2]}
    monday = datetime(2026, 11, 9, 20, 15, tzinfo=timezone.utc)
    assert user_automation.evaluate_trigger(trigger, {}, monday) == (True, "Agendado")
    assert user_automation.evaluate_trigger(trigger, {}, monday.replace(hour=20, minute=16)) == (False, "Fora do horário configurado")
    assert user_automation.evaluate_trigger(trigger, {}, monday.replace(day=10)) == (False, "Fora do horário configurado")


def test_schedule_occurrence_has_one_minute_catchup_grace_and_stable_identity():
    trigger = {"type": "schedule", "event": "fixed", "at": "20:15", "weekdays": [0]}
    due = datetime(2026, 11, 9, 20, 15, 0, tzinfo=timezone.utc)
    assert user_automation.schedule_occurrence(trigger, {}, due) == "2026-11-09T20:15+00:00"
    assert user_automation.schedule_occurrence(trigger, {}, due.replace(second=59)) == "2026-11-09T20:15+00:00"
    assert user_automation.schedule_occurrence(trigger, {}, due.replace(minute=16)) is None


def test_validate_fixed_schedule_preserves_time():
    rule = user_automation.validate_rule({
        "name": "Agenda válida",
        "trigger": {"type": "schedule", "event": "fixed", "at": "23:55", "weekdays": [0, 1, 2, 3, 4, 5, 6]},
        "actions": [{"type": "delay", "seconds": 1}],
        "enabled": True,
    })
    assert rule["trigger"]["at"] == "23:55"


def test_schema_persists_rules_and_execution_history():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    user_automation.ensure_schema(conn)
    payload = user_automation.validate_rule(valid_rule())
    conn.execute(
        "INSERT INTO user_automation_rules(id,name,enabled,trigger_json,action_json,runtime_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        ("rule-1", payload["name"], 1, json.dumps(payload["trigger"]), json.dumps(payload["actions"]), "{}", "2026-11-12", "2026-11-12"),
    )
    conn.execute(
        "INSERT INTO user_automation_runs(rule_id,rule_name,outcome,reason,details_json,occurred_at) VALUES(?,?,?,?,?,?)",
        ("rule-1", payload["name"], "confirmed", "Todas as ações foram confirmadas", json.dumps({"action_count": 2}), "2026-11-12"),
    )
    rules = user_automation.list_rules(conn)
    events = user_automation.history(conn)
    assert rules[0]["actions"] == payload["actions"]
    assert events[0]["details"]["action_count"] == 2
    conn.close()
