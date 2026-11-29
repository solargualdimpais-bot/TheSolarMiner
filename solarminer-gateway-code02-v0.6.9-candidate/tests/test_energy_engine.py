from __future__ import annotations

import sqlite3
import asyncio
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from solarminer_gateway import energy_engine, energy_registry


def database():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    energy_registry.ensure_schema(conn)
    conn.execute("CREATE TABLE system_state(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
    return conn


def insert_reading(conn, equipment_id, field, value, unit, observed_at):
    energy_registry.add_reading(conn, equipment_id, {
        "field": field, "value": value, "unit": unit, "observed_at": observed_at,
        "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP", "trust": "LIVE_UNVERIFIED",
    })


def test_solar_weather_returns_daily_forecast_and_sun_times_for_next_days(monkeypatch):
    payload = {
        "timezone": "Europe/Lisbon",
        "hourly": {"time": ["2026-11-28T12:00", "2026-11-28T13:00"],
                   "shortwave_radiation": [300, 400], "temperature_2m": [14, 15],
                   "apparent_temperature": [13, 14], "wind_speed_10m": [12, 15],
                   "weather_code": [2, 3]},
        "daily": {"time": ["2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01"],
                  "sunrise": ["2026-11-28T07:30", "2026-11-29T07:31", "2026-11-30T07:32", "2026-12-01T07:33"],
                  "sunset": ["2026-11-28T17:15", "2026-11-29T17:14", "2026-11-30T17:13", "2026-12-01T17:12"],
                  "weather_code": [2, 51, 3, 61],
                  "temperature_2m_min": [9, 8, 6, 5],
                  "temperature_2m_max": [16, 14, 13, 14]},
    }
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _limit): return json.dumps(payload).encode()

    requests = []
    monkeypatch.setattr(energy_engine.urllib.request, "urlopen",
                        lambda request, timeout: (requests.append((request, timeout)) or Response()))
    monkeypatch.setitem(energy_engine._WEATHER_CACHE, "key", None)
    monkeypatch.setitem(energy_engine._WEATHER_CACHE, "expires_at", 0.0)
    result = energy_engine._solar_weather(38.7, -9.1)

    query = parse_qs(urlparse(requests[0][0].full_url).query)
    assert requests[0][1] == 4
    assert query["forecast_days"] == ["4"]
    assert "weather_code" in query["daily"][0]
    assert "temperature_2m_min" in query["daily"][0]
    assert "temperature_2m_max" in query["daily"][0]
    assert result["timezone"] == "Europe/Lisbon"
    assert result["daily_forecast"][1] == {
        "date": "2026-11-29", "sunrise": "2026-11-29T07:31", "sunset": "2026-11-29T17:14",
        "weather_code": 51, "temperature_min_c": 8.0, "temperature_max_c": 14.0,
    }
    assert result["solar_days"]["2026-11-29"]["sunset"] == "2026-11-29T17:14"


def test_tuya_confirmed_energy_preset_scales_dps_but_preserves_raw_values_and_trust():
    conn = database()
    observed = datetime.now(timezone.utc).isoformat()
    status = [{"code": f"dps_{dp}", "dps_id": dp, "value": value}
              for dp, value in ((1, True), (9, 0), (17, 62), (18, 6081), (19, 14008), (20, 2302))]
    count = energy_engine.persist_tuya_telemetry(conn, [{"device_id": "meter-1", "name": "Bomba",
        "connection_state": "local_responded", "observed_at": observed, "status": status}],
        [{"device_id": "meter-1", "dps_preset_id": "energy_monitor_switch", "functions": [], "status_spec": []}])
    telemetry = energy_engine.read_tuya_telemetry(conn)["meter-1"]
    assert count == 3
    assert telemetry["metrics"]["current"]["value"] == 6.081
    assert telemetry["metrics"]["power"]["value"] == 1400.8
    assert telemetry["metrics"]["voltage"]["value"] == 230.2
    assert telemetry["metrics"]["current"]["trust"] == "LIVE_UNVERIFIED"
    assert {row["dps_id"] for row in telemetry["status"]} == {1, 9, 17, 18, 19, 20}
    assert next(row for row in telemetry["status"] if row["dps_id"] == 18)["value"] == 6081
    assert "energy" not in telemetry["metrics"]


def test_owner_product_dps_mapping_drives_future_live_measurements():
    conn = database()
    observed = datetime.now(timezone.utc).isoformat()
    status = [{"code": f"dps_{dp}", "dps_id": dp, "value": value}
              for dp, value in ((71, 2310), (72, 145), (73, 850))]
    devices = [{"device_id": "breaker-a", "product_id": "breaker-pid", "functions": [], "status_spec": []}]
    product_schemas = {"breaker-pid": {"custom_dps_overrides": {
        "71": {"label": "Tensão", "semantic_code": "voltage", "unit": "V", "scale": 10},
        "72": {"label": "Corrente", "semantic_code": "current", "unit": "A", "scale": 100},
        "73": {"label": "Potência", "semantic_code": "power", "unit": "W", "scale": 10},
    }}}
    count = energy_engine.persist_tuya_telemetry(conn, [{"device_id": "breaker-a", "name": "Disjuntor",
        "connection_state": "local_responded", "observed_at": observed, "status": status}], devices, product_schemas)
    telemetry = energy_engine.read_tuya_telemetry(conn)["breaker-a"]
    assert count == 3
    assert telemetry["metrics"]["voltage"]["value"] == 231.0
    assert telemetry["metrics"]["current"]["value"] == 1.45
    assert telemetry["metrics"]["power"]["value"] == 85.0


def test_tuya_poll_keeps_last_sample_fresh_for_five_seconds_and_discards_late_old_response():
    conn = database()
    now = datetime.now(timezone.utc)
    device = {"device_id": "breaker-poll", "functions": [], "status_spec": []}
    newer = [{"code": "switch", "dps_id": 1, "value": True}]
    older = [{"code": "switch", "dps_id": 1, "value": False}]
    energy_engine.persist_tuya_telemetry(conn, [{"device_id": "breaker-poll", "name": "Termoacumulador",
        "connection_state": "local_responded", "observed_at": now.isoformat(), "status": newer}], [device])
    energy_engine.persist_tuya_telemetry(conn, [{"device_id": "breaker-poll", "name": "Termoacumulador",
        "connection_state": "local_responded", "observed_at": (now-timedelta(seconds=1)).isoformat(),
        "status": older}], [device])
    recent = energy_engine.read_tuya_telemetry(conn, max_age_seconds=5)["breaker-poll"]
    assert recent["fresh"] is True
    assert recent["status"] == newer
    conn.close()


def test_tuya_failed_attempt_keeps_last_good_dps_and_success_latency_but_marks_not_live():
    conn = database()
    now = datetime.now(timezone.utc)
    status = [{"code": "switch", "dps_id": 1, "value": True}]
    energy_engine.persist_tuya_telemetry(conn, [{"device_id": "tuya-latency", "name": "Luz",
        "connection_state": "local_responded", "observed_at": now.isoformat(), "latency_ms": 45.4,
        "status": status}], [{"device_id": "tuya-latency", "functions": [], "status_spec": []}])
    energy_engine.persist_tuya_telemetry(conn, [{"device_id": "tuya-latency", "name": "Luz",
        "connection_state": "failed", "observed_at": (now + timedelta(seconds=1)).isoformat(),
        "latency_ms": 1000.0, "reason": "lan_response_timeout"}],
        [{"device_id": "tuya-latency", "functions": [], "status_spec": []}])

    telemetry = energy_engine.read_tuya_telemetry(conn)["tuya-latency"]
    assert telemetry["status"] == status
    assert telemetry["last_latency_ms"] == 45.4
    assert telemetry["last_attempt_latency_ms"] == 1000.0
    assert telemetry["reason"] == "lan_response_timeout"
    assert telemetry["fresh"] is False
    conn.close()


def test_owner_product_dps_19_power_mapping_survives_as_live_card_metric():
    conn = database()
    observed = datetime.now(timezone.utc).isoformat()
    devices = [{"device_id": "water-heater", "product_id": "breaker-pid",
                "functions": [], "status_spec": []}]
    product_schemas = {"breaker-pid": {"custom_dps_overrides": {"19": {
        "label": "Potência instantânea", "semantic_code": "power", "unit": "W",
        "data_type": "number", "scale": 10}}}}
    status = [{"code": "dps_19", "dps_id": 19, "value": 1465}]
    energy_engine.persist_tuya_telemetry(conn, [{"device_id": "water-heater", "name": "Termoacumulador",
        "connection_state": "local_responded", "observed_at": observed, "status": status}],
        devices, product_schemas)
    telemetry = energy_engine.read_tuya_telemetry(conn)["water-heater"]
    assert telemetry["metrics"]["power"]["value"] == 146.5
    assert telemetry["metrics"]["power"]["unit"] == "W"


def test_solar_day_forecast_reports_missing_pv_capacity_as_a_setup_action():
    conn = database()
    result = energy_engine._solar_day_forecast(
        conn, {"id": "deye-inverter-test"}, {}, {"state": "available", "timezone": "UTC"},
        None, 0.85, {}, as_of=datetime.now(timezone.utc))
    assert result["state"] == "UNAVAILABLE"
    assert "potência nominal FV" in result["reason"]


def test_solar_day_forecast_distinguishes_missing_weather_from_missing_capacity():
    conn = database()
    result = energy_engine._solar_day_forecast(
        conn, {"id": "deye-inverter-test"}, {}, None, 12.0, 0.85, {},
        as_of=datetime.now(timezone.utc))
    assert result["state"] == "UNAVAILABLE"
    assert "Previsão meteorológica indisponível" in result["reason"]


def test_solar_day_forecast_records_comparison_snapshots_and_respects_cache():
    conn = database()
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    hourly = [{"observed_at": (now+timedelta(hours=hour)).isoformat(), "shortwave_radiation_w_m2": 500}
              for hour in range(0, 24-now.hour)]
    readings = {"pv_daily_energy": {"value": 2.0, "observed_at": now.isoformat()}}

    result = energy_engine._solar_day_forecast(
        conn, {"id": "deye-inverter-test"}, readings,
        {"state": "available", "timezone": "UTC", "hourly": hourly},
        9.0, 0.85, {}, as_of=now)

    assert result["state"] == "ESTIMATED"
    assert result["actual_today_kwh"] == 2.0
    rows = conn.execute("SELECT local_date,estimated_total_kwh,actual_today_kwh FROM energy_solar_day_forecasts").fetchall()
    assert len(rows) == 1
    assert rows[0][1] == result["estimated_total_kwh"]
    assert rows[0][2] == 2.0

    cached = energy_engine._solar_day_forecast(
        conn, {"id": "deye-inverter-test"}, readings,
        {"state": "available", "timezone": "UTC", "hourly": hourly},
        9.0, 0.85, {}, as_of=now+timedelta(minutes=2))
    assert cached == result
    assert conn.execute("SELECT COUNT(*) FROM energy_solar_day_forecasts").fetchone()[0] == 1


def test_solar_horizon_forecast_is_captured_at_sunset_and_persists_until_next_sunset(monkeypatch):
    conn = database()
    sunset = datetime.fromisoformat("2026-05-01T20:00:00+00:00")
    weather = {"state": "available",
               "solar_days": {"2026-05-01": {"sunset": "2026-05-01T20:00"}}}
    config = {"site_latitude": 38.7, "site_longitude": -9.1, "pv_capacity_kw": 9.0}
    energy_engine.save_config(conn, config)
    monkeypatch.setattr(energy_engine, "_solar_weather", lambda *_args: weather)
    points = [{"observed_at": (sunset.astimezone(timezone.utc) + timedelta(hours=hour)).isoformat(), "value": 1.0}
              for hour in range(72)]

    before_sunset = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, points, "LOW_INDICATIVE", as_of=sunset - timedelta(minutes=1), config=config)
    assert before_sunset["state"] == "ESTIMATED"
    assert before_sunset["capture_reason"] == "missing_snapshot_recovery"
    assert before_sunset["forecast_start_at"] == sunset.isoformat(timespec="minutes")
    assert energy_engine.solar_horizon_snapshot_due(conn, as_of=sunset + timedelta(minutes=5)) is True

    captured = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, points, "MEDIUM_INDICATIVE", as_of=sunset + timedelta(minutes=5), config=config)
    assert captured["state"] == "ESTIMATED"
    assert captured["capture_reason"] == "sunset_capture"
    assert captured["next_24h_kwh"] == 24.0
    assert captured["next_48h_kwh"] == 48.0
    assert captured["confidence"] == "MEDIUM_INDICATIVE"

    later_same_day = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, [{"observed_at": points[0]["observed_at"], "value": 0}], "LOW_INDICATIVE",
        as_of=sunset + timedelta(hours=3), config=config)
    assert later_same_day == captured
    assert conn.execute(f"SELECT COUNT(*) FROM {energy_engine.SOLAR_HORIZON_FORECAST_TABLE}").fetchone()[0] == 1

    next_sunset = sunset + timedelta(days=1)
    next_weather = {**weather, "solar_days": {"2026-05-02": {"sunset": "2026-05-02T20:00"}}}
    refreshed = energy_engine._solar_horizon_forecast_snapshot(
        conn, next_weather, points, "LOW_INDICATIVE", as_of=next_sunset + timedelta(minutes=5), config=config)
    assert refreshed["local_date"] == "2026-05-02"
    assert refreshed["next_24h_kwh"] == 24.0
    assert conn.execute(f"SELECT COUNT(*) FROM {energy_engine.SOLAR_HORIZON_FORECAST_TABLE}").fetchone()[0] == 2


def test_solar_horizon_forecast_persists_conservative_partial_horizon(monkeypatch):
    conn = database()
    sunset = datetime.fromisoformat("2026-05-01T20:00:00+00:00")
    weather = {"state": "available",
               "solar_days": {"2026-05-01": {"sunset": "2026-05-01T20:00"}}}
    energy_engine.save_config(conn, {"site_latitude": 38.7, "site_longitude": -9.1, "pv_capacity_kw": 9.0})
    monkeypatch.setattr(energy_engine, "_solar_weather", lambda *_args: weather)
    points = [{"observed_at": (sunset.astimezone(timezone.utc) + timedelta(hours=hour)).isoformat(), "value": 1.0}
              for hour in range(30)]
    result = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, points, "LOW_INDICATIVE", as_of=sunset + timedelta(minutes=5),
        config={"site_latitude": 38.7, "site_longitude": -9.1, "pv_capacity_kw": 9.0})
    assert result["state"] == "ESTIMATED"
    assert result["next_24h_kwh"] == 24.0
    assert result["next_48h_kwh"] == 30.0
    assert result["confidence"] == "LOW_PARTIAL"
    assert result["coverage_24h_percent"] == 100
    assert result["coverage_48h_percent"] == 62
    assert "uncovered intervals contribute zero" in result["method"]
    assert energy_engine.solar_horizon_snapshot_due(conn, as_of=sunset + timedelta(minutes=5)) is False
    assert conn.execute(f"SELECT COUNT(*) FROM {energy_engine.SOLAR_HORIZON_FORECAST_TABLE}").fetchone()[0] == 1


def test_solar_horizon_forecast_recovers_after_sunset_from_current_weather(monkeypatch):
    conn = database()
    sunset = datetime.fromisoformat("2026-05-01T20:00:00+00:00")
    now = sunset + timedelta(hours=3)
    weather = {"state": "available", "solar_days": {"2026-05-01": {"sunset": "2026-05-01T20:00"}}}
    monkeypatch.setattr(energy_engine, "_solar_weather", lambda *_args: weather)
    points = [{"observed_at": (now + timedelta(hours=hour)).isoformat(), "value": 0.75}
              for hour in range(30)]
    result = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, points, "MEDIUM_INDICATIVE", as_of=now,
        config={"site_latitude": 38.7, "site_longitude": -9.1, "pv_capacity_kw": 9.0})
    assert result["state"] == "ESTIMATED"
    assert result["late_capture_recovery"] is True
    assert result["forecast_start_at"] == now.isoformat(timespec="minutes")
    assert result["next_24h_kwh"] == 18.0
    assert result["next_48h_kwh"] == 22.5
    assert result["coverage_24h_percent"] == 100
    assert result["coverage_48h_percent"] == 62


def test_solar_horizon_forecast_replaces_incomplete_saved_snapshot_after_sunset(monkeypatch):
    conn = database()
    sunset = datetime.fromisoformat("2026-05-01T20:00:00+00:00")
    now = sunset + timedelta(hours=3)
    weather = {"state": "available", "solar_days": {"2026-05-01": {"sunset": "2026-05-01T20:00"}}}
    energy_engine.save_config(conn, {"site_latitude": 38.7, "site_longitude": -9.1, "pv_capacity_kw": 9.0})
    monkeypatch.setattr(energy_engine, "_solar_weather", lambda *_args: weather)
    energy_engine._ensure_solar_horizon_forecasts(conn)
    conn.execute(
        f"INSERT INTO {energy_engine.SOLAR_HORIZON_FORECAST_TABLE} "
        "(local_date,calculated_at,sunset_at,next_24h_kwh,next_48h_kwh,confidence,forecast_json) "
        "VALUES(?,?,?,?,?,?,?)",
        ("2026-05-01", "2026-05-01T20:05:00+00:00", "2026-05-01T20:00", 0, 0,
         "NONE", json.dumps({"state": "WAITING", "reason": "FORECAST_DATA_UNAVAILABLE"})),
    )
    assert energy_engine.solar_horizon_snapshot_due(conn, as_of=now) is True
    points = [{"observed_at": (now + timedelta(hours=hour)).isoformat(), "value": 0.75}
              for hour in range(48)]

    result = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, points, "MEDIUM_INDICATIVE", as_of=now,
        config={"site_latitude": 38.7, "site_longitude": -9.1, "pv_capacity_kw": 9.0})

    assert result["state"] == "ESTIMATED"
    assert result["next_24h_kwh"] == 18.0
    assert result["next_48h_kwh"] == 36.0
    assert conn.execute(f"SELECT COUNT(*) FROM {energy_engine.SOLAR_HORIZON_FORECAST_TABLE}").fetchone()[0] == 1
    saved = energy_engine._stored_solar_horizon_forecast(conn)
    assert saved["state"] == "ESTIMATED"
    assert saved["next_48h_kwh"] == 36.0


def test_missing_solar_horizon_forecast_is_retried_after_sunset(monkeypatch):
    conn = database()
    sunset = datetime.fromisoformat("2026-05-01T20:00:00+00:00")
    now = sunset + timedelta(hours=2)
    weather = {"state": "available", "solar_days": {"2026-05-01": {"sunset": "2026-05-01T20:00"}}}
    config = {"site_latitude": 38.7, "site_longitude": -9.1, "pv_capacity_kw": 9.0}
    energy_engine.save_config(conn, config)
    monkeypatch.setattr(energy_engine, "_solar_weather", lambda *_args: weather)

    first_attempt = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, [], "LOW_INDICATIVE", as_of=now, config=config)
    assert first_attempt["reason"] == "FORECAST_DATA_UNAVAILABLE"
    assert conn.execute(f"SELECT COUNT(*) FROM {energy_engine.SOLAR_HORIZON_FORECAST_TABLE}").fetchone()[0] == 0
    assert energy_engine.solar_horizon_snapshot_due(conn, as_of=now) is True

    points = [{"observed_at": (now + timedelta(hours=hour)).isoformat(), "value": 0.5}
              for hour in range(48)]
    recovered = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, points, "LOW_INDICATIVE", as_of=now, config=config)
    assert recovered["state"] == "ESTIMATED"
    assert recovered["next_24h_kwh"] == 12.0
    assert recovered["next_48h_kwh"] == 24.0
    assert energy_engine.solar_horizon_snapshot_due(conn, as_of=now) is False


def test_missing_solar_horizon_forecast_is_recovered_before_sunset(monkeypatch):
    conn = database()
    sunset = datetime.fromisoformat("2026-05-01T20:00:00+00:00")
    now = sunset - timedelta(hours=8)
    weather = {"state": "available", "solar_days": {"2026-05-01": {"sunset": "2026-05-01T20:00"}}}
    config = {"site_latitude": 38.7, "site_longitude": -9.1, "pv_capacity_kw": 9.0}
    energy_engine.save_config(conn, config)
    monkeypatch.setattr(energy_engine, "_solar_weather", lambda *_args: weather)
    assert energy_engine.solar_horizon_snapshot_due(conn, as_of=now) is True
    points = [{"observed_at": (sunset + timedelta(hours=hour)).isoformat(), "value": 0.5}
              for hour in range(48)]

    recovered = energy_engine._solar_horizon_forecast_snapshot(
        conn, weather, points, "LOW_INDICATIVE", as_of=now, config=config)

    assert recovered["state"] == "ESTIMATED"
    assert recovered["capture_reason"] == "missing_snapshot_recovery"
    assert recovered["forecast_start_at"] == sunset.isoformat(timespec="minutes")
    assert recovered["next_24h_kwh"] == 12.0
    assert recovered["next_48h_kwh"] == 24.0
    assert energy_engine.solar_horizon_snapshot_due(conn, as_of=now) is False


def test_solar_horizon_forecast_exposes_missing_location_capacity_and_weather_reasons():
    conn = database()
    assert energy_engine._solar_horizon_forecast_snapshot(
        conn, None, [], "LOW_INDICATIVE", config={})["reason"] == "LOCATION_NOT_CONFIGURED"
    config = {"site_latitude": 38.7, "site_longitude": -9.1}
    assert energy_engine._solar_horizon_forecast_snapshot(
        conn, {"state": "needs_pv_capacity"}, [], "LOW_INDICATIVE", config=config)["reason"] == "PV_CAPACITY_NOT_CONFIGURED"
    assert energy_engine._solar_horizon_forecast_snapshot(
        conn, {"state": "unavailable"}, [], "LOW_INDICATIVE", config=config)["reason"] == "WEATHER_UNAVAILABLE"


def test_solar_configuration_change_invalidates_cached_day_estimate():
    conn = database()
    conn.execute("INSERT INTO system_state(key,value) VALUES(?,?)",
                 (energy_engine.SOLAR_DAY_FORECAST_KEY, json.dumps({"state":"ESTIMATED"})))
    energy_engine.save_config(conn, {"pv_capacity_kw": 9.0})
    assert conn.execute("SELECT 1 FROM system_state WHERE key=?",
                        (energy_engine.SOLAR_DAY_FORECAST_KEY,)).fetchone() is None


def test_load_forecast_flattens_stable_load_instead_of_inventing_a_rising_trend():
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    series = [{"observed_at": (now-timedelta(minutes=5*index)).isoformat(),
               "value": 500 + (index % 3) * 8, "unit": "W"} for index in reversed(range(36))]
    result = energy_engine._bounded_load_forecast(series, 510, as_of=now)
    assert result["method"] == "robust_recent_median_with_bounded_slope"
    assert [item["value"] for item in result["hourly_values"]] == [0.51] * 6


def test_load_forecast_bounds_a_persistent_rising_trend():
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    series = [{"observed_at": (now-timedelta(minutes=5*index)).isoformat(),
               "value": 500 + (35-index) * 20, "unit": "W"} for index in reversed(range(36))]
    result = energy_engine._bounded_load_forecast(series, 1200, as_of=now)
    assert result["one_hour_value"] <= 1.25
    assert result["six_hour_value"] <= 1.5


def test_cloud_backfill_is_not_used_as_a_live_load_or_solar_trend():
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    cloud = [{"observed_at": (now-timedelta(minutes=5*index)).isoformat(),
              "value": 2200, "unit": "W", "source": "DEYE_CLOUD_HISTORY"}
             for index in reversed(range(36))]
    assert energy_engine._bounded_load_forecast(cloud, 140, as_of=now)["confidence"] == "INSUFFICIENT_HISTORY"
    assert energy_engine._linear_forecast(cloud, 1350)["confidence"] == "INSUFFICIENT_HISTORY"


def test_adaptive_potential_uses_engine_adjustment_and_never_dips_below_measured_pv():
    now = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)
    points = [
        {"observed_at": now.isoformat(), "value": 0.63, "unit": "kW", "segment": "historical"},
        {"observed_at": (now+timedelta(hours=1)).isoformat(), "value": 2.0, "unit": "kW", "segment": "forecast"},
    ]
    measured = [{"observed_at": (now+timedelta(minutes=5)).isoformat(),
                 "value": 1350, "unit": "W", "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP"}]
    result = energy_engine._apply_observed_potential_floor(points, measured, 0.8)
    assert result[0]["value"] == 1.35
    assert result[1]["value"] == 1.6


def test_cloud_backfill_does_not_replace_live_latest_reading():
    conn = database()
    conn.execute("INSERT INTO energy_equipment(id,category,name,connection_state,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                 ("deye-inverter-test", "inversores", "Inversor", "CONNECTED", "2026-10-25", "2026-10-25"))
    energy_registry.add_reading(conn, "deye-inverter-test", {
        "field": "load_total_power", "value": 140, "unit": "W",
        "observed_at": "2026-10-25T12:00:00+00:00",
        "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP", "trust": "LIVE_UNVERIFIED"})
    energy_registry.add_reading(conn, "deye-inverter-test", {
        "field": "load_total_power", "value": 2350, "unit": "W",
        "observed_at": "2026-10-25T12:01:00+00:00",
        "source": "DEYE_CLOUD_HISTORY", "trust": "LIVE_UNVERIFIED"})
    readings = energy_registry.latest_readings(conn, "deye-inverter-test")
    assert len(readings) == 1
    assert readings[0]["value"] == 140


def test_cloud_backfill_never_masquerades_as_live_reading_even_when_recent():
    conn = database()
    conn.execute("INSERT INTO energy_equipment(id,category,name,protocol,connection_state,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                 ("deye-inverter-cloud", "inversores", "Deye", "Deye Cloud OpenAPI", "CONNECTED", "2026-10-25", "2026-10-25"))
    fresh = datetime.now(timezone.utc).isoformat(timespec="seconds")
    energy_registry.add_reading(conn, "deye-inverter-cloud", {
        "field": "load_total_power", "value": 140, "unit": "W", "observed_at": fresh,
        "source": "DEYE_CLOUD_HISTORY", "trust": "LIVE_UNVERIFIED"})
    assert energy_registry.latest_readings(conn, "deye-inverter-cloud") == []

    conn.execute("DELETE FROM energy_readings")
    old = (datetime.now(timezone.utc)-timedelta(hours=1)).isoformat(timespec="seconds")
    energy_registry.add_reading(conn, "deye-inverter-cloud", {
        "field": "load_total_power", "value": 2350, "unit": "W", "observed_at": old,
        "source": "DEYE_CLOUD_HISTORY", "trust": "LIVE_UNVERIFIED"})
    assert energy_registry.latest_readings(conn, "deye-inverter-cloud") == []


def test_single_cloud_station_history_is_merged_into_the_only_modbus_device():
    conn = database()
    energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Inversor",
        "protocol": "Modbus TCP FC03", "connection_state": "CONNECTED"}, equipment_id="deye-inverter-local")
    energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Cloud history",
        "protocol": "Deye Cloud OpenAPI", "connection_state": "CONNECTED"}, equipment_id="deye-inverter-cloud")
    energy_registry.add_reading(conn, "deye-inverter-cloud", {
        "field": "load_total_power", "value": 3000, "unit": "W",
        "observed_at": "2026-10-24T12:00:00+00:00",
        "source": "DEYE_CLOUD_HISTORY", "trust": "LIVE_UNVERIFIED"})

    energy_engine._merge_single_cloud_device_history(conn)
    row = conn.execute("SELECT equipment_id,source FROM energy_readings").fetchone()
    assert tuple(row) == ("deye-inverter-local", "DEYE_CLOUD_HISTORY")


def test_cloud_station_history_stays_separate_when_multiple_local_inverters_exist():
    conn = database()
    for equipment_id in ("deye-inverter-local-a", "deye-inverter-local-b"):
        energy_registry.upsert_equipment(conn, {"category": "inversores", "name": equipment_id,
            "protocol": "Modbus TCP FC03", "connection_state": "CONNECTED"}, equipment_id=equipment_id)
    energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Cloud station",
        "protocol": "Deye Cloud OpenAPI", "connection_state": "CONNECTED"}, equipment_id="deye-inverter-cloud")
    energy_registry.add_reading(conn, "deye-inverter-cloud", {
        "field": "pv_total_power", "value": 1800, "unit": "W",
        "observed_at": "2026-10-24T12:00:00+00:00",
        "source": "DEYE_CLOUD_HISTORY", "trust": "LIVE_UNVERIFIED"})

    energy_engine._merge_single_cloud_device_history(conn)

    row = conn.execute("SELECT equipment_id,source FROM energy_readings").fetchone()
    assert tuple(row) == ("deye-inverter-cloud", "DEYE_CLOUD_HISTORY")


def test_cloud_power_and_load_train_solar_reference_when_mppt_samples_are_absent():
    conn = database()
    energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Inversor",
        "protocol": "Modbus TCP FC03", "connection_state": "CONNECTED"}, equipment_id="deye-inverter-local")
    now = datetime.now(timezone.utc)
    completed_hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    for field, value in (("pv_total_power", 2200), ("load_total_power", 4000)):
        energy_registry.add_reading(conn, "deye-inverter-local", {
            "field": field, "value": value, "unit": "W",
            "observed_at": (completed_hour-timedelta(minutes=30)).isoformat(),
            "source": "DEYE_CLOUD_HISTORY", "trust": "LIVE_UNVERIFIED"})
    result = energy_engine._learn_solar_performance(
        conn, {"hourly": [{"observed_at": completed_hour.isoformat(),
                           "shortwave_radiation_w_m2": 500}]},
        {"id": "deye-inverter-local"}, None, 8.0, 0.85, 100.0)
    assert result["sample_count"] == 1
    assert result["demand_supported_samples"] == 1
    assert result["recent_performance_observations"][-1]["classification"] == "DEMAND_SUPPORTED_NORMAL_REFERENCE"


def test_cloud_history_soc_is_not_used_to_claim_full_battery_or_curtailment():
    conn = database()
    inverter = energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye",
        "protocol": "Modbus TCP FC03", "connection_state": "CONNECTED"}, equipment_id="deye-inverter-local")
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Bateria",
        "protocol": "Modbus TCP FC03", "connection_state": "CONNECTED"}, equipment_id="deye-battery-local")
    now = datetime.now(timezone.utc)
    completed_hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    for index in range(6):
        observed = (completed_hour-timedelta(minutes=50-index*8)).isoformat()
        for field, value, unit, equipment in (
            ("pv_total_power", 1800, "W", inverter), ("load_total_power", 1700, "W", inverter),
            ("battery_soc_percent", 100, "%", battery), ("battery_charge_power", 5, "W", battery),
        ):
            energy_registry.add_reading(conn, equipment["id"], {
                "field": field, "value": value, "unit": unit, "observed_at": observed,
                "source": "DEYE_CLOUD_HISTORY", "trust": "LIVE_UNVERIFIED"})
    result = energy_engine._learn_solar_performance(
        conn, {"hourly": [{"observed_at": completed_hour.isoformat(), "shortwave_radiation_w_m2": 900}]},
        inverter, battery, 8.0, 0.85, 100.0, 20.0)
    assert result["new_curtailment_candidates"] == 0
    assert result["last_curtailment_candidate"] is None


def test_fresh_deye_soc_is_the_energy_engine_value_and_dispatch_input():
    conn = database()
    inverter = energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye",
        "protocol": "Deye Cloud OpenAPI", "connection_state": "CONNECTED"}, equipment_id="deye-inverter-cloud")
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Bateria",
        "protocol": "Deye Cloud OpenAPI", "connection_state": "CONNECTED"}, equipment_id="deye-battery-cloud")
    now = datetime.now(timezone.utc)
    insert_reading(conn, battery["id"], "battery_voltage", 55, "V",
                   (now-timedelta(minutes=1)).isoformat(timespec="seconds"))
    stamp = now.isoformat(timespec="seconds")
    for equipment, field, value, unit in ((inverter, "pv_total_power", 1800, "W"),
                                          (inverter, "load_total_power", 1700, "W"),
                                          (battery, "battery_soc_percent", 100, "%"),
                                          (battery, "battery_voltage", 54, "V"),
                                          (battery, "battery_charge_power", 5, "W")):
        energy_registry.add_reading(conn, equipment["id"], {"field": field, "value": value, "unit": unit,
            "observed_at": stamp, "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP", "trust": "LIVE_UNVERIFIED"})
    energy_engine.save_config(conn, {"battery_capacity_kwh": 20})
    result = energy_engine.build_summary(conn)
    assert result["current"]["battery_soc_percent"] == 100
    assert result["current"]["battery_soc_integrated_percent"] is None
    assert result["current"]["battery_soc_source"] == "deye_reported"
    assert result["current"]["battery_inverter_reported_soc_percent"] == 100
    assert result["current"]["battery_inverter_reported_soc_trust"] == "LIVE_UNVERIFIED"
    assert result["current"]["battery_energy_available_kwh_above_minimum"] == 16
    assert result["current"]["battery_at_configured_maximum"] is True
    dispatch = energy_engine.build_dispatch_plan(
        {**result["current"], "pv_power_w": 1800, "load_power_w": 1700,
         "battery_power_w": 5, "battery_charge_headroom_kwh_to_maximum": 0},
        {"automation": {"enabled": True, "commissioned": True, "deye_map_verified": True}},
        sample_state="LIVE", telemetry_trust="OWNER_COMMISSIONED")
    assert dispatch["state"] != "BLOCKED_MISSING_TELEMETRY"


def test_two_live_battery_inputs_do_not_masquerade_channel_one_soc_as_total_and_sum_power():
    conn = database()
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Deye battery",
        "protocol": "Modbus TCP FC03", "connection_state": "CONNECTED"}, equipment_id="deye-battery-test")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for field, value, unit in (
        ("battery_soc", 92, "%"), ("battery_2_soc", 80, "%"),
        ("battery_voltage", 53.7, "V"), ("battery_2_voltage", 52.4, "V"),
        ("battery_output_power", -100, "W"), ("battery_2_power", 40, "W"),
        ("battery_output_current", -2, "A"), ("battery_2_current", 1, "A"),
        ("battery_total_power", -60, "W"), ("battery_total_current", -1, "A"),
        ("battery_total_charge_power", 100, "W"), ("battery_total_discharge_power", 40, "W"),
    ):
        insert_reading(conn, battery["id"], field, value, unit, stamp)
    energy_engine.save_config(conn, {"battery_capacity_kwh": 20})

    current = energy_engine.build_summary(conn)["current"]

    assert current["battery_soc_percent"] is None
    assert current["battery_soc_source"] == "deye_individual_banks_no_total_weight"
    assert current["battery_inverter_reported_soc_percent"] == 92
    assert current["battery_energy_available_kwh_above_minimum"] is None
    assert current["battery_power_w"] == -60
    assert current["battery_current_a"] == -1
    assert current["battery_charge_power_w"] == 100
    assert current["battery_discharge_power_w"] == 40


def test_live_engine_assessment_flags_full_battery_low_charge_and_pv_below_engine_potential(monkeypatch):
    conn = database()
    inverter = energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye",
        "protocol": "Deye Cloud OpenAPI", "connection_state": "CONNECTED"}, equipment_id="deye-inverter-cloud")
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Bateria",
        "protocol": "Deye Cloud OpenAPI", "connection_state": "CONNECTED"}, equipment_id="deye-battery-cloud")
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    for equipment, field, value, unit in ((inverter, "pv_total_power", 1800, "W"),
                                          (inverter, "load_total_power", 1700, "W"),
                                          (battery, "battery_soc_percent", 100, "%"),
                                          (battery, "battery_voltage", 55, "V"),
                                          (battery, "battery_charge_power", 5, "W")):
        energy_registry.add_reading(conn, equipment["id"], {"field": field, "value": value, "unit": unit,
            "observed_at": now.isoformat(), "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP", "trust": "LIVE_UNVERIFIED"})
    energy_engine.save_config(conn, {"battery_capacity_kwh": 20, "pv_capacity_kw": 8,
                                     "site_latitude": 38.7, "site_longitude": -9.1})
    hourly = [{"observed_at": (now.replace(minute=0)+timedelta(hours=hour)).isoformat(),
               "shortwave_radiation_w_m2": 900, "direct_normal_irradiance_w_m2": 700,
               "diffuse_radiation_w_m2": 120, "temperature_c": 22, "weather_code": 1}
              for hour in range(-1, 7)]
    monkeypatch.setattr(energy_engine, "_solar_weather", lambda *_args: {
        "state": "available", "provider": "test", "timezone": "UTC", "hourly": hourly})
    result = energy_engine.build_summary(conn)
    assessment = result["current"]["curtailment_assessment"]
    assert assessment["state"] == "POSSIBLE_CURTAILMENT", assessment
    assert assessment["evidence"]["battery_at_configured_maximum"] is True


def test_daily_history_pruning_removes_records_past_90_days_from_cloud_and_logs(tmp_path, monkeypatch):
    from solarminer_gateway import app as gateway, connectors

    monkeypatch.setattr(gateway, "DB_PATH", tmp_path / "gateway.db")
    now = datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc)
    old = (now-timedelta(days=91)).isoformat(timespec="seconds")
    recent = (now-timedelta(days=89)).isoformat(timespec="seconds")
    with gateway.db() as conn:
        conn.executescript(gateway.SCHEMA)
        energy_registry.ensure_schema(conn)
        energy_engine._ensure_solar_forecast_history(conn)
        connectors.ensure_schema(conn)
        energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye",
            "protocol": "Deye Cloud OpenAPI", "connection_state": "CONNECTED"}, equipment_id="deye-inverter-cloud")
        for stamp, value in ((old, 1000), (recent, 500)):
            energy_registry.add_reading(conn, "deye-inverter-cloud", {
                "field": "pv_total_power", "value": value, "unit": "W", "observed_at": stamp,
                "source": "DEYE_CLOUD_HISTORY", "trust": "LIVE_UNVERIFIED"})
        conn.executemany("INSERT INTO audit(occurred_at,action,outcome,details_json) VALUES(?,?,?,?)",
                         [(old, "old", "success", "{}"), (recent, "recent", "success", "{}")])
        conn.execute("INSERT INTO energy_solar_day_forecasts(local_date,calculated_at,estimated_total_kwh,actual_today_kwh,remaining_estimate_kwh,confidence) VALUES(?,?,?,?,?,?)",
                     ((now-timedelta(days=91)).date().isoformat(), old, 10, 1, 9, "LOW"))
        conn.execute("INSERT INTO energy_solar_day_forecasts(local_date,calculated_at,estimated_total_kwh,actual_today_kwh,remaining_estimate_kwh,confidence) VALUES(?,?,?,?,?,?)",
                     ((now-timedelta(days=89)).date().isoformat(), recent, 10, 1, 9, "LOW"))
        conn.execute("INSERT INTO update_operations(id,state,installed_version,created_at,updated_at,details_json) VALUES(?,?,?,?,?,?)",
                     ("old-op", "FAILED", "0.6.79", 1, int((now-timedelta(days=91)).timestamp()), "{}"))
        conn.execute("INSERT INTO update_operations(id,state,installed_version,created_at,updated_at,details_json) VALUES(?,?,?,?,?,?)",
                     ("recent-op", "FAILED", "0.6.79", 1, int((now-timedelta(days=89)).timestamp()), "{}"))

    removed = gateway._prune_historical_records(now)
    with gateway.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM energy_readings").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM energy_solar_day_forecasts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM update_operations").fetchone()[0] == 1
    assert removed["energy_readings"] == 1
    assert removed["audit"] == 1


def test_engine_quarter_hour_projection_uses_daily_calibration_and_weighted_load_profile():
    now = datetime(2026, 10, 25, 10, 0, tzinfo=timezone.utc)
    expected = [{"observed_at": (now+timedelta(hours=hour)).isoformat(), "value": 2.0, "unit": "kW"}
                for hour in range(1, 7)]
    potential = [{"observed_at": (now+timedelta(hours=hour)).isoformat(), "value": 3.0, "unit": "kW"}
                 for hour in range(1, 7)]
    result = energy_engine._engine_quarter_hour_projection(
        now, expected, potential,
        [{"load_power_w": 1000, "duration_hours": 6, "history_days": 3}],
        day_end=now+timedelta(hours=6), actual_today_kwh=5.0,
        expected_remaining_kwh=6.0, potential_remaining_kwh=9.0,
        expected_load_remaining_kwh=6.0,
        confidence="MEDIUM_INDICATIVE")

    assert result["state"] == "ESTIMATED"
    assert result["cadence_minutes"] == 15
    assert result["source_resolution_minutes"] == 60
    assert result["confidence"] == "MEDIUM_INDICATIVE"
    assert result["values"][0]["forecast_at"] == "2026-10-25T10:15+00:00"
    assert result["values"][1]["forecast_at"] == "2026-10-25T10:30+00:00"
    assert result["values"][0]["solar_expected_power_kw"] == 1.0
    assert result["values"][0]["solar_potential_power_kw"] == 1.5
    assert result["values"][0]["load_power_kw"] == 1.0
    assert result["values"][0]["expected_net_cumulative_kwh"] == 0.0
    assert result["values"][0]["potential_net_cumulative_kwh"] == 0.125
    assert result["values"][0]["estimated_daily_pv_kwh"] == 11.0
    assert result["values"][0]["expected_net_remaining_kwh_6h"] == 0.0
    assert result["values"][0]["solar_expected_remaining_to_day_end_kwh"] == 5.75
    assert result["values"][0]["load_remaining_to_day_end_kwh"] == 5.75
    assert result["values"][0]["solar_available_after_load_to_day_end_kwh"] == 0.0


def test_day_end_load_forecast_selects_similar_low_load_days_from_today_so_far():
    now = datetime(2026, 10, 25, 12, 15, tzinfo=timezone.utc)
    history = []
    for day in range(1, 7):
        quiet = day <= 3
        for hour in range(8, 14):
            value = (100 if quiet else 3200) if hour <= 12 else (220 if quiet else 3800)
            history.append({"observed_at": (now-timedelta(days=day)).replace(hour=hour, minute=0).isoformat(),
                            "value": value, "unit": "W", "source": "DEYE_CLOUD_HISTORY"})
    for hour in range(8, 13):
        history.append({"observed_at": now.replace(hour=hour, minute=0).isoformat(),
                        "value": 110, "unit": "W", "source": "DEYE_CLOUD_HISTORY"})
    history.extend({"observed_at": (now-timedelta(minutes=minutes)).isoformat(), "value": 130,
                    "unit": "W", "source": "DEYE_MODBUS_FC03_CANDIDATE_MAP"}
                   for minutes in (2, 6, 12))

    result = energy_engine._estimate_remaining_load_to_day_end(history, 130, "UTC", as_of=now)
    hour_13 = next(item for item in result["profile"] if item["hour"] == 13)

    assert result["pattern_days_used"] == 3
    assert result["method"] == "similar_observed_day_pattern_plus_weighted_hourly_history_and_live_15m"
    assert hour_13["source"] == "SIMILAR_DAILY_PATTERN"
    assert hour_13["load_power_w"] < 300


def test_battery_autonomy_blends_current_load_with_weighted_same_hour_history():
    now = datetime(2026, 10, 24, 12, 5, tzinfo=timezone.utc)
    history = [{"observed_at": (now - timedelta(days=day, hours=hour)).isoformat(),
                "value": 100.0, "unit": "W"}
               for day in range(1, 8) for hour in range(24)]
    history.extend({"observed_at": (now - timedelta(minutes=minutes)).isoformat(),
                    "value": 1000.0, "unit": "W"}
                   for minutes in (1, 5, 10))

    result = energy_engine._estimate_battery_autonomy(1.0, 1000.0, history, as_of=now)

    assert result["state"] == "ESTIMATED"
    assert result["history_days_used"] == 7
    assert result["live_load_w"] == 1000.0
    assert result["hours"] < 2.0
    assert result["estimated_cutoff_at"] is not None


def test_battery_autonomy_is_unavailable_without_energy_or_load_profile():
    now = datetime(2026, 10, 24, 12, 5, tzinfo=timezone.utc)
    assert energy_engine._estimate_battery_autonomy(None, None, [], now)["state"] == "UNAVAILABLE"
    result = energy_engine._estimate_battery_autonomy(1.0, None, [], now)
    assert result["state"] == "UNAVAILABLE"
    assert result["reason"] == "no_positive_load_profile"


def test_engine_history_can_be_bounded_to_a_selected_past_window():
    conn = database()
    inverter = energy_registry.upsert_equipment(
        conn, {"category": "inversores", "name": "Deye"}, "deye-inverter-chart")
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    earlier = (now-timedelta(hours=3)).isoformat()
    insert_reading(conn, inverter["id"], "pv_total_power", 400, "W", earlier)
    insert_reading(conn, inverter["id"], "pv_daily_energy", 2.4, "kWh", earlier)
    insert_reading(conn, inverter["id"], "pv_total_power", 900, "W", (now-timedelta(hours=1)).isoformat())
    energy_engine._ensure_solar_forecast_history(conn)
    conn.execute("INSERT INTO energy_solar_day_forecasts(local_date,calculated_at,estimated_total_kwh,actual_today_kwh,remaining_estimate_kwh,confidence) VALUES(?,?,?,?,?,?)",
                 (earlier[:10], earlier, 8.2, 2.4, 5.8, "LOW_INDICATIVE"))

    result = energy_engine.build_summary(conn, history_hours=2, history_until=now-timedelta(hours=2))

    assert [point["value"] for point in result["history"]["pv_total_power"]] == [400]
    assert [point["value"] for point in result["history"]["pv_daily_energy"]] == [2.4]
    assert [point["value"] for point in result["history"]["solar_day_forecast"]] == [8.2]














def test_energy_summary_uses_latest_fresh_deye_soc_without_estimating_or_forecasting():
    conn = database()
    inverter = energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye"},
                                                 "deye-inverter-test")
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Deye battery"},
                                                "deye-battery-test")
    energy_engine.save_config(conn, {"battery_capacity_kwh": 20, "minimum_soc_percent": 20,
                                     "maximum_soc_percent": 95})
    now = datetime.now(timezone.utc)
    insert_reading(conn, inverter["id"], "pv_total_power", 1500, "W", now.isoformat())
    insert_reading(conn, inverter["id"], "load_total_power", 640, "W", now.isoformat())
    insert_reading(conn, battery["id"], "battery_soc_percent", 75, "%", (now-timedelta(seconds=10)).isoformat())
    insert_reading(conn, battery["id"], "battery_soc", 80, "%", now.isoformat())
    insert_reading(conn, battery["id"], "battery_voltage", 53.4, "V", now.isoformat())
    insert_reading(conn, battery["id"], "battery_output_power", 100, "W", now.isoformat())
    conn.execute("INSERT INTO system_state(key,value) VALUES(?,?)", (
        "energy_engine_battery_estimator",
        json.dumps({"integrated_net_discharge_kwh": 18.0, "anchor_at": "2026-10-23T00:00:00+00:00"}),
    ))

    result = energy_engine.build_summary(conn)
    current = result["current"]

    assert current["battery_soc_percent"] == 80
    assert current["battery_soc_source"] == "deye_reported"
    assert current["battery_inverter_reported_soc_percent"] == 80
    assert current["battery_soc_integrated_percent"] is None
    assert current["battery_soc_estimate"] is None
    assert current["battery_energy_available_kwh_above_minimum"] == 12
    assert result["forecast"]["battery_soc"]["one_hour_value"] is None
    assert conn.execute("SELECT 1 FROM system_state WHERE key='energy_engine_battery_estimator'").fetchone() is None

@pytest.mark.parametrize("payload", [
    {"battery_capacity_kwh": -1, "minimum_soc_percent": 20, "maximum_soc_percent": 100},
    {"battery_capacity_kwh": 10, "minimum_soc_percent": 95, "maximum_soc_percent": 90},
    {"battery_capacity_kwh": float("nan"), "minimum_soc_percent": 20, "maximum_soc_percent": 100},
    {"battery_capacity_kwh": 10, "minimum_soc_percent": True, "maximum_soc_percent": 100},
    {"battery_capacity_kwh": 10, "minimum_soc_percent": 20, "maximum_soc_percent": 100, "unexpected": True},
])
def test_engine_rejects_invalid_battery_configuration(payload):
    with pytest.raises(ValueError):
        energy_engine.save_config(database(), payload)


def test_only_online_parallel_battery_banks_contribute_capacity():
    conn = database()
    banks = [{"id": f"bank-{index}", "name": f"Banco {index}", "capacity_kwh": 15,
              "minimum_soc_percent": 20, "maximum_soc_percent": 100, "active": index != 3}
             for index in range(1, 4)]
    saved = energy_engine.save_config(conn, {"battery_banks": banks})
    assert saved["battery_capacity_kwh"] == 30
    assert [bank["active"] for bank in saved["battery_banks"]] == [True, True, False]

    saved = energy_engine.save_config(conn, {"battery_banks": [dict(bank, active=False) for bank in banks]})
    assert saved["battery_capacity_kwh"] is None
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Deye battery"}, "deye-battery-test")
    stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    insert_reading(conn, battery["id"], "battery_voltage", 55.0, "V", stamp)
    insert_reading(conn, battery["id"], "battery_output_power", 0, "W", stamp)
    summary = energy_engine.build_summary(conn)
    assert summary["current"]["battery_capacity_kwh"] is None
    assert summary["current"]["battery_soc_percent"] is None
    assert summary["current"]["battery_energy_available_kwh_above_minimum"] is None


def test_direct_deye_soc_is_available_without_capacity_but_energy_is_not():
    conn = database()
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Deye battery"},
                                                "deye-battery-no-capacity")
    insert_reading(conn, battery["id"], "battery_soc", 100, "%", datetime.now(timezone.utc).isoformat())

    result = energy_engine.build_summary(conn)

    assert result["current"]["battery_soc_percent"] == 100
    assert result["current"]["battery_soc_source"] == "deye_reported"
    assert result["current"]["battery_energy_available_kwh_above_minimum"] is None
    assert result["current"]["battery_at_configured_maximum"] is True


def test_non_deye_soc_source_is_not_used_as_the_live_battery_soc():
    conn = database()
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Battery"},
                                                "battery-non-deye-soc")
    energy_registry.add_reading(conn, battery["id"], {
        "field": "battery_soc", "value": 63, "unit": "%",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "source": "OTHER_ESTIMATOR", "trust": "LIVE_UNVERIFIED",
    })

    result = energy_engine.build_summary(conn)

    assert result["current"]["battery_soc_percent"] is None
    assert result["current"]["battery_soc_source"] == "unavailable"

def test_legacy_soc_estimator_state_is_ignored_and_removed():
    conn = database()
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Deye battery"},
                                                "deye-battery-legacy-state")
    stamp = datetime.now(timezone.utc).isoformat()
    insert_reading(conn, battery["id"], "battery_soc", 63, "%", stamp)
    conn.execute("INSERT INTO system_state(key,value) VALUES(?,?)", (
        "energy_engine_battery_estimator",
        json.dumps({"integrated_net_discharge_kwh": 15.0, "anchor_at": "2026-10-23T00:00:00+00:00"}),
    ))

    result = energy_engine.build_summary(conn)

    assert result["current"]["battery_soc_percent"] == 63
    assert result["current"]["battery_soc_source"] == "deye_reported"
    assert conn.execute("SELECT 1 FROM system_state WHERE key='energy_engine_battery_estimator'").fetchone() is None

def test_fresh_deye_soc_is_used_directly_and_not_projected():
    conn = database()
    inverter = energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye"},
                                                 "deye-inverter-soc-test")
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Battery"},
                                                "deye-battery-soc-test")
    energy_engine.save_config(conn, {"battery_capacity_kwh": 30})
    stamp = datetime.now(timezone.utc).isoformat()
    insert_reading(conn, inverter["id"], "load_total_power", 1800, "W", stamp)
    insert_reading(conn, battery["id"], "battery_soc", 100, "%", stamp)

    current = energy_engine.build_summary(conn)["current"]

    assert current["battery_inverter_reported_soc_percent"] == 100
    assert current["battery_soc_percent"] == 100
    assert current["battery_soc_source"] == "deye_reported"
    assert current["battery_soc_integrated_percent"] is None
    assert current["battery_soc_estimate"] is None
    assert current["battery_energy_available_kwh_above_minimum"] == 24
    assert current["battery_autonomy_forecast"]["state"] == "ESTIMATED"
    assert current["battery_autonomy_forecast"]["hours"] is not None
    assert energy_engine.build_summary(conn)["forecast"]["battery_soc"]["state"] == "UNAVAILABLE"

def test_live_half_minute_sample_uses_direct_deye_soc_without_changing_history():
    conn = database()
    inverter = energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye"}, "deye-inverter-test")
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Battery"}, "deye-battery-test")
    old = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="microseconds")
    insert_reading(conn, inverter["id"], "pv_total_power", 1000, "W", old)
    insert_reading(conn, battery["id"], "battery_soc", 70, "%", old)
    fresh = datetime.now(timezone.utc).isoformat(timespec="microseconds")

    result = energy_engine.build_summary(conn, latest_sample={
        "sampled_at": fresh,
        "metrics": [
            {"category": "inversores", "field": "pv_total_power", "value": 1800, "unit": "W", "register": 40673},
            {"category": "baterias", "field": "battery_soc", "value": 82, "unit": "%", "register": 40589},
        ],
    })

    assert result["current"]["pv_power_w"] == 1800
    assert result["current"]["battery_soc_percent"] == 82
    assert result["current"]["battery_soc_source"] == "deye_reported"
    assert result["latest_readings"]["battery_soc"]["observed_at"] == fresh
    assert result["latest_readings"]["pv_total_power"]["observed_at"] == fresh
    assert result["latest_readings"]["pv_total_power"]["trust"] == "LIVE_UNVERIFIED"
    assert [point["value"] for point in result["history"]["pv_total_power"]] == [1000]


def test_history_exposes_each_mppt_and_curtailed_hour_does_not_train_panels_down():
    conn = database()
    inverter = energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye"}, "deye-inverter-test")
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Battery"}, "deye-battery-test")
    stamp = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    weather = {"hourly": [{"observed_at": stamp.isoformat(), "shortwave_radiation_w_m2": 700}]}
    conn.execute("INSERT INTO system_state(key,value) VALUES(?,?)", ("energy_engine_solar_performance", json.dumps({
        "performance_ratio": 1.0, "sample_count": 3,
        "mppt_voltage_profiles": {"7": {"samples": 3, "mppt1_voltage_v": 390, "mppt1_current_a": 5,
                                          "mppt2_voltage_v": 385, "mppt2_current_a": 5}},
    })))
    for index in range(12):
        observed = (stamp - timedelta(minutes=55) + timedelta(minutes=index * 4)).isoformat(timespec="microseconds")
        for field, value, unit in (("pv1_input_power", 500, "W"), ("pv2_input_power", 500, "W"),
                                   ("pv1_voltage", 410, "V"), ("pv1_current", 1.3, "A"),
                                   ("pv2_voltage", 405, "V"), ("pv2_current", 1.3, "A"),
                                   ("load_total_power", 100, "W")):
            insert_reading(conn, inverter["id"], field, value, unit, observed)
        insert_reading(conn, battery["id"], "battery_soc", 100, "%", observed)
        insert_reading(conn, battery["id"], "battery_charge_power", 0, "W", observed)
        insert_reading(conn, battery["id"], "battery_voltage", 55.0, "V", observed)
        insert_reading(conn, battery["id"], "battery_output_power", 0, "W", observed)
    charge_before_anchor = (stamp-timedelta(minutes=13)).isoformat(timespec="microseconds")
    insert_reading(conn, battery["id"], "battery_voltage", 54.8, "V", charge_before_anchor)
    insert_reading(conn, battery["id"], "battery_output_power", -1000, "W", charge_before_anchor)
    for minute in range(12, 0, -1):
        if minute == 11:  # already added by the four-minute telemetry sample above
            continue
        stable_at = (stamp-timedelta(minutes=minute)).isoformat(timespec="microseconds")
        insert_reading(conn, battery["id"], "battery_voltage", 55.0, "V", stable_at)
        insert_reading(conn, battery["id"], "battery_output_power", 0, "W", stable_at)
    model = energy_engine._learn_solar_performance(conn, weather, inverter, battery, 8.0, 0.85, 100.0, 30.0)
    assert model["possible_curtailment_hours"] == 1
    assert model["new_curtailment_candidates"] == 1
    assert model["sample_count"] == 3
    assert model["last_curtailment_candidate"]["mppt_voltage_support"] is True
    assert model["last_curtailment_candidate"]["state"] == "POSSIBLE_CURTAILMENT_VOLTAGE_SUPPORTED"
    assert model["mppt_empirical_curtailment_voltage_v"]["mppt1"] == 410

    result = energy_engine.build_summary(conn)
    assert len(result["history"]["pv1_voltage"]) == 12
    assert len(result["history"]["pv1_current"]) == 12
    assert len(result["history"]["pv2_voltage"]) == 12
    assert len(result["history"]["pv2_current"]) == 12


def test_stale_in_memory_sample_blocks_dispatch_even_if_owner_enabled_it():
    conn = database()
    inverter = energy_registry.upsert_equipment(conn, {"category": "inversores", "name": "Deye"}, "deye-inverter-test")
    battery = energy_registry.upsert_equipment(conn, {"category": "baterias", "name": "Battery"}, "deye-battery-test")
    config = energy_engine.save_config(conn, {
        "battery_capacity_kwh": 10,
        "loads": [{"id": "water-heater-1", "name": "AQS 1", "kind": "water_heater",
                   "control_type": "manual", "rated_power_w": 1500, "automatic": True}],
        "automation": {"enabled": True, "commissioned": True, "deye_map_verified": True,
                       "surplus_margin_w": 100, "decision_interval_seconds": 300},
    })
    assert config["automation"]["enabled"] is True
    stale_at = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat(timespec="microseconds")
    result = energy_engine.build_summary(conn, latest_sample={"sampled_at": stale_at, "metrics": [
        {"category": "inversores", "field": "pv_total_power", "value": 5000, "unit": "W"},
        {"category": "inversores", "field": "load_total_power", "value": 1000, "unit": "W"},
        {"category": "baterias", "field": "battery_soc", "value": 100, "unit": "%"},
        {"category": "baterias", "field": "battery_output_power", "value": 0, "unit": "W"},
    ]})
    assert result["dispatch"]["state"] == "BLOCKED_STALE_TELEMETRY"
    assert result["limits"]["controls_enabled"] is False


def test_flexible_load_schema_supports_multiple_heaters_and_radiant_heating():
    conn = database()
    config = energy_engine.save_config(conn, {"loads": [
        {"id": "aqs-1", "name": "AQS 1", "kind": "water_heater", "control_type": "tuya_breaker",
         "rated_power_w": 1500, "tuya_device_id": "switch1", "tuya_switch_code": "switch_1"},
        {"id": "aqs-2", "name": "AQS 2", "kind": "water_heater", "control_type": "tuya_smart",
         "rated_power_w": 1200, "tuya_device_id": "switch2", "tuya_switch_code": "switch_1"},
        {"id": "radiant", "name": "Toalheiro radiante", "kind": "underfloor_heating", "control_type": "tuya_breaker",
         "rated_power_w": 700, "tuya_device_id": "switch3", "tuya_switch_code": "switch_1"},
    ]})
    assert [item["id"] for item in config["loads"]] == ["aqs-1", "aqs-2", "radiant"]


def test_energy_config_stores_pv_string_and_aqs_owner_metadata():
    conn = database()
    config = energy_engine.save_config(conn, {
        "pv_strings": [{"id": "pv-mppt1-a", "name": "MPPT 1 · Sul", "mppt": 1,
                        "manufacturer": "Exemplo Solar", "panel_count": 12, "panel_power_w": 400,
                        "nominal_power_kw": 1, "active": True}],
        "loads": [{"id": "aqs-kitchen", "name": "Termoacumulador", "kind": "water_heater",
                   "control_type": "manual", "manufacturer": "MOES", "volume_l": 200,
                   "rated_power_w": 2000}],
    })
    assert config["pv_strings"] == [{"id": "pv-mppt1-a", "name": "MPPT 1 · Sul", "mppt": 1,
                                     "nominal_power_kw": 4.8, "active": True,
                                     "manufacturer": "Exemplo Solar", "panel_count": 12,
                                     "panel_power_w": 400.0}]
    assert config["loads"][0]["manufacturer"] == "MOES"
    assert config["loads"][0]["volume_l"] == 200


def test_pv_string_rejects_invalid_panel_metadata():
    conn = database()
    with pytest.raises(ValueError, match="invalid_pv_string_panel_count"):
        energy_engine.save_config(conn, {"pv_strings": [{
            "id": "pv-invalid", "name": "String inválida", "manufacturer": "Fabricante",
            "panel_count": 0, "panel_power_w": 400, "mppt": 1, "active": True,
        }]})


def test_automatic_miner_can_be_controlled_directly_without_a_tuya_relay():
    conn = database()
    config = energy_engine.save_config(conn, {"loads": [{
        "id": "miner", "name": "S19K Pro", "kind": "miner", "control_type": "antminer_braiins",
        "rated_power_w": 2500, "minimum_power_w": 800, "maximum_power_w": 2500,
        "automatic": True,
    }]})
    assert config["loads"][0]["automatic"] is True
    assert config["loads"][0]["requires_load_id"] is None


def test_antminer_can_store_its_associated_tuya_breaker_and_meter_codes():
    conn = database()
    config = energy_engine.save_config(conn, {"loads": [{
        "id": "miner", "name": "Mineradora", "kind": "miner", "control_type": "antminer_braiins",
        "rated_power_w": 2500, "minimum_power_w": 800, "maximum_power_w": 2500,
        "tuya_device_id": "breaker-device-1", "tuya_switch_code": "switch",
        "tuya_measurement_codes": {"power": "cur_power", "voltage": "cur_voltage"},
    }]})
    assert config["loads"][0]["tuya_device_id"] == "breaker-device-1"
    assert config["loads"][0]["tuya_switch_code"] == "switch"
    assert config["loads"][0]["tuya_measurement_codes"] == {"power": "cur_power", "voltage": "cur_voltage"}


def test_stale_tuya_values_are_not_exposed_to_accounting_after_device_engine_timeout():
    cached = {
        "measurement_valid": False,
        "metrics": {"power": {"code": "cur_power", "value": 1200, "unit": "W"}},
        "status": [{"code": "switch", "value": True}],
    }
    sample = energy_engine._tuya_accounting_sample(cached, {"power": "cur_power"}, "switch")
    assert sample == {"metrics": {}, "switch_on": None, "measurement_valid": False}


def test_live_tuya_values_are_exposed_to_accounting_only_for_selected_codes():
    cached = {
        "measurement_valid": True,
        "metrics": {
            "power": {"code": "cur_power", "value": 1200, "unit": "W"},
            "current": {"code": "cur_current", "value": 5, "unit": "A"},
        },
        "status": [{"code": "switch", "value": True}],
    }
    sample = energy_engine._tuya_accounting_sample(cached, {"power": "cur_power"}, "switch")
    assert sample["metrics"] == {"power": cached["metrics"]["power"]}
    assert sample["switch_on"] is True
    assert sample["measurement_valid"] is True


def test_shared_tuya_meter_is_not_attributed_as_each_miners_individual_power():
    config = {
        "automation": {"enabled": True, "commissioned": True, "deye_map_verified": True,
                       "surplus_margin_w": 100, "decision_interval_seconds": 300},
        "loads": [
            {"id": "miner-1", "name": "Mineradora 1", "kind": "miner", "control_type": "antminer_braiins",
             "rated_power_w": 2500, "minimum_power_w": 800, "maximum_power_w": 2500,
             "priority": 1, "enabled": True, "automatic": True, "tuya_device_id": "breaker-shared"},
            {"id": "miner-2", "name": "Mineradora 2", "kind": "miner", "control_type": "antminer_braiins",
             "rated_power_w": 2500, "minimum_power_w": 800, "maximum_power_w": 2500,
             "priority": 2, "enabled": True, "automatic": True, "tuya_device_id": "breaker-shared"},
        ],
    }
    current = {"pv_power_w": 5000, "load_power_w": 1000, "battery_soc_percent": 100,
               "battery_soc_source": "deye_reported",
               "battery_charge_headroom_kwh_to_maximum": 0, "battery_charge_power_w": 0, "battery_power_w": 0,
               "tuya_load_telemetry": {
                   "miner-1": {"device_id": "breaker-shared", "fresh": True,
                               "metrics": {"power": {"value": 2400, "unit": "W"}}},
                   "miner-2": {"device_id": "breaker-shared", "fresh": True,
                               "metrics": {"power": {"value": 2400, "unit": "W"}}},
               }}
    result = energy_engine.build_dispatch_plan(current, config, sample_state="LIVE", telemetry_trust="OWNER_COMMISSIONED")
    assert [item["state"] for item in result["actions"]] == ["BLOCKED_SHARED_METER", "BLOCKED_SHARED_METER"]
    assert [item["measured_power_w"] for item in result["actions"]] == [2400, 2400]


def test_dispatch_plan_starts_relay_before_miner_and_allocates_heaters_after_max():
    config = {
        "automation": {"enabled": True, "commissioned": True, "deye_map_verified": True,
                       "surplus_margin_w": 100, "decision_interval_seconds": 300},
        "loads": [
            {"id": "miner-relay", "name": "Relé mineradora", "control_type": "tuya_breaker",
             "rated_power_w": 1, "priority": 1, "enabled": True, "automatic": True},
            {"id": "miner", "name": "Mineradora", "control_type": "antminer_braiins",
             "rated_power_w": 2500, "minimum_power_w": 800, "maximum_power_w": 2500,
             "priority": 2, "enabled": True, "automatic": True, "requires_load_id": "miner-relay"},
            {"id": "aqs", "name": "AQS", "control_type": "tuya_smart", "rated_power_w": 1500,
             "priority": 3, "enabled": True, "automatic": True},
        ],
    }
    current = {"pv_power_w": 5000, "load_power_w": 1000, "battery_soc_percent": 100,
               "battery_soc_source": "deye_reported",
               "battery_charge_headroom_kwh_to_maximum": 0, "battery_charge_power_w": 0, "battery_power_w": 0}
    result = energy_engine.build_dispatch_plan(current, config, sample_state="LIVE", telemetry_trust="OWNER_COMMISSIONED")
    assert [item["state"] for item in result["actions"]] == ["ON", "TARGET", "WAITING_FOR_SURPLUS"]
    assert result["actions"][1]["target_power_w"] == 2500


def test_dispatch_sheds_automatic_loads_when_battery_needs_charge():
    config = {"automation": {"enabled": True, "commissioned": True, "deye_map_verified": True,
                             "surplus_margin_w": 100, "decision_interval_seconds": 300},
              "loads": [{"id": "aqs", "name": "AQS", "control_type": "tuya_breaker",
                         "rated_power_w": 1500, "enabled": True, "automatic": True}]}
    current = {"pv_power_w": 4000, "load_power_w": 1000, "battery_soc_percent": 90,
               "battery_soc_source": "deye_reported",
               "battery_charge_headroom_kwh_to_maximum": 1, "battery_charge_power_w": 500,
               "battery_power_w": -500}
    result = energy_engine.build_dispatch_plan(current, config, sample_state="LIVE", telemetry_trust="OWNER_COMMISSIONED")
    assert result["state"] == "WAITING_FOR_BATTERY"
    assert result["actions"] == [{"load_id": "aqs", "name": "AQS", "state": "OFF_FOR_BATTERY",
                                  "target_power_w": 0, "control_type": "tuya_breaker", "requires_load_id": None}]
    discharging = {**current, "battery_charge_headroom_kwh_to_maximum": 0,
                   "battery_charge_power_w": 0, "battery_discharge_power_w": 250,
                   "battery_power_w": 250}
    result = energy_engine.build_dispatch_plan(discharging, config, sample_state="LIVE", telemetry_trust="OWNER_COMMISSIONED")
    assert result["state"] == "WAITING_FOR_BATTERY"


def test_forecast_guided_dispatch_respects_profile_actual_surplus_and_manual_override():
    config = {
        "automation": {"enabled": True, "commissioned": True, "deye_map_verified": True,
                       "surplus_margin_w": 100, "decision_interval_seconds": 300},
        "surplus_manager": {"enabled": True, "manual_override": False,
                            "minimum_potential_surplus_w": 800,
                            "battery_reserve_soc_percent": 70, "priority_profile": "tesla_home"},
        "loads": [
            {"id": "miner", "name": "Mineradora", "kind": "miner", "control_type": "antminer_braiins",
             "rated_power_w": 2500, "minimum_power_w": 800, "maximum_power_w": 2500,
             "priority": 1, "enabled": True, "automatic": True},
            {"id": "aqs", "name": "AQS", "kind": "water_heater", "control_type": "tuya_breaker",
             "rated_power_w": 1000, "priority": 2, "enabled": True, "automatic": True},
        ],
    }
    current = {"pv_power_w": 2200, "load_power_w": 1000, "battery_soc_percent": 85,
               "battery_soc_source": "deye_reported", "battery_charge_headroom_kwh_to_maximum": 0,
               "battery_charge_power_w": 0, "battery_discharge_power_w": 0, "battery_power_w": 0}
    home = energy_engine.build_dispatch_plan(current, config, sample_state="LIVE",
        telemetry_trust="OWNER_COMMISSIONED", forecast_surplus_w=5000)
    assert home["mode"] == "FORECAST_GUIDED"
    assert [action["state"] for action in home["actions"]] == ["ON", "STOP_FOR_TESLA_HOME"]
    assert home["potential_surplus_w"] == 5000
    assert home["actions"][0]["load_id"] == "aqs"

    detected = energy_engine.build_dispatch_plan(current, config, sample_state="LIVE",
        telemetry_trust="OWNER_COMMISSIONED", forecast_surplus_w=5000,
        tesla_presence={"state": "DETECTED"})
    assert detected["effective_priority_profile"] == "tesla_home"
    assert detected["actions"][0]["load_id"] == "aqs"

    not_detected = energy_engine.build_dispatch_plan(current, config, sample_state="LIVE",
        telemetry_trust="OWNER_COMMISSIONED", forecast_surplus_w=5000,
        tesla_presence={"state": "NOT_DETECTED"})
    assert not_detected["effective_priority_profile"] == "tesla_away"
    assert not_detected["actions"][0]["load_id"] == "miner"

    away_config = {**config, "surplus_manager": {**config["surplus_manager"], "priority_profile": "tesla_away"}}
    away = energy_engine.build_dispatch_plan(current, away_config, sample_state="LIVE",
        telemetry_trust="OWNER_COMMISSIONED", forecast_surplus_w=5000)
    assert away["actions"][0]["load_id"] == "miner"
    assert away["actions"][0]["target_power_w"] <= current["pv_power_w"] - current["load_power_w"] - 100

    custom_loads = [dict(item) for item in config["loads"]]
    custom_loads[0]["priority"], custom_loads[1]["priority"] = 1, 2
    custom_config = {**config, "loads": custom_loads,
                     "surplus_manager": {**config["surplus_manager"], "priority_profile": "custom"}}
    custom = energy_engine.build_dispatch_plan(current, custom_config, sample_state="LIVE",
        telemetry_trust="OWNER_COMMISSIONED", forecast_surplus_w=5000,
        tesla_presence={"state": "DETECTED"})
    assert custom["effective_priority_profile"] == "custom"
    assert custom["actions"][0]["load_id"] == "miner"

    low_battery = energy_engine.build_dispatch_plan({**current, "battery_soc_percent": 60}, config,
        sample_state="LIVE", telemetry_trust="OWNER_COMMISSIONED", forecast_surplus_w=5000)
    assert low_battery["state"] == "WAITING_FOR_BATTERY_RESERVE"
    assert [action["state"] for action in low_battery["actions"]] == ["STOP_FOR_BATTERY", "OFF_FOR_BATTERY"]

    manual = energy_engine.build_dispatch_plan(current,
        {**config, "surplus_manager": {**config["surplus_manager"], "manual_override": True}},
        sample_state="LIVE", telemetry_trust="OWNER_COMMISSIONED", forecast_surplus_w=5000)
    assert manual["state"] == "MANUAL_OVERRIDE"
    assert manual["actions"] == []


def test_forecast_guided_dispatch_fails_closed_without_forecast():
    config = {"automation": {"enabled": True, "commissioned": True, "deye_map_verified": True},
              "surplus_manager": {"enabled": True}}
    result = energy_engine.build_dispatch_plan(
        {"pv_power_w": 2000, "load_power_w": 500, "battery_soc_percent": 90,
         "battery_soc_source": "deye_reported", "battery_charge_headroom_kwh_to_maximum": 0,
         "battery_charge_power_w": 0, "battery_power_w": 0},
        config, sample_state="LIVE", telemetry_trust="OWNER_COMMISSIONED")
    assert result["state"] == "BLOCKED_FORECAST_UNAVAILABLE"
    assert result["actions"] == []


def test_energy_sampler_uses_response_latency_and_fivefold_backoff():
    from solarminer_gateway import app as gateway

    assert gateway._deye_poll_delay_for_latency(3) == 3
    assert gateway._deye_poll_delay_for_latency(4) == 4
    assert gateway._deye_failure_backoff_seconds(5) == 25
    assert gateway._deye_failure_backoff_seconds(10) == 50


def test_background_sampler_persists_snapshot_without_pwa_request(tmp_path, monkeypatch):
    from solarminer_gateway import app as gateway

    monkeypatch.setattr(gateway, "DB_PATH", tmp_path / "gateway.db")
    # The production startup initializes this schema before starting the
    # background sampler; this isolated test must do the same explicitly.
    with gateway.db() as conn:
        energy_registry.ensure_schema(conn)
    monkeypatch.setattr(gateway.hardware_integrations, "load_config", lambda: {"deye": {"host": "192.168.8.10", "port": 502, "unit_id": 1, "enabled": True}})
    monkeypatch.setattr(gateway.hardware_integrations, "read_deye", lambda _config: {
        "host": "192.168.8.10", "unit_id": 1, "connection_state": "mapped_registers_response",
        "model": "SUN-15K-SG05LP3-EU-SM2", "register_map": {"source": "test-map"},
        "metrics": [
            {"field": "pv_total_power", "value": 1234, "unit": "W", "category": "inversores", "label": "PV total", "register": 40673},
            {"field": "battery_soc", "value": 76, "unit": "%", "category": "baterias", "label": "SOC", "register": 40589},
        ],
    })

    async def stop_after_one_sample(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(gateway.asyncio, "sleep", stop_after_one_sample)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(gateway._energy_sampling_loop())
    with gateway.db() as conn:
        rows = conn.execute("SELECT field,value_json,trust FROM energy_readings ORDER BY field").fetchall()
    assert [(row[0], row[2]) for row in rows] == [("battery_soc", "LIVE_UNVERIFIED"), ("pv_total_power", "LIVE_UNVERIFIED")]

