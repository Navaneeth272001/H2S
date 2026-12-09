"""Outil de diagnostic et vérification de bout en bout sur Raspberry Pi (Jalon 3 — Points 1, 2 et 3).

S'exécute directement sur le Raspberry Pi (contre PostgreSQL local ``postgresql://h2s_agent:...@127.0.0.1:5432/h2s_agent``
et ``/etc/h2s-agent/agent.json``) ou en mode auto-test hors-ligne (``--self-test``).

Utilisation sur le Raspberry Pi :
    sudo -u h2s-agent /opt/h2s-agent/venv/bin/python /opt/h2s-agent/tools/verify_e2e_pipeline.py --config /etc/h2s-agent/agent.json
    # Ou en mode auto-test :
    PYTHONPATH=agent:H2S_Shelly_RPi python3 agent/tools/verify_e2e_pipeline.py --self-test
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT / "agent", ROOT / "H2S_Shelly_RPi"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from h2s_agent import config as agent_config
from h2s_agent import energy_calculator, local_policy, rules
from h2s_agent.collector import Collector
from h2s_agent.crypto import SoftwareKeyStore, b64url
from h2s_agent.decisions import DecisionManager, Identity
from h2s_agent.live import LivePublisher
from h2s_agent.storage import Database, migrate
from src.battery import BatteryManager
from src.mqtt_publisher import verify_agent_command_signature
from src.renewable import ProductionSimulator


class InMemoryBroker:
    """Courtier MQTT en mémoire reliant DecisionManager, Collector et H2S_Shelly_RPi."""

    def __init__(self) -> None:
        self.published: list[tuple[str, str, int, bool]] = []
        self.retained: dict[str, str] = {}

    def publish(self, topic: str, payload: str, qos: int = 1, retain: bool = False) -> bool:
        self.published.append((topic, payload, qos, retain))
        if retain:
            self.retained[topic] = payload
        return True


class InMemoryBuffer:
    """Tampon mémoire reproduisant l'interface de h2s_agent.buffer.Buffer."""

    def __init__(self) -> None:
        self.items: list[dict] = []

    def push(
        self,
        kind: str,
        payload: dict,
        at: dt.datetime,
        now: dt.datetime | None = None,
        message_id: str | None = None,
        **kwargs,
    ) -> str:
        mid = message_id or f"msg-{len(self.items) + 1}"
        self.items.append({"id": mid, "kind": kind, "payload": payload, "at": at})
        return mid


class InMemoryStateDB:
    """Adaptateur SQL en mémoire reproduisant le schéma PostgreSQL du Raspberry Pi pour --self-test."""

    def __init__(self) -> None:
        self.measurements: list[dict] = []
        self.aggregated: list[dict] = []
        self.decision_cache: dict[str, dict] = {}
        self.local_decisions: list[dict] = []
        self.local_commands: list[dict] = []
        self.security_rules: list[dict] = [
            {"stock_id": 1, "rule_code": "SEC2", "threshold_value": 15.0, "is_active": True},
            {"stock_id": 1, "rule_code": "SEC3", "threshold_value": 95.0, "is_active": True},
            {"stock_id": 1, "rule_code": "SEC4", "threshold_value": 200.0, "is_active": True},
            {"stock_id": 1, "rule_code": "SEC5", "threshold_value": 500.0, "is_active": True},
            {"stock_id": 1, "rule_code": "SEC6", "threshold_value": 60.0, "is_active": True},
        ]
        self.battery_profiles: dict[int, dict] = {
            1: {"stock_id": 1, "capacity_wh": 1000.0, "soc_min": 15.0, "soc_max": 95.0}
        }
        self._result: list[dict] = []
        self.rowcount: int = 0

    @contextlib.contextmanager
    def tx(self):
        yield self

    def execute(self, sql: str, params: tuple = ()) -> None:
        s = " ".join(sql.split())
        self._result = []
        self.rowcount = 1
        if s.startswith("INSERT INTO local_measurements"):
            is_sim = False
            if len(params) == 10:
                _, device_id, device_type, data_type, value, unit, ts, _, quality, is_sim = params
            elif len(params) == 9:
                _, device_id, device_type, data_type, value, unit, ts, _, quality = params
            else:
                device_id, device_type, data_type, value, unit, ts, quality = params
            self.measurements.append(
                {
                    "device_id": device_id,
                    "device_type": device_type,
                    "data_type": data_type,
                    "value": float(value),
                    "unit": unit,
                    "measurement_timestamp": ts,
                    "data_quality": quality,
                    "is_simulated": bool(is_sim),
                }
            )
        elif "SELECT max(period_end) AS last FROM local_aggregated" in s:
            period = "5min" if "'5min'" in s else "1h"
            ends = [a["period_end"] for a in self.aggregated if a["aggregation_period"] == period]
            self._result = [{"last": max(ends) if ends else None}]
        elif "FROM local_measurements WHERE device_type IN ('device', 'weather')" in s:
            start, end = params
            buckets: dict[tuple, list[dict]] = {}
            for m in self.measurements:
                if m["device_type"] in ("device", "weather") and start <= m["measurement_timestamp"] < end:
                    ts = m["measurement_timestamp"]
                    w = ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)
                    buckets.setdefault((m["device_id"], m["device_type"], m["data_type"], w), []).append(m)
            rows = []
            for (dev_id, dev_type, dtype, w), vals in sorted(
                buckets.items(), key=lambda x: (x[0][3], x[0][0], x[0][2])
            ):
                v_list = [r["value"] for r in vals]
                rows.append(
                    {
                        "device_id": dev_id,
                        "device_type": dev_type,
                        "data_type": dtype,
                        "w": w,
                        "avg": sum(v_list) / len(v_list),
                        "sum": sum(v_list),
                        "min": min(v_list),
                        "max": max(v_list),
                        "n": len(v_list),
                        "estimated": any(r["data_quality"] != "OK" for r in vals),
                        "simulated": any(r.get("is_simulated", False) for r in vals),
                    }
                )
            self._result = rows
        elif "AND data_type IN ('energy_total_wh', 'energy_injected_total_wh')" in s:
            start_lb, end = params
            rows = [
                {
                    "device_id": m["device_id"],
                    "data_type": m["data_type"],
                    "at": m["measurement_timestamp"],
                    "value": m["value"],
                }
                for m in sorted(self.measurements, key=lambda r: (r["device_id"], r["measurement_timestamp"]))
                if m["device_type"] == "device"
                and m["data_type"] in ("energy_total_wh", "energy_injected_total_wh")
                and start_lb <= m["measurement_timestamp"] < end
            ]
            self._result = rows
        elif s.startswith("INSERT INTO local_aggregated"):
            if "'5min'" in s:
                is_sim = False
                if len(params) == 10:
                    site, dev_id, dtype, avg_v, min_v, max_v, n, w_start, w_end, is_sim = params
                elif len(params) == 9:
                    site, dev_id, dtype, avg_v, min_v, max_v, n, w_start, w_end = params
                else:
                    site, w_start, w_end = params
                    dev_id, dtype, avg_v, min_v, max_v, n = "-", "-", 0.0, 0.0, 0.0, 0
                self.aggregated.append(
                    {
                        "site_id": site,
                        "device_id": dev_id,
                        "data_type": dtype,
                        "aggregation_period": "5min",
                        "period_start": w_start,
                        "period_end": w_end,
                        "avg_value": avg_v,
                        "min_value": min_v,
                        "max_value": max_v,
                        "sample_count": n,
                        "is_simulated": bool(is_sim),
                    }
                )
            elif "'1h'" in s:
                site, start, end = params
                buckets = {}
                for m in self.measurements:
                    if start <= m["measurement_timestamp"] < end:
                        if "'energy_total_wh'" in s and m["data_type"] != "energy_total_wh":
                            continue
                        if "'energy_total_wh'" not in s and m["data_type"] == "energy_total_wh":
                            continue
                        ts = m["measurement_timestamp"]
                        w = ts.replace(minute=0, second=0, microsecond=0)
                        buckets.setdefault((m["device_id"], m["data_type"], w), []).append(m["value"])
                for (dev_id, dtype, w), vals in buckets.items():
                    is_counter = "'energy_total_wh'" in s
                    delta = max(0.0, max(vals) - min(vals))
                    self.aggregated.append(
                        {
                            "site_id": site,
                            "device_id": dev_id,
                            "data_type": "energy_wh" if is_counter else dtype,
                            "aggregation_period": "1h",
                            "period_start": w,
                            "period_end": w + dt.timedelta(hours=1),
                            "avg_value": delta if is_counter else sum(vals) / len(vals),
                            "min_value": min(vals),
                            "max_value": max(vals),
                            "sum_value": delta if is_counter else sum(vals),
                            "sample_count": len(vals),
                        }
                    )
        elif s.startswith("INSERT INTO decision_cache"):
            (
                site_id,
                did,
                sid,
                act,
                pw,
                dur,
                prio,
                origin,
                vfrom,
                rec_at,
                exp,
                payload_s,
                sig,
                kv,
                target_dev,
                trace,
            ) = params
            if did not in self.decision_cache:
                self.decision_cache[did] = {
                    "cache_id": len(self.decision_cache) + 1,
                    "site_id": site_id,
                    "decision_id": did,
                    "stock_id": int(sid),
                    "action": act,
                    "power_w": float(pw),
                    "duration_s": int(dur),
                    "priority": int(prio),
                    "origin": origin,
                    "valid_from": vfrom,
                    "received_at": rec_at,
                    "expires_at": exp,
                    "signature": sig,
                    "key_version": kv,
                    "traceability": json.loads(trace) if isinstance(trace, str) else trace,
                    "executed": False,
                }
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif "FROM decision_cache WHERE stock_id = %s" in s:
            sid, now_ts = params
            candidates = [
                r
                for r in self.decision_cache.values()
                if r["stock_id"] == int(sid) and (r["valid_from"] or r["received_at"]) <= now_ts
            ]
            candidates.sort(key=lambda r: ((r["valid_from"] or r["received_at"]).timestamp(), r["cache_id"]), reverse=True)
            self._result = candidates[:1]
        elif "FROM local_security_rules WHERE stock_id = %s" in s:
            sid = int(params[0])
            self._result = [r for r in self.security_rules if r["stock_id"] == sid and r["is_active"]]
        elif "SELECT capacity_wh FROM local_battery_profiles WHERE stock_id = %s" in s:
            sid = int(params[0])
            prof = self.battery_profiles.get(sid)
            self._result = [{"capacity_wh": prof["capacity_wh"]}] if prof else []
        elif "FROM local_measurements WHERE device_id = %s AND data_type = 'soc_pct'" in s:
            dev_id = params[0]
            matches = [m for m in self.measurements if m["device_id"] == dev_id and m["data_type"] == "soc_pct"]
            matches.sort(key=lambda m: m["measurement_timestamp"], reverse=True)
            if matches:
                self._result = [
                    {"value": matches[0]["value"], "measurement_timestamp": matches[0]["measurement_timestamp"]}
                ]
        elif "FROM local_decisions WHERE stock_id = %s AND execution_status = 'EXECUTED'" in s:
            sid = int(params[0])
            matches = [
                d for d in self.local_decisions if d["stock_id"] == sid and d["execution_status"] == "EXECUTED"
            ]
            matches.sort(key=lambda d: (d["executed_at"], d["decision_id"]), reverse=True)
            self._result = matches[:1]
        elif "FROM local_decisions WHERE decision_ref = %s" in s:
            dref = params[0]
            matches = [d for d in self.local_decisions if d["decision_ref"] == dref]
            matches.sort(key=lambda d: (d["created_at"], d["decision_id"]), reverse=True)
            self._result = matches[:1]
        elif s.startswith("INSERT INTO local_decisions"):
            (
                site_id,
                act,
                pw,
                soc_b,
                src,
                status,
                reason,
                cmd_id,
                exec_at,
                dref,
                sid,
                rule,
                creat_at,
                dur,
                pred_id,
                rule_trig,
                exp_soc,
            ) = params
            row_id = len(self.local_decisions) + 1
            self.local_decisions.append(
                {
                    "decision_id": row_id,
                    "site_id": site_id,
                    "decision_ref": dref,
                    "stock_id": int(sid),
                    "action": act,
                    "power_w": float(pw),
                    "duration_s": int(dur or 0),
                    "source": src,
                    "soc_before": soc_b,
                    "execution_status": status,
                    "command_id": cmd_id,
                    "transmission_verified": False,
                    "verification_details": None,
                    "prediction_id": pred_id,
                    "rule_triggered": rule_trig,
                    "expected_soc_pct": exp_soc,
                    "rejection_rule": rule,
                    "rejection_reason": reason,
                    "executed_at": exec_at,
                    "created_at": creat_at,
                }
            )
            self._result = [{"decision_id": row_id}]
        elif s.startswith("INSERT INTO local_commands"):
            (
                did,
                site_id,
                target_dev,
                act,
                pw,
                dur,
                prio,
                status,
                topic,
                payload_str,
                sent_at,
                exec_at,
                err_msg,
                cref,
                t_status,
            ) = params
            self.local_commands.append(
                {
                    "decision_id": int(did),
                    "site_id": site_id,
                    "target_device": target_dev,
                    "stock_id": int(str(target_dev).split(":", 1)[1]) if ":" in str(target_dev) else 1,
                    "command_ref": cref,
                    "mqtt_topic": topic,
                    "payload": json.loads(payload_str) if payload_str else None,
                    "acknowledged": False,
                    "transmission_status": t_status,
                    "verification_details": None,
                    "sent_at": sent_at,
                    "acknowledged_at": None,
                }
            )
        elif s.startswith("UPDATE local_commands SET transmission_status = %s"):
            t_status, now_ts, details_json, cmd_ref = params
            for c in self.local_commands:
                if c["command_ref"] == cmd_ref:
                    c["acknowledged"] = True
                    c["transmission_status"] = t_status
                    c["acknowledged_at"] = now_ts
                    c["verification_details"] = json.loads(details_json)
        elif s.startswith("UPDATE local_decisions SET transmission_verified = %s"):
            verified, details_json, cmd_id = params
            for d in self.local_decisions:
                if d["command_id"] == cmd_id:
                    d["transmission_verified"] = bool(verified)
                    d["verification_details"] = json.loads(details_json)
                    self._result = [d]
        elif "FROM local_decisions d LEFT JOIN local_commands c" in s:
            sid = int(params[0])
            matches = [d for d in self.local_decisions if d["stock_id"] == sid]
            matches.sort(key=lambda d: d["decision_id"], reverse=True)
            if matches:
                d = matches[0]
                cmds = [c for c in self.local_commands if c["decision_id"] == d["decision_id"]]
                c = cmds[-1] if cmds else {}
                self._result = [
                    {
                        **d,
                        "transmission_status": c.get("transmission_status"),
                        "acknowledged_at": c.get("acknowledged_at"),
                    }
                ]
        elif "SELECT DISTINCT ON (device_id, data_type)" in s:
            keys, min_ts, max_ts = params
            latest: dict[tuple[str, str], dict] = {}
            for m in self.measurements:
                if (
                    m["device_id"] in keys
                    and m["data_type"] in ("power_w", "soc_pct")
                    and min_ts < m["measurement_timestamp"] <= max_ts
                ):
                    k = (m["device_id"], m["data_type"])
                    if k not in latest or m["measurement_timestamp"] > latest[k]["at"]:
                        latest[k] = {
                            "device_id": m["device_id"],
                            "data_type": m["data_type"],
                            "value": m["value"],
                            "at": m["measurement_timestamp"],
                            "is_simulated": bool(m.get("is_simulated", False)),
                        }
            self._result = list(latest.values())

    def fetchall(self) -> list[dict]:
        return list(self._result)

    def fetchone(self) -> dict | None:
        return self._result[0] if self._result else None


def verify_point_2_poc_ratings_and_energy(db, buf, now: dt.datetime) -> dict:
    """Vérifie le dimensionnement 200 W Solaire / 200 W Éolien et l'agrégation exacte de l'énergie (Wh)."""
    example_cfg = json.loads((ROOT / "deploy" / "agent.example.json").read_text(encoding="utf-8"))
    sources = [
        energy_calculator.SourceTheorique(
            type=s["type"],
            surface_m2=s.get("surface_m2"),
            rendement_pv=s.get("rendement_pv", 0.22),
            diametre_rotor_m=s.get("diametre_rotor_m"),
            rendement_eolien=s.get("rendement_eolien", 0.35),
            vent_demarrage_m_s=s.get("vent_demarrage_m_s"),
            vent_arret_m_s=s.get("vent_arret_m_s"),
            puissance_nominale_w=s.get("puissance_nominale_w"),
        )
        for s in example_cfg["sources"]
    ]
    prod = energy_calculator.production_totale(sources, irradiance_w_m2=1000.0, vitesse_vent_m_s=12.0)
    assert round(prod["production_solaire_w"], 1) == 200.0, f"Solar expected 200.0 W, got {prod['production_solaire_w']}"
    assert round(prod["production_eolienne_w"], 1) == 200.0, f"Wind expected 200.0 W, got {prod['production_eolienne_w']}"
    assert round(prod["production_totale_w"], 1) == 400.0, f"Total expected 400.0 W, got {prod['production_totale_w']}"

    sim = ProductionSimulator()
    sim_step = sim.step(irradiance_w_m2=1000.0, wind_speed_m_s=12.0, timestamp=now)
    assert round(sim_step[29].power_w, 1) == 200.0, f"RPi simulator solar expected 200.0 W, got {sim_step[29].power_w}"
    assert round(sim_step[30].power_w, 1) == 200.0, f"RPi simulator wind expected 200.0 W, got {sim_step[30].power_w}"

    cfg = agent_config.AgentConfig(
        cloud_url="https://h2s.example/api",
        db_url="postgresql://h2s_agent:h2s_agent@127.0.0.1:5432/h2s_agent",
        data_dir=Path(tempfile.gettempdir()),
        devices=[
            agent_config.DeviceConf(29, "h2s_json", topic="h2s/site4/devices/29/status", role="PRODUCTION"),
            agent_config.DeviceConf(30, "h2s_json", topic="h2s/site4/devices/30/status", role="PRODUCTION"),
        ],
        batteries=[agent_config.BatteryConf(1, "h2s/site4/batteries/1/status", "h2s/site4/commands")],
    )
    col = Collector(db, buf, cfg, lambda: now, lambda: True, lambda: "4")
    w0 = dt.datetime(2026, 6, 15, 12, 0, tzinfo=dt.timezone.utc)
    for m in range(5):
        ts = w0 + dt.timedelta(minutes=m)
        col.on_message(
            "h2s/site4/devices/29/status",
            json.dumps(
                {
                    "power_w": 180.0,
                    "energy_wh": 3.0,
                    "energy_total_wh": 1000.0 + m * 3.0,
                    "is_simulated": True,
                    "timestamp": ts.isoformat(),
                }
            ).encode(),
        )
    agg_now = w0 + dt.timedelta(minutes=10)
    col._now = lambda: agg_now
    count = col.aggregate(agg_now)
    assert count >= 1
    solar_item = next(
        i for i in buf.items if i["kind"] == "MEASUREMENT" and i["payload"].get("device_id") in (29, "device:29")
    )
    reported_energy_wh = solar_item["payload"]["values"]["energy_wh"]
    assert reported_energy_wh == 12.0, (
        f"Expected 5-min counter delta 12.0 Wh (not 1-min avg 3.0 Wh), got {reported_energy_wh}"
    )
    assert solar_item["payload"]["quality"] == "ESTIMATED", (
        f"Expected simulated solar reading quality 'ESTIMATED', got {solar_item['payload']['quality']}"
    )
    solar_agg_rows = [
        r for r in db.aggregated if r["aggregation_period"] == "5min" and r["device_id"] == "device:29"
    ]
    assert solar_agg_rows and all(r.get("is_simulated") is True for r in solar_agg_rows)
    col.hourly(w0 + dt.timedelta(hours=1, minutes=5))
    hourly_energy_rows = [
        r for r in db.aggregated if r["aggregation_period"] == "1h" and r["data_type"] == "energy_wh"
    ]
    assert len(hourly_energy_rows) >= 1
    return {
        "solar_rated_w": round(prod["production_solaire_w"], 1),
        "wind_rated_w": round(prod["production_eolienne_w"], 1),
        "five_min_energy_wh_delta": reported_energy_wh,
        "hourly_energy_wh": hourly_energy_rows[0]["avg_value"],
    }


def verify_points_1_and_3_ai_to_rules_to_twin_and_ack(
    db, buf, tmp_dir: Path, now: dt.datetime
) -> dict:
    """Vérifie la chaîne complète : Prédiction IA -> Moteur de règles -> Signature -> RPi Twin -> ACK -> Dashboard."""
    cloud_signing_key = ed25519.Ed25519PrivateKey.generate()
    cloud_pub_b64 = b64url(
        cloud_signing_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
    )
    ident = Identity(
        agent_uuid="00000000-0000-4000-8000-000000000004",
        site_id=4,
        decision_key_id="cloud-k1",
        decision_public_key=cloud_pub_b64,
        gradient_public_key=cloud_pub_b64,
    )
    agent_keys = SoftwareKeyStore(tmp_dir / "agent-ed25519.pem")
    broker = InMemoryBroker()

    dm = DecisionManager(
        db=db,
        buffer=buf,
        publisher=broker,
        identity=lambda: ident,
        command_prefix=lambda s: "h2s/site4/commands" if s == 1 else None,
        now=lambda: now,
        alert=lambda *a, **kw: None,
        clock_synced=lambda: True,
        signer=agent_keys,
        devices=lambda: [("device:29", "PRODUCTION"), ("device:30", "PRODUCTION"), ("device:21", "CONSUMPTION")],
    )

    dm.publish_public_key("h2s/site4/agent/pubkey")
    pub_msg = json.loads(broker.retained["h2s/site4/agent/pubkey"])

    with db.tx() as cur:
        cur.execute(
            "INSERT INTO local_measurements (device_id, device_type, data_type, value, unit, measurement_timestamp, quality)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("stock:1", "BATTERY", "soc_pct", 45.0, "%", now, "OK"),
        )

    decision_payload = {
        "v": 1,
        "type": "decision",
        "decision_id": "11111111-2222-4333-8444-555555555555",
        "site_id": 4,
        "stock_id": 1,
        "action": "CHARGE",
        "power_w": 180.0,
        "duration_s": 900,
        "priority": 2,
        "valid_from": (now - dt.timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
        "expires_at": (now + dt.timedelta(minutes=14)).isoformat().replace("+00:00", "Z"),
        "traceability": {
            "prediction_id": "PRED-20260615-1200",
            "predicted_production_w": 260.0,
            "predicted_consumption_w": 80.0,
            "rule_triggered": "R1_SURPLUS_CHARGE",
            "expected_soc_pct": 49.5,
        },
    }
    raw_str = json.dumps(decision_payload)
    sig_b64 = b64url(cloud_signing_key.sign(raw_str.encode("utf-8")))
    received = dm.receive([{"payload": raw_str, "signature": sig_b64, "key_id": "cloud-k1"}])
    assert len(received) == 1

    executed = dm.tick([1], online=True)
    assert executed == ["EXECUTED"]
    cmd_topic, cmd_payload_str, _, _ = broker.published[-1]
    assert cmd_topic == "h2s/site4/commands/charge"
    cmd_payload = json.loads(cmd_payload_str)

    assert verify_agent_command_signature(cmd_payload, pub_msg["public_key"]) is True
    bm = BatteryManager(initial_soc=45.0, capacity_wh=1000.0)
    bm.set_action(
        "CHARGE",
        command_id=cmd_payload["command_id"],
        decision_id=cmd_payload.get("decision_id"),
        source=cmd_payload.get("source"),
        power_w=cmd_payload.get("power_w"),
    )
    reading = bm.update(
        active_load_w=80.0,
        dt_seconds=900.0,
        timestamp=now + dt.timedelta(minutes=15),
        simulated_production_w=260.0,
    )
    assert reading.control_signal_active is True
    assert reading.last_command_id == cmd_payload["command_id"]
    assert reading.last_decision_id == "11111111-2222-4333-8444-555555555555"

    ack_payload = {
        "command_id": cmd_payload["command_id"],
        "decision_id": cmd_payload["decision_id"],
        "stock_id": 1,
        "action": "CHARGE",
        "power_w": 180.0,
        "transmission_status": "VERIFIED",
        "relays_switched_on": [21],
        "relays_switched_off": [],
        "relays_failed": [],
        "executed_at": (now + dt.timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
    }
    assert dm.acknowledge_command(ack_payload) is True

    ctrl = dm.control_state(1)
    assert ctrl is not None
    assert ctrl["control_signal_active"] is True
    assert ctrl["transmission_verified"] is True
    assert ctrl["transmission_status"] == "VERIFIED"
    assert ctrl["prediction_id"] == "PRED-20260615-1200"
    assert ctrl["rule_triggered"] == "R1_SURPLUS_CHARGE"

    live = LivePublisher(
        db=db,
        site=lambda: 4,
        devices=lambda: [],
        stocks=lambda: [1],
        now=lambda: now,
        control_state=dm.control_state,
    )
    snap = live.snapshot(now)
    assert snap is not None
    assert snap["battery_control"]["1"]["transmission_verified"] is True

    local_act, local_pw, local_rule = local_policy.decide_with_trace(
        soc=45.0,
        surplus_w=160.0,
        consumption_w=40.0,
        t=local_policy.thresholds({}, 15.0, 95.0),
        p_charge_max_w=200.0,
        p_discharge_max_w=500.0,
        price_eur_kwh=0.08,
    )
    assert local_act == "CHARGE"
    assert local_rule == "CDC_R1_SURPLUS_SOC_BAS_PRIX_BAS"

    return {
        "command_id": cmd_payload["command_id"],
        "decision_id": cmd_payload["decision_id"],
        "signature_verified_on_rpi": True,
        "transmission_status": ctrl["transmission_status"],
        "prediction_id": ctrl["prediction_id"],
        "rule_triggered": ctrl["rule_triggered"],
        "expected_soc_pct": ctrl["expected_soc_pct"],
        "twin_soc_after_15m_pct": round(reading.soc_pct, 2),
        "local_fallback_rule": local_rule,
        "local_fallback_power_w": local_pw,
    }


def inspect_raspberry_pi_live_db(config_path: str) -> dict:
    """Inspecte la base PostgreSQL locale sur le Raspberry Pi (/etc/h2s-agent/agent.json)."""
    conf = agent_config.load(config_path)
    db = Database(conf.db_url)
    migrate(db)
    with db.tx() as cur:
        cur.execute(
            "SELECT decision_id, stock_id, action, power_w, source, execution_status,"
            " transmission_verified, prediction_id, rule_triggered, expected_soc_pct, executed_at"
            " FROM local_decisions ORDER BY created_at DESC LIMIT 10"
        )
        recent_decisions = cur.fetchall()
        cur.execute(
            "SELECT command_ref, decision_id, stock_id, mqtt_topic, acknowledged, transmission_status,"
            " sent_at, acknowledged_at FROM local_commands ORDER BY sent_at DESC LIMIT 10"
        )
        recent_commands = cur.fetchall()
        cur.execute(
            "SELECT device_id, data_type, aggregation_period, period_start, avg_value, sum_value"
            " FROM local_aggregated WHERE device_id IN ('device:29', 'device:30')"
            " ORDER BY period_start DESC LIMIT 10"
        )
        recent_production = cur.fetchall()
    db.close()
    return {
        "config_path": config_path,
        "batteries": [
            {
                "stock_id": b.stock_id,
                "status_topic": b.status_topic,
                "command_prefix": b.command_prefix,
            }
            for b in conf.batteries
        ],
        "recent_decisions": recent_decisions,
        "recent_commands": recent_commands,
        "recent_production_aggregates": recent_production,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Vérification E2E H2S sur Raspberry Pi (Jalon 3)")
    parser.add_argument("--config", help="Chemin vers /etc/h2s-agent/agent.json sur le Raspberry Pi")
    parser.add_argument("--self-test", action="store_true", help="Exécute l'auto-test complet de la chaîne")
    args = parser.parse_args(argv)

    now = dt.datetime(2026, 6, 15, 12, 0, tzinfo=dt.timezone.utc)
    summary: dict = {"status": "PASSED"}

    if args.self_test or not args.config:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = InMemoryStateDB()
            buf = InMemoryBuffer()
            summary["point_2_poc_and_energy_verification"] = verify_point_2_poc_ratings_and_energy(db, buf, now)
            summary["points_1_and_3_transmission_and_ai_twin_verification"] = (
                verify_points_1_and_3_ai_to_rules_to_twin_and_ack(db, buf, tmp_path, now)
            )

    if args.config:
        summary["raspberry_pi_live_inspection"] = inspect_raspberry_pi_live_db(args.config)

    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
