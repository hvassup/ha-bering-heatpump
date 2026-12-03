# BEXP20i display bus protocol

Status (2026-10-29): **Modbus RTU, 9600 8N1, display = master, heat pump =
slave 2.** Power, setpoint and Powerful/Smart/Silent are decoded; most
measurements have likely meanings. Heat/cool/auto mode not yet captured.

Confidence: **confirmed** (seen changing with an annotated action, or
unambiguous), **likely** (consistent with all captures, not proven), **guess**.

Register numbers below are Modbus addresses (0-based), values big-endian.

## Physical layer

| Item | Value | Confidence |
|---|---|---|
| Wires | +12 V, GND, A, B | confirmed (measured) |
| Wire colours (tap) | green = GND, blue = A, blue/white = B | confirmed |
| Levels with display running | A-GND 3.5-4.5 V, B-GND 0-1 V, A-B 3-4.5 V, flickering | confirmed |
| Transceiver in display | MAX485 (half duplex) | confirmed (PCB) |
| Display PCB | XKAC01-V1.0: MCU, MAX485, HT1381 RTC, TM1620 LED driver | confirmed |
| Tap | DSD TECH SH-U11 (FT232R), 1 = A+, 2 = B-, 5 = GND | confirmed working |
| Display cable 4-pin connector | pin 1 = A (~+4.6 V idle), pin 2 = GND, pin 3 = B (~0 V idle), pin 4 = +13.8 V from the pump | confirmed (measured 2026-10-30) |
| SH-U11 own bias | its terminals show ~4.75 V on A even when connected to nothing, so voltages at the adapter cannot prove a connection | confirmed |
| Pi device | `/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_<serial>-if00-port0` (pass with `--device`) | confirmed |
| Line settings | 9600 baud 8N1 (8N2 indistinguishable on receive) | confirmed (100% CRC) |

## Bus cycle

The display polls slave 2 with four transactions, ~205 ms apart; the whole
cycle repeats every **0.988 s**. The slave answers after ~10 ms.
Checksum: standard Modbus CRC16, little-endian. Confidence: confirmed.

| # | Request (display -> pump) | Response | Content |
|---|---|---|---|
| 1 | FC15 write 16 coils from 0, 1 data byte | echo `02 0f 00 00 00 10` | commands (bits) |
| 2 | FC16 write 10 holding registers from 0 | echo `02 10 00 00 00 0a` | settings |
| 3 | FC02 read 48 discrete inputs from 0 | 6 bytes | status / alarm bits |
| 4 | FC04 read 17 input registers from 0 | 34 bytes | measurements |

The display rewrites the coils and holding registers **every cycle** and
keeps the settings in its own non-volatile memory (see the replug test
below); the pump stores nothing and stops without a master. Consequences for
control:

- Injecting writes into the gaps does not work: the display overwrites them
  within ~1 s.
- Pi as sole master (display removed): full control, the Pi must hold the
  state, no physical display.
- Pi in between (second adapter): the Pi rewrites values on their way to the
  pump; the display keeps showing its own setpoint/mode, out of sync.
- Bus-free on/off: switch the pool filtration pump (smart plug/relay). The
  flow switch stops the heat pump (bus shows IR3 = 9) and it restarts after
  the delay once flow returns; the manual describes this as intended
  behaviour. On/off only, and it couples filtration to heating. Check the
  heat pump's own pump dry contact (terminals 1-2, parameter P3) first.

## Coils (FC15, display -> pump)

Data byte seen: `0x05` (on) / `0x04` (off).

| Coil | Meaning | Confidence |
|---|---|---|
| 0 | power: 1 = on, 0 = off | confirmed (19:30:33 off, 19:31:33 on) |
| 2 | always 1; possibly heat mode | guess (mode changes not captured yet) |
| 1, 3-15 | always 0 | - |

## Holding registers (FC16, display -> pump)

Example: `010e 00c8 0118 0000 0000 0000 0001 0032 015e 01f4`

| Reg | Value seen | Meaning | Confidence |
|---|---|---|---|
| HR0 | 160 / 270 / 280 | setpoint, 0.1 °C (27.0 / 28.0; 16.0 set by user at 20:22:38) | confirmed |
| HR1 | 200 | 20.0: second setpoint or limit (cooling setpoint?) | guess |
| HR2 | 280 | 28.0: another setpoint (auto mode?) | guess |
| HR3-5 | 0 | - | - |
| HR6 | 0 / 1 / 2 | **0 = Silent, 1 = Smart, 2 = Powerful** | confirmed (20:17:35/43/51) |
| HR7 | 50 | unknown parameter | - |
| HR8 | 350 | unknown; equals IR6 at standby (EEV initial steps?) | guess |
| HR9 | 500 | unknown parameter (EEV max steps?) | guess |

The display also wrote HR6 = 0 by itself when the fault at 20:18:51 occurred.

## Discrete inputs (FC02, pump -> display)

6 data bytes = inputs 0-47; input n is bit (n % 8) of byte n / 8.

| Input | Meaning | Confidence |
|---|---|---|
| 2 | alarm for code 9 (set 20:18:54 - 20:21:48) | likely |
| 3 | alarm for code 4 / EE04 (set 20:22:40) | likely |
| 40, 41 | compressor / fan running (off ~0.5 s after power off, on ~15 s after start) | likely |
| 43 | water pump running (off ~15 s after compressor, on first at start) | likely |
| 45 | set 0.2 s after an injected power-on (22:57:52); off at 22:55 with the display long off; but **on** at 11:02 (30.10.) with power off under the Pi as master; flickered during the flow fault | unknown |

## Input registers (FC04, pump -> display)

| Reg | Range seen | Meaning | Confidence |
|---|---|---|---|
The manual's "d" parameter menu (d0-d11, see below) lists the same set of
readings, which is what most of these meanings are matched against.

| Reg | Range seen | Meaning | Manual | Confidence |
|---|---|---|---|---|
| IR0 | 253-256 | water inlet temperature, 0.1 °C | d1 | confirmed (display showed 25.5 = 255 at 20:29) |
| IR1 | 253-304 | water outlet temperature, 0.1 °C (= inlet when off) | d2 | likely |
| IR2 | 166-203 | ambient air temperature, 0.1 °C | d3 | likely |
| IR3 | 0, 4, 9 | error code: 0 = none, 4 = EE04, 9 = seen during no-flow (manual: EE03) | - | 4 confirmed; numbering is not simply the EE number |
| IR4 | 41-212 | piping (evaporator coil) temperature, 0.1 °C | d5 | likely |
| IR5 | 336-877 | gas discharge temperature, 0.1 °C | d6 | likely |
| IR6 | 0-350 | EEV steps (d7 shows steps / 5; 350 at standby = HR8) | d7 | likely |
| IR7 | 0-99 | compressor running frequency, Hz | d8 | likely |
| IR8 | 0-17 | compressor current, A (manual range 0-30 A) | d9 | likely |
| IR9 | 240-500 | fan speed, rpm (manual range 0-1200) | d10 | likely |
| IR10 | 0 / 1 / 2 | run state: 0 = stopped; 1 and 2 both seen with the compressor running (1 at 45 Hz in Silent, 20:40), so not "starting" | - | 0 likely, 1/2 unknown |
| IR11 | 0-8 | frequency limitation code, bitmask: 1 coil temp, 2 over-heat/cool, 4 drive current, 8 drive voltage, 16 drive temp | d4 | guess (values fit a bitmask) |
| IR12 | 410 | constant | - |
| IR13 | 60 | constant | - |
| IR14 | 0-99 | follows the compressor (power, current or target frequency?) | guess |
| IR15 | 0 | - | - |
| IR16 | 1314 (0x0522) | constant; firmware version? | guess |

## Sequences seen

- **Power off** (19:30:33): coil 0 -> 0; DI 40/41 off after 0.5 s;
  IR7 -> 0; DI 43 off and IR10 -> 0 after 15 s.
- **Power on** (19:31:33): coil 0 -> 1; nothing for 2 min (restart delay);
  then IR10 = 1 and DI 43 on, DI 40/41 on 15 s later, IR10 = 2 after 3 min.
- **Fault** (20:18:51, no user action annotated): IR3 4 -> 9, DI 2 on,
  compressor and water pump off, IR10 -> 0, display wrote HR6 = 0.
  Outlet temperature rose 27.5 -> 30.4 °C with the compressor off.
  Cause: the user switched off the pool circulation pump, so **IR3 = 9 is
  very likely the no-water-flow fault**. Cleared at 20:21:48 when the
  circulation pump came back on.
- **EE04** (20:22:40): 2 s after the user lowered the setpoint to 16.0 °C
  (trying to get cooling), IR3 = 4 and DI 3 set; the display showed EE04. The
  manual: EE04 = outlet water > setpoint + 7 °C in heating mode (25.6 vs 16.0).
  Cleared within a minute.

- **Display unplug / replug** (20:36:51 - 20:38:26): the bus is completely
  silent for ~95 s (the display is the only master). On power-up the display
  sends FC04, FC02, FC04 (reads only), then its normal FC15/FC16 writes with
  the previous state (power on, setpoint 27.0, Silent). It never reads coils
  or holding registers, and no input register contains those values, so
  **the settings are stored in the display, not the pump** (confirmed). The
  first reply after reconnecting had IR3 = 12 (cleared on the next read):
  likely the pump's communication-loss code.

## Transmit tests (2026-10-29, approved steps only)

Sent with `python3 -m hpbus inject read|noop` (capture service stopped), one
frame each, ~40 ms into the ~205 ms gap after the pump's FC04 reply. Logs:
`captures/inject-20261029T214345.jsonl`, `captures/inject-20261029T214409.jsonl`.

| Step | Sent | Pump | Display | Confidence |
|---|---|---|---|---|
| read | FC04 read IR0-16 | full reply ~10 ms after our frame, valid CRC, same values the display just got | delayed its next request to ~247 ms after the pump's reply to us (cycle +~100 ms once), then normal | confirmed |
| noop | the display's own last FC16 write, byte for byte | normal echo ~10 ms after our frame; no change in state, IR3 = 0 | next request ~213 ms after the pump's echo to us; normal afterwards | confirmed |
| setpoint 28 | the display's FC16 write with HR0 = 280 (21:47:13.646, `inject-20261029T214712.jsonl`) | normal echo; no visible change (compressor 35 Hz, IR3 = 0). Water 25.5 °C is below 27 and 28, so heating is right either way | restored 27.0 °C with its regular write 0.49 s later; no other reaction | write accepted; effect not observable |

Findings:
- The pump answers any master on the bus; nothing ties it to the display.
- The display times each request from the **last traffic it hears**, so it
  gives way to frames sent in the gaps instead of colliding with them.
- The SH-U11 does not receive its own transmission (receiver off while
  sending), so our frames are visible only as `tx` records in the log.
- The pump does not report the setpoint it is using, so a changed value can
  only be seen through its behaviour.

**Hold test** (21:50:44-21:51:44, `inject-20261029T215043.jsonl`):
`inject hold --value 24 --max-change 3 --seconds 60`. After each display
write (27.0) the tool re-sent it with HR0 = 240, ~40 ms after the pump's ack.

- 55 writes, all acknowledged (median 41 ms); 24.0 °C was in place for 0.99 s
  of each cycle (~92 %), 27.0 for the ~90 ms between the display's write and
  ours. The display's cycle stretched from 0.988 to ~1.08 s (it backs off).
- Inlet 25.5 °C, so by the manual's "stop at Tset + 1" rule (25.0) the
  compressor should have stopped. **It did not within 60 s**: 35 Hz, IR10 = 1,
  IR3 = 0, DI unchanged throughout and for 20 s after.
- Not explained yet. Candidates: the stop rule has a delay longer than 60 s;
  the pump acts on the setpoint only at moments that fall in the display's
  ~90 ms window; or the setpoint the pump uses comes from somewhere else.
  Earlier evidence that the pump does act on HR0 quickly: when the user set
  16.0 °C at the display (20:22:38), EE04 followed 2 s later.

**Power-off test** (22:00:50.983, `inject-20261029T220050.jsonl` and the
passive `capture-20261029T220104.jsonl`): one FC15 write with coil 0 cleared,
`02 0f 00 00 00 10 02 04 00 f4 10` (byte-identical to the display's own
power-off at 19:30:33), sent ~40 ms after the pump's ack to the display's
FC15 write. **The pump acted on it exactly as on a display power-off**:

| Time | Event | Display power-off at 19:30 |
|---|---|---|
| 22:00:50.983 | sent; pump ack 22 ms later | - |
| 22:00:51.491 | DI 40/41 off (compressor, fan) | same, +0.5 s |
| ~22:00:51.9 | display's next FC15 sets power on again | - |
| 22:01:06.5 | IR10 1 -> 0 | same, +15 s |
| 22:01:07.3 | DI 43 off (water pump) | same, +15 s |
| 22:03:52.2 | DI 43 on, IR10 0 -> 1 (restart delay ~3 min) | same as power-on at 19:31 |
| 22:04:06.0 | DI 40/41 on, compressor ramping (14 Hz) | same |

No error code at any point. So **a single injected power-off write stops the
heat pump**, and the display's routine "power on" one second later does not
cancel it: the pump goes through its normal stop and restart delay. Power can
therefore be switched off from the bus without new hardware; staying off
would need the off write repeated after each display write (not tested).
The setpoint hold showing no effect is now more likely a matter of the
pump's stop logic or timing than of ignoring a second master.

**Hold-on test** (22:57:51-23:00:55, `inject-20261029T225751.jsonl`): display
set to off; after each display FC15 write (`... 02 04 00 f4 10`) the tool sent
it again with power on (`... 02 05 00 f5 80`), so the pump saw "off" for
~90 ms per cycle. Planned 6 min; ended after ~3 min when the SSH session
dropped and the script was killed (sending stopped, display's off took over).
No missed cycles (144/144 up to 23:00:25), no error codes.

| Time | Event |
|---|---|
| 22:57:52.9 | first "on"; DI 45 set 0.2 s later |
| 22:58:37.6 | DI 43 (water pump) on, IR10 0 -> 1 |
| 22:58:51.4 | aborted: DI 43 off, IR10 -> 0 |
| 22:58:52.5 | DI 43 on, IR10 -> 1 again |
| 22:59:06.3 | DI 40/41 on (compressor, fan) |
| 22:59:08.4 | DI 40/41 off after 2 s |
| 22:59:23.3 | DI 43 off, IR10 -> 0; stayed off to the end (restart delay) |

Conclusion: the pump accepts an injected "on" (DI 45 follows it at once),
but the display's "off" write in every cycle interrupts the start sequence,
so **"display off, Pi switches on" does not work** and short-cycles the
compressor. The window cannot be removed: the pump always processes the
display's own write first. The mirror case (display on, Pi holding off)
probably has the same problem with brief "on" windows (untested).
DI 45 now looks like "unit switched on" (on 0.2 s after the first "on").

- Not tested (not approved): holding power off; a longer setpoint hold;
  the Pi as sole master with the display unplugged.

## Pi as sole master (display unplugged)

`python3 -m hpbus master` (hpbus/master.py) sends the display's cycle with the
display's timing and values. Adapter wired straight to the display cable's
4-pin connector (1 -> pin 1, 2 -> pin 3, 5 -> pin 2, pin 4 unused).

- 08:34-08:56: no replies at all (488 requests). Cause: bad contact of the
  bare wires in the connector; fixed by stripping more wire. The display,
  plugged back in meanwhile, worked at once.
- **11:02:54, test A (power off, 30 s): 124 requests, 124 valid replies**,
  error 0, power off, 0 Hz, DI `00 00 00 00 00 20`. The pump accepts the Pi as
  its only master.
- DI 45 was on here with power off, so its meaning is open again (it was off
  at 22:55 with power off, and came on with an injected power-on at 22:57).
- **11:04:53, test B (power on, planned 6 min with a 30 s pause at 5 min),
  `master-20261030T110453.jsonl`**: the pump started under the Pi: DI 43
  (water pump) at 11:05:42 (+45 s), DI 40/41 at 11:05:56, compressor ramping
  4 -> 12 Hz by 11:06:19. Then replies went **missing** (no garbled bytes,
  just silence) from 11:06:17, completely from 11:06:19.7; the master quit
  after 5 misses. Most likely the bare wires in the connector lost contact
  when the compressor started and the unit vibrated. The planned pause was
  never reached.
- **Real fail-safe observed**: when communication resumed at 11:06:49
  (`master-20261030T110646.jsonl`, power off, 64/64 replies), the compressor
  was already stopped (0 Hz) after < 30 s without a working master; the water
  pump was in its after-run and stopped 1 s after our power-off.
- Needed before going further: a proper connection to the 4-pin connector
  (matching plug, crimped pins, ferrules or a screw terminal), not bare wires.
- 11:20:46 after re-wiring: test A 84/84 replies.
- **11:21:18, test B rerun (`master-20261030T112118.jsonl`)**: DI 43 on at
  11:21:22, DI 40/41 at 11:21:37, compressor 2 Hz at 11:21:56 ramping to 60 Hz
  by 11:22:45, then easing to ~36 Hz by 11:24. **739 of 740 requests answered
  while the compressor ran**: the wiring holds under vibration now. The
  master was killed ~20 s after the SSH session dropped (last log entry
  11:24:24), before the planned pause; the pump was found stopped (0 Hz,
  run 0, DI 43 off) at 11:29:05. Tests must run detached from SSH.
- **11:30:17, test B complete (detached; `master-20261030T113017.jsonl`,
  `testB-output.txt`)**, power on, 5 min, polling paused 30 s at 3 min:

| Time | Event |
|---|---|
| 11:30:21 | first reply: IR3 = 12 after ~56 s without a master; cleared on the next read |
| 11:31:05 | DI 43 on (water pump), IR10 = 1 |
| 11:31:20 | DI 40/41 on |
| 11:31:39 - 11:32:27 | compressor 3 -> 60 Hz, then steady at 60 Hz; every request answered |
| 11:33:20.9 | **polling stopped** (simulated Pi failure) |
| 11:33:50.7 | polling resumed |
| 11:33:51.5 | **compressor 0 Hz, IR10 = 0**, DI 40/41 off, DI 43 still on (after-run); IR3 = 0 |
| 11:33:52.5 | DI 43 off; stayed stopped until the end (11:35:19) despite power on (restart delay) |

  **Fail-safe confirmed: ≤ 30 s without a master stops the compressor**, and
  the pump then waits out its restart delay even when polling and "power on"
  return. IR3 = 12 (comm loss) was flagged after ~56 s of silence but not
  after 30 s, so the comm-loss code comes later than the stop.

## Error codes (manual, section 8.1)

The manual's table is badly laid out, so the code-to-text pairing for EE05
onwards is uncertain. Clear ones:

| Code | Meaning |
|---|---|
| PP01 / PP02 / PP03 | inlet / outlet / piping temperature sensor failure |
| PP10 | piping temperature too high (cooling) |
| PP11 | outlet water too cold in cooling mode (Tset - Tout > 7) |
| EE01 / EE02 | high / low pressure failure |
| EE03 | water flow failure (flow switch / no flow) |
| EE04 | water overheating: Tout - Tset > 7 in heating mode |
| EE05 | discharge temperature too high |
| EE08-EE11 (approx.) | communication failure controller <-> main board |
| EE12-EE28 | driver board, IPM/PFC, fan motor, compressor, EEPROM faults |

The code number on the bus (IR3) is not always the EE number: 4 matched
EE04, but the flow fault showed 9 where the manual says EE03. Note down what
the display shows next time a code appears.

## Display menus (manual, section 7.4)

- d0-d11 (read only): d0 IPM temp, d1 inlet, d2 outlet, d3 ambient,
  d4 frequency limit code, d5 piping, d6 discharge, d7 EEV step, d8
  compressor Hz, d9 compressor current, d10 fan rpm, d11 last error.
- P0-P7 (settings, held by the display): P0 forced defrost, P1 working mode
  (1 heat / 0 cool), P2 timer on/off, P3 water pump always running, P4 clock,
  P5/P6 timer on/off times, P7 inlet temperature correction.
- Heating only / Auto / Cooling only; Powerful / Smart / Silent (default Smart).
- The display has the clock and timers (HT1381 RTC), not the pump.

Source: AstralPool Bering inverter manual (covers BEXP05i-BEXP30i),
https://piscihome.es/wp-content/uploads/2021/03/Bering-Inverter-AstralPool-manual.pdf

## Not yet captured

- Heat / cool / auto mode
- Error code meanings (compare IR3 with the code shown on the display)
- Defrost

## Capture log

| Date | File(s) | Actions annotated | Notes |
|---|---|---|---|
| 2026-10-29 19:24-20:12 | capture-20261029T192409.jsonl.gz | setpoint 27/28, power off/on, Powerful | ends with a cut-off line: the user rebooted the Pi at ~20:12 (it was hard to reach; its Wi-Fi is unstable where it is mounted) |
| 2026-10-29 20:13- | capture-20261029T201300.jsonl | Silent, Smart, Powerful | fault at 20:18:51 |

## Tooling notes

- `timeline.py` prints register-level changes and notes:
  `python3 tools/timeline.py [files]`.
- About 0.3% of frames are split or merged by the gap framer, likely Pi
  scheduling hiccups; harmless for analysis.
