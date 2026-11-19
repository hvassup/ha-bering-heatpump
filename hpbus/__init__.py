"""Passive sniffer and analysis tools for the heat pump's RS485 bus.

Layout, so MQTT and (approved) transmitting can be added later:
  serialio   receive-only port access
  framing    byte stream -> frames
  store      rotating JSON Lines log
  checksums  checksum algorithms and search
  capture    scan / capture / note commands
  analyze    offline analysis
Planned: protocol (decode frames into state), mqtt (Home Assistant discovery),
and a separate transmit module that is off unless explicitly enabled.
"""
