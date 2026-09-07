#!/usr/bin/env python3
"""Antenna Switch desktop client.

Cross-platform (Windows/macOS/Linux) CustomTkinter GUI that talks to the
Pico-based antenna switch controller over TCP using a simple line-based
ASCII protocol. See README.md for the full protocol reference.

Dependencies: customtkinter (pip install customtkinter). Everything else
is Python 3.10+ standard library.
"""

from __future__ import annotations

import json
import os
import platform
import queue
import socket
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from typing import Optional

import customtkinter as ctk

APP_NAME = "AntennaSwitch"

DEFAULT_CONFIG = {
    "ip": "10.0.10.32",
    "port": 5000,
    "labels": {
        "1": "Antenna 1",
        "2": "Antenna 2",
        "3": "Antenna 3",
        "4": "Antenna 4",
        "5": "Antenna 5",
        "6": "Antenna 6",
    },
}

PING_INTERVAL_S = 10.0
PONG_TIMEOUT_S = 5.0
RECV_TIMEOUT_S = 0.5
BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 5.0


# ============================================================================
# Config persistence
# ============================================================================


class ConfigManager:
    """Loads/saves config.json in the platform-appropriate user config dir."""

    def __init__(self) -> None:
        self._dir = self._config_dir()
        self._path = os.path.join(self._dir, "config.json")
        self._config = self._load()

    @staticmethod
    def _config_dir() -> str:
        system = platform.system()
        if system == "Windows":
            base = os.environ.get("APPDATA", os.path.expanduser("~"))
            return os.path.join(base, APP_NAME)
        if system == "Darwin":
            return os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
        base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        return os.path.join(base, APP_NAME)

    def _load(self) -> dict:
        os.makedirs(self._dir, exist_ok=True)

        if not os.path.exists(self._path):
            config = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
            self._write(config)
            return config

        try:
            with open(self._path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except (OSError, json.JSONDecodeError):
            try:
                os.replace(self._path, self._path + ".bak")
            except OSError:
                pass
            config = json.loads(json.dumps(DEFAULT_CONFIG))
            self._write(config)
            return config

        # Merge over defaults so a config from an older version (missing
        # keys) doesn't crash the app.
        config = json.loads(json.dumps(DEFAULT_CONFIG))
        if isinstance(loaded, dict):
            config["ip"] = loaded.get("ip", config["ip"])
            config["port"] = loaded.get("port", config["port"])
            if isinstance(loaded.get("labels"), dict):
                config["labels"].update(loaded["labels"])
        return config

    def _write(self, config: dict) -> None:
        tmp_path = self._path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
        os.replace(tmp_path, self._path)

    def save(self) -> None:
        self._write(self._config)

    def get_ip(self) -> str:
        return self._config["ip"]

    def get_port(self) -> int:
        return int(self._config["port"])

    def set_connection(self, ip: str, port: int) -> None:
        self._config["ip"] = ip
        self._config["port"] = int(port)
        self.save()

    def get_label(self, n: int) -> str:
        return self._config["labels"].get(str(n), f"Antenna {n}")

    def set_label(self, n: int, text: str) -> None:
        self._config["labels"][str(n)] = text
        self.save()


# ============================================================================
# Networking
# ============================================================================


class ConnState:
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    STOPPED = "stopped"


@dataclass
class _Target:
    ip: str
    port: int
    changed: threading.Event = field(default_factory=threading.Event)


class NetworkClient(threading.Thread):
    """Background thread owning the TCP connection to the antenna switch.

    All communication with the UI goes through `ui_queue` (worker -> UI).
    Commands are sent via `send_command()` (UI -> worker), which is
    thread-safe. No Tk calls are made from this thread.
    """

    def __init__(self, ip: str, port: int, ui_queue: "queue.Queue[dict]") -> None:
        super().__init__(daemon=True)
        self._target = _Target(ip, port)
        self._ui_queue = ui_queue
        self._outbound: "queue.Queue[str]" = queue.Queue()
        self._stop_event = threading.Event()
        self._sock: Optional[socket.socket] = None

    # --- Public, thread-safe API -------------------------------------------------

    def send_command(self, text: str) -> None:
        self._outbound.put(text)

    def set_target(self, ip: str, port: int) -> None:
        self._target = _Target(ip, port, self._target.changed)
        self._target.changed.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._target.changed.set()

    # --- Thread body ---------------------------------------------------------

    def run(self) -> None:
        backoff = BACKOFF_INITIAL_S
        while not self._stop_event.is_set():
            self._post_status(ConnState.CONNECTING)
            target = self._target
            target.changed.clear()

            sock = self._try_connect(target.ip, target.port)
            if sock is None:
                self._post_status(ConnState.RECONNECTING)
                if self._wait_backoff(backoff):
                    continue  # stop requested or target changed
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

        Returns True if it should abandon this backoff early (stop requested
        or the connection target changed), False if it slept the full time.
        """
        end = time.monotonic() + backoff
        while time.monotonic() < end:
            if self._stop_event.is_set() or self._target.changed.is_set():
                return True
            time.sleep(0.1)
        return self._stop_event.is_set() or self._target.changed.is_set()

    def _service_connection(self, sock: socket.socket) -> None:
        recv_buf = b""
        last_ping_sent = time.monotonic()
        awaiting_pong = False

        while not self._stop_event.is_set() and not self._target.changed.is_set():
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
        parts = line.split()
        verb = parts[0].upper() if parts else ""
        if verb == "STATE" and len(parts) >= 2:
            try:
                antenna = int(parts[1])
            except ValueError:
                return
            self._ui_queue.put({"type": "state", "antenna": antenna})
        elif verb == "ERR":
            message = line[4:] if len(line) > 4 else "unknown error"
            self._ui_queue.put({"type": "error", "message": message})
        # PONG is consumed by the caller before reaching here; unrecognized
        # lines are ignored.

    def _post_status(self, value: str) -> None:
        self._ui_queue.put({"type": "status", "value": value})


# ============================================================================
# UI
# ============================================================================


class SettingsDialog(ctk.CTkToplevel):
    def __init__(self, master: "MainWindow") -> None:
        super().__init__(master)
        self.title("Settings")
        self.geometry("320x180")
        self.resizable(False, False)
        self._master_window = master
        self.transient(master)
        self.grab_set()

        ctk.CTkLabel(self, text="Switch IP address").pack(pady=(16, 4))
        self._ip_entry = ctk.CTkEntry(self, width=220)
        self._ip_entry.insert(0, master.config.get_ip())
        self._ip_entry.pack()

        ctk.CTkLabel(self, text="Port").pack(pady=(12, 4))
        self._port_entry = ctk.CTkEntry(self, width=220)
        self._port_entry.insert(0, str(master.config.get_port()))
        self._port_entry.pack()

        self._error_label = ctk.CTkLabel(self, text="", text_color="#e05555")
        self._error_label.pack(pady=(6, 0))

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=16)
        ctk.CTkButton(btn_frame, text="Cancel", width=90, command=self.destroy).pack(
            side="left", padx=8
        )
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack(
            side="left", padx=8
        )

    def _on_save(self) -> None:
        ip = self._ip_entry.get().strip()
        port_text = self._port_entry.get().strip()

        if not ip:
            self._error_label.configure(text="IP address is required")
            return
        try:
            socket.inet_aton(ip)
        except OSError:
            self._error_label.configure(text="Enter a valid IPv4 address")
            return

        try:
            port = int(port_text)
        except ValueError:
            self._error_label.configure(text="Port must be a number")
            return
        if not (1 <= port <= 65535):
            self._error_label.configure(text="Port must be 1-65535")
            return

        self._master_window.apply_new_connection(ip, port)
        self.destroy()


class EditLabelsDialog(ctk.CTkToplevel):
    """Batch editor for all 6 antenna labels, opened from the app menu."""

    def __init__(self, master: "MainWindow") -> None:
        super().__init__(master)
        self.title("Edit Labels")
        self.geometry("340x480")
        self.minsize(300, 320)
        self._master_window = master
        self.transient(master)
        self.grab_set()

        self._entries: dict[int, ctk.CTkEntry] = {}

        # Buttons are packed to the bottom first, so they always stay visible
        # regardless of window height or how much room the form needs.
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=16)
        ctk.CTkButton(btn_frame, text="Cancel", width=90, command=self.destroy).pack(
            side="left", padx=8
        )
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack(
            side="left", padx=8
        )

        form_frame = ctk.CTkScrollableFrame(self, fg_color="transparent")
        form_frame.pack(fill="both", expand=True, padx=16, pady=(16, 8))

        for n in range(1, 7):
            ctk.CTkLabel(form_frame, text=f"Antenna {n}", anchor="w").pack(
                fill="x", pady=(6, 0)
            )
            entry = ctk.CTkEntry(form_frame)
            entry.insert(0, master.config.get_label(n))
            entry.pack(fill="x", pady=(2, 0))
            self._entries[n] = entry

    def _on_save(self) -> None:
        for n, entry in self._entries.items():
            text = entry.get().strip()
            if text:
                self._master_window.apply_new_label(n, text)
        self.destroy()


class MainWindow(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        self.geometry("300x420")
        self.minsize(260, 380)

        self.config = ConfigManager()
        self.title(self.config.get_ip())
        self.ui_queue: "queue.Queue[dict]" = queue.Queue()
        self.network = NetworkClient(self.config.get_ip(), self.config.get_port(), self.ui_queue)

        self.current_state: Optional[int] = None
        self.antenna_buttons: dict[int, ctk.CTkButton] = {}
        self._default_fg_color = None
        self._highlight_color = "#2fa572"
        self._always_on_top_var = tk.BooleanVar(value=False)

        self._build_menu()
        self._build_ui()
        self.network.start()

        self._after_id = self.after(75, self._poll_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # --- UI construction -----------------------------------------------------

    def _build_menu(self) -> None:
        menu_bar = tk.Menu(self)

        app_menu = tk.Menu(menu_bar, tearoff=False)
        app_menu.add_command(label="Settings...", command=self._open_settings)
        app_menu.add_command(label="Edit Labels...", command=self._open_edit_labels)
        app_menu.add_separator()
        app_menu.add_checkbutton(
            label="Always on Top",
            variable=self._always_on_top_var,
            command=self._toggle_always_on_top,
        )
        menu_bar.add_cascade(label="Menu", menu=app_menu)

        self.config_menu = menu_bar  # keep a reference; tk.Menu needs one
        self.configure(menu=menu_bar)

    def _build_ui(self) -> None:
        top_frame = ctk.CTkFrame(self, fg_color="transparent")
        top_frame.pack(fill="x", padx=16, pady=(16, 8))

        self.status_label = ctk.CTkLabel(
            top_frame, text="Connecting...", anchor="w", font=("", 14, "bold")
        )
        self.status_label.pack(side="left", fill="x", expand=True)

        column_frame = ctk.CTkFrame(self, fg_color="transparent")
        column_frame.pack(fill="both", expand=True, padx=16, pady=8)

        for n in range(1, 7):
            btn = ctk.CTkButton(
                column_frame,
                text=self.config.get_label(n),
                height=32,
                font=("", 14),
                command=lambda n=n: self._on_antenna_click(n),
            )
            btn.pack(fill="both", expand=True, pady=4)
            self.antenna_buttons[n] = btn

        if self._default_fg_color is None:
            self._default_fg_color = self.antenna_buttons[1].cget("fg_color")

        self._set_buttons_enabled(False)

    # --- Button handlers -------------------------------------------------------

    def _on_antenna_click(self, n: int) -> None:
        # No optimistic UI update here: the highlight only changes when a
        # STATE broadcast comes back from the server.
        self.network.send_command(f"SET {n}\n")

    def apply_new_label(self, n: int, text: str) -> None:
        self.config.set_label(n, text)
        self.antenna_buttons[n].configure(text=text)

    def _open_settings(self) -> None:
        SettingsDialog(self)

    def _open_edit_labels(self) -> None:
        EditLabelsDialog(self)

    def _toggle_always_on_top(self) -> None:
        self.attributes("-topmost", self._always_on_top_var.get())

    def apply_new_connection(self, ip: str, port: int) -> None:
        self.config.set_connection(ip, port)
        self.title(ip)
        self.current_state = None
        self._render_highlight()
        self.status_label.configure(text=f"Connecting... ({ip}:{port})")
        self.network.set_target(ip, port)

    # --- Queue polling / state rendering ----------------------------------------

    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self.ui_queue.get_nowait()
                self._handle_message(msg)
        except queue.Empty:
            pass
        self._after_id = self.after(75, self._poll_queue)

    def _handle_message(self, msg: dict) -> None:
        msg_type = msg.get("type")
        if msg_type == "status":
            self._handle_status(msg["value"])
        elif msg_type == "state":
            self.current_state = msg["antenna"]
            self._render_highlight()
        elif msg_type == "error":
            self._flash_status(f"Error: {msg['message']}")

    def _handle_status(self, value: str) -> None:
        ip = self.config.get_ip()
        port = self.config.get_port()
        if value == "connected":
            self.status_label.configure(text=f"Connected — {ip}:{port}", text_color=("#1a7a3a", "#3ecb70"))
            self._set_buttons_enabled(True)
        elif value == "connecting":
            self.status_label.configure(text=f"Connecting… {ip}:{port}", text_color=("gray30", "gray70"))
            self._set_buttons_enabled(False)
            self.current_state = None
            self._render_highlight()
        elif value == "reconnecting":
            self.status_label.configure(text=f"Reconnecting… {ip}:{port}", text_color=("#a06a1a", "#e0a030"))
            self._set_buttons_enabled(False)
            self.current_state = None
            self._render_highlight()
        elif value in ("disconnected", "stopped"):
            self.status_label.configure(text=f"Disconnected — {ip}:{port}", text_color=("#a03030", "#e06060"))
            self._set_buttons_enabled(False)
            self.current_state = None
            self._render_highlight()

    def _flash_status(self, text: str) -> None:
        # Transient text; the next status/state message will overwrite it.
        self.status_label.configure(text=text)

    def _set_buttons_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for btn in self.antenna_buttons.values():
            btn.configure(state=state)

    def _render_highlight(self) -> None:
        for n, btn in self.antenna_buttons.items():
            if self.current_state == n:
                btn.configure(fg_color=self._highlight_color)
            else:
                btn.configure(fg_color=self._default_fg_color)

    # --- Shutdown ---------------------------------------------------------------

    def _on_close(self) -> None:
        if self._after_id is not None:
            self.after_cancel(self._after_id)
        self.network.stop()
        self.destroy()


def main() -> None:
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    app = MainWindow()
    app.mainloop()


if __name__ == "__main__":
    main()
