"""USB serial device auto-detection.

Filters the system's enumerated serial ports down to ones matching the
Pico's USB VID/PID, then confirms each candidate is actually running this
firmware by opening it, briefly waiting for the connect banner the
firmware sends unprompted on DTR-assert (see antenna_switch.ino's
serviceSerial()), and then actively asking (SERIAL/NAME/VERSION -- all
already-existing, unauthenticated, side-effect-free protocol commands) as
a fallback. The active fallback is load-bearing, not a nicety: DTR-based
connect-edge detection has been observed to intermittently miss a
transition on rapid reopen (the passive banner then never arrives at all),
while sending a command to an already-open connection has proven reliable
in every real-hardware test -- see git history for antenna_switch.ino's
serviceSerial() ordering fix, which this fallback also guards against any
future variant of the same class of issue.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Optional

import serial
from serial.tools import list_ports

# Raspberry Pi Foundation's USB VID, and the default CDC PID the
# arduino-pico core assigns a USB-CDC Arduino sketch. Not guaranteed for
# every board/toolchain configuration -- if a real device isn't being
# found, plug it in and run `python3 -m serial.tools.list_ports -v` to see
# its actual VID:PID and adjust these two constants.
RP2040_USB_VID = 0x2E8A
RP2040_USB_PID = 0x000A

SERIAL_PROBE_TIMEOUT_S = 1.0
SERIAL_BAUDRATE = 115200
DEBUG_LINE_PREFIX = "# "


@dataclass
class DiscoveredSerialDevice:
    port_path: str
    serial: str
    name: str
    firmware: str


def _candidate_ports() -> list[str]:
    return [
        p.device
        for p in list_ports.comports()
        if p.vid == RP2040_USB_VID and p.pid == RP2040_USB_PID
    ]


def probe_port(port_path: str, timeout: float = SERIAL_PROBE_TIMEOUT_S) -> Optional[DiscoveredSerialDevice]:
    """Opens `port_path`, waits briefly for the firmware's connect banner,
    then actively queries SERIAL/NAME/VERSION as a reliable fallback (see
    module docstring). Returns None if nothing valid arrives -- either it
    isn't one of these switches, or the port is already in use by an active
    SerialClient connection elsewhere in this app (both fail to open/
    respond and are silently skipped, same tolerance UDP discovery already
    has for silence)."""
    try:
        ser = serial.Serial(port_path, baudrate=SERIAL_BAUDRATE, timeout=0.2)
    except (serial.SerialException, OSError):
        return None

    try:
        buf = b""
        serial_no = ""
        name = ""
        firmware = ""
        end = time.monotonic() + timeout
        queried = False
        query_at = time.monotonic() + 0.3
        while time.monotonic() < end and not (serial_no and firmware):
            if not queried and time.monotonic() >= query_at:
                try:
                    ser.write(b"SERIAL\n")
                    ser.write(b"NAME\n")
                    ser.write(b"VERSION\n")
                except serial.SerialException:
                    break
                queried = True
            try:
                chunk = ser.read(ser.in_waiting or 1)
            except serial.SerialException:
                break
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.replace(b"\r", b"").decode("ascii", errors="replace").strip()
                if text.startswith(DEBUG_LINE_PREFIX):
                    continue
                if text.startswith("SERIAL "):
                    serial_no = text[len("SERIAL ") :]
                elif text.startswith("NAME "):
                    name = text[len("NAME ") :]
                elif text.startswith("VERSION "):
                    firmware = text[len("VERSION ") :]
        if not serial_no:
            return None
        return DiscoveredSerialDevice(port_path=port_path, serial=serial_no, name=name, firmware=firmware)
    finally:
        try:
            ser.close()
        except serial.SerialException:
            pass


class SerialDiscoveryWorker(threading.Thread):
    """One-shot background scan: probes every VID/PID-matching serial port
    and posts the results to `result_queue` as {"type":
    "serial_discovery_done", "devices": [...]} and exits.
    """

    def __init__(self, result_queue: "queue.Queue[dict]") -> None:
        super().__init__(daemon=True)
        self._result_queue = result_queue

    def run(self) -> None:
        devices = [d for d in (probe_port(p) for p in _candidate_ports()) if d is not None]
        self._result_queue.put({"type": "serial_discovery_done", "devices": devices})
