#!/usr/bin/env python3
"""On-demand simulated SoC scenario replayer for H2S testing.

Supports two modes:
- ``override`` (default): publishes to ``h2s/site4/battery/soc_override`` so
  ``h2s-collector.service`` applies the injected SoC immediately and holds it
  without needing to pause the collector.
- ``direct``: publishes H2S gateway JSON directly to ``h2s/site4/battery/status``
  (for standalone agent testing when the collector is stopped).

Examples:
    # Live SoC injection without pausing h2s-collector.service
    python3 H2S_Shelly_RPi/tools/replay_soc.py --soc 18.0 --power-discharge 150

    # Live SoC sequence (one step every 5 seconds, held for 120 s each)
    python3 H2S_Shelly_RPi/tools/replay_soc.py --sequence 90,70,45,18,12 --interval 5

    # Replay a JSON or CSV scenario file
    python3 H2S_Shelly_RPi/tools/replay_soc.py --file scenario.json --interval 2

    # Release override hold and resume normal physics
    python3 H2S_Shelly_RPi/tools/replay_soc.py --clear
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Load collector env defaults (/etc/h2s-edge/collector.env or H2S_Shelly_RPi/.env) when available
_RPI_DIR = Path(__file__).resolve().parents[1]
if str(_RPI_DIR) not in sys.path:
    sys.path.insert(0, str(_RPI_DIR))


def load_collector_env(env_file: str | Path | None = None) -> None:
    """Load non-overriding defaults from collector.env or local .env when readable."""
    try:
        from dotenv import load_dotenv
    except Exception:
        return

    candidates: list[Path] = []
    if env_file:
        candidates.append(Path(env_file))
    env_hint = os.getenv("H2S_COLLECTOR_ENV", "").strip()
    if env_hint:
        candidates.append(Path(env_hint))
    candidates.append(Path("/etc/h2s-edge/collector.env"))
    candidates.append(_RPI_DIR / ".env")

    for candidate in candidates:
        try:
            if candidate.is_file() and os.access(candidate, os.R_OK):
                load_dotenv(candidate, override=False)
        except Exception:
            continue


load_collector_env()


def build_battery_payload(
    soc_pct: float,
    *,
    stock_id: int = 1,
    power_charge_w: float = 0.0,
    power_discharge_w: float = 0.0,
    voltage_v: float | None = None,
    current_a: float | None = None,
    temperature_c: float | None = None,
    action: str | None = None,
    timestamp: str | None = None,
    voltage_nominal: float = 36.0,
    max_power_w: float = 1000.0,
) -> dict[str, Any]:
    """Build a valid H2S battery status payload matching ``parsers.h2s_battery``."""
    soc = max(0.0, min(100.0, float(soc_pct)))
    p_chg = max(0.0, float(power_charge_w))
    p_dis = max(0.0, float(power_discharge_w))

    if action is None:
        if p_chg > 0 and p_chg >= p_dis:
            action = "CHARGE"
        elif p_dis > 0:
            action = "DISCHARGE"
        else:
            action = "STANDBY"
    else:
        action = str(action).upper().strip()

    if voltage_v is None:
        soc_ratio = soc / 100.0
        ocv = (voltage_nominal - 3.0) + (soc_ratio * 5.6)
        droop = (p_dis / max(1.0, max_power_w)) * 0.8
        boost = (p_chg / max(1.0, max_power_w)) * 0.8
        voltage_v = ocv - droop + boost

    active_power = max(p_chg, p_dis)
    if current_a is None:
        current_a = active_power / max(1.0, float(voltage_v))
    if temperature_c is None:
        temperature_c = 21.5 + (active_power / max(1.0, max_power_w)) * 7.5

    ts = timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "timestamp": ts,
        "stock_id": int(stock_id),
        "soc_pct": round(soc, 2),
        "power_charge_w": round(p_chg, 1),
        "power_discharge_w": round(p_dis, 1),
        "voltage_v": round(float(voltage_v), 1),
        "current_a": round(float(current_a), 3),
        "temperature_c": round(float(temperature_c), 1),
        "is_simulated": True,
        "action": action,
    }


def _optional_float(row: dict[str, Any], key: str) -> float | None:
    val = row.get(key)
    if val is None or str(val).strip() == "":
        return None
    return float(val)


def load_scenario_file(path: Path) -> list[dict[str, Any]]:
    """Load scenario steps from a JSON array or CSV file."""
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "steps" in data:
            data = data["steps"]
        if not isinstance(data, list) or not data:
            raise ValueError("JSON scenario must be a non-empty list of step objects (or {'steps': [...]})")
        return [dict(item) for item in data]

    if suffix == ".csv":
        with path.open(encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            steps = [dict(row) for row in reader if any(str(v or "").strip() for v in row.values())]
        if not steps:
            raise ValueError("CSV scenario file has no data rows")
        return steps

    raise ValueError(f"Unsupported scenario file extension {suffix!r}; use .json or .csv")


def steps_from_args(args: argparse.Namespace) -> list[dict[str, Any]]:
    if getattr(args, "clear", False):
        return [{"clear": True}]
    if args.file:
        return load_scenario_file(Path(args.file))
    if args.sequence:
        values = [float(x.strip()) for x in args.sequence.split(",") if x.strip()]
        if not values:
            raise ValueError("--sequence must contain at least one numeric SoC value")
        return [
            {
                "soc_pct": v,
                "power_charge_w": args.power_charge,
                "power_discharge_w": args.power_discharge,
                "action": args.action,
            }
            for v in values
        ]
    if args.soc is not None:
        return [
            {
                "soc_pct": args.soc,
                "power_charge_w": args.power_charge,
                "power_discharge_w": args.power_discharge,
                "action": args.action,
            }
        ]
    raise ValueError("Specify one of --soc, --sequence, or --file")


def publish_steps(
    steps: list[dict[str, Any]],
    *,
    topic: str,
    stock_id: int,
    host: str,
    port: int,
    username: str | None,
    password: str | None,
    interval_s: float,
    mode: str = "override",
    hold_s: float = 120.0,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Build and publish all scenario steps; returns the list of payloads sent."""
    client = None
    if not dry_run:
        import paho.mqtt.client as mqtt

        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"h2s-soc-replay-{os.getpid()}",
            protocol=mqtt.MQTTv5,
        )
        if username:
            client.username_pw_set(username, password)
        client.connect(host, port, keepalive=30)
        client.loop_start()

    published: list[dict[str, Any]] = []
    try:
        for idx, step in enumerate(steps):
            if step.get("clear"):
                payload: dict[str, Any] = {"clear": True}
            else:
                soc_raw = step.get("soc_pct") if step.get("soc_pct") is not None else step.get("soc")
                if soc_raw is None or str(soc_raw).strip() == "":
                    raise ValueError(f"Scenario step {idx} is missing soc_pct")
                payload = build_battery_payload(
                    soc_pct=float(soc_raw),
                    stock_id=int(step.get("stock_id") or stock_id),
                    power_charge_w=float(_optional_float(step, "power_charge_w") or 0.0),
                    power_discharge_w=float(_optional_float(step, "power_discharge_w") or 0.0),
                    voltage_v=_optional_float(step, "voltage_v"),
                    current_a=_optional_float(step, "current_a"),
                    temperature_c=_optional_float(step, "temperature_c"),
                    action=step.get("action") or None,
                    timestamp=step.get("timestamp") or None,
                )
                if mode == "override":
                    step_hold = _optional_float(step, "hold_s")
                    payload["hold_s"] = hold_s if step_hold is None else max(0.0, step_hold)
            encoded = json.dumps(payload)
            if dry_run:
                print(f"[DRY-RUN {idx + 1}/{len(steps)}] {topic} -> {encoded}")
            else:
                assert client is not None
                info = client.publish(topic, encoded, qos=1)
                info.wait_for_publish(timeout=5)
                if payload.get("clear"):
                    print(f"[{idx + 1}/{len(steps)}] Published clear to {topic}")
                else:
                    print(f"[{idx + 1}/{len(steps)}] Published to {topic}: soc_pct={payload['soc_pct']}% action={payload['action']}")
            published.append(payload)

            delay = _optional_float(step, "wait_s")
            wait_s = interval_s if delay is None else max(0.0, delay)
            if idx + 1 < len(steps) and wait_s > 0:
                time.sleep(wait_s)
    finally:
        if client is not None:
            client.loop_stop()
            client.disconnect()

    return published


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--soc", type=float, help="Single SoC percentage to inject (0..100)")
    source.add_argument("--sequence", help="Comma-separated SoC values to replay, e.g. 90,60,30,15")
    source.add_argument("--file", help="Path to a .json or .csv scenario file")
    source.add_argument("--clear", action="store_true", help="Clear active SoC override hold and resume normal physics")

    parser.add_argument(
        "--mode",
        choices=("override", "direct"),
        default="override",
        help="override = live collector override topic (no pause needed); direct = battery/status topic",
    )
    parser.add_argument("--hold-s", type=float, default=120.0, help="Seconds to hold injected SoC in override mode (default: 120)")
    parser.add_argument("--power-charge", type=float, default=0.0, help="Charge power in W (for --soc/--sequence)")
    parser.add_argument("--power-discharge", type=float, default=0.0, help="Discharge power in W (for --soc/--sequence)")
    parser.add_argument("--action", choices=("CHARGE", "DISCHARGE", "STANDBY"), default=None, help="Explicit battery action")
    parser.add_argument("--interval", type=float, default=2.0, help="Seconds between scenario steps (default: 2.0)")

    parser.add_argument("--env-file", default=None, help="Optional collector.env / .env file to load defaults from")
    parser.add_argument("--stock-id", type=int, default=int(os.getenv("BATTERY_STOCK_ID", "1")))
    parser.add_argument("--topic", default=None, help="Override target MQTT topic")
    parser.add_argument("--host", default=os.getenv("MQTT_BROKER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("MQTT_BROKER_PORT", "1883")))
    parser.add_argument("--username", default=os.getenv("MQTT_USER", "h2s-agent"))
    parser.add_argument("--password", default=os.getenv("MQTT_PASSWORD", ""))
    parser.add_argument("--dry-run", action="store_true", help="Print payloads without connecting to MQTT")
    return parser


def main(argv: list[str] | None = None) -> int:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=None)
    pre_args, _ = pre.parse_known_args(argv)
    load_collector_env(pre_args.env_file)

    parser = build_parser()
    args = parser.parse_args(argv)
    steps = steps_from_args(args)
    default_topic = (
        os.getenv("MQTT_TOPIC_BATTERY_SOC_OVERRIDE", "h2s/site4/battery/soc_override")
        if args.mode == "override"
        else os.getenv("MQTT_TOPIC_BATTERY_STATUS", "h2s/site4/battery/status")
    )
    publish_steps(
        steps,
        topic=args.topic or default_topic,
        stock_id=args.stock_id,
        host=args.host,
        port=args.port,
        username=args.username or None,
        password=args.password or None,
        interval_s=max(0.0, args.interval),
        mode=args.mode,
        hold_s=max(0.0, args.hold_s),
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
