"""Publishes the decoded heat pump state to MQTT with Home Assistant discovery.

Read-only by default (the capture service): the climate entity only shows
the display's settings. With controllable=True (the controller service) the
climate entity gets command topics, and commands arrive in `commands` as
(name, payload) pairs for the controller to apply; nothing here acts on them.

All entities read one retained JSON state topic. Availability follows the
bus: offline when the broker connection drops (last will) or when no valid
frame has been decoded for a while (e.g. display unplugged).
"""
from __future__ import annotations

import json
import queue
import sys
import time

import paho.mqtt.client as mqtt

DEVICE = {
    "identifiers": ["hpbus_bexp20i"],
    "name": "Pool heat pump",
    "manufacturer": "AstralPool (Fluidra)",
    "model": "Bering BEXP20i",
}

TEMP = {"unit_of_measurement": "°C", "device_class": "temperature", "state_class": "measurement"}
DIAG = {"entity_category": "diagnostic"}

# key -> (name, extra discovery fields)
SENSORS = {
    "inlet_temp": ("Water inlet temperature", TEMP),
    "outlet_temp": ("Water outlet temperature", TEMP),
    "ambient_temp": ("Ambient temperature", TEMP),
    "coil_temp": ("Coil temperature", TEMP),
    "discharge_temp": ("Discharge temperature", TEMP),
    "setpoint": ("Setpoint", TEMP),
    "compressor_freq": ("Compressor frequency",
                        {"unit_of_measurement": "Hz", "device_class": "frequency", "state_class": "measurement"}),
    "compressor_current": ("Compressor current",
                           {"unit_of_measurement": "A", "device_class": "current", "state_class": "measurement"}),
    "estimated_power": ("Estimated power",
                        {"unit_of_measurement": "W", "device_class": "power", "state_class": "measurement"}),
    "fan_speed": ("Fan speed", {"unit_of_measurement": "rpm", "state_class": "measurement"}),
    "eev_steps": ("Expansion valve steps", {"state_class": "measurement", **DIAG}),
    "error_code": ("Error code", {}),
    "run_state": ("Run state", {}),  # 0 = stopped; 1/2 not yet understood
    "preset": ("Preset", {"device_class": "enum", "options": ["Silent", "Smart", "Powerful"]}),
    "freq_limit": ("Frequency limit code", DIAG),
    # Not identified yet; published raw so they can be watched in Home Assistant.
    **{f"hr{i}": (f"Register HR{i}", DIAG) for i in (1, 2, 3, 4, 5, 7, 8, 9)},
    **{f"ir{i}": (f"Register IR{i}", DIAG) for i in (12, 13, 14, 15, 16)},
    "coils": ("Coils", DIAG),
    "discrete_inputs": ("Discrete inputs", DIAG),
}

BINARY_SENSORS = {
    "power": ("Power", {"device_class": "power"}),
    "compressor_running": ("Compressor", {"device_class": "running"}),
    "water_pump": ("Water pump", {"device_class": "running"}),
    "problem": ("Problem", {"device_class": "problem"}),
    "no_flow": ("No water flow", {"device_class": "problem"}),
}

# Only published by the controller service.
CONTROLLER_SENSORS = {
    "controller": ("Controller", {"device_class": "enum", "options": ["pi", "display", "none"]}),
    "safety": ("Last safety action", {}),
}
CONTROLLER_BINARY_SENSORS = {
    "lockout": ("Fault lockout", {"device_class": "problem"}),
    "ha_contact": ("Home Assistant contact", {"device_class": "connectivity", **DIAG}),
}

# Changes to these are published at once; everything else at most every `interval` seconds.
IMMEDIATE = {"power", "setpoint", "preset", "error_code", "run_state", "compressor_running", "water_pump",
             "controller", "safety", "lockout", "pending_on"}


class Publisher:
    def __init__(self, host: str, port: int = 1883, username: str | None = None, password: str | None = None,
                 base: str = "hpbus", discovery_prefix: str = "homeassistant", interval: float = 10.0,
                 controllable: bool = False):
        self.base, self.prefix, self.interval = base, discovery_prefix, interval
        self.controllable = controllable
        self.state_topic, self.status_topic = f"{base}/state", f"{base}/status"
        self.command_prefix = f"{base}/set"
        self.commands: queue.SimpleQueue = queue.SimpleQueue()
        self.connected = False
        # Home Assistant announces itself on <prefix>/status ("online"/"offline", the latter
        # also as its last will). Until it says otherwise, a broker connection counts as contact.
        self.ha_online = True
        self._published: dict = {}
        self._payload = ""
        self._pending: dict = {}
        self._last_publish = 0.0
        self._available = False
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{base}-bridge")
        if username:
            self._client.username_pw_set(username, password)
        self._client.will_set(self.status_topic, "offline", qos=1, retain=True)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.reconnect_delay_set(1, 60)
        # connect_async + loop_start: connecting and reconnecting happen in paho's thread,
        # so a missing broker never blocks the capture loop.
        self._client.connect_async(host, port, keepalive=60)
        self._client.loop_start()

    # ---- paho callbacks (network thread)

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            print(f"mqtt: connect refused: {reason_code}", file=sys.stderr, flush=True)
            return
        print("mqtt: connected", flush=True)
        self.connected = True
        for topic, payload in self.discovery():
            client.publish(topic, json.dumps(payload), qos=1, retain=True)
        client.publish(self.status_topic, "online" if self._available else "offline", qos=1, retain=True)
        payload = self._payload  # a finished string, safe to read from this thread
        if payload:
            client.publish(self.state_topic, payload, qos=1, retain=True)
        if self.controllable:
            client.subscribe([(f"{self.command_prefix}/+", 1), (f"{self.prefix}/status", 1)])

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False
        print(f"mqtt: disconnected ({reason_code}), retrying", file=sys.stderr, flush=True)

    def _on_message(self, client, userdata, message):
        payload = message.payload.decode("utf-8", "replace").strip()
        if message.topic == f"{self.prefix}/status":
            self.ha_online = payload == "online"
            print(f"mqtt: Home Assistant is {payload}", flush=True)
        elif message.topic.startswith(self.command_prefix + "/"):
            self.commands.put((message.topic.rsplit("/", 1)[1], payload))

    # ---- discovery

    def _entity(self, key: str, name: str, extra: dict) -> dict:
        return {
            "name": name,
            "unique_id": f"{self.base}_{key}",
            "object_id": f"pool_heat_pump_{key}",
            "state_topic": self.state_topic,
            "value_template": f"{{{{ value_json.{key} }}}}",
            "availability_topic": self.status_topic,
            "device": DEVICE,
            **extra,
        }

    def discovery(self) -> list[tuple[str, dict]]:
        sensors, binary_sensors = dict(SENSORS), dict(BINARY_SENSORS)
        if self.controllable:
            sensors.update(CONTROLLER_SENSORS)
            binary_sensors.update(CONTROLLER_BINARY_SENSORS)
        configs = []
        for key, (name, extra) in sensors.items():
            configs.append((f"{self.prefix}/sensor/{self.base}/{key}/config", self._entity(key, name, extra)))
        for key, (name, extra) in binary_sensors.items():
            entity = self._entity(key, name, extra)
            entity["value_template"] = f"{{{{ 'ON' if value_json.{key} else 'OFF' }}}}"
            configs.append((f"{self.prefix}/binary_sensor/{self.base}/{key}/config", entity))
        climate = {
            "name": None,  # the entity takes the device name
            "unique_id": f"{self.base}_climate",
            "object_id": "pool_heat_pump",
            "availability_topic": self.status_topic,
            "device": DEVICE,
            "modes": ["off", "heat"],
            "mode_state_topic": self.state_topic,
            "mode_state_template": "{{ 'heat' if value_json.power else 'off' }}",
            "action_topic": self.state_topic,
            "action_template": "{{ value_json.action }}",
            "current_temperature_topic": self.state_topic,
            "current_temperature_template": "{{ value_json.inlet_temp }}",
            "temperature_state_topic": self.state_topic,
            "temperature_state_template": "{{ value_json.setpoint }}",
            "temperature_unit": "C",
            "precision": 0.1,
            "temp_step": 1,
            "min_temp": 10,
            "max_temp": 40,
        }
        if self.controllable:
            # Home Assistant only accepts preset_modes together with a preset command topic,
            # so the read-only variant shows the preset as a sensor only.
            climate.update({
                "mode_command_topic": f"{self.command_prefix}/mode",
                "temperature_command_topic": f"{self.command_prefix}/setpoint",
                "preset_mode_command_topic": f"{self.command_prefix}/preset",
                "preset_modes": ["Silent", "Smart", "Powerful"],
                "preset_mode_state_topic": self.state_topic,
                "preset_mode_value_template": "{{ value_json.preset }}",
                # A requested "on" waiting for the minimum off time already shows as heat.
                "mode_state_template": "{{ 'heat' if value_json.power or value_json.pending_on else 'off' }}",
                "min_temp": 15,
                "max_temp": 35,
            })
        configs.append((f"{self.prefix}/climate/{self.base}/climate/config", climate))
        return configs

    # ---- called from the capture loop

    def set_available(self, available: bool) -> None:
        if available != self._available:
            self._available = available
            self._client.publish(self.status_topic, "online" if available else "offline", qos=1, retain=True)

    def update(self, state: dict, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        changed = {k: v for k, v in state.items() if self._published.get(k) != v}
        if not changed:
            return
        self._pending.update(changed)
        if IMMEDIATE & changed.keys() or now - self._last_publish >= self.interval:
            self._published.update(self._pending)
            self._pending.clear()
            self._last_publish = now
            self._payload = json.dumps(self._published)
            self._client.publish(self.state_topic, self._payload, qos=0, retain=True)

    def close(self) -> None:
        try:
            self._client.publish(self.status_topic, "offline", qos=1, retain=True).wait_for_publish(timeout=2)
        except (RuntimeError, ValueError):
            pass  # not connected; the broker's last will reports offline anyway
        self._client.disconnect()
        self._client.loop_stop()
