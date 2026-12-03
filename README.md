# Bering heat pump for Home Assistant

Control an **AstralPool Bering BEXP20i** pool heat pump from Home Assistant,
locally, without the vendor's display or app.

A Raspberry Pi with a USB-RS485 adapter connects to the cable between the heat
pump and its wired display. The Pi speaks the pump's protocol (Modbus RTU,
fully documented in [PROTOCOL.md](PROTOCOL.md)) and appears in Home Assistant
via MQTT discovery. No custom component is needed.

<p align="center">
  <img src="docs/images/ha-climate-card.png" alt="The heat pump as a climate entity in Home Assistant" width="380">
</p>

**What you get in Home Assistant**

- A climate entity: power on/off and setpoint (15–35 °C)
- Preset: Silent / Smart / Powerful
- Sensors: water inlet/outlet, ambient, coil and discharge temperature,
  compressor frequency and current, estimated power, fan speed, error code
- Binary sensors: compressor running, water pump, no water flow, problem
- Raw diagnostic registers for anyone who wants to dig further
- `Controller` and `Last safety action` sensors, so you always know who is in
  charge and why the pump was switched off

**Two modes, switched automatically**

| Display | What happens |
|---|---|
| Plugged in | Read-only. The Pi listens and publishes the state; the display stays in charge. |
| Unplugged | The Pi takes over polling the pump, and Home Assistant controls it. |

Plug the display back in and the Pi goes silent immediately.

> ⚠️ **Use at your own risk.** This sends commands to a heating appliance and
> is not affiliated with or endorsed by AstralPool/Fluidra. It may void your
> warranty. Safety measures are built in (see below), but you are responsible
> for your installation. Disconnect mains power before opening the pump.

## Hardware

| Part | Used here |
|---|---|
| Computer | Raspberry Pi Zero 2 W (any Linux box with USB works) |
| RS485 adapter | DSD TECH SH-U11 (FT232R); other USB-RS485 adapters should work |
| Connection | 3 wires into the display cable: A, B and GND |

<p align="center">
  <img src="docs/images/install-overview.jpg" alt="Installed: wired display, Raspberry Pi in a red case, USB-RS485 adapter on the display cable" width="420">
</p>

Display cable, 4-pin connector (measured on a BEXP20i):

| Pin | Signal | Adapter (SH-U11) |
|---|---|---|
| 1 | A (~+4.6 V idle) | 1 = A+ |
| 2 | GND | 5 = GND |
| 3 | B (~0 V idle) | 2 = B- |
| 4 | +13.8 V from the pump | **do not connect** |

<p align="center">
  <img src="docs/images/connector-pins.jpg" alt="The 4-pin display connector with pins numbered 1 to 4" width="280">
  &nbsp;
  <img src="docs/images/rs485-tap.jpg" alt="The USB-RS485 adapter wired into the cable from the heat pump, display unplugged" width="280">
</p>
<p align="center"><em>Left: pin numbering used in the table. Right: the adapter wired into the
pump's cable, with the display unplugged so the Pi is in control.</em></p>

Use a proper connector, crimped pins or ferrules. Bare wires lost contact
under compressor vibration during testing.

## Install

On the Pi (Raspberry Pi OS):

    sudo apt install python3-serial python3-paho-mqtt
    git clone https://github.com/hvassup/ha-bering-heatpump ~/heatpump-bus
    cd ~/heatpump-bus
    mkdir captures      # the service may only write here (logs and saved settings)

MQTT credentials (a Home Assistant user), mode 600:

    printf 'HPBUS_MQTT_USER=...\nHPBUS_MQTT_PASSWORD=...\n' > mqtt.env
    chmod 600 mqtt.env

Start the service. In `hpbus.service`, edit `--mqtt-host` if your broker is
not `homeassistant.local`, and add `--device <port>` if your adapter is not
`/dev/ttyUSB0`. A `/dev/serial/by-id/...` path survives reboots and replugging
best; `ls /dev/serial/by-id/` shows yours.

    sudo cp hpbus.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now hpbus
    journalctl -u hpbus -f

The device "Pool heat pump" then appears in Home Assistant under
**Settings → Devices → MQTT**.

## Safety

- The heater is off after every start and every takeover until you switch it on in Home Assistant.
- It switches off after 15 min without the MQTT broker or Home Assistant.
- It switches off with a `Fault lockout` after 3 consecutive error codes.
- "On" waits 5 min after a switch-off; "off" is always immediate.
- If the program hangs, systemd's watchdog restarts it and the pump stops by itself within 30 s.

## Status

Runs daily on my own pool. Power, setpoint and presets are confirmed; heat/
cool/auto mode is not decoded yet. Have a Bering, or another heat pump with an
**XKAC01** display board? Please open an issue. It may use the same protocol.

## More

- [PROTOCOL.md](PROTOCOL.md): every register, how it was found, and how sure I am
- [docs/TOOLS.md](docs/TOOLS.md): the sniffer, analysis tools, capture service and tests

## License

[MIT](LICENSE). Provided as is, without warranty.
