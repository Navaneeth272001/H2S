"""
MQTT Publisher — local broker
=================================================
Topics (per-agent ACL namespace):
    h2s/agents/<uuid>/telemetrie       Pi → cloud   QoS 1
    h2s/agents/<uuid>/comptes-rendus   Pi → cloud   QoS 1
    h2s/agents/<uuid>/etat             Pi → cloud   QoS 1
    h2s/agents/<uuid>/ordres           cloud → Pi   QoS 1   subscribe only

Payload format (JSON):
    Raw JSON. h2s_agent will sign, buffer, and forward to the cloud.
"""

import base64
import json
import logging
import time
import os
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

from .config import (
    MQTT_BROKER_HOST, MQTT_BROKER_PORT, MQTT_USER, MQTT_PASSWORD,
    MQTT_CLIENT_ID, AGENT_UUID,
    MQTT_TOPIC_TELEMETRIE, MQTT_TOPIC_COMPTES_RENDUS,
    MQTT_TOPIC_ETAT, MQTT_TOPIC_ORDRES,
    MQTT_TOPIC_BATTERY_STATUS, MQTT_TOPIC_BATTERY_COMMANDS,
    MQTT_TOPIC_BATTERY_COMMAND_ACK, MQTT_TOPIC_AGENT_PUBKEY,
    MQTT_TOPIC_BATTERY_SOC_OVERRIDE, BATTERY_SOC_OVERRIDE_ENABLED, BATTERY_SOURCE,
    MQTT_TOPIC_WEATHER_STATUS, PUBLISH_LEGACY_AGENT_TOPICS
)

logger = logging.getLogger(__name__)

_client = None
_ordres_callback = None
_soc_override_callback = None
_agent_pubkey_info: dict | None = None
QOS = 1

# ---------------------------------------------------------------------------
#  MQTT client lifecycle
# ---------------------------------------------------------------------------

def _on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logger.info(f"Connected to MQTT broker at {MQTT_BROKER_HOST}:{MQTT_BROKER_PORT}")
        client.subscribe(MQTT_TOPIC_ORDRES, qos=QOS)
        logger.info(f"Subscribed to {MQTT_TOPIC_ORDRES}")
        if MQTT_TOPIC_BATTERY_COMMANDS:
            cmd_wildcard = f"{MQTT_TOPIC_BATTERY_COMMANDS.rstrip('/')}/+"
            client.subscribe(cmd_wildcard, qos=QOS)
            logger.info(f"Subscribed to local agent battery commands on {cmd_wildcard}")
        if MQTT_TOPIC_AGENT_PUBKEY:
            client.subscribe(MQTT_TOPIC_AGENT_PUBKEY, qos=QOS)
            logger.info(f"Subscribed to agent public key topic {MQTT_TOPIC_AGENT_PUBKEY}")
        if BATTERY_SOC_OVERRIDE_ENABLED and MQTT_TOPIC_BATTERY_SOC_OVERRIDE:
            client.subscribe(MQTT_TOPIC_BATTERY_SOC_OVERRIDE, qos=QOS)
            logger.info(f"Subscribed to simulated SoC override topic {MQTT_TOPIC_BATTERY_SOC_OVERRIDE}")
    else:
        logger.error(f"MQTT connection failed with code {rc}")

def _on_disconnect(client, userdata, flags, rc, properties=None):
    if rc != 0:
        logger.warning(f"Unexpected MQTT disconnect (rc={rc}). Will auto-reconnect.")

def _on_message(client, userdata, msg):
    global _agent_pubkey_info
    if MQTT_TOPIC_BATTERY_COMMAND_ACK and msg.topic == MQTT_TOPIC_BATTERY_COMMAND_ACK:
        # Ignore our own published ACK messages on h2s/site4/commands/ack
        return
    if MQTT_TOPIC_AGENT_PUBKEY and msg.topic == MQTT_TOPIC_AGENT_PUBKEY:
        try:
            data = json.loads(msg.payload) if msg.payload else {}
            if isinstance(data, dict) and data.get("public_key"):
                _agent_pubkey_info = data
                logger.info("Cached h2s_agent public key (key_id=%s)", data.get("key_id"))
        except Exception as e:
            logger.error(f"Error parsing agent public key on {msg.topic}: {e}")
        return
    if BATTERY_SOC_OVERRIDE_ENABLED and MQTT_TOPIC_BATTERY_SOC_OVERRIDE and msg.topic == MQTT_TOPIC_BATTERY_SOC_OVERRIDE:
        if _soc_override_callback is not None:
            try:
                data = json.loads(msg.payload) if msg.payload else {}
                if isinstance(data, dict):
                    _soc_override_callback(data)
            except Exception as e:
                logger.error(f"Error processing SoC override on {msg.topic}: {e}")
        return
    logger.info(f"Received order on {msg.topic}")
    if _ordres_callback is not None:
        try:
            # Pass the raw payload to the callback; if the topic is h2s/site4/commands/<action>,
            # ensure action is populated if not already in the JSON body.
            data = json.loads(msg.payload) if msg.payload else {}
            if isinstance(data, dict) and "action" not in data and "/" in msg.topic:
                leaf = msg.topic.rsplit("/", 1)[-1].upper()
                if leaf in ("CHARGE", "DISCHARGE", "STANDBY"):
                    data["action"] = leaf
            _ordres_callback(data)
        except Exception as e:
            logger.error(f"Error processing incoming order: {e}")


def get_agent_pubkey() -> dict | None:
    return _agent_pubkey_info


def verify_agent_command_signature(cmd: dict, pubkey_b64url: str | None = None) -> bool:
    """Verify H2S-COMMAND-V1 signature on a local battery command when agent pubkey is known."""
    if not isinstance(cmd, dict):
        return False
    pub_raw = pubkey_b64url or (_agent_pubkey_info or {}).get("public_key")
    if "signature" not in cmd:
        # If agent has not announced a key yet, allow unsigned local commands in dev/test
        return not bool(pub_raw)
    if not pub_raw:
        return True
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
        canonical = "\n".join(
            [
                "H2S-COMMAND-V1",
                str(cmd["command_id"]),
                str(cmd["action"]),
                f"{float(cmd['power_w']):.2f}",
                str(int(cmd["duration_s"])),
                str(int(cmd["priority"])),
                str(cmd["timestamp"]),
                str(cmd["source"]),
            ]
        )
        pub_raw = str(pub_raw)
        pad = "=" * (-len(pub_raw) % 4)
        pub_bytes = base64.urlsafe_b64decode(pub_raw + pad)
        sig_raw = str(cmd["signature"])
        sig_pad = "=" * (-len(sig_raw) % 4)
        sig_bytes = base64.urlsafe_b64decode(sig_raw + sig_pad)
        ed25519.Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, canonical.encode("utf-8"))
        return True
    except Exception as exc:
        logger.error("H2S-COMMAND-V1 signature verification failed: %s", exc)
        return False

def get_mqtt_client():
    global _client
    if _client is not None and _client.is_connected():
        return _client

    try:
        _client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=MQTT_CLIENT_ID,
            protocol=mqtt.MQTTv5
        )
        if MQTT_USER and MQTT_PASSWORD:
            _client.username_pw_set(MQTT_USER, MQTT_PASSWORD)

        _client.on_connect = _on_connect
        _client.on_disconnect = _on_disconnect
        _client.on_message = _on_message

        _client.reconnect_delay_set(min_delay=1, max_delay=60)
        _client.connect(MQTT_BROKER_HOST, MQTT_BROKER_PORT, keepalive=60)
        _client.loop_start()
        logger.info("MQTT client initialised and loop started.")
        return _client
    except Exception as e:
        logger.error(f"Failed to initialise MQTT client: {e}")
        _client = None
        return None

def set_ordres_callback(callback):
    global _ordres_callback
    _ordres_callback = callback


def set_soc_override_callback(callback):
    global _soc_override_callback
    _soc_override_callback = callback

# ---------------------------------------------------------------------------
#  Internal publish helper
# ---------------------------------------------------------------------------

def _publish_raw(topic: str, payload_dict: dict):
    payload_json = json.dumps(payload_dict)
    if _client is not None and _client.is_connected():
        try:
            res = _client.publish(topic, payload_json, qos=QOS)
            res.wait_for_publish(timeout=5)
        except Exception as e:
            logger.error(f"Failed to publish to {topic}: {e}")
    else:
        logger.error(f"Cannot publish to {topic}, MQTT client not connected")

def _iso_utc(timestamp=None) -> str:
    """Instant ISO-8601 en UTC, suffixe « Z ».

    ``main_collector`` passe ``datetime.now(tz).replace(tzinfo=None)`` : un datetime NAÏF, à l'heure
    locale du boîtier. Le formater tel quel avec un « Z » annonce une mesure décalée du fuseau — cinq
    heures et demie dans le futur pour un Pi en UTC+5:30. h2s_agent ramène alors l'horodatage à l'heure
    de réception (marquée ESTIMATED) et le cloud refuse purement et simplement une mesure datée dans le
    futur. Un datetime naïf est donc interprété dans le fuseau local puis converti en UTC.
    """
    if timestamp is None:
        moment = datetime.now(timezone.utc)
    elif isinstance(timestamp, datetime):
        # datetime naïf : astimezone() suppose le fuseau local, puis convertit vers UTC.
        moment = timestamp.astimezone(timezone.utc)
    else:
        text = str(timestamp)
        return text if text.endswith("Z") else text + "Z"
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_payload_dict(valeur, unite: str, capteur_id: str, timestamp=None,
                       is_simulated: bool | None = None) -> dict:
    ts = _iso_utc(timestamp)

    payload = {
        "timestamp": ts,
        "valeur": valeur,
        "unite": unite,
        "capteur_id": capteur_id
    }
    if is_simulated is not None:
        payload["is_simulated"] = bool(is_simulated)
    return payload

# ---------------------------------------------------------------------------
#  Public publish functions
# ---------------------------------------------------------------------------

def publish_energy_minute(device_id, device_name, current_a, voltage_v,
                          power_w, energy_minute_wh, timestamp,
                          is_simulated: bool | None = None):
    if not PUBLISH_LEGACY_AGENT_TOPICS:
        return
    capteur_prefix = f"shelly-{device_id}"
    readings = [
        (power_w,          "W",  f"{capteur_prefix}-power"),
        (current_a,        "A",  f"{capteur_prefix}-current"),
        (voltage_v,        "V",  f"{capteur_prefix}-voltage"),
        (energy_minute_wh, "Wh", f"{capteur_prefix}-energy-minute"),
    ]

    for valeur, unite, capteur_id in readings:
        if valeur is None:
            continue
        payload = _make_payload_dict(valeur, unite, capteur_id, timestamp, is_simulated=is_simulated)
        _publish_raw(MQTT_TOPIC_TELEMETRIE, payload)

    logger.debug(f"Telemetrie published for {device_name} ({capteur_prefix})")

def publish_device_status_h2s(device_id: int, current_a: float, voltage_v: float, power_w: float,
                              energy_wh: float, timestamp=None,
                              energy_total_wh: float | None = None,
                              power_factor: float | None = None,
                              is_simulated: bool | None = None):
    """
    Publish device status in H2S JSON gateway format consumed by h2s_agent (parsers.h2s_device).

    ``energy_total_wh`` is the cumulative meter index: h2s_agent differentiates it across a
    5-minute window to obtain that window's energy. ``energy_wh`` is the energy of a single
    sample and is never substituted for the counter — the agent would then average increments
    instead of summing them.
    """
    ts = _iso_utc(timestamp)

    device_payload = {
        "timestamp": ts,
        "device_id": device_id,
    }
    if power_w is not None:
        device_payload["power_w"] = round(float(power_w), 2)
    if current_a is not None:
        device_payload["current_a"] = round(float(current_a), 3)
    if voltage_v is not None:
        device_payload["voltage_v"] = round(float(voltage_v), 1)
    if energy_wh is not None:
        device_payload["energy_wh"] = round(float(energy_wh), 3)
    if energy_total_wh is not None:
        device_payload["energy_total_wh"] = round(float(energy_total_wh), 3)
    if power_factor is not None:
        device_payload["power_factor"] = round(float(power_factor), 3)
    if len(device_payload) == 2:
        logger.warning("Skipping empty device status for device %s", device_id)
        return
    if is_simulated is not None:
        device_payload["is_simulated"] = bool(is_simulated)
    topic = f"h2s/devices/{device_id}/status"
    _publish_raw(topic, device_payload)
    logger.debug(f"Device status published to {topic}")


def publish_weather_status_h2s(temperature_c: float | None, humidity_pct: float | None,
                               wind_speed_m_s: float | None, irradiance_w_m2: float | None,
                               rain_mm: float | None, timestamp=None,
                               is_simulated: bool | None = None):
    """Weather in the H2S gateway format, the only one h2s_agent subscribes to (``parsers.h2s_weather``).

    The per-sensor packets on the agent telemetry topic carry ``valeur``/``unite``/``capteur_id``;
    no agent route reads that shape, so weather never reached the cloud and the forecast had no
    input. Field names here are the backend's: ``temperature_c``, ``humidity_pct``,
    ``wind_speed_m_s``, ``irradiance_w_m2``, ``rain_mm``.
    """
    ts = _iso_utc(timestamp)
    values = {
        "temperature_c": temperature_c,
        "humidity_pct": humidity_pct,
        "wind_speed_m_s": wind_speed_m_s,
        "irradiance_w_m2": irradiance_w_m2,
        "rain_mm": rain_mm,
    }
    payload: dict = {"timestamp": ts}
    for key, value in values.items():
        if value is None:
            continue
        if key == "temperature_c":
            payload[key] = round(float(value), 2)
        else:
            payload[key] = round(max(0.0, float(value)), 3)
    if len(payload) == 1:
        logger.warning("Skipping empty weather status")
        return
    if is_simulated is not None:
        payload["is_simulated"] = bool(is_simulated)
    _publish_raw(MQTT_TOPIC_WEATHER_STATUS, payload)
    logger.debug(f"Weather status published to {MQTT_TOPIC_WEATHER_STATUS}")

def publish_weather_hourly(temperature, humidity, wind_speed, precipitation,
                           condition, ghi, timestamp,
                           is_simulated: bool | None = None):
    if not PUBLISH_LEGACY_AGENT_TOPICS:
        return
    readings = [
        (temperature,   "°C",   "weather-temperature"),
        (humidity,       "%",   "weather-humidity"),
        (wind_speed,    "m/s",  "weather-wind-speed"),
        (precipitation, "mm",   "weather-precipitation"),
        (ghi,           "W/m²", "weather-ghi"),
    ]

    for valeur, unite, capteur_id in readings:
        payload = _make_payload_dict(valeur, unite, capteur_id, timestamp, is_simulated=is_simulated)
        _publish_raw(MQTT_TOPIC_TELEMETRIE, payload)

    condition_payload = _make_payload_dict(condition, "", "weather-condition", timestamp, is_simulated=is_simulated)
    _publish_raw(MQTT_TOPIC_COMPTES_RENDUS, condition_payload)
    logger.debug("Weather telemetrie published")

def publish_energy_hourly(device_id, device_name, avg_current_a, avg_voltage_v,
                          avg_power_w, total_energy_wh, start_time, end_time,
                          is_simulated: bool | None = None):
    if not PUBLISH_LEGACY_AGENT_TOPICS:
        return
    capteur_prefix = f"shelly-{device_id}"
    readings = [
        (avg_power_w,       "W",  f"{capteur_prefix}-avg-power"),
        (avg_current_a,     "A",  f"{capteur_prefix}-avg-current"),
        (avg_voltage_v,     "V",  f"{capteur_prefix}-avg-voltage"),
        (total_energy_wh,   "Wh", f"{capteur_prefix}-total-energy"),
    ]

    for valeur, unite, capteur_id in readings:
        if valeur is None:
            continue
        payload = _make_payload_dict(valeur, unite, capteur_id, start_time, is_simulated=is_simulated)
        _publish_raw(MQTT_TOPIC_COMPTES_RENDUS, payload)

    logger.debug(f"Compte-rendu published for {device_name} ({capteur_prefix})")

def publish_battery_minute(stock_id: int, battery_name: str, soc_pct: float,
                           power_charge_w: float, power_discharge_w: float,
                           voltage_v: float, current_a: float, temperature_c: float,
                           timestamp=None,
                           is_simulated: bool | None = None):
    """
    Publish granular battery readings to telemetry topic in standard H2S sensor packet format.
    """
    if not PUBLISH_LEGACY_AGENT_TOPICS:
        return
    capteur_prefix = f"battery-{stock_id}"
    readings = [
        (round(soc_pct, 2),             "%",   f"{capteur_prefix}-soc"),
        (round(power_charge_w, 1),      "W",   f"{capteur_prefix}-charge-power"),
        (round(power_discharge_w, 1),   "W",   f"{capteur_prefix}-discharge-power"),
        (round(voltage_v, 1),           "V",   f"{capteur_prefix}-voltage"),
        (round(current_a, 3),           "A",   f"{capteur_prefix}-current"),
        (round(temperature_c, 1),       "°C",  f"{capteur_prefix}-temperature"),
    ]

    for valeur, unite, capteur_id in readings:
        payload = _make_payload_dict(valeur, unite, capteur_id, timestamp, is_simulated=is_simulated)
        _publish_raw(MQTT_TOPIC_TELEMETRIE, payload)

    logger.debug(f"Battery telemetrie published for {battery_name} ({capteur_prefix})")

def publish_battery_status_h2s(stock_id: int, soc_pct: float,
                               power_charge_w: float, power_discharge_w: float,
                               voltage_v: float, current_a: float, temperature_c: float,
                               timestamp=None,
                               action: str | None = None,
                               is_simulated: bool | None = None,
                               control_signal_active: bool | None = None,
                               last_command_id: str | None = None,
                               last_decision_id: str | None = None,
                               command_source: str | None = None):
    """
    Publish full status payload to local Mosquitto topic (e.g. h2s/site4/battery/status)
    so h2s_agent's collector ingests it directly for local storage, signed buffer, and live telemetry.
    """
    ts = _iso_utc(timestamp)

    battery_payload = {
        "timestamp": ts,
        "stock_id": stock_id,
        "soc_pct": round(soc_pct, 2),
        "power_charge_w": round(power_charge_w, 1),
        "power_discharge_w": round(power_discharge_w, 1),
        "voltage_v": round(voltage_v, 1),
        "current_a": round(current_a, 3),
        "temperature_c": round(temperature_c, 1),
    }
    if action is not None:
        battery_payload["action"] = action
    if is_simulated is not None:
        battery_payload["is_simulated"] = bool(is_simulated)
    if control_signal_active is not None:
        battery_payload["control_signal_active"] = bool(control_signal_active)
    if last_command_id is not None:
        battery_payload["last_command_id"] = str(last_command_id)
    if last_decision_id is not None:
        battery_payload["last_decision_id"] = str(last_decision_id)
    if command_source is not None:
        battery_payload["command_source"] = str(command_source)
    _publish_raw(MQTT_TOPIC_BATTERY_STATUS, battery_payload)
    logger.debug(f"H2S local battery status published to {MQTT_TOPIC_BATTERY_STATUS}")


def publish_command_ack(ack_payload: dict, timestamp=None):
    """
    Publish structured hardware execution ACK to h2s/site4/commands/ack so h2s_agent
    can verify that the control signal was transmitted to the battery/relays.
    """
    payload = dict(ack_payload)
    payload.setdefault("executed_at", _iso_utc(timestamp))
    _publish_raw(MQTT_TOPIC_BATTERY_COMMAND_ACK, payload)
    logger.info(
        "Command ACK published to %s (command_id=%s, status=%s)",
        MQTT_TOPIC_BATTERY_COMMAND_ACK,
        payload.get("command_id"),
        payload.get("transmission_status"),
    )


def publish_decision_report(action: str, details: dict, timestamp=None):
    """
    Publish relay execution and decision outcome to comptes-rendus topic (if legacy enabled).
    """
    if not PUBLISH_LEGACY_AGENT_TOPICS:
        return
    report_payload = _make_payload_dict(
        valeur=json.dumps(details),
        unite="",
        capteur_id=f"decision-{action.lower()}",
        timestamp=timestamp
    )
    _publish_raw(MQTT_TOPIC_COMPTES_RENDUS, report_payload)
    logger.info(f"Decision report for {action} published to {MQTT_TOPIC_COMPTES_RENDUS}")

def publish_etat(extra: dict = None):
    if not PUBLISH_LEGACY_AGENT_TOPICS:
        return
    ts = _iso_utc()
    etat_payload = {
        "timestamp": ts,
        "valeur": 1,
        "unite": "",
        "capteur_id": f"agent-{AGENT_UUID}"
    }
    if extra:
        etat_payload.update(extra)

    _publish_raw(MQTT_TOPIC_ETAT, etat_payload)
    logger.debug("Heartbeat (etat) published")

def disconnect_mqtt():
    global _client
    if _client is not None:
        try:
            _client.loop_stop()
            _client.disconnect()
            logger.info("MQTT client disconnected gracefully.")
        except Exception as e:
            logger.error(f"Error disconnecting MQTT client: {e}")
        finally:
            _client = None
