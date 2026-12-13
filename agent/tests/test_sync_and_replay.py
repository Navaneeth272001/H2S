"""Tests for sync_agent_config.py (command_prefix repair) and replay_soc.py (SoC scenario replay)."""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT / "agent", ROOT / "agent" / "tools", ROOT / "H2S_Shelly_RPi", ROOT / "H2S_Shelly_RPi" / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import replay_soc
import sync_agent_config
from h2s_agent import config as agent_config
from h2s_agent import parsers


def test_sync_agent_config_repairs_missing_and_null_command_prefix(tmp_path: Path) -> None:
    cfg = tmp_path / "agent.json"
    cfg.write_text(
        json.dumps(
            {
                "cloud_url": "https://dev.h2splug.com",
                "db_url": "postgresql://h2s_agent:pass@127.0.0.1:5432/h2s_agent",
                "data_dir": "/var/lib/h2s-agent",
                "batteries": [
                    {"stock_id": 1, "status_topic": "h2s/site4/battery/status", "command_prefix": None},
                    {"stock_id": 2, "status_topic": "", "command_prefix": "   "},
                ],
            }
        ),
        encoding="utf-8",
    )

    updated = sync_agent_config.update_agent_json(cfg)
    assert updated["batteries"] == [
        {
            "stock_id": 1,
            "status_topic": "h2s/site4/battery/status",
            "command_prefix": "h2s/site4/commands",
        },
        {
            "stock_id": 2,
            "status_topic": "h2s/site4/battery/status",
            "command_prefix": "h2s/site4/commands",
        },
    ]

    # Must also pass h2s_agent.config.load cleanly
    loaded = agent_config.load(cfg)
    assert len(loaded.batteries) == 2
    assert loaded.batteries[0].command_prefix == "h2s/site4/commands"
    assert loaded.batteries[1].command_prefix == "h2s/site4/commands"


def test_sync_agent_config_preserves_custom_command_prefix(tmp_path: Path) -> None:
    cfg = tmp_path / "agent.json"
    cfg.write_text(
        json.dumps(
            {
                "cloud_url": "https://dev.h2splug.com",
                "db_url": "postgresql://h2s_agent:pass@127.0.0.1:5432/h2s_agent",
                "batteries": [
                    {
                        "stock_id": 7,
                        "status_topic": "h2s/site9/battery/status",
                        "command_prefix": "h2s/site9/commands",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    updated = sync_agent_config.update_agent_json(cfg)
    assert updated["batteries"] == [
        {
            "stock_id": 7,
            "status_topic": "h2s/site9/battery/status",
            "command_prefix": "h2s/site9/commands",
        }
    ]


def test_replay_soc_payload_is_accepted_by_h2s_agent_parser(tmp_path: Path) -> None:
    scenario_json = tmp_path / "scenario.json"
    scenario_json.write_text(
        json.dumps(
            [
                {"soc_pct": 88.0, "power_discharge_w": 150.0, "wait_s": 0},
                {"soc_pct": 14.5, "power_charge_w": 180.0, "wait_s": 0},
            ]
        ),
        encoding="utf-8",
    )
    steps = replay_soc.load_scenario_file(scenario_json)
    payloads = replay_soc.publish_steps(
        steps,
        topic="h2s/site4/battery/status",
        stock_id=1,
        host="127.0.0.1",
        port=1883,
        username=None,
        password=None,
        interval_s=0.0,
        dry_run=True,
    )
    assert len(payloads) == 2
    assert payloads[0]["action"] == "DISCHARGE"
    assert payloads[1]["action"] == "CHARGE"

    now = dt.datetime.now(dt.timezone.utc)
    for payload in payloads:
        readings = parsers.h2s_battery(1, json.dumps(payload).encode("utf-8"), now)
        by_type = {r.data_type: r.value for r in readings}
        assert by_type["soc_pct"] == payload["soc_pct"]
        assert all(r.is_simulated for r in readings)


def test_replay_soc_csv_and_sequence(tmp_path: Path) -> None:
    scenario_csv = tmp_path / "scenario.csv"
    scenario_csv.write_text(
        "soc_pct,power_charge_w,power_discharge_w,wait_s\n90,0,200,0\n20,120,0,0\n",
        encoding="utf-8",
    )
    steps = replay_soc.load_scenario_file(scenario_csv)
    assert len(steps) == 2
    assert float(steps[0]["soc_pct"]) == 90.0
    assert float(steps[1]["power_charge_w"]) == 120.0

    rc = replay_soc.main(["--sequence", "85,40,15", "--interval", "0", "--dry-run"])
    assert rc == 0
    assert replay_soc.main(["--clear", "--dry-run"]) == 0


def test_battery_manager_live_soc_override_hold_and_clear() -> None:
    from src.battery import BatteryManager

    t0 = dt.datetime(2026, 12, 10, 10, 0, tzinfo=dt.timezone.utc)
    bm = BatteryManager(initial_soc=85.0, capacity_wh=1000.0)
    bm.set_soc_override(22.5, hold_s=120.0, action="DISCHARGE", power_discharge_w=180.0, now=t0)

    # During hold window, physics loop keeps injected SoC steady
    r1 = bm.update(active_load_w=400.0, dt_seconds=60.0, timestamp=t0 + dt.timedelta(seconds=60))
    assert r1.soc_pct == 22.5
    assert r1.power_discharge_w == 180.0
    assert r1.is_simulated is True

    # After clear, normal physics resumes from 22.5%
    bm.clear_soc_override()
    r2 = bm.update(active_load_w=400.0, action="DISCHARGE", dt_seconds=360.0, timestamp=t0 + dt.timedelta(seconds=420))
    assert r2.soc_pct < 22.5


def test_battery_manager_update_async_holds_soc_override_with_physical_driver(monkeypatch) -> None:
    import asyncio
    import pytest
    import src.battery as battery_mod

    monkeypatch.setattr(battery_mod, "BATTERY_SOURCE", "socketry")

    class FakeJackeryDriver:
        def __init__(self) -> None:
            self.calls = 0

        async def read_battery(self) -> dict[str, float]:
            self.calls += 1
            return {
                "soc_pct": 14.0,
                "power_charge_w": 0.0,
                "power_discharge_w": 0.0,
                "voltage_v": 230.0,
                "current_a": 0.0,
                "temperature_c": 22.0,
            }

    t0 = dt.datetime(2026, 12, 13, 10, 0, tzinfo=dt.timezone.utc)
    bm = battery_mod.BatteryManager(
        stock_id=3,
        initial_soc=50.0,
        capacity_wh=1000.0,
        voltage_nominal=36.0,
        max_power_w=1000.0,
    )
    fake_driver = FakeJackeryDriver()
    bm._physical_driver = fake_driver

    # Baseline physical read before override
    r0 = asyncio.run(bm.update_async(timestamp=t0))
    assert r0 is not None
    assert r0.stock_id == 3
    assert r0.soc_pct == 14.0
    assert r0.is_simulated is False
    assert fake_driver.calls == 1

    # Inject live SoC override during physical bench testing
    bm.set_soc_override(75.0, hold_s=120.0, action="DISCHARGE", power_discharge_w=250.0, now=t0)
    r_imm = bm.build_override_reading(timestamp=t0)
    assert r_imm.stock_id == 3
    assert r_imm.soc_pct == 75.0
    assert r_imm.power_discharge_w == 250.0
    assert r_imm.action == "DISCHARGE"
    assert r_imm.is_simulated is True
    # Hand-derived: OCV = (36 - 3) + 0.75 * 5.6 = 37.2 V; droop = (250 / 1000) * 0.8 = 0.2 V -> 37.0 V
    assert round(r_imm.voltage_v, 1) == 37.0

    # 60s later, update_async must hold the override and NOT overwrite with physical 14%
    r_held = asyncio.run(bm.update_async(timestamp=t0 + dt.timedelta(seconds=60)))
    assert r_held is not None
    assert r_held.soc_pct == 75.0
    assert r_held.is_simulated is True
    assert fake_driver.calls == 1

    # Clearing override immediately restores physical Jackery reads (and fail-closed sync update())
    bm.clear_soc_override()
    r_resumed = asyncio.run(bm.update_async(timestamp=t0 + dt.timedelta(seconds=65)))
    assert r_resumed is not None
    assert r_resumed.soc_pct == 14.0
    assert r_resumed.is_simulated is False
    assert fake_driver.calls == 2

    with pytest.raises(RuntimeError):
        bm.update(timestamp=t0 + dt.timedelta(seconds=70))


def test_replay_soc_loads_collector_env_file(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / "collector.env"
    env_file.write_text(
        "BATTERY_STOCK_ID=3\n"
        "MQTT_USER=h2s-edge-local\n"
        "MQTT_PASSWORD=local-secret\n"
        "MQTT_TOPIC_BATTERY_SOC_OVERRIDE=h2s/site4/battery/soc_override\n",
        encoding="utf-8",
    )
    for key in ("BATTERY_STOCK_ID", "MQTT_USER", "MQTT_PASSWORD", "MQTT_TOPIC_BATTERY_SOC_OVERRIDE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("H2S_COLLECTOR_ENV", str(env_file))

    replay_soc.load_collector_env()
    parser = replay_soc.build_parser()
    args = parser.parse_args(["--soc", "65.0", "--dry-run"])
    assert args.stock_id == 3
    assert args.username == "h2s-edge-local"
    assert args.password == "local-secret"


def test_sync_agent_config_supports_battery_stock_id_override_and_env(tmp_path: Path, monkeypatch) -> None:
    # 1. Missing batteries array defaults to BATTERY_STOCK_ID from environment (e.g. 3)
    monkeypatch.setenv("BATTERY_STOCK_ID", "3")
    cfg_new = tmp_path / "agent_new.json"
    cfg_new.write_text(
        json.dumps(
            {
                "cloud_url": "https://dev.h2splug.com",
                "db_url": "postgresql://h2s_agent:pass@127.0.0.1:5432/h2s_agent",
            }
        ),
        encoding="utf-8",
    )
    updated_new = sync_agent_config.update_agent_json(cfg_new)
    assert updated_new["batteries"] == [
        {
            "stock_id": 3,
            "status_topic": "h2s/site4/battery/status",
            "command_prefix": "h2s/site4/commands",
        }
    ]

    # 2. Explicit stock_id override updates existing single-battery entry to 3
    cfg_existing = tmp_path / "agent_existing.json"
    cfg_existing.write_text(
        json.dumps(
            {
                "cloud_url": "https://dev.h2splug.com",
                "db_url": "postgresql://h2s_agent:pass@127.0.0.1:5432/h2s_agent",
                "batteries": [
                    {
                        "stock_id": 1,
                        "status_topic": "h2s/site4/battery/status",
                        "command_prefix": "h2s/site4/commands",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    updated_existing = sync_agent_config.update_agent_json(cfg_existing, stock_id=3)
    assert updated_existing["batteries"][0]["stock_id"] == 3


def test_mqtt_publisher_routes_soc_override_when_battery_source_is_auto_or_socketry(monkeypatch) -> None:
    import types
    import src.mqtt_publisher as pub_mod

    monkeypatch.setattr(pub_mod, "BATTERY_SOURCE", "socketry")
    monkeypatch.setattr(pub_mod, "BATTERY_SOC_OVERRIDE_ENABLED", True, raising=False)
    monkeypatch.setattr(pub_mod, "MQTT_TOPIC_BATTERY_SOC_OVERRIDE", "h2s/site4/battery/soc_override")

    subscribed: list[tuple[str, int]] = []

    class FakeClient:
        def subscribe(self, topic: str, qos: int = 1) -> None:
            subscribed.append((topic, qos))

    pub_mod._on_connect(FakeClient(), None, None, 0)
    assert ("h2s/site4/battery/soc_override", 1) in subscribed

    received: list[dict] = []
    pub_mod.set_soc_override_callback(lambda data: received.append(data))
    msg = types.SimpleNamespace(
        topic="h2s/site4/battery/soc_override",
        payload=json.dumps({"soc_pct": 80.0, "hold_s": 60.0}).encode("utf-8"),
    )
    pub_mod._on_message(FakeClient(), None, msg)
    assert received == [{"soc_pct": 80.0, "hold_s": 60.0}]



