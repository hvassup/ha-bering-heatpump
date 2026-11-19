"""Receive-only access to the USB-RS485 adapter.

The bus is shared by the display (master) and the heat pump. Nothing in this
module writes to the port. Transmitting will get its own module, behind an
explicit opt-in, once the protocol is understood and sending has been approved.
"""
from __future__ import annotations

import serial

DEFAULT_DEVICE = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_BH00M5WM-if00-port0"

FORMATS = {
    "8N1": (serial.PARITY_NONE, serial.STOPBITS_ONE),
    "8E1": (serial.PARITY_EVEN, serial.STOPBITS_ONE),
    "8O1": (serial.PARITY_ODD, serial.STOPBITS_ONE),
    "8N2": (serial.PARITY_NONE, serial.STOPBITS_TWO),
}


def char_time(baud: int, fmt: str) -> float:
    """Seconds needed to transmit one character (start + data + parity + stop bits)."""
    parity, stopbits = FORMATS[fmt]
    bits = 1 + 8 + (parity != serial.PARITY_NONE) + (2 if stopbits == serial.STOPBITS_TWO else 1)
    return bits / baud


class PassivePort:
    """Opens the adapter for reading only; there is deliberately no write method."""

    def __init__(self, device: str = DEFAULT_DEVICE, baud: int = 9600, fmt: str = "8N1",
                 read_timeout: float = 0.002):
        parity, stopbits = FORMATS[fmt]
        self.device, self.baud, self.fmt = device, baud, fmt
        # exclusive=True stops a scan and the capture service from sharing the port.
        self._ser = serial.Serial(device, baud, bytesize=serial.EIGHTBITS, parity=parity,
                                  stopbits=stopbits, timeout=read_timeout, exclusive=True)
        self.low_latency = self._enable_low_latency()
        self._ser.reset_input_buffer()

    def _enable_low_latency(self) -> bool:
        # The FT232R holds received bytes for up to 16 ms (its latency timer) before
        # passing them to USB, which hides short gaps between frames. ASYNC_LOW_LATENCY
        # makes the driver set it to 1 ms while the port is open; it resets on replug.
        try:
            self._ser.set_low_latency_mode(True)
            return True
        except (OSError, ValueError, AttributeError):
            return False

    def read(self) -> bytes:
        """Everything already received, or wait up to read_timeout for one byte."""
        return self._ser.read(self._ser.in_waiting or 1)

    def close(self) -> None:
        self._ser.close()

    def __enter__(self) -> PassivePort:
        return self

    def __exit__(self, *exc) -> None:
        self.close()
