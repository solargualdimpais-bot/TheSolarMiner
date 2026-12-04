import json
import hashlib
import threading

import pytest

from solarminer_gateway import integrations, tuya_dps_registry, tuya_local_catalog
from solarminer_gateway import tuya_device_handler_catalog


def test_exact_product_handlers_are_bundled_offline_and_preserve_owner_dps_edits():
    handlers = tuya_device_handler_catalog.profiles_by_product_id()
    assert len(handlers) >= 50
    product_id, handler = next((product_id, item) for product_id, item in handlers.items()
                               if item.get("dps"))
    dps_id = handler["dps"][0]["id"]
    owner_row = {"dps_id": dps_id, "display_name": "Potência instantânea",
                 "semantic_code": "power", "unit": "W", "scale": 10,
                 "confidence": "OWNER_CUSTOM", "source": "Gateway Product ID mapping"}
    schema = {"product_name": "Owner model", "dps_profile": {"product_id": product_id,
              "dps": [owner_row]}, "custom_dps_overrides": {str(dps_id): {
                  "label": "Potência instantânea", "semantic_code": "power",
                  "unit": "W", "scale": 10}}, "functions": [], "status_spec": []}
    _, enriched = tuya_device_handler_catalog.apply_profile(
        {"product_id": product_id, "manufacturer": "Tuya"}, schema)
    mapped = next(row for row in enriched["dps_profile"]["dps"] if row["dps_id"] == dps_id)
    assert mapped["display_name"] == "Potência instantânea"
    assert mapped["semantic_code"] == "power"
    assert mapped["scale"] == 10
    assert enriched["custom_dps_overrides"][str(dps_id)]["semantic_code"] == "power"


def test_exact_product_handler_schema_uses_divisor_scale_and_does_not_cross_match():
    handlers = tuya_device_handler_catalog.profiles_by_product_id()
    product_id, handler = next((product_id, item) for product_id, item in handlers.items()
                               if any(isinstance(dp.get("range"), dict)
                                      and dp["range"].get("scale") == 1 for dp in item.get("dps", [])))
    row = next(dp for dp in handler["dps"] if isinstance(dp.get("range"), dict)
               and dp["range"].get("scale") == 1)
    profile = tuya_device_handler_catalog.product_schema(handler)
    reference = next(dp for dp in profile["dps_profile"]["dps"] if dp["dps_id"] == row["id"])
    assert reference["scale"] == 10
    assert reference["tuya_scale"] == 1
    unrelated, _ = tuya_device_handler_catalog.apply_profile(
        {"product_id": product_id + "-other", "manufacturer": "Tuya"}, {})
    assert "community_handler" not in unrelated


def test_owner_dps_meaning_survives_gateway_config_reload_for_handler_product(tmp_path, monkeypatch):
    handlers = tuya_device_handler_catalog.profiles_by_product_id()
    product_id, handler = next((product_id, item) for product_id, item in handlers.items()
                               if item.get("dps"))
    dps_id = handler["dps"][0]["id"]
    profile = tuya_device_handler_catalog.product_schema(handler)
    profile["custom_dps_overrides"] = {str(dps_id): {
        "label": "Potência instantânea", "semantic_code": "power", "unit": "W",
        "data_type": "number", "scale": 10, "write_enabled": False}}
    profile["dps_profile"]["dps"][0].update({"display_name": "Potência instantânea",
        "semantic_code": "power", "unit": "W", "scale": 10,
        "confidence": "OWNER_CUSTOM", "source": "Gateway Product ID mapping"})
    monkeypatch.setattr(integrations, "_data_dir", lambda: tmp_path)
    config_path = tmp_path / "hardware-integrations.json"
    config_path.write_text(json.dumps({"tuya": {"devices": [{"device_id": "breaker",
        "name": "Disjuntor", "product_id": product_id, "product": "model-a",
        "category": "dlq", "device_kind": "breaker", "manufacturer": "Tuya",
        "functions": [], "status_spec": []}], "product_schemas": {product_id: profile}}}),
        encoding="utf-8")
    loaded = integrations.load_config()
    public = integrations.public_config(loaded)["tuya"]
    saved_profile = public["devices"][0]["product_profile"]
    row = next(item for item in saved_profile["dps"] if item["dps_id"] == dps_id)
    assert row["display_name"] == "Potência instantânea"
    assert row["semantic_code"] == "power"
    assert row["scale"] == 10
    mapped = next(item for item in public["devices"][0]["dps_knowledge"]["dps"]
                  if item["dps_id"] == dps_id)
    assert mapped["confidence"] == "OWNER_CUSTOM"
    assert mapped["display_name"] == "Potência instantânea"


def test_tuya_local_dps_prefers_tuya_dp_id_to_channel_suffix():
    device = {
        "functions": [
            {"code": "switch_1", "type": "Boolean", "dp_id": 7},
            {"code": "switch_2", "type": "Boolean", "dpId": 9},
        ],
    }
    assert integrations._tuya_local_dps(device, "switch_1") == "7"
    assert integrations._tuya_local_dps(device, "switch_2") == "9"
    with pytest.raises(ValueError, match="tuya_local_datapoint_mapping_required"):
        integrations._tuya_local_dps({"functions": []}, "switch_2")


def test_cloud_refresh_preserves_pid_dps_edits_and_joins_only_declared_numeric_ids():
    previous = {"dps": [{"dps_id": 1, "display_name": "Nome escolhido", "semantic_code": "switch",
                         "source_kind": "function", "code": "switch", "unit": "W"}],
                "reference_dps": [{"id": 41, "name": "Community reference"}]}
    functions = [{"code": "switch", "name": "Switch", "type": "Boolean", "dp_id": 1},
                 {"code": "countdown_1", "name": "Countdown", "type": "Integer"}]
    statuses = [{"code": "cur_power", "name": "Power", "type": "Integer", "dpId": 9}]
    merged = integrations._tuya_merge_pid_dps_rows(previous, {"dps": [{"dps_id": 1, "display_name": "Default"}]}, functions, statuses)
    by_id = {row["dps_id"]: row for row in merged["dps"]}
    assert by_id[1]["display_name"] == "Nome escolhido"
    assert (by_id[1]["source_kind"], by_id[1]["code"], by_id[1]["write_supported"]) == ("function", "switch", True)
    assert (by_id[9]["source_kind"], by_id[9]["code"], by_id[9]["read_supported"]) == ("status", "cur_power", True)
    assert 2 not in by_id  # No numeric DPS ID is invented for a cloud-only capability.
    assert merged["reference_dps"] == previous["reference_dps"]


def test_pid_editor_mapping_applies_cloud_function_and_status_ids_without_mutating_device():
    device = {"device_id": "unit", "product_id": "pid", "functions": [{"code": "switch", "type": "Boolean"}],
              "status_spec": [{"code": "cur_power", "type": "Integer"}]}
    schema = {"pid": {"functions": [{"code": "switch", "type": "Boolean"}],
                      "status_spec": [{"code": "cur_power", "type": "Integer"}]}}
    maps = {"pid": {"dps_profile": {"dps": [
        {"dps_id": 1, "code": "switch", "source_kind": "function"},
        {"dps_id": 9, "code": "cur_power", "source_kind": "status"}]}}}
    enriched = integrations._tuya_apply_product_dps_overrides(device, schema, maps)
    assert enriched["functions"][0]["dp_id"] == 1
    assert enriched["status_spec"][0]["dp_id"] == 9
    assert enriched["local_dps_map"]["switch"] == "1"
    assert "dp_id" not in device["functions"][0] and "dp_id" not in device["status_spec"][0]


def test_tuya_multichannel_switch_requires_real_dp_mapping():
    device = {"functions": [
        {"code": f"switch_{index}", "type": "Boolean"}
        for index in range(1, 7)
    ]}
    with pytest.raises(ValueError, match="tuya_local_datapoint_mapping_required"):
        integrations._tuya_local_dps(device, "switch_1")
    device["local_dps_map"] = {"switch_1": "7"}
    assert integrations._tuya_local_dps(device, "switch_1") == "7"
    with pytest.raises(ValueError, match="tuya_local_datapoint_mapping_required"):
        integrations._tuya_local_dps({"channel_count": 6}, "switch_1")


def test_tuya_kg_standard_six_switch_profile_maps_only_full_declared_channels():
    device = {"category": "kg", "functions": [
        {"code": f"switch_{index}", "type": "Boolean"} for index in range(1, 7)
    ]}
    assert [integrations._tuya_local_dps(device, f"switch_{i}") for i in range(1, 7)] == ["1", "2", "3", "4", "5", "6"]
    incomplete = {"category": "kg", "functions": device["functions"][:-1]}
    with pytest.raises(ValueError, match="tuya_local_datapoint_mapping_required"):
        integrations._tuya_local_dps(incomplete, "switch_1")


def test_tuya_product_catalog_keys_profile_by_product_and_channel_count_without_live_values():
    device = {
        "product_id": "kg-six-product",
        "product_name": "KG Six Channel",
        "category": "kg",
        "device_kind": "multi_switch",
        "channel_count": 6,
        "schema_source": "TUYA_DEVICE_SPEC",
        "functions": [{"code": f"switch_{index}", "type": "Boolean", "dp_id": index}
                      for index in range(1, 7)] + [
            {"code": "switch_all", "type": "Boolean", "dp_id": 13},
            {"code": "pair_1_mode", "type": "Enum", "dp_id": 113,
             "values": {"range": ["switch", "curtain"]}},
        ],
        "status_spec": [{"code": f"switch_{index}", "type": "Boolean", "dp_id": index}
                        for index in range(1, 7)],
        "current_status": [{"code": "switch_1", "dps_id": 1, "value": True}],
    }
    profile = tuya_dps_registry.product_profile(device)
    assert profile["product_id"] == "kg-six-product"
    assert profile["category"] == "kg"
    assert profile["channel_count"] == 6
    assert profile["functions"]["switch_1"] == 1
    assert next(row for row in profile["dps"] if row["dps_id"] == 1)["semantic_code"] == "switch_1"
    assert all("raw_value" not in row for row in profile["dps"])
    bounded = integrations._bounded_tuya_product_schemas({"kg-six-product": {
        **profile, "dps_profile": profile, "functions": device["functions"],
        "status_spec": device["status_spec"], "cached_at": 10,
    }})
    assert bounded["kg-six-product"]["channel_count"] == 6
    assert bounded["kg-six-product"]["dps_profile"]["product_id"] == "kg-six-product"
    public = integrations.public_config({"tuya": {
        "client_id": "client-public", "client_secret": "must-not-leak", "devices": [device],
        "product_schemas": bounded,
    }})["tuya"]
    assert public["devices"][0]["dps_knowledge"]["channel_count"] == 6
    assert public["devices"][0]["product_profile"]["product_id"] == "kg-six-product"
    assert public["product_catalog"]["kg-six-product"]["dps_profile"]["category"] == "kg"
    assert "must-not-leak" not in json.dumps(public)


def test_tuya_local_status_does_not_guess_when_schema_codes_conflict_for_same_dps(monkeypatch):
    monkeypatch.setattr(integrations, "_tuya_probe_local_status", lambda _device: (
        None, {"dps": {"1": True, "2": False}}, "3.3"))
    device = {
        "device_id": "kg-conflict",
        "category": "kg",
        "functions": [
            {"code": "switch_1", "type": "Boolean", "dp_id": 1},
            {"code": "switch_2", "type": "Boolean", "dp_id": 1},
        ],
        "status_spec": [{"code": "switch_2", "type": "Boolean", "dp_id": 2}],
    }
    reading = integrations._tuya_local_status(device)
    assert reading["status"] == [
        {"code": "dps_1", "dps_id": 1, "value": True},
        {"code": "dps_2", "dps_id": 2, "value": False},
    ]
    knowledge = tuya_dps_registry.analyze_device({**device, "current_status": reading["status"]})
    assert knowledge["mapping_conflicts"] == [{"dps_id": 1, "codes": ["switch_1", "switch_2"]}]
    assert next(row for row in knowledge["dps"] if row["dps_id"] == 1)["semantic_code"] == "unknown"
    with pytest.raises(ValueError, match="tuya_local_datapoint_mapping_required"):
        integrations._tuya_local_dps(device, "switch_1")


def test_tuya_command_without_ack_is_left_for_independent_state_confirmation(monkeypatch):
    class LocalDevice:
        def set_socketTimeout(self, _value): pass
        def set_retry(self, _value): pass
        def set_status(self, _on, switch=1):
            return {"Error": "DPS 2 is not writable: local protocol!"}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda _device: LocalDevice())
    device = {"device_id": "relay-1", "local_key": "local-key-123", "local_ip": "192.168.1.20",
              "functions": [{"code": "switch_2", "type": "Boolean", "dp_id": 2}]}
    result = integrations.control_tuya_switch({"devices": [device]}, "relay-1", True, "switch_2")
    assert result["control_command_sent"] is True
    assert result["command_acknowledged"] is False
    assert result["state_confirmed"] is False
    assert result["connection_state"] == "command_sent_awaiting_independent_scan"


def test_tuya_dps_registry_keeps_dp18_scoped_and_unknown_read_only():
    observed_energy = {"current_status": [
        {"dps_id": dp, "code": f"dps_{dp}", "value": value}
        for dp, value in ((1, True), (9, 0), (17, 62), (18, 6081), (19, 14008), (20, 2302))
    ]}
    suggestion = tuya_dps_registry.analyze_device(observed_energy)
    assert suggestion["preset_id"] is None
    assert suggestion["confidence"] == "SUGGESTED"
    energy = tuya_dps_registry.analyze_device({**observed_energy, "dps_preset_id": "energy_monitor_switch"})
    assert energy["preset_id"] == "energy_monitor_switch"
    assert next(row for row in energy["dps"] if row["dps_id"] == 18)["semantic_code"] == "current"
    assert energy["write_authorized"] is False
    assert energy["raw_dps"]["18"] == 6081
    qccdz = tuya_dps_registry.analyze_device({"category": "qccdz", "current_status": [
        {"dps_id": 18, "code": "dps_18", "value": True}
    ]})
    assert qccdz["preset_id"] == "qccdz_ev_charger"
    assert next(row for row in qccdz["dps"] if row["dps_id"] == 18)["semantic_code"] == "switch"
    unknown = tuya_dps_registry.analyze_device({"current_status": [{"dps_id": 250, "value": {"x": 1}}]})
    unknown_row = next(row for row in unknown["dps"] if row["dps_id"] == 250)
    assert unknown_row["semantic_code"] == "unknown"
    assert unknown_row["write_supported"] is False
    assert unknown["raw_dps"]["250"] == {"x": 1}


def test_owner_product_dps_override_is_scoped_to_pid_and_only_enables_safe_switches():
    profile = {
        "product-a": {"custom_dps_overrides": {
            "7": {"label": "Tensão", "semantic_code": "voltage", "unit": "V", "data_type": "number", "scale": 10},
            "8": {"label": "Corrente", "semantic_code": "current", "unit": "A", "data_type": "number", "scale": 100},
            "9": {"label": "Interruptor", "semantic_code": "switch", "data_type": "boolean", "write_enabled": True},
        }},
        "product-b": {"custom_dps_overrides": {"7": {"label": "Tensão antiga", "semantic_code": "voltage", "unit": "V"}}},
    }
    device = {"device_id": "device-a", "product_id": "product-a", "product": "model-a",
              "category": "dlq", "device_kind": "breaker", "functions": [],
              "current_status": [{"dps_id": 7, "code": "dps_7", "value": 2310},
                                 {"dps_id": 8, "code": "dps_8", "value": 145},
                                 {"dps_id": 9, "code": "dps_9", "value": False}]}
    identity_key = integrations.tuya_product_identity_key(device)
    scoped_maps = {identity_key: {"custom_dps_overrides": profile["product-a"]["custom_dps_overrides"]}}
    enriched = integrations._tuya_apply_product_dps_overrides(device, {}, scoped_maps)
    assert enriched["switch_code"] == "switch_9"
    assert enriched["local_dps_map"]["switch_9"] == "9"
    assert tuya_dps_registry.analyze_device({**device, "product_dps_overrides": profile["product-a"]["custom_dps_overrides"]})["dps"][0]["display_name"] == "Tensão"
    other = integrations._tuya_apply_product_dps_overrides({**device, "product_id": "product-b"}, {}, scoped_maps)
    assert not other.get("switch_code")
    # Names, category and functional classification are editable product
    # metadata; every device with the same immutable PID shares the DPS map.
    for metadata_change in ({"product": "translated label"}, {"category": "kg"}, {"device_kind": "multi_switch"}):
        same_product = integrations._tuya_apply_product_dps_overrides({**device, **metadata_change}, {}, scoped_maps)
        assert same_product["switch_code"] == "switch_9"
        assert integrations.tuya_product_identity_key({**device, **metadata_change}) == "product-a"


def test_legacy_composite_tuya_maps_migrate_to_pid_and_owner_metadata_is_applied(tmp_path, monkeypatch):
    monkeypatch.setattr(integrations, "_data_dir", lambda: tmp_path)
    device = {"device_id": "dev-one", "product_id": "pid-one", "product": "智能断路器",
              "category": "cz", "functions": [], "current_status": []}
    old_key = json.dumps(("pid-one", "智能断路器", "cz", "unknown"), ensure_ascii=False,
                         separators=(",", ":"))
    integrations.save_config({"tuya": {
        "devices": [device], "product_schemas": {},
        "product_dps_maps": {old_key: {"product_id": "pid-one", "product": "智能断路器",
            "category": "cz", "device_kind": "unknown",
            "custom_dps_overrides": {"1": {"label": "Interruptor", "semantic_code": "switch",
                "data_type": "boolean", "write_enabled": True}},
            "dps_profile": {"dps": [{"dps_id": 1, "display_name": "Interruptor"}]}}},
        "product_metadata": {"pid-one": {"product_name_pt": "Disjuntor Wi-Fi",
                                             "device_kind": "breaker"}},
    }})
    loaded = integrations.load_config()["tuya"]
    assert list(loaded["product_dps_maps"]) == ["pid-one"]
    assert loaded["devices"][0]["product_name_pt"] == "Disjuntor Wi-Fi"
    assert loaded["devices"][0]["device_kind"] == "breaker"
    assert loaded["devices"][0]["device_kind_label"] == integrations.TUYA_DEVICE_KINDS["breaker"]


def test_tuya_product_translation_uses_online_portuguese_and_returns_empty_when_unavailable(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _limit):
            return json.dumps({"responseStatus": 200,
                "responseData": {"translatedText": "Disjuntor inteligente"}}).encode()

    def urlopen(request, timeout):
        seen["url"], seen["timeout"] = request.full_url, timeout
        return Response()

    monkeypatch.setattr(integrations.urllib.request, "urlopen", urlopen)
    assert integrations.translate_tuya_product_name("智能断路器") == "Disjuntor inteligente"
    assert "zh-CN%7Cpt-PT" in seen["url"]
    assert seen["timeout"] <= 3

    monkeypatch.setattr(integrations.urllib.request, "urlopen",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("offline")))
    assert integrations.translate_tuya_product_name("智能断路器") == ""


def test_owner_product_switch_mapping_routes_command_to_observed_boolean_dp(monkeypatch):
    sent = {}
    class LocalDevice:
        def set_status(self, value, switch):
            sent.update(value=value, dps=switch)
            return {"dps": {str(switch): value}}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda _device: LocalDevice())
    device = {"device_id": "switch-unit", "product_id": "product-switch", "product": "breaker-model",
                     "category": "dlq", "device_kind": "breaker", "local_key": "secret",
                     "local_ip": "192.168.1.30", "local_protocol": "3.3",
                     "current_status": [{"dps_id": 9, "code": "dps_9", "value": False}],
                     "functions": [], "status_spec": []}
    config = {"devices": [device], "product_schemas": {}, "product_dps_maps": {
        integrations.tuya_product_identity_key(device): {"custom_dps_overrides": {
            "9": {"label": "Interruptor", "semantic_code": "switch", "data_type": "boolean", "write_enabled": True}
        }}
    }}
    result = integrations.control_tuya_switch(config, "switch-unit", True)
    assert result["switch_code"] == "switch_9"
    assert sent == {"value": True, "dps": 9}


def test_bounded_product_catalog_preserves_owner_dps_overrides():
    bounded = integrations._bounded_tuya_product_schemas({"pid": {
        "dps_profile": {"product_id": "pid", "dps": [{"dps_id": 18}]},
        "custom_dps_overrides": {"18": {"label": "Interruptor", "semantic_code": "switch", "write_enabled": True}},
    }})
    assert bounded["pid"]["custom_dps_overrides"]["18"]["label"] == "Interruptor"


def test_every_configured_product_id_exposes_complete_normalized_characteristics():
    pid = "breaker-pid-1"
    public = integrations.public_config({"tuya": {"devices": [{
        "device_id": "breaker-1", "name": "Disjuntor", "product_id": pid,
        "functions": [], "status_spec": [],
    }]}})["tuya"]
    profile = public["product_catalog"][pid]["dps_profile"]
    choices = {item["code"]: item for item in profile["normalized_characteristics"]}
    assert {"power", "active_power", "apparent_power", "reactive_power", "frequency",
            "energy_import", "energy_export", "energy_daily", "energy_session",
            "leakage_current", "over_voltage", "short_circuit", "auto_reclosing",
            "trip_reason", "operating_mode"}.issubset(choices)
    assert choices["power"]["data_type"] == "number"
    assert choices["fault"]["data_type"] == "bitmap"


def test_normalized_characteristics_registry_seeds_sqlite_without_deleting_extensions():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE tuya_canonical_features(
        canonical_key TEXT PRIMARY KEY,display_name TEXT,category TEXT,canonical_unit TEXT,
        canonical_type TEXT,units_json TEXT,description TEXT,source TEXT,registry_version INTEGER,updated_at TEXT)""")
    conn.execute("INSERT INTO tuya_canonical_features(canonical_key,display_name,updated_at) VALUES('future_custom','future feature','2025')")
    count = tuya_dps_registry.sync_canonical_features(conn, "2026-11-04T00:00:00Z")
    assert count == len(tuya_dps_registry.NORMALIZED_CHARACTERISTICS)
    assert conn.execute("SELECT canonical_type,canonical_unit FROM tuya_canonical_features WHERE canonical_key='power'").fetchone() == ("number", "W")
    assert conn.execute("SELECT display_name FROM tuya_canonical_features WHERE canonical_key='future_custom'").fetchone() == ("future feature",)


def test_pinned_tuya_local_breaker_references_are_visible_exact_pid_and_read_only():
    pid = "ai1wxf8tow62uieb"
    public = integrations.public_config({"tuya": {"devices": [{
        "device_id": "brinna-1", "name": "Brinna", "product_id": pid,
        "functions": [], "status_spec": [], "current_status": [],
    }]}})["tuya"]
    product = public["product_catalog"][pid]
    assert product["schema_source"] == "TUYA_LOCAL_EXACT_PRODUCT_REFERENCE"
    refs = product["dps_profile"]["reference_dps"]
    dp6 = next(item for item in refs if item["id"] == 6)
    assert dp6["type"] == "base64"
    assert len(dp6["representations"]) >= 4
    assert {item.get("unit") for item in dp6["representations"]} >= {"V", "A", "W"}
    assert all(item["write_supported"] is False for item in refs)
    assert product["reference_commit"] == "75019afbada5210f8752c6476b50c2c1a3fc74fe"

    knowledge = tuya_dps_registry.analyze_device({
        "product_id": pid, "current_status": [{"dps_id": 6, "code": "dps_6", "value": "AA=="}],
        "functions": [], "status_spec": [],
    })
    row = next(item for item in knowledge["dps"] if item["dps_id"] == 6)
    assert row["confidence"] == "COMMUNITY_REFERENCE"
    assert row["write_supported"] is False
    assert row["community_reference"]["representations"] == dp6["representations"]


def test_pinned_tuya_local_catalog_covers_all_current_product_profiles_offline():
    profiles = tuya_local_catalog.profiles_by_product_id()
    assert len(profiles) >= 1800
    assert "ai1wxf8tow62uieb" in profiles
    assert "tj9l3ghsjnbdjom6" in profiles
    assert profiles["tj9l3ghsjnbdjom6"]["dps"]


def test_tuya_community_catalog_is_exact_product_scoped_and_never_authorizes_writes():
    ev_profile = tuya_dps_registry.analyze_device({
        "category": "qccdz", "product_id": "tj9l3ghsjnbdjom6",
        "current_status": [{"dps_id": 18, "code": "dps_18", "value": False}],
    })
    dp18 = next(row for row in ev_profile["dps"] if row["dps_id"] == 18)
    assert dp18["semantic_code"] != "switch"
    assert "factory_reset" in dp18["display_name"]
    assert dp18["confidence"] == "COMMUNITY_REFERENCE"
    assert dp18["write_supported"] is False
    assert ev_profile["write_authorized"] is False
    by_id = {row["dps_id"]: row for row in ev_profile["dps"]}
    assert by_id[3]["display_name"] == "status"
    assert by_id[14]["display_name"] == "charging_mode"
    assert by_id[106]["semantic_code"] == "current_x"
    assert all(row["write_supported"] is False for row in by_id.values())

    different_product = tuya_dps_registry.analyze_device({
        "category": "qccdz", "product_id": "unlisted-ev-product",
        "current_status": [{"dps_id": 18, "code": "dps_18", "value": False}],
    })
    other_dp18 = next(row for row in different_product["dps"] if row["dps_id"] == 18)
    assert other_dp18["semantic_code"] == "switch"
    assert other_dp18["confidence"] == "OWNER_CONFIRMED"
    assert other_dp18["write_supported"] is False


def test_tuya_qccdz_owner_reference_labels_are_ev_scoped_and_read_only():
    status = [{"dps_id": dp, "code": f"dps_{dp}", "value": value}
              for dp, value in ((3, "charging"), (10, 0), (14, "charge_now"),
                                (15, 1), (16, False), (18, True), (25, 2),
                                (27, "online"), (101, "connect"), (106, 4))]
    report = tuya_dps_registry.analyze_device({"category": "qccdz", "current_status": status})
    by_id = {row["dps_id"]: row for row in report["dps"]}
    assert by_id[3]["semantic_code"] == "charger_state"
    assert by_id[10]["semantic_code"] == "alarms_faults"
    assert by_id[14]["semantic_code"] == "charging_mode"
    assert by_id[18]["semantic_code"] == "switch"
    assert by_id[25]["semantic_code"] == "last_session_energy"
    assert by_id[106]["semantic_code"] == "total_energy"
    assert all(row["write_supported"] is False for row in by_id.values())
    assert report["write_authorized"] is False


def test_tuya_dlq_category_uses_product_schema_ids_for_breaker_semantics():
    device = {
        "category": "dlq",
        "product_id": "breaker-product-a",
        "functions": [
            {"code": "relay_state", "name": "Estado do relé", "type": "Boolean", "dp_id": 7},
            {"code": "switch", "name": "Switch", "type": "Boolean", "dp_id": 12},
        ],
        "status_spec": [
            {"code": "daily_energy", "name": "Daily electricity", "type": "Raw", "dp_id": 38},
            {"code": "cur_voltage_a", "name": "Phase A voltage", "type": "Integer", "dp_id": 44},
        ],
        "current_status": [
            {"dps_id": 7, "code": "dps_7", "value": True},
            {"dps_id": 38, "code": "dps_38", "value": "today-series"},
            {"dps_id": 44, "code": "dps_44", "value": 2291},
        ],
    }
    report = tuya_dps_registry.analyze_device(device)
    by_id = {item["dps_id"]: item for item in report["dps"]}
    assert by_id[7]["semantic_code"] == "switch"
    assert by_id[7]["function_code"] == "relay_state"
    assert by_id[38]["semantic_code"] == "daily_energy"
    assert by_id[44]["semantic_code"] == "voltage_phase_a"
    assert by_id[44]["function_code"] == "cur_voltage_a"
    assert report["write_authorized"] is False


def test_tuya_dps_registry_suggests_hybrid_entities_without_writes():
    status = [{"dps_id": dp, "code": f"dps_{dp}", "value": value}
              for dp, value in [(1, False), (2, False), (3, False), (4, False), (5, False), (6, False),
                                (13, False), (14, "memory"), (107, "rturn"),
                                (113, "switch"), (114, "curtain"), (115, "curtain")]]
    suggestion = tuya_dps_registry.analyze_device({"category": "kg", "current_status": status})
    assert suggestion["preset_id"] == "six_channel_hybrid"
    assert suggestion["selection_source"] == "kg_category_and_six_channels"
    suggested_dps = {row["dps_id"]: row for row in suggestion["dps"]}
    assert suggested_dps[13]["semantic_code"] == "master_switch"
    assert suggested_dps[13]["data_type"] == "boolean"
    assert suggested_dps[13]["confidence"] == "DOCUMENTED"
    assert suggested_dps[14]["semantic_code"] == "power_on_state"
    assert suggested_dps[14]["data_type"] == "enum"
    assert suggested_dps[14]["confidence"] == "DOCUMENTED"
    assert suggestion["write_authorized"] is False
    assert all(row["write_supported"] is False for row in suggested_dps.values())
    result = suggestion
    assert result["preset_id"] == "six_channel_hybrid"
    assert result["write_authorized"] is False
    assert result["dynamic_entities"] == [
        {"entity_type": "switch", "channel": 1, "source_dps": [1]},
        {"entity_type": "switch", "channel": 2, "source_dps": [2]},
        {"entity_type": "cover", "pair": 2, "source_dps": [3, 4], "supported_controls": [],
         "note": "Cortina detetada; posição e comandos não inferidos."},
        {"entity_type": "cover", "pair": 3, "source_dps": [5, 6], "supported_controls": [],
         "note": "Cortina detetada; posição e comandos não inferidos."},
    ]


def test_tuya_kg_six_channel_category_selects_read_only_profile_without_pair_modes():
    status = [{"dps_id": dp, "code": f"dps_{dp}", "value": False}
              for dp in range(1, 7)]
    result = tuya_dps_registry.analyze_device({"category": "KG", "channel_count": 6,
                                                "current_status": status})
    assert result["preset_id"] == "six_channel_hybrid"
    assert result["selection_source"] == "kg_category_and_six_channels"
    assert result["write_authorized"] is False
    assert result["dynamic_entities"] == []


def test_tuya_kg_pair_mode_setting_is_only_sent_for_declared_switch_curtain_enum(monkeypatch):
    calls = []
    class LocalDevice:
        def set_socketTimeout(self, value): pass
        def set_retry(self, value): pass
        def status(self): pytest.fail("pair-mode command must not read DPS")
        def set_value(self, dps, value):
            calls.append((dps, value))
            return {"dps": {str(dps): value}}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda device: LocalDevice())
    device = {"device_id": "kg-six", "category": "kg", "local_ip": "192.168.1.20",
              "local_key": "local-key-123", "functions": [
                  {"code": "pair_1_mode", "type": "Enum", "dp_id": 113,
                   "values": {"range": ["switch", "curtain"]}},
              ]}
    result = integrations.control_tuya_setting({"devices": [device]}, "kg-six", "pair_1_mode", "curtain")
    assert calls == [(113, "curtain")]
    assert result["state_confirmed"] is False
    device["functions"][0]["values"]["range"] = ["switch", "blind"]
    with pytest.raises(ValueError, match="tuya_setting_not_supported"):
        integrations.control_tuya_setting({"devices": [device]}, "kg-six", "pair_1_mode", "blind")
    assert calls == [(113, "curtain")]


def test_qccdz_ev_charger_uses_its_dps_18_switch_profile():
    device = {"category": "qccdz", "functions": []}
    profile = integrations.classify_tuya_device(device)
    assert profile["device_kind"] == "ev_charger"
    assert profile["channel_count"] == 1
    assert integrations._tuya_local_dps(device, "switch") == "18"
    assert integrations._tuya_local_dps(device, "switch_1") == "18"
    with pytest.raises(ValueError, match="tuya_local_datapoint_mapping_required"):
        integrations._tuya_local_dps({"category": "qld", "functions": []}, "switch")


def test_qccdz_local_status_names_dps_18_as_switch(monkeypatch):
    class Client:
        pass

    monkeypatch.setattr(integrations, "_tuya_probe_local_status",
                        lambda device: (Client(), {"dps": {"18": True}}, "3.3"))
    result = integrations._tuya_local_status({"device_id": "ev-1", "category": "qccdz", "functions": []})
    assert result["status"] == [{"code": "switch", "dps_id": 18, "value": True}]


def test_deye_cloud_config_keeps_credentials_private_and_supports_centers():
    config = integrations.validate_config({"deye_cloud": {
        "data_center": "india", "app_id": "app-123", "app_secret": "app-secret-123",
        "email": "owner@example.com", "password": "account-password",
    }}, existing={})
    public = integrations.public_config(config)
    assert config["deye_cloud"]["data_center"] == "india"
    assert public["deye_cloud"]["configured"] is True
    assert public["deye_cloud"]["secrets_returned"] is False
    assert "app-secret-123" not in json.dumps(public)
    assert "account-password" not in json.dumps(public)
    assert integrations.DEYE_CLOUD_BASES["india"].startswith("https://")


def test_deye_cloud_token_hash_and_station_history_requests(monkeypatch):
    calls = []
    progress = []

    def request(center, path, **kwargs):
        calls.append((center, path, kwargs))
        if path == "/account/token":
            assert kwargs["query"] == {"appId": "app-123"}
            assert kwargs["body"] == {
                "appSecret": "app-secret-123", "email": "owner@example.com",
                "password": hashlib.sha256(b"account-password").hexdigest(),
            }
            return {"success": True, "code": 1000000, "accessToken": "Bearer cloud-token"}
        assert kwargs["token"] == "Bearer cloud-token"
        if path == "/station/list":
            return {"success": True, "code": 1000000,
                    "stationList": [{"id": 12345, "name": "Casa"}], "total": 1}
        assert path == "/station/history/power"
        body = kwargs["body"]
        assert body["stationId"] == 12345
        assert body["endTimestamp"] - body["startTimestamp"] <= 7 * 86400
        return {"success": True, "code": 1000000, "stationDataItems": [
            {"timeStamp": "2026-10-24T10:00:00Z", "generationPower": 1500}
        ], "total": 1}

    monkeypatch.setattr(integrations, "_deye_cloud_request", request)
    config = {"data_center": "eu", "app_id": "app-123", "app_secret": "app-secret-123",
              "email": "owner@example.com", "password": "account-password"}
    stations = integrations.deye_cloud_list_stations(config)
    history = integrations.deye_cloud_history(config, "12345", days=90,
                                               progress_callback=lambda percent, message: progress.append((percent, message)))
    assert stations == [{"station_id": 12345, "name": "Casa"}]
    assert len(history) == 13
    assert all(item[0] == "eu" for item in calls)
    assert sum(path == "/account/token" for _, path, _ in calls) == 2
    assert integrations._deye_cloud_timestamp(history[0]["timeStamp"]) == "2026-10-24T10:00:00+00:00"
    assert progress[0][0] == 2 and "autenticar" in progress[0][1]
    assert progress[-1][0] == 78
    assert all(left[0] <= right[0] for left, right in zip(progress, progress[1:]))


def test_deye_cloud_history_splits_timed_out_intervals(monkeypatch):
    requests = []

    def request(center, path, **kwargs):
        if path == "/account/token":
            return {"success": True, "code": 1000000, "accessToken": "cloud-token"}
        start = kwargs["body"]["startTimestamp"]
        end = kwargs["body"]["endTimestamp"]
        requests.append((start, end))
        if end - start > 86400:
            raise RuntimeError("deye_cloud_upstream_timeout")
        return {"success": True, "code": 1000000, "stationDataItems": [], "total": 0}

    monkeypatch.setattr(integrations, "_deye_cloud_request", request)
    result = integrations.deye_cloud_history(
        {"data_center": "eu", "app_id": "id", "app_secret": "secret", "email": "e@example.com", "password": "pw"},
        12345, days=2,
    )
    assert result == []
    assert len(requests) > 3
    assert any(end - start > 86400 for start, end in requests)
    assert all(end - start <= 86400 for start, end in requests[-2:])


@pytest.mark.parametrize(("device", "expected_kind", "expected_channels"), [
    ({"category": "dlq", "product_name": "智能断路器", "functions": [
        {"code": "switch_1", "type": "Boolean"}, {"code": "trip_reset", "type": "Boolean"}]}, "breaker", 1),
    ({"category": "kg", "product_name": "six channel relay", "functions": [
        {"code": f"switch_{index}", "type": "Boolean"} for index in range(1, 7)]}, "multi_switch", 6),
    ({"category": "cl", "product_name": "curtain motor", "functions": []}, "blind", 0),
    ({"category": "evse", "product_name": "AC wallbox charger", "functions": []}, "ev_charger", 0),
    ({"category": "qccdz", "product_name": "AC charger", "functions": []}, "ev_charger", 1),
    ({"category": "unknown", "name": "Carregador EV garagem", "functions": []}, "unknown", 0),
])
def test_tuya_device_profile_is_inferred_from_product_and_schema(device, expected_kind, expected_channels):
    profile = integrations.classify_tuya_device(device)
    assert profile["device_kind"] == expected_kind
    assert profile["channel_count"] == expected_channels
    assert profile["device_kind_label"]


def test_tuya_device_profile_is_derived_automatically_from_cloud_type_and_category():
    existing = {"tuya": {"client_id": "client", "client_secret": "secret-value-123", "devices": [{
        "device_id": "breaker_1", "name": "Disjuntor", "category": "dlq", "product_name": "断路器",
        "functions": [{"code": "switch_1", "type": "Boolean"}, {"code": "trip_reset", "type": "Boolean"}],
    }]}}
    edited = integrations.validate_config({"tuya": {"devices": [{
        "device_id": "breaker_1", "name": "Disjuntor",
    }]}}, existing=existing)
    public = integrations.public_config(edited)["tuya"]["devices"][0]
    assert public["device_kind"] == "breaker"
    assert public["channel_count"] == 1
    auto = integrations.validate_config({"tuya": {"devices": [{
        "device_id": "breaker_1", "name": "Disjuntor", "device_kind_override": "multi_switch",
    }]}}, existing=edited)
    assert "device_kind_override" not in auto["tuya"]["devices"][0]


def test_tuya_explicitly_clearing_stale_ip_preserves_mac_identity():
    existing = {"tuya": {"region": "eu_central", "client_id": "client-id", "client_secret": "secret-value-123", "devices": [{
        "device_id": "relay_123", "name": "Relay", "local_mac": "AA:BB:CC:DD:EE:77",
        "local_ip": "192.168.1.77", "local_key": "private-key-123",
    }]}}
    updated = integrations.validate_config({"tuya": {"region": "eu_central", "client_id": "client-id", "client_secret": "secret-value-123", "devices": [{
        "device_id": "relay_123", "name": "Relay", "local_mac": "AA:BB:CC:DD:EE:77", "local_ip": "",
    }]}}, existing=existing)

    device = updated["tuya"]["devices"][0]
    assert "local_ip" not in device
    assert device["local_mac"] == "AA:BB:CC:DD:EE:77"
    assert device["local_key"] == "private-key-123"


def test_ev_charger_profile_is_specific_and_exposes_ev_label():
    profile = integrations.classify_tuya_device({
        "category": "evse", "product_name": "AC Wallbox Charger", "functions": [],
    })
    assert profile["device_kind"] == "ev_charger"
    assert profile["device_kind_label"] == "Carregador EV"
    assert profile["channel_count"] == 0


@pytest.mark.parametrize("station_id,days", [("../x", 90), ("123", 91), (True, 90)])
def test_deye_cloud_history_rejects_invalid_station_or_range(station_id, days):
    with pytest.raises(ValueError):
        integrations.deye_cloud_history({"data_center": "eu"}, station_id, days=days)


def test_private_target_validation_rejects_public_and_dns():
    for host in ("8.8.8.8", "example.com", "127.0.0.1", "169.254.1.2"):
        with pytest.raises(ValueError):
            integrations._private_ip(host)
    assert integrations._private_ip("192.168.8.10") == "192.168.8.10"


def test_config_accepts_deye_antminer_and_tuya_and_redacts_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(integrations, "_data_dir", lambda: tmp_path)
    config = integrations.validate_config({
        "deye": {"host": "192.168.8.10", "port": 502, "unit_id": 1, "model": "SUN-15K-SG05LP3-EU-SM2"},
        "antminer": {"host": "192.168.8.20", "port": 4028, "rest_port": 80, "username": "root", "password": "antminer-secret", "model": "S19K Pro"},
        "tuya": {"region": "eu_central", "client_id": "client-id", "client_secret": "secret-value-123", "devices": [{"device_id": "device_123", "name": "Tomada"}]},
    }, existing={})
    public = integrations.save_config(config)
    loaded = integrations.load_config()
    assert loaded["tuya"]["client_secret"] == "secret-value-123"
    assert public["tuya"]["configured"] is True
    assert public["antminer_control_configured"] is True
    assert public["antminer"]["rest_port"] == 80
    assert "antminer-secret" not in json.dumps(public)
    assert "client_secret" not in json.dumps(public)
    assert "secret-value-123" not in json.dumps(public)


def test_tuya_local_names_and_capability_aliases_are_bound_to_synced_schema():
    synced = {"tuya": {"region": "eu_central", "client_id": "client-id", "client_secret": "secret-value-123", "devices": [{
        "device_id": "device_123", "name": "Cloud name", "functions": [
            {"code": f"switch_{index}", "type": "Boolean", "name": f"Switch {index}"} for index in range(1, 7)
        ], "status_spec": [{"code": "relay_status", "type": "Enum", "name": "Relay status"}],
    }]}}
    existing = integrations.validate_config({"tuya": {"region": "eu_central", "client_id": "client-id", "client_secret": "secret-value-123", "devices": [{"device_id": "device_123", "name": "Cloud name"}]}}, existing={})
    existing["tuya"]["devices"][0]["functions"] = synced["tuya"]["devices"][0]["functions"]
    existing["tuya"]["devices"][0]["status_spec"] = synced["tuya"]["devices"][0]["status_spec"]
    edited_payload = {"tuya": {"region": "eu_central", "client_id": "client-id", "client_secret": "secret-value-123", "devices": [{
        "device_id": "device_123", "name": "Luzes da frente", "name_source": "local", "room": "Jardim", "floor": "Exterior",
        "dps_preset_id": "six_channel_hybrid",
        "channel_labels": {"switch_1": "Canteiro esquerdo", "switch_6": "Portão"},
        "capability_labels": {"switch_1": "Canteiro esquerdo", "relay_status": "Estado do relé"},
    }]}}
    updated = integrations.validate_config(edited_payload, existing=existing)
    public_device = integrations.public_config(updated)["tuya"]["devices"][0]
    assert public_device["name"] == "Luzes da frente"
    assert public_device["room"] == "Jardim" and public_device["floor"] == "Exterior"
    assert public_device["switch_channels"] == [f"switch_{index}" for index in range(1, 7)]
    assert public_device["channel_labels"]["switch_6"] == "Portão"
    assert public_device["capability_labels"]["relay_status"] == "Estado do relé"
    assert public_device["dps_preset_id"] == public_device["dps_knowledge"]["preset_id"]
    invalid_preset = {"tuya": {**edited_payload["tuya"], "devices": [{**edited_payload["tuya"]["devices"][0], "dps_preset_id": "invented"}]}}
    accepted_without_manual_preset = integrations.validate_config(invalid_preset, existing=existing)
    assert accepted_without_manual_preset["tuya"]["devices"][0].get("dps_preset_id") != "invented"
    invalid = {"tuya": {**edited_payload["tuya"], "devices": [{**edited_payload["tuya"]["devices"][0], "capability_labels": {"not_synced": "Inventado"}}]}}
    with pytest.raises(ValueError, match="invalid_tuya_capability_label"):
        integrations.validate_config(invalid, existing=existing)


@pytest.mark.parametrize("payload", [
    {"deye": {"host": "8.8.8.8", "port": 502, "unit_id": 1}},
    {"antminer": {"host": "gateway.example.com", "port": 4028}},
    {"tuya": {"region": "evil", "client_id": "id", "client_secret": "secret-value-123", "devices": []}},
    {"tuya": {"region": "eu_central", "client_id": "id", "client_secret": "secret-value-123", "devices": [{"device_id": "../bad", "name": "X"}]}},
])
def test_invalid_hardware_config_rejected(payload):
    with pytest.raises(ValueError):
        integrations.validate_config(payload, existing={})


def test_antminer_uses_only_allowlisted_read_commands(monkeypatch):
    calls = []
    frames = []

    class FakeSocket:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def settimeout(self, _timeout): pass
        def sendall(self, payload):
            frames.append(payload)
            calls.append(json.loads(payload)["command"])
        def recv(self, _size): return b'{"STATUS":[{"STATUS":"S"}],"id":1}\0'

    monkeypatch.setattr(integrations.socket, "create_connection", lambda *_args, **_kwargs: FakeSocket())
    response = integrations.read_antminer("192.168.8.20")
    assert calls == ["summary", "stats", "devs", "tunerstatus"]
    assert response["control_commands_sent"] is False
    assert response["commands"] == ["summary", "stats", "devs"]
    assert response["optional_commands"] == ["tunerstatus"]
    assert response["configured_model"] == "S19K Pro"
    assert response["model_identity_verified"] is False
    assert all(frame.endswith(b"\n") for frame in frames)


def test_antminer_control_uses_authenticated_braiins_public_api(monkeypatch):
    calls = []

    def request(host, port, path, **kwargs):
        calls.append((host, port, path, kwargs))
        if path == "/api/v1/auth/login":
            assert kwargs["payload"] == {"username": "root", "password": "miner-secret"}
            return {"token": "session-token"}
        assert kwargs["token"] == "session-token"
        if path == "/api/v1/performance/power-target":
            assert kwargs["method"] == "PUT" and kwargs["payload"] == {"watt": 2400}
            return {"watt": 2400}
        return {"ok": True}

    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    config = {"host": "192.168.8.69", "rest_port": 80, "username": "root", "password": "miner-secret"}
    result = integrations.control_antminer(config, "set_power_target", 2400)
    assert result == {"action": "set_power_target", "requested_watt": 2400, "applied_watt": 2400,
                      "connection_state": "control_applied", "control_command_sent": True}
    assert len(calls) == 2
    assert all(call[0:2] == ("192.168.8.69", 80) for call in calls)


def test_antminer_control_probe_reapplies_current_target_without_changing_mining_state(monkeypatch):
    calls = []

    def request(host, port, path, **kwargs):
        calls.append((path, kwargs))
        if path == "/api/v1/auth/login":
            return {"token": "session-token"}
        assert kwargs["token"] == "session-token"
        if path == "/api/v1/performance/tuner-state":
            return {"mode_state": {"powertargetmodestate": {"current_target": {"watt": 2500}}}}
        assert path == "/api/v1/performance/power-target"
        assert kwargs["method"] == "PUT" and kwargs["payload"] == {"watt": 2500}
        return {"watt": 2500}

    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.test_antminer_control({"host": "192.168.8.69", "password": "secret"})
    assert result == {"action": "test_control", "previous_target_watt": 2500, "applied_watt": 2500,
                      "connection_state": "control_verified", "control_command_sent": True,
                      "mining_state_changed": False}
    assert [path for path, _ in calls] == ["/api/v1/auth/login", "/api/v1/performance/tuner-state",
                                          "/api/v1/performance/power-target"]


def test_antminer_control_probe_sends_no_write_without_a_current_positive_target(monkeypatch):
    calls = []

    def request(_host, _port, path, **_kwargs):
        calls.append(path)
        if path == "/api/v1/auth/login": return {"token": "session-token"}
        return {"mode_state": {"powertargetmodestate": {"current_target": {"watt": 0}}}}

    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    with pytest.raises(RuntimeError, match="antminer_control_probe_target_unavailable"):
        integrations.test_antminer_control({"host": "192.168.8.69", "password": "secret"})
    assert calls == ["/api/v1/auth/login", "/api/v1/performance/tuner-state"]


def test_antminer_control_probe_accepts_documented_power_targets_above_2900_watts(monkeypatch):
    calls = []

    def request(_host, _port, path, **kwargs):
        calls.append((path, kwargs))
        if path == "/api/v1/auth/login": return {"token": "session-token"}
        if path == "/api/v1/performance/tuner-state":
            return {"mode_state": {"powertargetmodestate": {"current_target": {"watt": 3730}}}}
        assert kwargs["method"] == "PUT" and kwargs["payload"] == {"watt": 3730}
        return {"watt": 3730}

    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.test_antminer_control({"host": "192.168.8.69", "password": "secret"})
    assert result["connection_state"] == "control_verified"
    assert result["previous_target_watt"] == result["applied_watt"] == 3730


def test_antminer_control_probe_accepts_snake_case_tuner_state_and_string_watts(monkeypatch):
    calls = []

    def request(_host, _port, path, **kwargs):
        calls.append((path, kwargs))
        if path == "/api/v1/auth/login": return {"token": "session-token"}
        if path == "/api/v1/performance/tuner-state":
            return {"mode_state": {"power_target_mode_state": {"current_target": {"watt": "2500"}}}}
        assert kwargs["method"] == "PUT" and kwargs["payload"] == {"watt": 2500}
        return {"watt": "2500"}

    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.test_antminer_control({"host": "192.168.8.69", "password": "secret"})
    assert result["connection_state"] == "control_verified"
    assert result["previous_target_watt"] == result["applied_watt"] == 2500
    assert result["mining_state_changed"] is False
    assert len(calls) == 3


@pytest.mark.parametrize("action,path", [("pause", "/api/v1/actions/pause"),
                                           ("stop", "/api/v1/actions/stop"),
                                           ("start", "/api/v1/actions/start")])
def test_antminer_start_stop_pause_use_only_fixed_actions(monkeypatch, action, path):
    calls = []

    def request(host, port, route, **kwargs):
        calls.append((route, kwargs))
        return {"token": "session-token"} if route.endswith("/auth/login") else False

    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.control_antminer({"host": "192.168.8.69", "username": "root", "password": "secret"}, action)
    assert result["connection_state"] == "control_applied"
    assert result["control_command_sent"] is True
    assert result["already_in_requested_state"] is False
    assert calls[-1][0] == path
    assert calls[-1][1]["method"] == "PUT"


def test_braiins_rest_accepts_boolean_action_response(monkeypatch):
    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, _size): return b"false"

    class FakeOpener:
        def open(self, _request, timeout):
            assert timeout == 8.0
            return FakeResponse()

    monkeypatch.setattr(integrations.urllib.request, "build_opener", lambda *_args: FakeOpener())
    result = integrations._bos_rest_request("192.168.8.69", 80, "/api/v1/actions/start", method="PUT",
                                             token="session-token")
    assert result is False


def test_antminer_control_rejects_missing_credentials_and_out_of_range_power(monkeypatch):
    with pytest.raises(RuntimeError, match="antminer_control_credentials_required"):
        integrations.control_antminer({"host": "192.168.8.69"}, "start")
    config = {"host": "192.168.8.69", "username": "root", "password": "secret"}
    monkeypatch.setattr(integrations, "_bos_rest_request", lambda *_args, **_kwargs: {"token": "x"})
    with pytest.raises(ValueError, match="power_target_out_of_range"):
        integrations.control_antminer(config, "set_power_target", 0)
    with pytest.raises(ValueError, match="unsupported_antminer_control_action"):
        integrations.control_antminer(config, "reboot")


def test_antminer_password_only_config_defaults_braiins_username_to_root():
    configured = integrations.validate_config({"antminer": {
        "host": "192.168.8.69", "port": 4028, "rest_port": 80, "password": "secret"
    }}, existing={})
    assert configured["antminer"]["username"] == "root"
    assert integrations.public_config(configured)["antminer_control_configured"] is True


def test_antminer_control_authenticates_with_fixed_root_and_password_only(monkeypatch):
    calls = []

    def request(host, port, path, **kwargs):
        calls.append((host, port, path, kwargs))
        if path == "/api/v1/auth/login":
            return {"token": "session-token"}
        return True

    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.control_antminer({"host": "192.168.8.69", "password": "secret"}, "start")
    assert calls[0][3]["payload"] == {"username": "root", "password": "secret"}
    assert result["control_command_sent"] is True


def test_antminer_power_target_read_uses_tuner_state_instead_of_unsupported_get(monkeypatch):
    calls = []

    def request(_host, _port, path, **kwargs):
        calls.append((path, kwargs))
        if path.endswith("/auth/login"):
            return {"token": "temporary-token"}
        return {"mode_state": {"powertargetmodestate": {"current_target": {"watt": 2500}}}}

    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.antminer_management({"host": "192.168.8.69", "password": "secret"}, "power_target")
    assert result["state"] == "read"
    assert calls[-1][0] == "/api/v1/performance/tuner-state"
    assert calls[-1][1]["method"] == "GET"
    assert result["data"]["mode_state"]["powertargetmodestate"]["current_target"]["watt"] == 2500


def test_antminer_management_reads_documented_sections_and_redacts_pool_secrets(monkeypatch):
    calls = []
    def request(host, port, path, **kwargs):
        calls.append((host, port, path, kwargs))
        if path.endswith("/auth/login"):
            return {"token": "temporary-token"}
        return [{"uid": "pool-a", "pools": [{"url": "stratum+tcp://example:3333",
                "user": "worker", "password": "private"}]}]
    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.antminer_management({"host": "192.168.8.69", "password": "secret"}, "pools")
    assert result["state"] == "read"
    assert result["data"][0]["pools"][0]["password"] == "[guardado no minerador]"
    assert calls[-1][2] == "/api/v1/pools/"
    assert calls[-1][3]["method"] == "GET"


def test_antminer_management_reads_default_advanced_settings_and_deletes_pool_without_body(monkeypatch):
    calls = []
    def request(_host, _port, path, **kwargs):
        calls.append((path, kwargs))
        if path.endswith("/auth/login"):
            return {"token": "temporary-token"}
        return {"state": "ok"}
    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    integrations.antminer_management({"host": "192.168.8.69", "password": "secret"}, "advanced_settings")
    assert calls[-1][1]["query"] == {"include_default": "true"}
    integrations.antminer_management({"host": "192.168.8.69", "password": "secret"},
                                      "delete_pool_group", resource_id="pool-group-1")
    assert calls[-1][0] == "/api/v1/pools/pool-group-1"
    assert calls[-1][1]["method"] == "DELETE"
    assert calls[-1][1]["payload"] is None


def test_antminer_api_explorer_only_allows_paths_and_methods_from_device_openapi(monkeypatch):
    calls = []
    specification = {"paths": {"/api/v1/actions/start": {"put": {}},
                                "/api/v1/pools/{pool_id}": {"get": {}, "put": {"requestBody": {
                                    "required": True, "content": {"application/json": {}}}}}}}
    def request(_host, _port, path, **kwargs):
        calls.append((path, kwargs))
        if path.endswith("/auth/login"):
            return {"token": "temporary-token"}
        if path == "/api/v1/docs/openapi.json":
            return specification
        return {"password": "should-be-redacted"}
    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.antminer_management({"host": "192.168.8.69", "password": "secret"}, "api_call",
                                               payload={"method": "PUT", "path": "/api/v1/pools/group-1",
                                                        "body": {"enabled": True}, "query": {}})
    assert result["state"] == "command_accepted"
    assert result["data"]["password"] == "[guardado no minerador]"
    assert calls[-1][0] == "/api/v1/pools/group-1"
    assert calls[-1][1]["method"] == "PUT"
    with pytest.raises(ValueError, match="antminer_api_operation_not_documented"):
        integrations.antminer_management({"host": "192.168.8.69", "password": "secret"}, "api_call",
                                          payload={"method": "GET", "path": "/api/v1/shell"})


def test_antminer_management_writes_only_catalogued_operations_and_reports_acceptance(monkeypatch):
    calls = []
    def request(host, port, path, **kwargs):
        calls.append((path, kwargs))
        if path.endswith("/auth/login"):
            return {"token": "temporary-token"}
        return {"mode": "manual", "password": "should-not-leak"}
    monkeypatch.setattr(integrations, "_bos_rest_request", request)
    result = integrations.antminer_management({"host": "192.168.8.69", "password": "secret"},
                                               "cooling_mode", payload={"manual": {"fan_speed": 70}})
    assert result["state"] == "command_accepted"
    assert result["command_sent"] is True
    assert result["data"]["password"] == "[guardado no minerador]"
    assert calls[-1][0] == "/api/v1/cooling/mode"
    assert calls[-1][1]["method"] == "PUT"
    with pytest.raises(ValueError, match="antminer_management_operation_unsupported"):
        integrations.antminer_management({"host": "192.168.8.69", "password": "secret"}, "shell")


def test_antminer_management_rejects_invalid_payloads_before_contact(monkeypatch):
    monkeypatch.setattr(integrations, "_bos_rest_request", lambda *_args, **_kwargs: pytest.fail("must not contact miner"))
    with pytest.raises(ValueError, match="power_target_out_of_range"):
        integrations.antminer_management({"host": "192.168.8.69", "password": "secret"},
                                          "set_power_target", payload={"watt": 50000})
    with pytest.raises(ValueError, match="antminer_management_payload_invalid"):
        integrations.antminer_management({"host": "192.168.8.69", "password": "secret"},
                                          "pools_batch", payload={"not": "a list"})


def test_deye_sg05lp3_reads_full_candidate_telemetry_without_fc43(monkeypatch):
    monkeypatch.setattr(integrations, "probe_tcp", lambda host, port, timeout: {"state": "tcp_reachable", "host": host, "port": port})
    monkeypatch.setattr(integrations.deye_modbus, "read_device_identification",
                        lambda *_args, **_kwargs: pytest.fail("FC43 must be skipped for DYDA_WiBLE"))
    reads = []
    blocks = {
        0: (5,), 24: (2,), 108: (40, 50), 115: (20,), 500: (2,),
        512: (2,),
        514: (12, 7, 256, 1, 512, 2, 33, 9, 1000, 3, 20, 0, 50, 1200, 4, 82, 0, 0, 0, 0, 3456, 5),
        586: (1250, 5378, 100, 77, 65250, 65006, 676, 5200, 300, 156, 1210),
        598: tuple([0] * 28),
        627: (2287, 2298, 2299, 630, 60, 10, 1458, 169, 33, 1660, 1660, 5000,
              0, 1458, 169, 33, 1660, 2290, 2299, 2294, 0, 0, 0, 1458, 169, 33, 1660, 1660, 5000),
        672: (1869, 173, 0, 0, 3935, 47, 2412, 50),
    }
    reject_candidate = False
    def read_registers(host, **kwargs):
        assert host == "192.168.8.10"
        reads.append((kwargs["start_address"], kwargs["count"], kwargs["port"], kwargs["unit_id"]))
        if reject_candidate and kwargs["start_address"] == 512:
            raise integrations.deye_modbus.ModbusExceptionResponse(3, 2)
        block = blocks[kwargs["start_address"]]
        assert len(block) == kwargs["count"]
        return type("Probe", (), {"raw_registers": block})()
    monkeypatch.setattr(integrations.deye_modbus, "read_holding_registers", read_registers)
    result = integrations.read_deye({"host": "192.168.8.10", "port": 502, "unit_id": 1, "model": "SUN-15K-SG05LP3-EU-SM2"})
    assert reads == [(0, 1, 502, 1), (108, 2, 502, 1), (500, 1, 502, 1),
                     (514, 22, 502, 1), (24, 1, 502, 1), (512, 1, 502, 1),
                     (586, 11, 502, 1),
                     (115, 1, 502, 1),
                     (598, 28, 502, 1), (627, 29, 502, 1), (672, 8, 502, 1)]
    assert result["metrics_decoded"] is True
    assert result["connection_state"] == "mapped_registers_response"
    assert result["device_type_code"] == 5
    assert result["status_code"] == 2
    metrics = {metric["field"]: metric for metric in result["metrics"]}
    assert (metrics["pv1_voltage"]["register"], metrics["pv1_voltage"]["value"], metrics["pv1_voltage"]["unit"]) == (40677, 393.5, "V")
    assert (metrics["pv1_current"]["register"], metrics["pv1_current"]["value"]) == (40678, 4.7)
    assert (metrics["pv1_input_power"]["value"], metrics["pv2_input_power"]["value"], metrics["pv_total_power"]["value"]) == (1869, 173, 2042)
    assert (metrics["battery_voltage"]["value"], metrics["battery_soc"]["value"]) == (53.78, 100)
    assert (metrics["battery_2_voltage"]["value"], metrics["battery_2_soc"]["value"]) == (52.0, 77)
    assert (metrics["battery_2_current"]["value"], metrics["battery_2_power"]["value"]) == (3.0, 156)
    # Register 590 is already total inverter battery power. Battery 2's own
    # register is telemetry for its tab and must not be added a second time.
    assert (metrics["battery_total_power"]["value"], metrics["battery_total_current"]["value"]) == (-286, -2.3)
    assert (metrics["battery_total_charge_power"]["value"], metrics["battery_total_discharge_power"]["value"]) == (286, 0)
    assert metrics["battery_cutoff_soc_percent"]["value"] == 20
    assert metrics["battery_input_count"]["value"] == 2
    assert (metrics["battery_pack_count_candidate"]["register"],
            metrics["battery_pack_count_candidate"]["value"]) == (40513, 2)
    assert result["battery_banks_detected"] == [
        {"channel": 1, "online": True, "detection_source": "DEYE_MODBUS_BATTERY_INPUT_VOLTAGE", "voltage_v": 53.78},
        {"channel": 2, "online": True, "detection_source": "DEYE_MODBUS_BATTERY_INPUT_VOLTAGE", "voltage_v": 52.0},
    ]
    assert (metrics["battery_output_power"]["value"], metrics["battery_output_current"]["value"]) == (-286, -5.3)
    assert metrics["battery_charge_current"]["value"] == 5.3
    assert metrics["battery_discharge_current"]["value"] == 0
    assert metrics["battery_charge_power"]["value"] == 286
    assert metrics["battery_discharge_power"]["value"] == 0
    assert metrics["battery_daily_charge_energy"]["value"] == 1.2
    assert metrics["battery_daily_discharge_energy"]["value"] == 0.7
    assert metrics["battery_total_charge_energy"]["value"] == 6579.2
    assert metrics["battery_total_charge_energy"]["registers"] == [40517, 40518]
    assert metrics["battery_total_discharge_energy"]["value"] == 13158.4
    assert metrics["battery_max_charge_current"]["value"] == 40
    assert metrics["battery_max_discharge_current"]["value"] == 50
    assert metrics["pv_daily_energy"]["value"] == 8.2
    assert metrics["pv_total_energy"]["value"] == 33113.6
    assert metrics["pv_total_energy"]["registers"] == [40535, 40536]
    assert metrics["load_daily_energy"]["value"] == 5.0
    assert metrics["load_total_energy"]["value"] == 26334.4
    assert (metrics["inverter_power_total"]["value"], metrics["load_total_power"]["value"]) == (1660, 1660)
    assert metrics["grid_power_factor"]["register"] == 40622
    assert len(result["metrics"]) == 96
    checks = {item["field"]: item for item in result["quality_checks"]}
    assert checks["device_type"]["state"] == "protocol_value_mismatch"
    assert checks["battery_pack_count_candidate"]["state"] == "candidate_value_unverified"
    assert checks["pv1_power_vs_voltage_current"]["state"] == "consistent"
    assert checks["pv2_power_vs_voltage_current"]["state"] == "inconsistent"
    assert checks["grid_voltage_and_frequency"]["state"] == "all_zero_check_meter_or_logger_mapping"
    assert result["register_map"]["status"] == "COMMUNITY_MAP_LIVE_BLOCKS_CONFIRMED_NOT_MANUFACTURER_FIRMWARE_VALIDATED"
    assert result["trust"] == "LIVE_UNVERIFIED"
    assert result["control_commands_sent"] is False

    # Unsupported candidate must not break the validated telemetry windows.
    reject_candidate = True
    reads.clear()
    fallback = integrations.read_deye({"host": "192.168.8.10", "port": 502, "unit_id": 1,
                                       "model": "SUN-15K-SG05LP3-EU-SM2"})
    fallback_metrics = {metric["field"]: metric for metric in fallback["metrics"]}
    fallback_checks = {item["field"]: item for item in fallback["quality_checks"]}
    assert fallback["metrics_decoded"] is True
    assert "battery_pack_count_candidate" not in fallback_metrics
    assert fallback_checks["battery_pack_count_candidate"]["state"] == "candidate_read_failed"


def test_successful_deye_snapshot_is_persisted_for_pwa_energy_pages():
    import sqlite3
    from solarminer_gateway import app as gateway

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    energy = gateway.energy_registry
    energy.ensure_schema(conn)
    result = gateway._persist_deye_telemetry(conn, {
        "host": "192.168.8.10", "unit_id": 1, "model": "SUN-15K-SG05LP3-EU-SM2",
        "connection_state": "mapped_registers_response",
        "register_map": {"source": "https://example.test/map", "sha256": "abc", "protocol_reference": "protocol"},
        "metrics": [
            {"field": "pv_total_power", "value": 2048, "unit": "W", "category": "inversores",
             "register": 40673, "raw_value": 2048, "label": "Potência FV total", "derived": True},
            {"field": "battery_soc", "value": 100, "unit": "%", "category": "baterias",
             "register": 40589, "raw_value": 100, "label": "Carga da bateria"},
            {"field": "battery_total_charge_energy", "value": 6579.2, "unit": "kWh", "category": "baterias",
             "register": 40517, "registers": [40517, 40518], "raw_value": 65792,
             "label": "Energia acumulada de carga"},
        ],
    })
    assert result == 3
    equipment = energy.list_equipment(conn)
    assert {item["category"] for item in equipment} == {"inversores", "baterias"}
    inverter = next(item for item in equipment if item["category"] == "inversores")
    battery = next(item for item in equipment if item["category"] == "baterias")
    assert inverter["readings"][0]["field"] == "pv_total_power"
    assert inverter["readings"][0]["trust"] == "LIVE_UNVERIFIED"
    assert inverter["readings"][0]["evidence"]["register"] == 40673
    assert battery["readings"][0]["field"] == "battery_soc"
    cumulative = next(reading for reading in battery["readings"] if reading["field"] == "battery_total_charge_energy")
    assert cumulative["evidence"]["registers"] == [40517, 40518]
    conn.close()


def test_deye_detected_battery_inputs_are_persisted_as_distinct_energy_banks():
    import sqlite3
    from solarminer_gateway import app as gateway

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    gateway.energy_registry.ensure_schema(conn)
    snapshot = {
        "host": "192.168.8.10", "unit_id": 1, "model": "SUN-15K-SG05LP3-EU-SM2",
        "connection_state": "mapped_registers_response",
        "register_map": {"source": "https://example.test/map", "protocol_reference": "protocol"},
        "battery_banks_detected": [
            {"channel": 1, "online": True, "voltage_v": 53.78},
            {"channel": 2, "online": True, "voltage_v": 52.0},
        ],
        "metrics": [
            {"field": "pv_total_power", "value": 2048, "unit": "W", "category": "inversores"},
            {"field": "battery_1_soc", "value": 92, "unit": "%", "category": "baterias", "register": 40589},
            {"field": "battery_1_current", "value": -5.3, "unit": "A", "category": "baterias", "register": 40592},
            {"field": "battery_2_soc", "value": 81, "unit": "%", "category": "baterias", "register": 40590},
            {"field": "battery_2_current", "value": 3.0, "unit": "A", "category": "baterias", "register": 40595},
        ],
    }
    gateway._persist_deye_telemetry(conn, snapshot)

    equipment = gateway.energy_registry.list_equipment(conn, "baterias")
    banks = {item["id"]: item for item in equipment
             if isinstance(item.get("config", {}).get("deye_battery_channel"), int)}
    assert len(equipment) == 3  # the aggregate inverter telemetry record plus two detected banks
    assert len(banks) == 2
    assert {item["config"]["deye_battery_channel"] for item in banks.values()} == {1, 2}
    bank1 = next(item for item in banks.values() if item["config"]["deye_battery_channel"] == 1)
    bank2 = next(item for item in banks.values() if item["config"]["deye_battery_channel"] == 2)
    assert {reading["field"] for reading in bank1["readings"]} == {"battery_1_soc", "battery_1_current"}
    assert {reading["field"] for reading in bank2["readings"]} == {"battery_2_soc", "battery_2_current"}
    assert all(reading["trust"] == "LIVE_UNVERIFIED" for item in banks.values() for reading in item["readings"])
    conn.close()


def test_deye_energy_identity_uses_inventoried_mac_across_ip_changes():
    import json
    import sqlite3
    from solarminer_gateway import app as gateway

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    gateway.energy_registry.ensure_schema(conn)
    conn.execute("""CREATE TABLE gateway_device_inventory(
        device_key TEXT PRIMARY KEY, source_provider TEXT NOT NULL DEFAULT '',
        device_type TEXT NOT NULL DEFAULT 'unknown', mac TEXT NOT NULL DEFAULT '',
        last_ip TEXT NOT NULL DEFAULT '')""")
    conn.execute("INSERT INTO gateway_device_inventory(device_key,source_provider,device_type,mac,last_ip) VALUES(?,?,?,?,?)",
                 ("mac:AA:BB:CC:DD:EE:10", "deye", "inverter", "AA:BB:CC:DD:EE:10", "192.168.8.10"))

    def snapshot(host, watts):
        return {"host": host, "unit_id": 1, "model": "SUN-Deye",
                "connection_state": "mapped_registers_response", "metrics": [
                    {"field": "pv_total_power", "value": watts, "unit": "W", "category": "inversores"}]}

    gateway._persist_deye_telemetry(conn, snapshot("192.168.8.10", 1000))
    first = conn.execute("SELECT id,config_json FROM energy_equipment WHERE category='inversores'").fetchone()
    assert json.loads(first["config_json"])["identity_mac"] == "AA:BB:CC:DD:EE:10"

    conn.execute("UPDATE gateway_device_inventory SET last_ip='192.168.8.37' WHERE mac='AA:BB:CC:DD:EE:10'")
    gateway._persist_deye_telemetry(conn, snapshot("192.168.8.37", 1200))
    equipment = conn.execute("SELECT id FROM energy_equipment WHERE category='inversores'").fetchall()
    assert [row["id"] for row in equipment] == [first["id"]]
    readings = conn.execute("SELECT value_json FROM energy_readings WHERE equipment_id=? AND field='pv_total_power' ORDER BY observed_at",
                            (first["id"],)).fetchall()
    assert [json.loads(row["value_json"]) for row in readings] == [1000, 1200]
    conn.close()


def test_deye_mac_identity_migrates_only_matching_legacy_ip_history():
    import json
    import sqlite3
    from solarminer_gateway import app as gateway

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    gateway.energy_registry.ensure_schema(conn)
    conn.execute("""CREATE TABLE gateway_device_inventory(
        device_key TEXT PRIMARY KEY, source_provider TEXT NOT NULL DEFAULT '',
        device_type TEXT NOT NULL DEFAULT 'unknown', mac TEXT NOT NULL DEFAULT '',
        last_ip TEXT NOT NULL DEFAULT '')""")
    conn.execute("INSERT INTO gateway_device_inventory(device_key,source_provider,device_type,mac,last_ip) VALUES(?,?,?,?,?)",
                 ("mac:AA:BB:CC:DD:EE:11", "deye", "inverter", "AA:BB:CC:DD:EE:11", "192.168.8.37"))
    gateway.energy_registry.upsert_equipment(conn, {
        "category": "inversores", "name": "Inversor Deye antigo", "manufacturer": "Deye",
        "model": "SUN-15K", "protocol": "Modbus TCP FC03", "connection_state": "UNKNOWN",
        "config": {"unit_id": 1, "trust": "LIVE_UNVERIFIED"},
    }, equipment_id="deye-inverter-old-ip-key")
    gateway.energy_registry.add_reading(conn, "deye-inverter-old-ip-key", {
        "field": "pv_total_power", "value": 900, "unit": "W",
        "observed_at": "2026-11-03T12:00:00+00:00", "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP",
        "trust": "LIVE_UNVERIFIED",
    })
    gateway._persist_deye_telemetry(conn, {
        "host": "192.168.8.37", "unit_id": 1, "model": "SUN-15K",
        "connection_state": "mapped_registers_response", "metrics": [
            {"field": "pv_total_power", "value": 1200, "unit": "W", "category": "inversores"}],
    })

    legacy = conn.execute("SELECT protocol,config_json FROM energy_equipment WHERE id='deye-inverter-old-ip-key'").fetchone()
    assert legacy["protocol"] == "Modbus TCP FC03 (histórico associado)"
    assert conn.execute("SELECT status FROM energy_equipment WHERE id='deye-inverter-old-ip-key'").fetchone()[0] == "ARCHIVED"
    assert json.loads(legacy["config_json"])["historical_identity_merged_into"].startswith("deye-inverter-")
    canonical_id = json.loads(legacy["config_json"])["historical_identity_merged_into"]
    assert [item["id"] for item in gateway.energy_registry.list_equipment(conn, "inversores")] == [canonical_id]
    values = conn.execute("SELECT value_json FROM energy_readings WHERE equipment_id=? AND field='pv_total_power' ORDER BY observed_at",
                          (canonical_id,)).fetchall()
    assert [json.loads(row["value_json"]) for row in values] == [900, 1200]
    conn.close()


def test_deye_falls_back_to_read_only_fc03_when_identification_is_unsupported(monkeypatch):
    monkeypatch.setattr(integrations, "probe_tcp", lambda host, port, timeout: {"state": "tcp_reachable", "host": host, "port": port})
    def identify(*_args, **_kwargs):
        raise integrations.deye_modbus.ModbusExceptionResponse(0x2B, 1)
    class RegisterProbe:
        function_code = 3
        register_count = 1
        raw_registers = (12345,)
    monkeypatch.setattr(integrations.deye_modbus, "read_device_identification", identify)
    def read_registers(host, **kwargs):
        assert host == "192.168.8.10"
        assert kwargs["start_address"] == 0 and kwargs["count"] == 1
        return RegisterProbe()
    monkeypatch.setattr(integrations.deye_modbus, "read_holding_registers", read_registers)
    result = integrations.read_deye({"host": "192.168.8.10", "port": 502, "unit_id": 1, "model": "other"})
    assert result["connection_state"] == "modbus_register_probe_response"
    assert result["probe_method"] == "FC03 fallback after FC43 exception"
    assert result["metrics_decoded"] is False
    assert result["modbus_identity"]["value_discarded"] is True
    assert result["control_commands_sent"] is False


def test_deye_falls_back_to_fc03_when_fc43_silently_times_out(monkeypatch):
    monkeypatch.setattr(integrations, "probe_tcp", lambda host, port, timeout: {"state": "tcp_reachable", "host": host, "port": port})
    monkeypatch.setattr(integrations.deye_modbus, "read_device_identification",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(integrations.deye_modbus.ModbusTimeout("timeout")))
    monkeypatch.setattr(integrations.deye_modbus, "read_holding_registers", lambda *_args, **_kwargs: type(
        "Probe", (), {"function_code": 3, "register_count": 1, "raw_registers": (999,)}
    )())
    result = integrations.read_deye({"host": "192.168.8.10", "port": 502, "unit_id": 1, "model": "other"})
    assert result["connection_state"] == "modbus_register_probe_response"
    assert result["probe_method"] == "FC03 fallback after FC43 timeout"
    assert result["modbus_identity"]["fc43_result"] == "timeout"
    assert "raw_registers" not in json.dumps(result)


def test_deye_timeout_explains_web_credentials_do_not_authenticate_modbus(monkeypatch):
    monkeypatch.setattr(integrations, "probe_tcp", lambda host, port, timeout: {"state": "tcp_reachable", "host": host, "port": port})
    monkeypatch.setattr(integrations.deye_modbus, "read_device_identification",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(integrations.deye_modbus.ModbusTimeout("timeout")))
    monkeypatch.setattr(integrations.deye_modbus, "read_holding_registers",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(integrations.deye_modbus.ModbusTimeout("timeout")))
    result = integrations.read_deye({"host": "192.168.8.10", "port": 502, "unit_id": 1})
    assert result["connection_state"] == "modbus_timeout"
    assert result["web_ui_credentials_apply_to_modbus"] is False
    assert "Unit ID" in result["diagnostic_detail"]


def test_empty_hardware_configuration_is_reported_as_unconfigured():
    result = integrations.collect({})
    assert result["configuration"] == {"deye": "not_configured", "antminer": "not_configured", "tuya": "not_configured", "shelly": "not_configured"}
    assert result["deye"] is None and result["antminer"] is None
    assert result["errors"] == []


def test_retired_huawei_search_credentials_are_erased_from_saved_config(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLARMINER_DATA_DIR", str(tmp_path))
    integrations.save_config({
        "huawei_router": {"host": "192.168.8.1", "username": "admin", "password": "retired-secret"},
        "tuya": {"devices": []},
    })
    assert integrations.remove_legacy_huawei_config() is True
    saved = integrations.load_config()
    assert "huawei_router" not in saved
    assert saved["tuya"] == {"devices": []}
    assert integrations.remove_legacy_huawei_config() is False


def test_tuya_request_uses_fixed_https_region_and_does_not_log_or_return_secret(monkeypatch):
    captured = {}

    def fake_request(url, headers, timeout=8.0):
        captured.update(url=url, headers=headers, timeout=timeout)
        return {"success": True, "result": {"access_token": "temporary-token"}}

    monkeypatch.setattr(integrations, "_json_request", fake_request)
    config = {"region": "eu_central", "client_id": "client-id", "client_secret": "secret-value-123"}
    result = integrations._tuya_request(config, "/v1.0/token?grant_type=1")
    assert result["success"] is True
    assert captured["url"] == "https://openapi.tuyaeu.com/v1.0/token?grant_type=1"
    assert captured["headers"]["sign_method"] == "HMAC-SHA256"
    assert captured["headers"]["client_id"] == "client-id"
    assert "secret-value-123" not in json.dumps(captured)


def test_tuya_api_error_code_is_preserved_but_message_and_credentials_are_not(monkeypatch):
    class FakeResponse:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _limit): return json.dumps({
            "success": False, "code": 1004, "msg": "sign invalid secret-value-123"
        }).encode()
    class FakeOpener:
        def open(self, *_args, **_kwargs): return FakeResponse()
    monkeypatch.setattr(integrations.urllib.request, "build_opener", lambda *_args: FakeOpener())
    with pytest.raises(RuntimeError, match="tuya_api_rejected_request:1004") as exc:
        integrations._json_request("https://openapi.tuyaeu.com/v1.0/token?grant_type=1", {})
    assert "secret-value-123" not in str(exc.value)


def test_tuya_inventory_pagination_sorts_query_parameters_for_signature(monkeypatch):
    inventory_paths = []
    device_rows = [{"id": f"device_{index:02d}"} for index in range(44)]

    def request(config, path, token=None, *, method="GET", payload=None):
        if path == "/v1.0/token?grant_type=1":
            return {"result": {"access_token": "temporary-token"}}
        if path.startswith("/v2.0/cloud/thing/device?"):
            inventory_paths.append(path)
            page_start = (len(inventory_paths) - 1) * 20
            return {"result": device_rows[page_start:page_start + 20]}
        if path.startswith("/v2.0/cloud/thing/"):
            return {"result": {}}
        return {"result": []}

    monkeypatch.setattr(integrations, "_tuya_request", request)
    result = integrations.synchronize_tuya_devices({
        "region": "eu_central", "client_id": "client", "client_secret": "secret", "uid": "uid",
        "devices": [],
    })

    assert result["pages"] == 3
    assert len(result["devices"]) == 44
    assert inventory_paths[0] == "/v2.0/cloud/thing/device?page_size=20"
    assert inventory_paths[1] == "/v2.0/cloud/thing/device?last_id=device_19&page_size=20"
    assert inventory_paths[2] == "/v2.0/cloud/thing/device?last_id=device_39&page_size=20"


def test_tuya_subdevice_discovery_imports_parent_and_node_without_child_secrets(monkeypatch):
    calls = []
    def request(config, path, token=None, *, method="GET", payload=None):
        calls.append((path, token))
        if path == "/v1.0/token?grant_type=1":
            return {"result": {"access_token": "cloud-token"}}
        if path.endswith("/specification"):
            return {"result": {"functions": [{"code": "battery", "type": "Integer", "dp_id": 2}],
                                "status": [{"code": "motion", "type": "Boolean", "dp_id": 1}]}}
        return {"result": [{"id": "child-1", "name": "Motion sensor", "online": True,
                             "product_id": "pid-motion", "category": "zd" , "node_id": "00112233"},
                            {"id": "child-no-cid", "name": "Incomplete", "online": True,
                             "product_id": "pid-other"}]}
    monkeypatch.setattr(integrations, "_tuya_request", request)
    config = {"client_id": "client", "client_secret": "secret", "region": "eu_central", "devices": [
        {"device_id": "hub-1", "name": "MOES panel", "local_key": "hub-secret-key",
         "local_ip": "192.168.1.5", "local_protocol": "3.4"},
        {"device_id": "child-1", "name": "My sensor", "name_source": "local", "room": "Hall",
         "local_key": "stale-child-key", "local_ip": "192.168.1.99", "local_dps_map": {"motion": "1"}},
    ]}
    result = integrations.discover_tuya_subdevices(config, "hub-1")
    child = result["devices"][0]
    assert calls == [("/v1.0/token?grant_type=1", None),
                     ("/v1.0/iot-03/devices/hub-1/sub-devices", "cloud-token"),
                     ("/v1.0/iot-03/devices/child-1/specification", "cloud-token")]
    assert result["device_count"] == 1
    assert result["node_ids_missing"] == 1
    assert child["name"] == "My sensor"
    assert child["room"] == "Hall"
    assert child["transport"] == "tuya_gateway"
    assert child["parent_device_id"] == "hub-1"
    assert child["node_id"] == "00112233"
    assert child["functions"] == [{"code": "battery", "type": "Integer", "dp_id": 2}]
    assert child["status_spec"] == [{"code": "motion", "type": "Boolean", "dp_id": 1}]
    assert result["cloud_subdevice_count"] == 2
    assert result["schema_failures"] == 0
    assert child["local_dps_map"] == {"motion": "1"}
    assert "local_key" not in child and "local_ip" not in child
    assert "hub-secret-key" not in json.dumps(result)


def test_tuya_child_reads_through_parent_using_configured_protocol_and_cid(monkeypatch):
    created = []
    class FakeDevice:
        def __init__(self, device_id, address=None, local_key=None, *, version=None,
                     connection_timeout=None, persist=False, parent=None, cid=None):
            self.id, self.parent, self.cid = device_id, parent, cid
            self.version = parent.version if parent else version
            self.persist = persist
            self.socket = None
            created.append(self)
        def set_socketTimeout(self, _timeout): pass
        def set_retry(self, _retry): pass
        def status(self):
            if self.parent:
                assert self.parent.persist is True
                assert self.cid == "node-7"
                return {"dps": {"1": True}}
            return {"dps": {}}
        def close(self): self.socket = None
    monkeypatch.setattr(integrations, "tinytuya", type("Tiny", (), {"Device": FakeDevice}))
    monkeypatch.setattr(integrations, "_TUYA_GATEWAY_SESSIONS", {})
    parent = {"device_id": "hub", "name": "Hub", "is_gateway": True, "local_key": "parent-secret-key",
              "local_ip": "192.168.1.10", "local_protocol": "3.4"}
    child = {"device_id": "zigbee-7", "name": "Door sensor", "transport": "tuya_gateway",
             "parent_device_id": "hub", "node_id": "node-7", "functions": [
                 {"code": "contact", "type": "Boolean", "dp_id": 1}], "status_spec": []}
    readings = integrations.read_tuya({"devices": [parent, child]}, background_poll=True)
    by_id = {item["device_id"]: item for item in readings}
    assert by_id["hub"]["connection_state"] == "local_responded_no_properties"
    assert by_id["zigbee-7"]["connection_state"] == "local_responded"
    assert by_id["zigbee-7"]["status"] == [{"code": "contact", "dps_id": 1, "value": True}]
    assert by_id["zigbee-7"]["parent_device_id"] == "hub"
    assert len([item for item in created if item.id == "hub"]) == 1
    assert len([item for item in created if item.id == "zigbee-7"]) == 1


def test_tuya_gateway_child_requires_parent_and_node_id(monkeypatch):
    child = {"device_id": "child", "transport": "tuya_gateway", "parent_device_id": "missing",
             "node_id": "node-1"}
    monkeypatch.setattr(integrations, "tinytuya", type("Tiny", (), {"Device": object}))
    with pytest.raises(RuntimeError, match="tuya_gateway_parent_unavailable"):
        integrations._tuya_lan_client(child, [child])


def test_tuya_gateway_topology_and_private_parent_key_survive_owner_edits():
    existing = {"tuya": {"region": "eu_central", "client_id": "client-id",
                          "client_secret": "secret-value-123", "devices": [
        {"device_id": "hub", "name": "Painel", "is_gateway": True,
         "local_key": "private-parent-key", "local_ip": "192.168.1.10", "local_protocol": "3.4"},
        {"device_id": "child", "name": "Sensor", "transport": "tuya_gateway",
         "parent_device_id": "hub", "node_id": "node-9", "product_id": "child-product",
         "functions": [{"code": "switch", "type": "Boolean", "dp_id": 1}]},
    ]}}
    updated = integrations.validate_config({"tuya": {"devices": [
        {"device_id": "hub", "name": "Painel"},
        {"device_id": "child", "name": "Sensor corredor", "name_source": "local",
         "local_dps_map": {"switch": "3"}},
    ]}}, existing=existing)
    hub, child = updated["tuya"]["devices"]
    assert hub["is_gateway"] is True
    assert hub["local_key"] == "private-parent-key"
    assert child["transport"] == "tuya_gateway"
    assert child["parent_device_id"] == "hub" and child["node_id"] == "node-9"
    assert child["local_dps_map"] == {"switch": "3"}
    public = integrations.public_config(updated)["tuya"]["devices"]
    assert "local_key" not in public[0] and "local_key" not in public[1]
    assert public[1]["parent_device_id"] == "hub" and public[1]["node_id"] == "node-9"


def test_tuya_gateway_children_are_routed_to_their_own_node_and_isolate_failures(monkeypatch):
    class FakeDevice:
        def __init__(self, device_id, address=None, local_key=None, *, version=None,
                     connection_timeout=None, persist=False, parent=None, cid=None):
            self.id, self.parent, self.cid = device_id, parent, cid
            self.version = parent.version if parent else version
            self.persist = persist
            self.socket = None
        def set_socketTimeout(self, _timeout): pass
        def set_retry(self, _retry): pass
        def status(self):
            if self.parent is None:
                return {"dps": {}}
            if self.cid == "sleeping-node":
                raise OSError("child timed out")
            return {"dps": {"1": self.cid}}
        def close(self): self.socket = None
    monkeypatch.setattr(integrations, "tinytuya", type("Tiny", (), {"Device": FakeDevice}))
    monkeypatch.setattr(integrations, "_TUYA_GATEWAY_SESSIONS", {})
    parent = {"device_id": "hub", "is_gateway": True, "local_key": "parent-secret-key",
              "local_ip": "192.168.1.10", "local_protocol": "3.4"}
    children = [{"device_id": "child-a", "transport": "tuya_gateway", "parent_device_id": "hub",
                 "node_id": "node-a", "functions": [{"code": "probe", "type": "String", "dp_id": 1}]},
                {"device_id": "child-b", "transport": "tuya_gateway", "parent_device_id": "hub",
                 "node_id": "sleeping-node", "functions": [{"code": "probe", "type": "String", "dp_id": 1}]}]
    results = {row["device_id"]: row for row in integrations.read_tuya(
        {"devices": [parent, *children]}, background_poll=True)}
    assert results["hub"]["connection_state"] == "local_responded_no_properties"
    assert results["child-a"]["status"] == [{"code": "probe", "dps_id": 1, "value": "node-a"}]
    assert results["child-a"]["connection_state"] == "local_responded"
    assert results["child-b"]["connection_state"] == "failed"
    assert results["child-b"]["parent_device_id"] == "hub"


def test_tuya_gateway_child_without_parent_key_is_unavailable(monkeypatch):
    monkeypatch.setattr(integrations, "tinytuya", type("Tiny", (), {"Device": object}))
    monkeypatch.setattr(integrations, "_TUYA_GATEWAY_SESSIONS", {})
    parent = {"device_id": "hub", "is_gateway": True, "local_ip": "192.168.1.10"}
    child = {"device_id": "child", "transport": "tuya_gateway", "parent_device_id": "hub",
             "node_id": "node-1"}
    reading = integrations.read_tuya({"devices": [parent, child]})[1]
    assert reading["connection_state"] == "failed"
    assert reading["reason"] == "tuya_local_key_missing"


def test_tuya_gateway_child_control_uses_parent_session_and_waits_for_independent_readback(monkeypatch):
    commands = []
    class FakeDevice:
        def __init__(self, device_id, address=None, local_key=None, *, version=None,
                     connection_timeout=None, persist=False, parent=None, cid=None):
            self.id, self.parent, self.cid = device_id, parent, cid
            self.version = parent.version if parent else version
            self.persist = persist
            self.socket = None
        def set_socketTimeout(self, _timeout): pass
        def set_retry(self, _retry): pass
        def set_status(self, state, *, switch):
            commands.append((self.id, self.cid, self.version, state, switch))
            return {"Error": "no immediate child ack"}
        def close(self): self.socket = None
    monkeypatch.setattr(integrations, "tinytuya", type("Tiny", (), {"Device": FakeDevice}))
    monkeypatch.setattr(integrations, "_TUYA_GATEWAY_SESSIONS", {})
    parent = {"device_id": "hub", "is_gateway": True, "local_key": "parent-secret-key",
              "local_ip": "192.168.1.10", "local_protocol": "3.4"}
    child = {"device_id": "child", "transport": "tuya_gateway", "parent_device_id": "hub",
             "node_id": "node-1", "switch_code": "switch", "functions": [
                 {"code": "switch", "type": "Boolean", "dp_id": 4}]}
    result = integrations.control_tuya_switch({"devices": [parent, child]}, "child", True)
    assert commands == [("child", "node-1", 3.4, True, 4)]
    assert result["command_sent"] is True
    assert result["state_confirmed"] is False
    assert result["connection_state"] == "command_sent_awaiting_independent_scan"


def test_tuya_cloud_specification_is_fetched_once_per_product_id(monkeypatch):
    product_id = "shared-pid"
    specification_paths = []
    existing_mapping = {"dps_id": 30, "code": "owner_verified", "function_code": "owner_verified",
                        "semantic_code": "unknown", "data_type": "raw", "write_supported": False}

    def request(config, path, token=None, *, method="GET", payload=None):
        if path == "/v1.0/token?grant_type=1":
            return {"result": {"access_token": "temporary-token"}}
        if path.startswith("/v2.0/cloud/thing/device?"):
            return {"result": [{"id": "device-a", "productId": product_id},
                                {"id": "device-b", "productId": product_id}]}
        if path.startswith("/v2.0/cloud/thing/"):
            return {"result": {"product_id": product_id}}
        if path.endswith("/specification"):
            specification_paths.append(path)
            return {"result": {"functions": [{"code": "switch", "name": "Switch",
                                                  "type": "Boolean", "dp_id": 1,
                                                  "values": {"range": [True, False]}}],
                                "status": [{"code": "cur_voltage", "name": "Voltage",
                                            "type": "Integer", "dp_id": 20,
                                            "values": {"unit": "V", "scale": 1}}]}}
        return {"result": []}

    monkeypatch.setattr(integrations, "_tuya_request", request)
    result = integrations.synchronize_tuya_devices({
        "region": "eu_central", "client_id": "client", "client_secret": "secret", "uid": "uid",
        "devices": [], "product_schemas": {product_id: {"dps_profile": {"dps": [existing_mapping]}}},
    })

    assert len(specification_paths) == 1
    assert [device["product_id"] for device in result["devices"]] == [product_id, product_id]
    assert all(device["functions"][0]["dp_id"] == 1 for device in result["devices"])
    assert result["product_schemas"][product_id]["status_spec"][0]["values"] == {"unit": "V", "scale": 1}
    rows = result["product_schemas"][product_id]["dps_profile"]["dps"]
    assert any(row["dps_id"] == 30 and row["function_code"] == "owner_verified" for row in rows)


def test_lan_dps_discovery_adds_unmapped_ids_without_overwriting_pid_mapping():
    product_id = "shared-pid"
    confirmed = {"dps_id": 20, "function_code": "cur_voltage", "code": "cur_voltage",
                 "source_kind": "status", "semantic_code": "voltage", "unit": "V", "scale": 0.1,
                 "data_type": "value", "write_supported": False}
    config = {
        "devices": [{"device_id": "device-a", "product_id": product_id,
                      "functions": [{"code": "switch", "type": "Boolean", "dp_id": 1}],
                      "status_spec": [{"code": "switch", "type": "Boolean", "dp_id": 1},
                                      {"code": "cur_voltage", "type": "Integer", "dp_id": 20}]}],
        "product_schemas": {product_id: {"functions": [{"code": "switch", "type": "Boolean", "dp_id": 1}],
                                         "status_spec": [{"code": "switch", "type": "Boolean", "dp_id": 1},
                                                         {"code": "cur_voltage", "type": "Integer", "dp_id": 20}],
                                         "dps_profile": {"dps": [confirmed]}}},
    }
    readings = [{"device_id": "device-a", "connection_state": "local_responded", "observed_at": 1234,
                 "status": [{"dps_id": 1, "code": "switch", "value": True},
                            {"dps_id": 20, "code": "cur_voltage", "value": 2329},
                            {"dps_id": 30, "code": "dps_30", "value": 7.5}]}]

    assert integrations.merge_tuya_lan_dps_discoveries(config, readings) is True
    rows = config["product_schemas"][product_id]["dps_profile"]["dps"]
    by_id = {row["dps_id"]: row for row in rows}
    assert by_id[20] == confirmed
    assert by_id[1]["source_kind"] == "function"
    assert by_id[1]["function_code"] == "switch"
    assert by_id[1]["data_type"] == "bool"
    assert by_id[1]["read_supported"] is True
    assert by_id[1]["write_supported"] is True
    assert by_id[30]["source_kind"] == "unknown"
    assert by_id[30]["code"] == ""
    assert by_id[30]["data_type"] == "value"
    assert "value" not in by_id[30]
    assert integrations.merge_tuya_lan_dps_discoveries(config, readings) is False


def test_tuya_reports_devices_individually_when_one_status_request_fails(monkeypatch):
    monkeypatch.setattr(integrations, "_tuya_request", lambda *args, **kwargs: pytest.fail("Tuya status read used Cloud"))
    def local_status(device):
        if device["device_id"] == "bad-device":
            raise RuntimeError("tuya_lan_unavailable")
        return {"device_id": device["device_id"], "name": device["name"], "status": [{"code": "switch", "value": True}],
                "connection_state": "local_responded", "source": "TUYA_LAN"}
    monkeypatch.setattr(integrations, "_tuya_local_status", local_status)
    result = integrations.read_tuya({
        "devices": [{"device_id": "good-device", "name": "Good"},
                    {"device_id": "bad-device", "name": "Bad"}],
    })
    assert [item["connection_state"] for item in result] == ["local_responded", "failed"]
    assert result[0]["status"] == [{"code": "switch", "value": True}]
    assert result[1]["reason"] == "tuya_lan_unavailable"
    assert all(item["source"] == "TUYA_LAN" for item in result)


def test_tuya_local_read_uses_only_the_configured_protocol(monkeypatch):
    attempted = []
    class LocalDevice:
        def __init__(self, protocol): self.protocol = protocol
        def status(self):
            attempted.append(self.protocol)
            if self.protocol != "3.4":
                raise RuntimeError("protocol_mismatch")
            return {"dps": {"1": True}}
    monkeypatch.setattr(integrations, "_tuya_lan_client",
                        lambda device: LocalDevice(device["local_protocol"]))
    device = {"device_id": "relay-1", "name": "Relay", "local_key": "local-key-123",
              "local_ip": "192.168.8.44", "local_protocol": "3.3"}
    with pytest.raises(RuntimeError, match="tuya_protocol_probe_failed:3.3"):
        integrations._tuya_local_status(device)
    assert attempted == ["3.3"]
    assert device["local_protocol"] == "3.3"


def test_tuya_local_protocol_uses_the_saved_protocol(monkeypatch):
    attempted = []
    class LocalDevice:
        def __init__(self, protocol): self.protocol = protocol
        def status(self):
            attempted.append(self.protocol)
            return {"dps": {"1": False}}
    monkeypatch.setattr(integrations, "_tuya_lan_client",
                        lambda device: LocalDevice(device["local_protocol"]))
    device = {"device_id": "relay-known-protocol", "local_key": "local-key-123",
              "local_ip": "192.168.8.44", "local_protocol": "3.5"}
    result = integrations._tuya_local_status(device)
    assert attempted == ["3.5"]
    assert result["local_protocol"] == "3.5"
    assert result["status"] == [{"code": "dps_1", "dps_id": 1, "value": False}]


def test_tuya_local_protocol_failure_reports_single_attempt_without_cloud(monkeypatch):
    attempted = []
    class LocalDevice:
        def __init__(self, protocol): self.protocol = protocol
        def status(self):
            attempted.append(self.protocol)
            raise TimeoutError("offline")
    monkeypatch.setattr(integrations, "_tuya_lan_client",
                        lambda device: LocalDevice(device["local_protocol"]))
    monkeypatch.setattr(integrations, "_tuya_request", lambda *args, **kwargs: pytest.fail("Tuya fallback used Cloud"))
    with pytest.raises(RuntimeError, match="tuya_protocol_probe_failed:3.3"):
        integrations._tuya_local_status({"device_id": "relay-1", "local_key": "local-key-123",
                                         "local_ip": "192.168.8.44", "local_protocol": "3.3"})
    assert attempted == ["3.3"]


def test_tuya_background_poll_does_not_scan_network_after_a_failed_read(monkeypatch):
    device = {"device_id": "relay-1", "name": "Relay", "local_key": "local-key-123",
              "local_ip": "192.168.8.80", "local_mac": "AA:BB:CC:DD:EE:FF", "local_protocol": "3.4"}
    monkeypatch.setattr(integrations, "_tuya_local_status",
                        lambda _item: (_ for _ in ()).throw(RuntimeError("tuya_protocol_probe_failed:3.4")))
    monkeypatch.setattr(integrations, "_tuya_scan_local_ips_by_mac",
                        lambda **_kwargs: pytest.fail("background polling must not rediscover the LAN"))
    monkeypatch.setattr(integrations, "_persist_tuya_protocols",
                        lambda *_args: pytest.fail("background polling must not rewrite device network config"))

    result = integrations.read_tuya({"devices": [device]}, background_poll=True)

    assert result[0]["connection_state"] == "failed"
    assert result[0]["reason"] == "tuya_protocol_probe_failed:3.4"
    assert device["local_ip"] == "192.168.8.80"


def test_tuya_successful_protocol_and_mac_resolved_ip_are_saved_without_exposing_key(tmp_path, monkeypatch):
    monkeypatch.setattr(integrations, "_data_dir", lambda: tmp_path)
    integrations.save_config({"tuya": {"devices": [{
        "device_id": "relay-1", "local_key": "private-local-key", "local_protocol": "3.3",
        "local_mac": "AA:BB:CC:DD:EE:FF",
    }]}})
    integrations._persist_tuya_protocols({"relay-1": "3.5"}, {"relay-1": "192.168.8.44"})
    stored = integrations.load_config()["tuya"]["devices"][0]
    assert stored["local_protocol"] == "3.5"
    assert stored["local_ip"] == "192.168.8.44"
    assert "private-local-key" not in json.dumps(integrations.public_config())


def test_tuya_mac_only_configuration_resolves_private_ip_from_lan_scan(monkeypatch):
    monkeypatch.setattr(integrations, "_TUYA_MAC_SCAN_CACHE", (0.0, {}))
    monkeypatch.setattr(integrations, "tinytuya", type("TinyTuyaFake", (), {
        "deviceScan": staticmethod(lambda **_kwargs: {
            "relay-1": {"mac": "AA:BB:CC:DD:EE:FF", "ip": "192.168.8.44"}
        })
    }))
    assert integrations._tuya_resolve_local_ip({"local_mac": "aa-bb-cc-dd-ee-ff"}) == "192.168.8.44"


def test_tuya_mac_scan_does_not_choose_between_duplicate_ips(monkeypatch):
    monkeypatch.setattr(integrations, "_TUYA_MAC_SCAN_CACHE", (0.0, {}))
    monkeypatch.setattr(integrations, "tinytuya", type("TinyTuyaFake", (), {
        "deviceScan": staticmethod(lambda **_kwargs: {
            "relay-a": {"mac": "AA:BB:CC:DD:EE:FF", "ip": "192.168.8.44"},
            "relay-b": {"mac": "aa-bb-cc-dd-ee-ff", "ip": "192.168.8.45"},
            "relay-c": {"mac": "11:22:33:44:55:66", "ip": "192.168.8.46"},
        })
    }))
    found = integrations._tuya_scan_local_ips_by_mac(refresh=True)
    assert found == {"112233445566": "192.168.8.46"}


def test_tuya_read_refreshes_stale_ip_by_exact_mac_and_persists_new_ip(monkeypatch):
    device = {"device_id": "relay-1", "name": "Breaker", "local_key": "local-key-123",
              "local_ip": "192.168.8.80", "local_mac": "AA:BB:CC:DD:EE:FF", "local_protocol": "3.3"}
    attempts = []

    def local_status(item):
        attempts.append(item["local_ip"])
        if item["local_ip"] == "192.168.8.80":
            raise RuntimeError("tuya_protocol_probe_failed:3.3,3.4,3.5")
        return {"device_id": item["device_id"], "name": item["name"], "status": [{"code": "power", "value": 120}],
                "connection_state": "local_responded", "local_protocol": "3.4", "local_ip": item["local_ip"]}

    saved = []
    monkeypatch.setattr(integrations, "_tuya_local_status", local_status)
    monkeypatch.setattr(integrations, "_tuya_scan_local_ips_by_mac",
                        lambda **_kwargs: {"AABBCCDDEEFF": "192.168.8.200"})
    monkeypatch.setattr(integrations, "_persist_tuya_protocols", lambda protocols, ips: saved.append((protocols, ips)))

    result = integrations.read_tuya({"devices": [device]})

    assert attempts == ["192.168.8.80", "192.168.8.200"]
    assert device["local_ip"] == "192.168.8.200"
    assert result[0]["connection_state"] == "local_responded"
    assert result[0]["ip_refreshed_by_mac"] is True
    assert saved == [({"relay-1": "3.4"}, {"relay-1": "192.168.8.200"})]


def test_tuya_read_delivers_each_completed_device_before_slowest_finishes(monkeypatch):
    slow_started = threading.Event()
    release_slow = threading.Event()
    delivered = []

    def local_status(device):
        if device["device_id"] == "slow":
            slow_started.set()
            assert release_slow.wait(2)
        else:
            assert slow_started.wait(2)
        return {"device_id": device["device_id"], "name": device["name"],
                "connection_state": "local_responded", "status": [{"code": "switch", "value": True}]}

    monkeypatch.setattr(integrations, "_tuya_local_status", local_status)

    def on_reading(reading):
        delivered.append(reading["device_id"])
        if reading["device_id"] == "fast":
            release_slow.set()

    devices = [{"device_id": "slow", "name": "Slow", "local_key": "12345678", "local_ip": "192.168.8.10"},
               {"device_id": "fast", "name": "Fast", "local_key": "12345678", "local_ip": "192.168.8.11"}]
    results = integrations.read_tuya({"devices": devices}, on_reading=on_reading)

    assert delivered == ["fast", "slow"]
    assert [item["device_id"] for item in results] == ["slow", "fast"]


def test_tuya_read_marks_offline_and_discards_ip_when_mac_is_not_found(monkeypatch):
    device = {"device_id": "relay-1", "name": "Breaker", "local_key": "local-key-123",
              "local_ip": "192.168.8.80", "local_mac": "AA:BB:CC:DD:EE:FF", "local_protocol": "3.3"}
    monkeypatch.setattr(integrations, "_tuya_local_status",
                        lambda _item: (_ for _ in ()).throw(RuntimeError("tuya_protocol_probe_failed:3.3,3.4,3.5")))
    monkeypatch.setattr(integrations, "_tuya_scan_local_ips_by_mac", lambda **_kwargs: {})
    saved = []
    monkeypatch.setattr(integrations, "_persist_tuya_protocols", lambda protocols, ips: saved.append((protocols, ips)))

    result = integrations.read_tuya({"devices": [device]})

    assert result[0]["connection_state"] == "failed"
    assert result[0]["reason"] == "tuya_local_ip_not_found_for_mac"
    assert result[0]["local_ip"] is None
    assert "local_ip" not in device
    assert saved == [({}, {"relay-1": None})]


def test_tuya_switch_control_posts_only_configured_switch_without_immediate_readback(monkeypatch):
    calls = []
    class LocalDevice:
        def set_socketTimeout(self, value): pass
        def set_retry(self, value): pass
        def status(self): pytest.fail("switch command must not read DPS")
        def set_status(self, on, switch=1):
            calls.append(("set_status", on, switch))
            return {"dps": {str(switch): on}}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda device: LocalDevice())
    monkeypatch.setattr(integrations, "_persist_tuya_protocols", lambda *args, **kwargs: None)
    monkeypatch.setattr(integrations, "_tuya_local_status", lambda device: pytest.fail("switch command must not trigger an immediate status read"))
    monkeypatch.setattr(integrations, "_tuya_request", lambda *args, **kwargs: pytest.fail("Tuya control used Cloud"))
    result = integrations.control_tuya_switch({
        "region": "eu_central",
        "devices": [{"device_id": "device_123", "name": "AQS 1", "switch_code": "switch_1",
                      "functions": [{"code": "switch_1", "type": "Boolean", "dp_id": 1}],
                      "local_key": "local-key-123", "local_ip": "192.168.8.44"}],
    }, "device_123", True)
    assert calls == [("set_status", True, 1)]
    assert result["state_confirmed"] is False
    assert result["observed_on"] is None
    assert result["connection_state"] == "command_accepted_awaiting_independent_scan"
    assert result["source"] == "TUYA_LAN"


def test_tuya_switch_without_immediate_ack_waits_for_periodic_readback(monkeypatch):
    class LocalDevice:
        def set_socketTimeout(self, value): pass
        def set_retry(self, value): pass
        def status(self): pytest.fail("switch command must not read DPS")
        def set_status(self, on, switch=1): return {"Error": "no_dps_ack"}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda device: LocalDevice())
    monkeypatch.setattr(integrations, "_persist_tuya_protocols", lambda *args, **kwargs: None)
    monkeypatch.setattr(integrations, "_tuya_local_status", lambda device: pytest.fail("no immediate status read"))
    device = {"device_id": "breaker-1", "switch_code": "switch_1",
              "functions": [{"code": "switch_1", "type": "Boolean", "dp_id": 1}],
              "local_key": "local-key-123", "local_ip": "192.168.8.44"}
    result = integrations.control_tuya_switch({"devices": [device]}, "breaker-1", True)
    assert result["control_command_sent"] is True
    assert result["command_acknowledged"] is False
    assert result["state_confirmed"] is False
    assert result["connection_state"] == "command_sent_awaiting_independent_scan"


def test_tuya_switch_command_uses_saved_protocol_without_reading_status(monkeypatch):
    commands = []
    class LocalDevice:
        def __init__(self, protocol): self.protocol = protocol
        def status(self): pytest.fail("switch command must not read DPS")
        def set_socketTimeout(self, _value): pass
        def set_retry(self, _value): pass
        def set_status(self, on, switch=1):
            commands.append((self.protocol, on, switch))
            return {"dps": {str(switch): on}}
    monkeypatch.setattr(integrations, "_tuya_lan_client",
                        lambda device: LocalDevice(device["local_protocol"]))
    monkeypatch.setattr(integrations, "_tuya_local_status",
                        lambda _device: pytest.fail("switch command must not trigger an immediate status read"))
    monkeypatch.setattr(integrations, "_persist_tuya_protocols", lambda *_args, **_kwargs: None)
    result = integrations.control_tuya_switch({"devices": [{
        "device_id": "relay-1", "name": "Relay", "switch_code": "switch_1",
        "functions": [{"code": "switch_1", "type": "Boolean", "dp_id": 1}],
        "local_key": "local-key-123", "local_ip": "192.168.8.44", "local_protocol": "3.4",
    }]}, "relay-1", True)
    assert commands == [("3.4", True, 1)]
    assert result["state_confirmed"] is False


def test_kg_six_channel_switch_all_uses_dps_13_when_schema_omits_master_function(monkeypatch):
    calls = []
    class LocalDevice:
        def set_socketTimeout(self, _value): pass
        def set_retry(self, _value): pass
        def status(self): pytest.fail("switch-all command must not read DPS")
        def set_status(self, on, switch=1):
            calls.append((on, switch))
            return {"dps": {str(switch): on}}
    functions = [{"code": f"switch_{index}", "type": "Boolean", "dp_id": index}
                 for index in range(1, 7)]
    device = {"device_id": "kg-six", "category": "kg", "functions": functions,
              "local_key": "local-key-123", "local_ip": "192.168.8.44", "local_protocol": "3.3"}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda _device: LocalDevice())
    result = integrations.control_tuya_switch({"devices": [device]}, "kg-six", True, "switch_all")
    assert calls == [(True, 13)]
    assert result["switch_code"] == "switch_all"
    assert result["command_accepted"] is True


def test_tuya_switch_all_inference_is_not_allowed_for_non_kg_devices(monkeypatch):
    calls = []
    device = {"device_id": "other-six", "category": "other",
              "functions": [{"code": f"switch_{index}", "type": "Boolean", "dp_id": index}
                            for index in range(1, 7)],
              "local_key": "local-key-123", "local_ip": "192.168.8.44"}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda _device: calls.append("client"))
    with pytest.raises(ValueError, match="tuya_switch_function_code_not_configured"):
        integrations.control_tuya_switch({"devices": [device]}, "other-six", True, "switch_all")
    assert calls == []


def test_tuya_switch_control_rejects_unconfigured_device_without_request(monkeypatch):
    calls = []
    monkeypatch.setattr(integrations, "_tuya_request", lambda *a, **k: calls.append((a, k)))
    with pytest.raises(ValueError, match="tuya_device_not_configured"):
        integrations.control_tuya_switch({"client_id": "client", "client_secret": "private-secret", "devices": []},
                                          "unlisted", True)
    assert calls == []


def test_tuya_level_control_sends_percent_without_reading_back(monkeypatch):
    calls = []
    class LocalDevice:
        def set_socketTimeout(self, value): pass
        def set_retry(self, value): pass
        def status(self): pytest.fail("level command must not read DPS")
        def set_value(self, dps, value):
            calls.append(("set_value", dps, value))
            return {"dps": {str(dps): value}}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda device: LocalDevice())
    monkeypatch.setattr(integrations, "_tuya_local_status", lambda device: pytest.fail("level command must not read DPS"))
    monkeypatch.setattr(integrations, "_tuya_request", lambda *args, **kwargs: pytest.fail("Tuya level control used Cloud"))
    result = integrations.control_tuya_level({
        "region": "eu_central",
        "devices": [{"device_id": "device_123", "name": "Estore", "level_code": "position", "level_min": 10, "level_max": 1010, "local_dps_map": {"position": "2"}, "local_key": "local-key-123", "local_ip": "192.168.8.44"}],
    }, "device_123", 50)
    assert calls == [("set_value", 2, 510)]
    assert result["command_accepted"] is True
    assert result["state_confirmed"] is False
    assert result["observed_value"] is None
    assert result["source"] == "TUYA_LAN"


def test_tuya_level_control_rejects_unconfigured_device_without_request(monkeypatch):
    calls = []
    monkeypatch.setattr(integrations, "_tuya_request", lambda *a, **k: calls.append((a, k)))
    with pytest.raises(ValueError, match="tuya_device_not_configured"):
        integrations.control_tuya_level({"client_id": "client", "client_secret": "secret", "devices": []}, "unlisted", 25)
    assert calls == []


def test_tuya_setting_control_writes_only_a_declared_countdown_value(monkeypatch):
    calls = []
    class LocalDevice:
        def set_socketTimeout(self, value): pass
        def set_retry(self, value): pass
        def status(self): pytest.fail("setting command must not read DPS")
        def set_value(self, dps, value):
            calls.append((dps, value))
            return {"dps": {str(dps): value}}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda device: LocalDevice())
    monkeypatch.setattr(integrations, "_tuya_local_status", lambda device: pytest.fail("setting command must not read DPS"))
    monkeypatch.setattr(integrations, "_tuya_request", lambda *args, **kwargs: pytest.fail("Tuya setting control used Cloud"))
    config = {"devices": [{"device_id": "breaker-1", "local_ip": "192.168.1.10", "local_key": "local-key-123",
                           "local_dps_map": {"countdown_1": "7"},
                           "functions": [{"code": "countdown_1", "name": "Countdown", "type": "Integer", "values": '{"min":0,"max":3600,"step":1}'}]}]}
    result = integrations.control_tuya_setting(config, "breaker-1", "countdown_1", 120)
    assert calls == [(7, 120)]
    assert result["state_confirmed"] is False
    assert result["observed_value"] is None
    assert result["source"] == "TUYA_LAN"


def test_tuya_setting_control_rejects_undeclared_or_out_of_range_values(monkeypatch):
    config = {"devices": [{"device_id": "breaker-1", "functions": [{"code": "countdown", "name": "Countdown", "type": "Integer", "values": '{"min":0,"max":60}'}]}]}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda device: pytest.fail("Invalid setting sent to device"))
    with pytest.raises(ValueError, match="tuya_setting_value_out_of_range"):
        integrations.control_tuya_setting(config, "breaker-1", "countdown", 61)
    with pytest.raises(ValueError, match="tuya_setting_not_declared"):
        integrations.control_tuya_setting(config, "breaker-1", "child_lock", True)


@pytest.mark.parametrize(("code", "type_name", "values", "value"), [
    ("switch_led", "Boolean", "{}", True),
    ("led_type", "Enum", '{"range":["relay","pos","none","on"]}', "pos"),
])
def test_tuya_led_settings_accept_only_declared_values_and_mapped_dps(monkeypatch, code, type_name, values, value):
    calls = []

    class LocalDevice:
        def set_value(self, dps, requested):
            calls.append((dps, requested))
            return {"dps": {str(dps): requested}}

    device = {"device_id": "dimmer", "local_ip": "192.168.1.20", "local_key": "local-key-123",
              "local_dps_map": {code: "12"},
              "functions": [{"code": code, "name": code, "type": type_name, "values": values}]}
    monkeypatch.setattr(integrations, "_tuya_lan_client", lambda item: LocalDevice())
    result = integrations.control_tuya_setting({"devices": [device]}, "dimmer", code, value)
    assert calls == [(12, value)]
    assert result["command_accepted"] is True


def test_tesla_config_keeps_credentials_private_and_validates_selected_vehicle_ids():
    tesla = integrations.validate_tesla_config({
        "region": "europe", "client_id": "tesla-client",
        "refresh_token": "refresh-token-value", "vehicle_ids": ["12345678901234567"],
    }, existing={})
    config = {"tesla": tesla}
    public = integrations.public_tesla_config(config)
    assert public["configured"] is True
    assert public["vehicle_ids"] == ["12345678901234567"]
    assert "refresh-token-value" not in json.dumps(public)
    assert integrations.public_config(config).get("tesla") is None
    assert public["purpose"] == "ev_charging_status_read_only"
    assert integrations.validate_tesla_config({
        "region": "europe", "client_id": "tesla-client",
        "refresh_token": "refresh-token-value", "vehicle_ids": ["12345678901234567"],
    }, config)["vehicle_ids"] == ["12345678901234567"]


def test_tesla_local_mac_can_be_saved_without_fleet_credentials_and_preserves_existing_fleet():
    local_only = integrations.validate_tesla_config({"local_mac": "4c:fc:aa:d5:86:68"}, existing={})
    assert local_only == {"region": "europe", "local_mac": "4C:FC:AA:D5:86:68"}
    public = integrations.public_tesla_config({"tesla": local_only})
    assert public["local_mac"] == "4C:FC:AA:D5:86:68"
    assert public["configured"] is False

    previous = {"tesla": {"region": "europe", "client_id": "client-id",
                           "refresh_token": "refresh-token-value", "vehicle_ids": ["12345678901234567"]}}
    updated = integrations.validate_tesla_config({"local_mac": "4C:FC:AA:D5:86:68"}, existing=previous)
    assert updated["refresh_token"] == "refresh-token-value"
    assert updated["vehicle_ids"] == ["12345678901234567"]


def test_tesla_local_mac_rejects_malformed_address():
    with pytest.raises(ValueError, match="invalid_tesla_local_mac"):
        integrations.validate_tesla_config({"local_mac": "not-a-mac"}, existing={})


@pytest.mark.parametrize("region,vehicle_ids", [("other", ["123"]), ("europe", []), ("europe", ["../other"]), ("europe", ["123", "456"])])
def test_tesla_config_rejects_invalid_region_or_vehicle_ids(region, vehicle_ids):
    with pytest.raises(ValueError):
        integrations.validate_tesla_config({
            "region": region, "client_id": "tesla-client",
            "refresh_token": "refresh-token-value", "vehicle_ids": vehicle_ids,
        }, existing={})


def test_tesla_read_refreshes_token_and_returns_only_selected_non_location_data(monkeypatch):
    calls = []

    def fake_http(url, *, token=None, form=None):
        calls.append((url, token, form))
        if form:
            return {"access_token": "short-lived", "refresh_token": "rotated-refresh"}
        if url.endswith("/api/1/vehicles"):
            return {"response": [
                {"id": 123, "id_s": "123", "vin": "VIN0001", "display_name": "Solar Tesla", "state": "online"},
                {"id": 456, "id_s": "456", "vin": "VIN0002", "display_name": "Other Tesla", "state": "online"},
            ]}
        return {"response": {
            "charge_state": {"battery_level": 80}, "climate_state": {"is_climate_on": False},
            "vehicle_state": {"odometer": 1234, "location": "must-not-return"},
            "vehicle_config": {"car_type": "model3"}, "drive_state": {"latitude": 1.0},
        }}

    monkeypatch.setattr(integrations, "_tesla_http", fake_http)
    persisted = []
    result, rotated = integrations.read_tesla({
        "region": "europe", "client_id": "client",
        "refresh_token": "old-refresh", "vehicle_ids": ["123"],
    }, persisted.append)
    assert rotated == "rotated-refresh"
    assert persisted == ["rotated-refresh"]
    assert len(result["vehicles"]) == 1
    assert result["vehicles"][0]["name"] == "Solar Tesla"
    assert "location" not in json.dumps(result)
    assert "latitude" not in json.dumps(result)
    assert "climate_state" not in json.dumps(result)
    assert "vehicle_state" not in json.dumps(result)
    assert "vehicle_config" not in json.dumps(result)
    assert "battery_range" not in json.dumps(result)
    assert result["control_commands_sent"] is False
    assert all(call[1] != "old-refresh" for call in calls)
    assert calls[-1][0].endswith("/api/1/vehicles/123/vehicle_data")


def test_tesla_ev_read_persists_rotated_token_without_overwriting_other_integrations(tmp_path, monkeypatch):
    monkeypatch.setattr(integrations, "_data_dir", lambda: tmp_path)
    integrations.save_config({
        "deye": {"host": "192.168.8.10", "port": 502, "unit_id": 1},
        "tesla": {"region": "europe", "client_id": "client", "refresh_token": "old-refresh-token", "vehicle_ids": ["123"]},
    })
    def fake_http(url, *, token=None, form=None):
        if form: return {"access_token": "access", "refresh_token": "new-refresh-token"}
        if url.endswith("/api/1/vehicles"):
            return {"response": [{"id": 123, "id_s": "123", "vin": "VIN1234", "display_name": "Tesla EV"}]}
        return {"response": {"charge_state": {"battery_level": 70, "charging_state": "Charging"}}}
    monkeypatch.setattr(integrations, "_tesla_http", fake_http)

    result = integrations.read_tesla_ev(integrations.load_config()["tesla"])
    stored = integrations.load_config()
    assert result["vehicles"][0]["charge_state"]["battery_level"] == 70
    assert stored["tesla"]["refresh_token"] == "new-refresh-token"
    assert stored["deye"]["host"] == "192.168.8.10"
