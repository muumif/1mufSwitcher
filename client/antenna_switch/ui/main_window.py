"""Control screen for one connected antenna switch."""

from __future__ import annotations

import queue
import tkinter as tk
from tkinter import messagebox
from typing import TYPE_CHECKING, Optional

import customtkinter as ctk

from .. import omnirig
from ..band_switch import BandSwitchController
from ..hotkeys import GlobalHotkeyManager
from ..network import DEFAULT_LABEL, NetworkClient
from ..omnirig import OmniRigClient
from ..serial_client import SerialClient
from .dialogs import AdminLoginDialog, ChangePasswordDialog
from .serial_log_window import SerialLogWindow
from .settings_window import SettingsWindow

if TYPE_CHECKING:
    from .browser import DeviceBrowserWindow


class MainWindow(ctk.CTkToplevel):
    """Control screen for one antenna switch. Spawned by DeviceBrowserWindow
    when a device is picked/connected; closing it (window close or "Back to
    Devices") tears down this device's connection and reveals the browser
    again rather than quitting the app.
    """

    def __init__(self, browser: "DeviceBrowserWindow", device: dict) -> None:
        super().__init__(browser)
        self.geometry("300x420")
        self.minsize(260, 380)

        self.browser = browser
        self.config = browser.config  # shared instance: one config.json for the whole app
        self.transport = device.get("transport", "tcp")
        self.device_serial: Optional[str] = device.get("serial") or None
        self.device_firmware: Optional[str] = None
        self.device_name: Optional[str] = device.get("name") or None

        self.ui_queue: "queue.Queue[dict]" = queue.Queue()
        self._serial_log_window: Optional[SerialLogWindow] = None

        if self.transport == "serial":
            self.ip = ""
            self.port = 0
            self.port_path = device["port_path"]
            self.device_key = self.config.serial_device_key(self.device_serial or "")
            self.network = SerialClient(self.port_path, self.ui_queue)
        else:
            self.ip = device["ip"]
            self.port = int(device["port"])
            self.port_path = ""
            self.device_key = self.config.device_key(self.ip, self.port)
            self.network = NetworkClient(self.ip, self.port, self.ui_queue)

        self.title(self._window_title())

        self.current_state: Optional[int] = None
        self.labels: dict[int, str] = {n: DEFAULT_LABEL.format(n) for n in range(1, 7)}
        # Assume active until the device says otherwise, so buttons don't
        # flash hidden-then-shown on every connect.
        self.active: dict[int, bool] = {n: True for n in range(1, 7)}
        self.admin_authenticated = False
        self._auth_dialog: Optional[AdminLoginDialog] = None
        self._pwchange_dialog: Optional[ChangePasswordDialog] = None
        self._settings_window: Optional[SettingsWindow] = None
        self.antenna_buttons: dict[int, ctk.CTkButton] = {}
        self._default_fg_color = None
        self._highlight_color = "#2fa572"
        self._tx_color = "#e05555"
        self._always_on_top_var = tk.BooleanVar(value=False)
        self._connected = False

        self.hotkey_manager = GlobalHotkeyManager(self._on_hotkey_triggered)
        self.hotkey_manager.apply(self.config.get_hotkeys())

        # OmniRig rig-control integration (off by default). _band_switch is
        # the Tk/COM-free decision logic; omnirig_client is the background
        # poller feeding it, started/stopped by apply_omnirig_settings().
        self._band_switch = BandSwitchController()
        self.omnirig_client: Optional[OmniRigClient] = None
        self.omnirig_status: Optional[str] = None
        self.omnirig_freq_hz: int = 0
        self.omnirig_tx: bool = False

        self._build_menu()
        self._build_ui()
        self.apply_omnirig_settings()  # also seeds _band_switch's band map
        self.network.start()

        self._after_id = self.after(75, self._poll_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _address_text(self) -> str:
        return self.port_path if self.transport == "serial" else f"{self.ip}:{self.port}"

    def _window_title(self) -> str:
        if self.device_name:
            return f"{self.device_name} ({self._address_text()})"
        return self._address_text()

    def _sync_device_identity(self) -> None:
        # Pushes whatever's currently known (name/serial/firmware may still
        # be None if their message hasn't arrived yet); upsert_device/
        # upsert_serial_device never blank out a field on an empty value, so
        # partial info here never clobbers a fuller record from an earlier
        # sync or from discovery.
        if self.transport == "serial":
            self.browser.device_saved_serial(
                self.port_path,
                name=self.device_name or "",
                serial=self.device_serial or "",
                firmware=self.device_firmware or "",
            )
        else:
            self.browser.device_saved(
                self.ip,
                self.port,
                name=self.device_name or "",
                serial=self.device_serial or "",
                firmware=self.device_firmware or "",
            )

    # --- UI construction -----------------------------------------------------

    def _build_menu(self) -> None:
        menu_bar = tk.Menu(self)

        app_menu = tk.Menu(menu_bar, tearoff=False)
        app_menu.add_command(label="Settings...", command=self._open_settings)
        app_menu.add_separator()
        app_menu.add_command(label="Admin Login...", command=self._open_admin_login)
        app_menu.add_command(label="Change Admin Password...", command=self._open_change_password)
        if self.transport == "serial":
            app_menu.add_separator()
            app_menu.add_command(label="Serial Log...", command=self._open_serial_log)
        app_menu.add_separator()
        app_menu.add_command(label="Back to Devices...", command=self._on_close)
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

        self.tx_label = ctk.CTkLabel(
            top_frame, text="", anchor="e", font=("", 14, "bold"), text_color="#e05555"
        )
        self.tx_label.pack(side="right")

        column_frame = ctk.CTkFrame(self, fg_color="transparent")
        column_frame.pack(fill="both", expand=True, padx=16, pady=8)

        for n in range(1, 7):
            btn = ctk.CTkButton(
                column_frame,
                text=self.labels[n],
                height=32,
                font=("", 14),
                command=lambda n=n: self._on_antenna_click(n),
            )
            self.antenna_buttons[n] = btn

        if self._default_fg_color is None:
            self._default_fg_color = self.antenna_buttons[1].cget("fg_color")

        self._relayout_buttons()
        self._set_buttons_enabled(False)

    # --- Button handlers -------------------------------------------------------

    def _on_antenna_click(self, n: int) -> None:
        # No optimistic UI update here: the highlight only changes when a
        # STATE broadcast comes back from the server.
        if not self._band_switch.manual_switch_allowed():
            self._flash_status("Cannot switch antennas while transmitting")
            return
        self.network.send_command(f"SET {n}\n")

    def _on_hotkey_triggered(self, n: int) -> None:
        # Runs on pynput's listener thread, not Tk's -- NetworkClient's
        # outbound queue is thread-safe, so this is the only thing this
        # callback may safely do (no widget access). Reading
        # _band_switch.manual_switch_allowed() is safe too: it's a plain
        # bool comparison with no widget access. If the device rejects the
        # SET (inactive antenna, not connected, etc.) that surfaces to the
        # user the same way a mouse-click SET failure would, via the normal
        # ui_queue "error" message.
        if not self._band_switch.manual_switch_allowed():
            self.ui_queue.put(
                {"type": "error", "message": "Cannot switch antennas while transmitting"}
            )
            return
        self.network.send_command(f"SET {n}\n")

    def apply_hotkeys(self, hotkeys: dict[int, str]) -> None:
        self.config.set_hotkeys(hotkeys)
        self.hotkey_manager.apply(hotkeys)

    def apply_band_map(self, assignments: dict[int, dict]) -> None:
        settings = self.config.get_omnirig_settings()
        self._band_switch.configure(
            enabled=settings["enabled"],
            debounce_s=settings["band_debounce_s"],
            band_map={n: a.get("bands", []) for n, a in assignments.items()},
            priorities={n: a.get("priority", 0) for n, a in assignments.items()},
            ptt_lockout=settings["ptt_lockout"],
        )

    def apply_omnirig_settings(self) -> None:
        settings = self.config.get_omnirig_settings()
        self.apply_band_map(self.config.get_antenna_bands(self.device_key))

        if self.omnirig_client is not None:
            self.omnirig_client.stop()
            self.omnirig_client = None
            self.omnirig_status = None
            self.omnirig_freq_hz = 0
            self.omnirig_tx = False
            self._render_tx_lockout()

        if settings["enabled"] and omnirig.OMNIRIG_AVAILABLE:
            self.omnirig_client = OmniRigClient(
                self.ui_queue,
                rig_number=settings["rig_number"],
                poll_interval_ms=settings["poll_interval_ms"],
            )
            self.omnirig_client.start()

    def send_label_edit(self, n: int, text: str) -> None:
        # No optimistic UI update: the button text only changes when the
        # device echoes back a LABELS broadcast, the same pattern used for
        # SET/STATE. The device is the source of truth for labels.
        self.network.send_command(f"SETLABEL {n} {text}\n")

    def send_active_edit(self, n: int, active: bool) -> None:
        self.network.send_command(f"SETACTIVE {n} {1 if active else 0}\n")

    def send_name_edit(self, text: str) -> None:
        # Same no-optimistic-update pattern as labels: the window title and
        # this client's saved-device entry only update once the device
        # echoes the change back via a NAME broadcast (see _handle_message).
        self.network.send_command(f"SETNAME {text}\n")

    def _open_settings(self) -> None:
        if self._settings_window is not None:
            self._settings_window.focus()
            return
        SettingsWindow(self)

    def _open_admin_login(self) -> None:
        if self._auth_dialog is not None:
            self._auth_dialog.focus()
            return
        AdminLoginDialog(self)

    def _open_serial_log(self) -> None:
        if self._serial_log_window is not None:
            self._serial_log_window.focus()
            return
        self._serial_log_window = SerialLogWindow(self, on_close=self._on_serial_log_closed)

    def _on_serial_log_closed(self) -> None:
        self._serial_log_window = None

    def _open_change_password(self) -> None:
        if not self.admin_authenticated:
            messagebox.showinfo(
                "Admin Login Required", "Log in as admin first to change the password."
            )
            self._open_admin_login()
            return
        if self._pwchange_dialog is not None:
            self._pwchange_dialog.focus()
            return
        ChangePasswordDialog(self)

    def _toggle_always_on_top(self) -> None:
        self.attributes("-topmost", self._always_on_top_var.get())

    # --- Queue polling / state rendering ----------------------------------------

    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self.ui_queue.get_nowait()
                self._handle_message(msg)
        except queue.Empty:
            pass
        # Debounce timers have no callback of their own -- tick() is
        # polled here, piggybacking on this same 75ms loop, so a band
        # change only fires once it's been stable for band_debounce_s.
        n = self._band_switch.tick()
        if n is not None:
            self.network.send_command(f"SET {n}\n")
        self._after_id = self.after(75, self._poll_queue)

    def _handle_message(self, msg: dict) -> None:
        msg_type = msg.get("type")
        if msg_type == "status":
            self._handle_status(msg["value"])
        elif msg_type == "state":
            self.current_state = msg["antenna"]
            self._render_highlight()
            if self._connected:
                self.status_label.configure(text=self._connected_status_text())
        elif msg_type == "labels":
            self._apply_labels(msg["labels"])
            if self._settings_window is not None:
                self._settings_window.refresh_antenna_labels()
        elif msg_type == "active":
            self._apply_active(msg["active"])
        elif msg_type == "name":
            self.device_name = msg["name"] or None
            self.title(self._window_title())
            self._sync_device_identity()
        elif msg_type == "serial":
            self.device_serial = msg["serial"] or None
            self._sync_device_identity()
        elif msg_type == "firmware":
            self.device_firmware = msg["firmware"] or None
            self._sync_device_identity()
        elif msg_type == "auth":
            self.admin_authenticated = msg["success"]
            if self._auth_dialog is not None:
                self._auth_dialog.handle_result(msg["success"], msg["message"])
            if msg["success"] and self._settings_window is not None:
                self._settings_window.refresh_antenna_tab()
                self._settings_window.refresh_device_tab()
        elif msg_type == "pwchange":
            if self._pwchange_dialog is not None:
                self._pwchange_dialog.handle_result(True, "Password changed")
        elif msg_type == "error":
            self._flash_status(f"Error: {msg['message']}")
            # SETLABEL/SETACTIVE/SETPASSWORD failures (e.g. "not authorized")
            # surface here rather than as a dedicated message type; route
            # them to an open password-change dialog too, best-effort.
            if self._pwchange_dialog is not None:
                self._pwchange_dialog.handle_result(False, msg["message"])
        elif msg_type == "omnirig_status":
            self.omnirig_status = msg["value"]
            if self._settings_window is not None:
                self._settings_window.refresh_omnirig_status()
        elif msg_type == "omnirig_data":
            self.omnirig_freq_hz = msg["freq_hz"]
            self._band_switch.on_frequency(msg["freq_hz"])
            n = self._band_switch.on_tx(msg["tx"])
            self.omnirig_tx = msg["tx"]
            self._render_tx_lockout()
            if self._settings_window is not None:
                self._settings_window.refresh_omnirig_status()
            if n is not None:
                self.network.send_command(f"SET {n}\n")
        elif msg_type == "debug_log":
            if self._serial_log_window is not None:
                self._serial_log_window.append_line(msg["line"])

    def _connected_status_text(self) -> str:
        # The IP is still visible in the window title; the status line
        # itself shows what's actually selected, which is more useful at a
        # glance once connected.
        if self.current_state is not None:
            return self.labels.get(self.current_state, f"Antenna {self.current_state}")
        return "Connected"

    def _handle_status(self, value: str) -> None:
        addr = self._address_text()
        self._connected = value == "connected"
        if value == "connected":
            self.status_label.configure(
                text=self._connected_status_text(), text_color=("#1a7a3a", "#3ecb70")
            )
            self._update_button_enabled_state()
        elif value == "connecting":
            self.status_label.configure(text=f"Connecting… {addr}", text_color=("gray30", "gray70"))
            self._update_button_enabled_state()
            self.current_state = None
            self.admin_authenticated = False
            self._render_highlight()
        elif value == "reconnecting":
            self.status_label.configure(text=f"Reconnecting… {addr}", text_color=("#a06a1a", "#e0a030"))
            self._update_button_enabled_state()
            self.current_state = None
            self.admin_authenticated = False
            self._render_highlight()
        elif value in ("disconnected", "stopped"):
            self.status_label.configure(text=f"Disconnected — {addr}", text_color=("#a03030", "#e06060"))
            self._update_button_enabled_state()
            self.current_state = None
            self.admin_authenticated = False
            self._render_highlight()

    def _flash_status(self, text: str) -> None:
        # Transient text; the next status/state message will overwrite it.
        self.status_label.configure(text=text)

    def _set_buttons_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for btn in self.antenna_buttons.values():
            btn.configure(state=state)

    def _update_button_enabled_state(self) -> None:
        self._set_buttons_enabled(self._connected and self._band_switch.manual_switch_allowed())

    def _render_tx_lockout(self) -> None:
        self.tx_label.configure(text="● TX" if self.omnirig_tx else "")
        self._update_button_enabled_state()
        self._render_highlight()

    def _apply_labels(self, labels: dict[int, str]) -> None:
        for n, text in labels.items():
            if n not in self.antenna_buttons or not text:
                continue
            self.labels[n] = text
            self.antenna_buttons[n].configure(text=text)
        if self._connected:
            self.status_label.configure(text=self._connected_status_text())

    def _apply_active(self, active: dict[int, bool]) -> None:
        for n, flag in active.items():
            if n not in self.antenna_buttons:
                continue
            self.active[n] = flag
        self._relayout_buttons()

    def _relayout_buttons(self) -> None:
        # Inactive antennas (nothing physically connected) have their button
        # removed from the UI entirely, not just disabled, so an operator
        # can't accidentally select a port that isn't safe to transmit into.
        # Buttons are re-packed in order 1-6 each time so the visible ones
        # stay in a stable, gap-free order regardless of which are hidden.
        for btn in self.antenna_buttons.values():
            btn.pack_forget()
        for n in range(1, 7):
            if self.active.get(n, True):
                self.antenna_buttons[n].pack(fill="both", expand=True, pady=4)

    def _render_highlight(self) -> None:
        # TX takes over every button's color regardless of selection, as a
        # visual "don't touch these" cue -- checked here rather than only
        # in _render_tx_lockout so any other caller (e.g. a STATE broadcast
        # from another client's switch arriving mid-TX) can't accidentally
        # paint over it.
        if self.omnirig_tx:
            for btn in self.antenna_buttons.values():
                btn.configure(fg_color=self._tx_color)
            return
        for n, btn in self.antenna_buttons.items():
            if self.current_state == n:
                btn.configure(fg_color=self._highlight_color)
            else:
                btn.configure(fg_color=self._default_fg_color)

    # --- Shutdown ---------------------------------------------------------------

    def force_close(self) -> None:
        """Tears this window down without touching the browser -- used when
        the browser itself is closing (and would be destroyed already by the
        time a callback tried to reach it)."""
        if self._after_id is not None:
            self.after_cancel(self._after_id)
        self.hotkey_manager.stop()
        if self.omnirig_client is not None:
            self.omnirig_client.stop()
        self.network.stop()
        self.destroy()

    def _on_close(self) -> None:
        self.force_close()
        self.browser.on_child_closed()
