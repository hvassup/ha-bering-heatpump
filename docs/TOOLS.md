# Tools and services in detail

RS485 tools for the Bering BEXP20i heat pump and its wired display
(XKAC01-V1.0): a passive sniffer, analysis, and a controller service that
replaces the display (see "Controller service"). Only `serve`, `master` and
`inject` transmit. Findings live in [PROTOCOL.md](../PROTOCOL.md).

Requires `python3`, `python3-serial` and (for MQTT) `python3-paho-mqtt`. Run
everything from `~/heatpump-bus`.

## 1. Find the line settings

Stop the service first if it runs (the port is opened exclusively).

    python3 -m hpbus scan                    # 7 bauds x 8N1/8E1/8N2, 8 s each
    python3 -m hpbus scan --bauds 9600 --formats 8N1,8E1 --seconds 20

The best setting has repeating frame lengths, repeated identical frames and,
above all, a checksum that verifies. 8N1 and 8N2 cannot be told apart when
only receiving.

## 2. Capture

Interactively (type annotations straight into the same terminal):

    python3 -m hpbus capture --baud 9600 --format 8N1 --echo

Or let the service run and annotate from another SSH session:

    python3 -m hpbus note                    # interactive: one line per action
    python3 -m hpbus note "setpoint 28 -> 29"

Type the note **right after** each action. Leave ~30 s between actions so the
analysis can compare a stable before and after.

Files: `captures/capture-<start time>.jsonl` (the active file), rotated at
20 MB into `.jsonl.gz`; oldest archives are deleted beyond 2 GB
(`--max-file-mb`, `--keep-mb`). Record types:

    {"type":"meta", "ts":..., "baud":9600, "format":"8N1", "gap_ms":3.646, "low_latency":true}
    {"type":"frame","ts":1793295054.304623, "len":8, "hex":"01 03 ...", "gap_ms":20.1}
    {"type":"note", "ts":..., "text":"pressed power off"}
    {"type":"stats","ts":..., "interval_s":60, "frames":120, "bytes":1800}

`ts` is the unix time of the first byte, `gap_ms` the silence before it.
A frame ends after `--gap-chars` (default 3.5) character times of silence,
but never less than `--min-gap-ms` (default 2 ms; USB timing jitter is ~1 ms).

## 3. Analyse

    python3 -m hpbus analyze                         # all files in captures/
    python3 -m hpbus analyze --since "2026-10-30 10:00" --until "2026-10-30 11:00"
    python3 -m hpbus analyze captures/capture-20261030T100000.jsonl.gz --key-bytes 3

Reports frame types (length + first `--key-bytes` bytes), the polling
sequence and period, the checksum (CRC16 Modbus/ARC/USB/Maxim/CCITT/XMODEM/
Kermit/X25, CRC8, sum8/16, xor8; at varying start/end positions, with
constant offsets or complements), byte roles (const / flags / counter /
slow analog / 16-bit candidates), and for each annotation the bytes that
settled on a new value plus any rare frames (likely commands) around it.

## Service

    sudo cp hpbus-capture.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now hpbus-capture
    journalctl -u hpbus-capture -f

## Home Assistant (MQTT)

The service also decodes the bus (`hpbus/protocol.py`) and publishes it to
the Mosquitto broker on `homeassistant.local` (`hpbus/mqtt.py`), read-only:

- credentials in `~/heatpump-bus/mqtt.env` (mode 600):
  `HPBUS_MQTT_USER=...` and `HPBUS_MQTT_PASSWORD=...` (a Home Assistant user)
- topics: `hpbus/state` (retained JSON), `hpbus/status` (online/offline),
  discovery under `homeassistant/<component>/hpbus/...`
- device "Pool heat pump": a climate entity (display only; changing it in
  Home Assistant does nothing), sensors, binary sensors, raw diagnostic registers
- key changes are published at once, the rest at most every 10 s
  (`--mqtt-interval`); unavailable after 15 s without valid frames
- MQTT problems are logged to the journal and never stop the capture

After changing code or `mqtt.env`: `sudo systemctl restart hpbus-capture`.

## Controller service (replaces hpbus-capture)

`python3 -m hpbus serve` (hpbus/controller.py), installed as `hpbus.service`:

- **Display plugged in:** listens and publishes, like the capture service.
  Home Assistant's controls are ignored (`Controller` sensor = display).
- **Display unplugged (bus quiet 10 s):** the Pi polls the pump like the
  display (`Controller` = pi) and Home Assistant controls power (climate
  heat/off), setpoint (15-35 °C) and preset (Silent/Smart/Powerful).
- **Display plugged back in:** the Pi goes silent at once and listens again.

Safety, all in `Policy`:
- heater off after every start and every takeover, until switched on in HA;
- off after 15 min without the broker / with HA offline; stays off;
- off and `Fault lockout` after 3 consecutive reads of an error code (12,
  the pump's comm-loss code, excepted); switching on in HA clears it;
- "on" waits for 5 min after a switch-off; "off" is always immediate;
- if the program dies or hangs (watchdog 20 s), the bus goes quiet and the
  pump stops by itself within 30 s.

Setpoint and preset survive restarts (`captures/controller-state.json`);
power never does. `Last safety action` in HA says why the Pi switched off.
Logging and notes (`python3 -m hpbus note`) work as with the capture service.

Install, replacing the capture service:

    sudo systemctl disable --now hpbus-capture
    sudo cp /home/pi/heatpump-bus/hpbus.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now hpbus
    journalctl -u hpbus -f

Optional hardware watchdog (reboots the Pi if the whole system freezes):

    sudo mkdir -p /etc/systemd/system.conf.d
    printf '[Manager]\nRuntimeWatchdogSec=15\n' | sudo tee /etc/systemd/system.conf.d/watchdog.conf
    sudo systemctl daemon-reexec

Test tools that transmit (stop the service first): `python3 -m hpbus master`
(Pi as master for a fixed time) and `python3 -m hpbus inject` (single frames
next to a running display).

## Tests

    python3 -m unittest -v tests.test_hpbus tests.test_bridge tests.test_master tests.test_controller

## Later

`hpbus/__init__.py` lists the planned modules: `protocol` (decode frames into
state), `mqtt` (Home Assistant discovery: climate entity plus sensors) and a
separate transmit module that stays disabled unless explicitly enabled.
`serialio.PassivePort` has no write method by design.
