"""USB serial connection to one antenna switch. See README.md for the
protocol -- identical to the TCP protocol NetworkClient speaks; only the
transport differs. See network.py for the transport this mirrors."""

from __future__ import annotations

import queue
import threading
import time
from typing import Optional

import serial

from .network import ConnState
from .protocol import parse_line

PING_INTERVAL_S = 10.0
PONG_TIMEOUT_S = 5.0
RECV_TIMEOUT_S = 0.5
BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 5.0

# Native USB CDC on the Pico ignores the configured baud rate entirely (it
# runs at full USB speed regardless); this value only exists because
# pyserial's constructor requires one.
SERIAL_BAUDRATE = 115200

# Firmware debug output (DEBUG_SERIAL) is prefixed with this so it can never
# be mistaken for a protocol reply/broadcast -- see antenna_switch.ino.
DEBUG_LINE_PREFIX = "# "


class SerialClient(threading.Thread):
    """Background thread owning the USB serial connection to one antenna
    switch, mirroring NetworkClient's shape (see network.py) so MainWindow
    can use either interchangeably via the same send_command()/stop()/
    ui_queue surface.

    All communication with the UI goes through `ui_queue` (worker -> UI).
    Commands are sent via `send_command()` (UI -> worker), which is
    thread-safe. No Tk calls are made from this thread.
    """

    def __init__(self, port_path: str, ui_queue: "queue.Queue[dict]") -> None:
        super().__init__(daemon=True)
        self._port_path = port_path
        self._ui_queue = ui_queue
        self._outbound: "queue.Queue[str]" = queue.Queue()
        self._stop_event = threading.Event()
        self._ser: Optional[serial.Serial] = None

    # --- Public, thread-safe API -------------------------------------------------

    def send_command(self, text: str) -> None:
        self._outbound.put(text)

    def stop(self) -> None:
        self._stop_event.set()

    # --- Thread body ---------------------------------------------------------

    def run(self) -> None:
        backoff = BACKOFF_INITIAL_S
        while not self._stop_event.is_set():
            self._post_status(ConnState.CONNECTING)

            ser = self._try_connect(self._port_path)
            if ser is None:
                self._post_status(ConnState.RECONNECTING)
                if self._wait_backoff(backoff):
                    continue  # stop requested
                backoff = min(backoff * 2, BACKOFF_MAX_S)
                continue

            self._ser = ser
            backoff = BACKOFF_INITIAL_S
            self._post_status(ConnState.CONNECTED)
            self._service_connection(ser)
            self._ser = None

            if self._stop_event.is_set():
                break
            self._post_status(ConnState.RECONNECTING)

        self._post_status(ConnState.STOPPED)
        if self._ser is not None:
            try:
                self._ser.close()
            except serial.SerialException:
                pass

    def _try_connect(self, port_path: str) -> Optional[serial.Serial]:
        try:
            return serial.Serial(port_path, baudrate=SERIAL_BAUDRATE, timeout=RECV_TIMEOUT_S)
        except (serial.SerialException, OSError):
            return None

    def _wait_backoff(self, backoff: float) -> bool:
        """Sleeps up to `backoff` seconds in small increments.

        Returns True if it should abandon this backoff early (stop
        requested), False if it slept the full time.
        """
        end = time.monotonic() + backoff
        while time.monotonic() < end:
            if self._stop_event.is_set():
                return True
            time.sleep(0.1)
        return self._stop_event.is_set()

    def _service_connection(self, ser: serial.Serial) -> None:
        recv_buf = b""
        last_ping_sent = time.monotonic()
        awaiting_pong = False

        while not self._stop_event.is_set():
            # 1. Try to receive data.
            try:
                chunk = ser.read(ser.in_waiting or 1)
            except serial.SerialException:
                return  # port gone (unplugged, etc.) -> caller reconnects

            if chunk:
                recv_buf += chunk
                while b"\n" in recv_buf:
                    line, recv_buf = recv_buf.split(b"\n", 1)
                    line = line.replace(b"\r", b"").decode("ascii", errors="replace").strip()
                    if not line:
                        continue
                    if line.startswith(DEBUG_LINE_PREFIX):
                        self._ui_queue.put({"type": "debug_log", "line": line[len(DEBUG_LINE_PREFIX) :]})
                        continue
                    if line == "PONG":
                        awaiting_pong = False
                    else:
                        self._handle_line(line)

            # 2. Drain outbound commands.
            try:
                while True:
                    text = self._outbound.get_nowait()
                    try:
                        ser.write(text.encode("ascii"))
                    except serial.SerialException:
                        return
            except queue.Empty:
                pass

            # 3. Keepalive.
            now = time.monotonic()
            if not awaiting_pong and now - last_ping_sent >= PING_INTERVAL_S:
                try:
                    ser.write(b"PING\n")
                except serial.SerialException:
                    return
                last_ping_sent = now
                awaiting_pong = True
            elif awaiting_pong and now - last_ping_sent > PONG_TIMEOUT_S:
                return  # keepalive timed out -> treat as dropped

        try:
            ser.close()
        except serial.SerialException:
            pass

    def _handle_line(self, line: str) -> None:
        msg = parse_line(line)
        if msg is not None:
            self._ui_queue.put(msg)

    def _post_status(self, value: str) -> None:
        self._ui_queue.put({"type": "status", "value": value})
