#!/usr/bin/env python3
"""Safely update /etc/h2s-agent/agent.json without modifying existing credentials.

Preserves all existing identity/security/broker settings (cloud_url, db_url,
data_dir, key_store, tpm_tcti, require_tpm, package_public_key, mqtt,
cloud_mqtt, local_api_port) and ensures:
- Consumption devices (8..15) are present
- Production devices (29=SOLAR, 30=WIND, plus any PRODUCTION device_ids known
  from the cloud's policy.site in local PostgreSQL; stale 20/21 entries are
  removed unless present in cloud policy) are present on h2s/devices/<id>/status
- Theoretical renewable sources (solar + wind) are present in "sources"
- Battery (stock_id=1 on h2s/site4/battery/status) is present
- weather_topic is set to h2s/site4/weather/status
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path

DEFAULT_CONSUMPTION_IDS = (8, 9, 10, 11, 12, 13, 14, 15)
DEFAULT_PRODUCTION_IDS = (29, 30)
STALE_PRODUCTION_IDS = (20, 21)
DEFAULT_BATTERY_STATUS_TOPIC = "h2s/site4/battery/status"
DEFAULT_BATTERY_COMMAND_PREFIX = "h2s/site4/commands"
DEFAULT_SOURCES = [
    {
        "source_id": 29,
        "type": "solar",
        "surface_m2": 0.9091,
        "rendement_pv": 0.22,
        "puissance_nominale_w": 200.0,
    },
    {
        "source_id": 30,
        "type": "wind",
        "diametre_rotor_m": 1.2,
        "rendement_eolien": 0.35,
        "vent_demarrage_m_s": 3.0,
        "vent_arret_m_s": 25.0,
        "puissance_nominale_w": 200.0,
    },
]


def _discover_cloud_roles(db_url: str) -> dict[int, str]:
    """Read device roles synced from cloud (/api/agent/rules -> agent_kv.policy.site) if available."""
    if not db_url:
        return {}
    try:
        import psycopg

        with psycopg.connect(db_url, connect_timeout=3) as conn, conn.cursor() as cur:
            cur.execute("SELECT value FROM agent_kv WHERE key = 'policy.site'")
            row = cur.fetchone()
            if not row or not row[0]:
                return {}
            policy = json.loads(row[0]) if isinstance(row[0], str) else row[0]
            roles = (policy or {}).get("roles") or {}
            out: dict[int, str] = {}
            for k, role in roles.items():
                if isinstance(k, str) and k.startswith("device:"):
                    dev_str = k.split(":", 1)[1]
                    if dev_str.isdigit() and role in ("CONSUMPTION", "PRODUCTION"):
                        out[int(dev_str)] = role
            return out
    except Exception:  # noqa: BLE001 - best-effort DB lookup; any failure means no policy
        return {}


def _discover_cloud_stock_ids(db_url: str) -> list[int]:
    """Read synced battery stock_ids from local_battery_profiles when available."""
    if not db_url:
        return []
    try:
        import psycopg

        with psycopg.connect(db_url, connect_timeout=3) as conn, conn.cursor() as cur:
            cur.execute("SELECT stock_id FROM local_battery_profiles WHERE stock_id IS NOT NULL ORDER BY stock_id")
            return [int(row[0]) for row in cur.fetchall() if row and row[0] is not None]
    except Exception:  # noqa: BLE001 - best-effort DB lookup
        return []


def _resolve_default_stock_id(explicit_stock_id: int | None, db_url: str) -> int:
    if explicit_stock_id is not None:
        return int(explicit_stock_id)
    env_val = os.getenv("BATTERY_STOCK_ID", "").strip()
    if env_val.isdigit():
        return int(env_val)
    collector_env = Path(os.getenv("H2S_COLLECTOR_ENV", "/etc/h2s-edge/collector.env"))
    with contextlib.suppress(OSError, UnicodeDecodeError):
        if collector_env.is_file() and os.access(collector_env, os.R_OK):
            for line in collector_env.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped.startswith("BATTERY_STOCK_ID="):
                    val = stripped.split("=", 1)[1].strip().strip("'\"")
                    if val.isdigit():
                        return int(val)
    cloud_stocks = _discover_cloud_stock_ids(db_url)
    if cloud_stocks:
        return cloud_stocks[0]
    return 1


def update_agent_json(config_path: Path, *, stock_id: int | None = None) -> dict:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    db_url = raw.get("db_url", "")
    cloud_roles = _discover_cloud_roles(db_url)
    default_stock_id = _resolve_default_stock_id(stock_id, db_url)

    existing_devices = list(raw.get("devices") or [])
    by_id: dict[int, dict] = {}
    for d in existing_devices:
        if isinstance(d, dict) and d.get("device_id") is not None:
            dev_id = int(d["device_id"])
            by_id[dev_id] = dict(d)

    for dev_id in DEFAULT_CONSUMPTION_IDS:
        role = cloud_roles.get(dev_id, "CONSUMPTION")
        if dev_id not in by_id:
            by_id[dev_id] = {
                "device_id": dev_id,
                "kind": "h2s_json",
                "topic": f"h2s/devices/{dev_id}/status",
                "role": role,
            }
        else:
            by_id[dev_id].setdefault("kind", "h2s_json")
            by_id[dev_id].setdefault("topic", f"h2s/devices/{dev_id}/status")
            by_id[dev_id]["role"] = cloud_roles.get(dev_id, by_id[dev_id].get("role", "CONSUMPTION"))

    for stale_id in STALE_PRODUCTION_IDS:
        if stale_id not in cloud_roles:
            by_id.pop(stale_id, None)

    prod_ids = set(DEFAULT_PRODUCTION_IDS) | {dev_id for dev_id, role in cloud_roles.items() if role == "PRODUCTION"}
    for dev_id in sorted(prod_ids):
        if dev_id not in by_id:
            by_id[dev_id] = {
                "device_id": dev_id,
                "kind": "h2s_json",
                "topic": f"h2s/devices/{dev_id}/status",
                "role": "PRODUCTION",
            }
        else:
            by_id[dev_id]["role"] = "PRODUCTION"
            if by_id[dev_id].get("kind") == "h2s_json":
                by_id[dev_id].setdefault("topic", f"h2s/devices/{dev_id}/status")

    raw["devices"] = [by_id[k] for k in sorted(by_id)]

    if not raw.get("batteries"):
        raw["batteries"] = [
            {
                "stock_id": default_stock_id,
                "status_topic": DEFAULT_BATTERY_STATUS_TOPIC,
                "command_prefix": DEFAULT_BATTERY_COMMAND_PREFIX,
            }
        ]
    else:
        repaired_batteries = []
        raw_batteries = [e for e in raw["batteries"] if isinstance(e, dict)]
        for entry in raw_batteries:
            item = dict(entry)
            if stock_id is not None and len(raw_batteries) == 1:
                item["stock_id"] = int(stock_id)
            elif item.get("stock_id") is None:
                item["stock_id"] = default_stock_id
            if not str(item.get("status_topic") or "").strip():
                item["status_topic"] = DEFAULT_BATTERY_STATUS_TOPIC
            if not str(item.get("command_prefix") or "").strip():
                item["command_prefix"] = DEFAULT_BATTERY_COMMAND_PREFIX
            repaired_batteries.append(item)
        raw["batteries"] = repaired_batteries or [
            {
                "stock_id": default_stock_id,
                "status_topic": DEFAULT_BATTERY_STATUS_TOPIC,
                "command_prefix": DEFAULT_BATTERY_COMMAND_PREFIX,
            }
        ]

    raw["sources"] = DEFAULT_SOURCES

    if not raw.get("weather_topic"):
        raw["weather_topic"] = "h2s/site4/weather/status"

    if not raw.get("cloud_mqtt"):
        raw["cloud_mqtt"] = {
            "host": "mqtt.dev.h2splug.com",
            "port": 8883,
            "tls": True,
            "password_file": "/etc/h2s-agent/mqtt.secret",
        }

    config_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return raw


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default="/etc/h2s-agent/agent.json",
        help="Path to agent.json (default: /etc/h2s-agent/agent.json)",
    )
    parser.add_argument(
        "--stock-id",
        type=int,
        default=None,
        help="Optional battery stock_id to enforce (otherwise preserves existing or reads BATTERY_STOCK_ID)",
    )
    args = parser.parse_args()
    path = Path(args.config)
    if not path.exists():
        print(f"Config file not found: {path}", file=sys.stderr)
        return 1
    updated = update_agent_json(path, stock_id=args.stock_id)
    prod = [d["device_id"] for d in updated.get("devices", []) if d.get("role") == "PRODUCTION"]
    cons = [d["device_id"] for d in updated.get("devices", []) if d.get("role") == "CONSUMPTION"]
    batteries_summary = [
        {
            "stock_id": b.get("stock_id"),
            "status_topic": b.get("status_topic"),
            "command_prefix": b.get("command_prefix"),
        }
        for b in updated.get("batteries", [])
    ]
    print(
        f"Updated {path}: consumption={cons}, production={prod}, "
        f"batteries={batteries_summary}, "
        f"weather_topic={updated.get('weather_topic')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
