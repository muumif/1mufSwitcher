"""TCP connection to one antenna switch. See README.md for the protocol."""

from __future__ import annotations

import queue
import socket
import threading
import time
from typing import Optional

# Placeholder shown until the device's own LABELS message arrives. Labels
# live on the device, not in this client's config, so any client can connect
# cold and see the real names.
DEFAULT_LABEL = "Antenna {}"

PING_INTERVAL_S = 10.0
PONG_TIMEOUT_S = 5.0
RECV_TIMEOUT_S = 0.5
BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 5.0


class ConnState:
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    STOPPED = "stopped"


class NetworkClient(threading.Thread):
    """Background thread owning the TCP connection to one antenna switch,
    fixed for the lifetime of this object (a new MainWindow/NetworkClient
    pair is created each time the user picks a device in the browser).

    All communication with the UI goes through `ui_queue` (worker -> UI).
    Commands are sent via `send_command()` (UI -> worker), which is
    thread-safe. No Tk calls are made from this thread.
    """

    def __init__(self, ip: str, port: int, ui_queue: "queue.Queue[dict]") -> None:
        super().__init__(daemon=True)
        self._ip = ip
        self._port = port
        self._ui_queue = ui_queue
        self._outbound: "queue.Queue[str]" = queue.Queue()
        self._stop_event = threading.Event()
        self._sock: Optional[socket.socket] = None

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

            sock = self._try_connect(self._ip, self._port)
            if sock is None:
                self._post_status(ConnState.RECONNECTING)
                if self._wait_backoff(backoff):
                    continue  # stop requested
                backoff = min(backoff * 2, BACKOFF_MAX_S)
                continue

            self._sock = sock
            backoff = BACKOFF_INITIAL_S
            self._post_status(ConnState.CONNECTED)
            self._service_connection(sock)
            self._sock = None

            if self._stop_event.is_set():
                break
            self._post_status(ConnState.RECONNECTING)

        self._post_status(ConnState.STOPPED)
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass

    def _try_connect(self, ip: str, port: int) -> Optional[socket.socket]:
        try:
            sock = socket.create_connection((ip, port), timeout=3.0)
            sock.settimeout(RECV_TIMEOUT_S)
            return sock
        except OSError:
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

    def _service_connection(self, sock: socket.socket) -> None:
        recv_buf = b""
        last_ping_sent = time.monotonic()
        awaiting_pong = False

        while not self._stop_event.is_set():
            # 1. Try to receive data.
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                chunk = None
            except OSError:
                return  # connection error -> caller transitions to reconnecting

            if chunk is not None:
                if chunk == b"":
                    return  # peer closed the connection
                recv_buf += chunk
                while b"\n" in recv_buf:
                    line, recv_buf = recv_buf.split(b"\n", 1)
                    line = line.replace(b"\r", b"").decode("ascii", errors="replace").strip()
                    if not line:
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
                        sock.sendall(text.encode("ascii"))
                    except OSError:
                        return
            except queue.Empty:
                pass

            # 3. Keepalive.
            now = time.monotonic()
            if not awaiting_pong and now - last_ping_sent >= PING_INTERVAL_S:
                try:
                    sock.sendall(b"PING\n")
                except OSError:
                    return
                last_ping_sent = now
                awaiting_pong = True
            elif awaiting_pong and now - last_ping_sent > PONG_TIMEOUT_S:
                return  # keepalive timed out -> treat as dropped

        try:
            sock.close()
        except OSError:
            pass

    def _handle_line(self, line: str) -> None:
        sep = line.find(" ")
        verb = (line[:sep] if sep != -1 else line).upper()
        rest = line[sep + 1 :] if sep != -1 else ""

        if verb == "STATE" and rest:
            try:
                antenna = int(rest)
            except ValueError:
                return
            self._ui_queue.put({"type": "state", "antenna": antenna})
        elif verb == "LABELS":
            # Rest of the line is "|"-separated label text, which may itself
            # contain spaces, so it must not be split on whitespace.
            labels = {i + 1: text for i, text in enumerate(rest.split("|")[:6])}
            self._ui_queue.put({"type": "labels", "labels": labels})
        elif verb == "ACTIVE":
            active = {i + 1: flag == "1" for i, flag in enumerate(rest.split("|")[:6])}
            self._ui_queue.put({"type": "active", "active": active})
        elif verb == "NAME":
            self._ui_queue.put({"type": "name", "name": rest})
        elif verb == "SERIAL":
            self._ui_queue.put({"type": "serial", "serial": rest})
        elif verb == "VERSION":
            self._ui_queue.put({"type": "firmware", "firmware": rest})
        elif verb == "AUTHOK":
            self._ui_queue.put({"type": "auth", "success": True, "message": "Logged in"})
        elif verb == "AUTHERR":
            self._ui_queue.put(
                {"type": "auth", "success": False, "message": rest or "authentication failed"}
            )
        elif verb == "PWOK":
            self._ui_queue.put({"type": "pwchange", "success": True})
        elif verb == "ERR":
            message = line[4:] if len(line) > 4 else "unknown error"
            self._ui_queue.put({"type": "error", "message": message})
        # PONG is consumed by the caller before reaching here; unrecognized
        # lines are ignored.

    def _post_status(self, value: str) -> None:
        self._ui_queue.put({"type": "status", "value": value})
