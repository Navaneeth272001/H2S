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
