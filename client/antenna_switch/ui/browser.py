"""Startup screen: lists known/discovered antenna switches."""

from __future__ import annotations

import queue
import socket
from tkinter import messagebox
from typing import Callable, Optional

import customtkinter as ctk

from ..config import ConfigManager
from ..discovery import DiscoveryWorker
from .main_window import MainWindow


class AddEditDeviceDialog(ctk.CTkToplevel):
    """Adds a device by IP, or edits a saved entry's name/IP/port.

    A manually-added device has no serial until it either answers a
    broadcast (same subnet) or, once connected, its own NAME message backs
    it into the saved list with a serial -- see MainWindow._handle_message.
    """

    def __init__(self, master: "DeviceBrowserWindow", existing: Optional[dict] = None) -> None:
        super().__init__(master)
        self._master_window = master
        self._existing = existing
        self.title("Edit Device" if existing else "Add Device")
        self.geometry("320x320")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        # Packed to the bottom first, so it always stays visible regardless
        # of window height -- a widget packed afterward with its own
        # fill/expand could otherwise squeeze it out (see DeviceBrowserWindow
        # for the same fix applied to its toolbar).
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=16)
        ctk.CTkButton(btn_frame, text="Cancel", width=90, command=self.destroy).pack(
            side="left", padx=8
        )
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack(
            side="left", padx=8
        )

        self._error_label = ctk.CTkLabel(self, text="", text_color="#e05555")
        self._error_label.pack(side="bottom", pady=(6, 0))

        ctk.CTkLabel(self, text="Name (optional)").pack(pady=(16, 4))
        self._name_entry = ctk.CTkEntry(self, width=220)
        if existing:
            self._name_entry.insert(0, existing.get("name", ""))
        self._name_entry.pack()

        ctk.CTkLabel(self, text="IP address").pack(pady=(12, 4))
        self._ip_entry = ctk.CTkEntry(self, width=220)
        if existing:
            self._ip_entry.insert(0, existing["ip"])
        self._ip_entry.pack()

        ctk.CTkLabel(self, text="Port").pack(pady=(12, 4))
        self._port_entry = ctk.CTkEntry(self, width=220)
        self._port_entry.insert(0, str(existing["port"]) if existing else "5000")
        self._port_entry.pack()

    def _on_save(self) -> None:
        name = self._name_entry.get().strip()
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

        config = self._master_window.config
        if self._existing is not None:
            moved = (self._existing["ip"], self._existing["port"]) != (ip, port)
            if moved:
                # Serial-based matching in upsert_device only helps when the
                # entry already has a serial; a manually-added one doesn't,
                # so an IP/port change needs the old key removed explicitly
                # or it'd be left behind as a stale duplicate.
                config.remove_device(self._existing["ip"], self._existing["port"])
            serial = self._existing.get("serial", "")
            firmware = self._existing.get("firmware", "")
        else:
            serial = ""
            firmware = ""

        config.upsert_device(ip, port, name=name, serial=serial, firmware=firmware)
        self._master_window.refresh_list()
        self.destroy()


class DeviceRow(ctk.CTkFrame):
    """One row in the device browser's list: click anywhere on it to select.

    "Local" marks a device that answered this session's broadcast; devices
    only ever added manually, or added on a previous run, show without it.
    """

    def __init__(
        self,
        master,
        device: dict,
        is_local: bool,
        on_select: Callable[[dict], None],
        on_connect: Optional[Callable[[dict], None]] = None,
    ) -> None:
        super().__init__(master, corner_radius=6)
        self.device = device
        self._on_select = on_select
        self._on_connect = on_connect
        self._default_fg = self.cget("fg_color")
        self._selected_fg = "#2fa572"

        name = device.get("name") or "Unnamed switch"
        detail = f"{device['ip']}:{device['port']}   S/N {device.get('serial') or '—'}"
        if device.get("firmware"):
            detail += f"   fw {device['firmware']}"

        name_label = ctk.CTkLabel(self, text=name, anchor="w", font=("", 14, "bold"))
        name_label.pack(fill="x", padx=10, pady=(8, 0))

        detail_label = ctk.CTkLabel(self, text=detail, anchor="w", text_color=("gray30", "gray70"))
        detail_label.pack(fill="x", padx=10, pady=(0, 8))

        for widget in (self, name_label, detail_label):
            widget.bind("<Button-1>", self._select)
            widget.bind("<Double-Button-1>", self._connect)

        if is_local:
            ctk.CTkLabel(self, text="Local", text_color=("#1a7a3a", "#3ecb70")).place(
                relx=1.0, rely=0.0, anchor="ne", x=-8, y=8
            )

    def _select(self, _event=None) -> None:
        self._on_select(self.device)

    def _connect(self, _event=None) -> None:
        # Double-click: still select the row first (same as a single click)
        # so it's highlighted, then connect straight through -- a shortcut
        # for the Connect button, not a replacement for it.
        self._on_select(self.device)
        if self._on_connect is not None:
            self._on_connect(self.device)

    def set_selected(self, selected: bool) -> None:
        self.configure(fg_color=self._selected_fg if selected else self._default_fg)


class DeviceBrowserWindow(ctk.CTk):
    """Startup screen: lists known/discovered antenna switches and opens a
    MainWindow for the one the user picks."""

    def __init__(self) -> None:
        super().__init__()
        self.title("Antenna Switch Devices")
        self.geometry("380x460")
        self.minsize(320, 360)

        self.config = ConfigManager()
        self.ui_queue: "queue.Queue[dict]" = queue.Queue()

        self._rows: dict[tuple[str, int], DeviceRow] = {}
        self._local_keys: set[tuple[str, int]] = set()
        self._selected_key: Optional[tuple[str, int]] = None
        self._active_window: Optional[MainWindow] = None

        self._build_ui()
        self.refresh_list()
        self._preselect_last_device()

        self._after_id = self.after(75, self._poll_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._start_discovery()

    # --- UI construction -----------------------------------------------------

    def _build_ui(self) -> None:
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(16, 4))
        ctk.CTkLabel(header, text="Available devices", font=("", 14, "bold"), anchor="w").pack(
            side="left"
        )
        self._refresh_button = ctk.CTkButton(
            header, text="Refresh", width=80, command=self._start_discovery
        )
        self._refresh_button.pack(side="right")

        # Toolbar is packed to the bottom first, before the expanding list
        # frame, so it always stays visible regardless of window height or
        # how many devices are listed -- a fill="both", expand=True widget
        # packed first claims all remaining space and squeezes out anything
        # packed after it.
        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(side="bottom", fill="x", padx=16, pady=(0, 16))
        ctk.CTkButton(toolbar, text="+", width=36, command=self._open_add).pack(side="left")
        ctk.CTkButton(toolbar, text="Edit", width=52, command=self._open_edit).pack(
            side="left", padx=(6, 0)
        )
        ctk.CTkButton(toolbar, text="Delete", width=64, command=self._delete_selected).pack(
            side="left", padx=(6, 0)
        )
        self._connect_button = ctk.CTkButton(
            toolbar, text="Connect >", width=110, command=self._connect_selected, state="disabled"
        )
        self._connect_button.pack(side="right")

        self._list_frame = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self._list_frame.pack(fill="both", expand=True, padx=16, pady=(4, 8))

        self._empty_label = ctk.CTkLabel(
            self._list_frame,
            text=(
                "No devices yet.\n\nClick Refresh to search this network,\n"
                "or + to add one by IP address."
            ),
            text_color=("gray30", "gray70"),
            justify="center",
        )

    # --- Discovery -------------------------------------------------------------

    def _start_discovery(self) -> None:
        self._refresh_button.configure(state="disabled", text="Scanning...")
        DiscoveryWorker(self.ui_queue).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self.ui_queue.get_nowait()
                self._handle_message(msg)
        except queue.Empty:
            pass
        self._after_id = self.after(75, self._poll_queue)

    def _handle_message(self, msg: dict) -> None:
        if msg["type"] == "discovery_done":
            self._local_keys = set()
            for device in msg["devices"]:
                self._local_keys.add((device.ip, device.port))
                self.config.upsert_device(
                    device.ip,
                    device.port,
                    name=device.name,
                    serial=device.serial,
                    firmware=device.firmware,
                )
            self._refresh_button.configure(state="normal", text="Refresh")
            self.refresh_list()

    # --- List rendering ----------------------------------------------------------

    def refresh_list(self) -> None:
        for row in self._rows.values():
            row.destroy()
        self._rows.clear()
        self._empty_label.pack_forget()

        devices = self.config.get_devices()
        if not devices:
            self._empty_label.pack(pady=40)
            self._selected_key = None
            self._connect_button.configure(state="disabled")
            return

        for device in devices:
            key = (device["ip"], device["port"])
            row = DeviceRow(
                self._list_frame,
                device,
                key in self._local_keys,
                self._on_select_device,
                on_connect=self._connect_device,
            )
            row.pack(fill="x", pady=4)
            self._rows[key] = row

        if self._selected_key in self._rows:
            self._rows[self._selected_key].set_selected(True)
        else:
            self._selected_key = None
            self._connect_button.configure(state="disabled")

    def _preselect_last_device(self) -> None:
        last = self.config.get_last_device()
        if last is None:
            return
        for device in self.config.get_devices():
            if (device["ip"], device["port"]) == last:
                self._on_select_device(device)
                return

    def _on_select_device(self, device: dict) -> None:
        key = (device["ip"], device["port"])
        if self._selected_key is not None and self._selected_key in self._rows:
            self._rows[self._selected_key].set_selected(False)
        self._selected_key = key
        if key in self._rows:
            self._rows[key].set_selected(True)
        self._connect_button.configure(state="normal")

    def _selected_device(self) -> Optional[dict]:
        if self._selected_key is None:
            return None
        for device in self.config.get_devices():
            if (device["ip"], device["port"]) == self._selected_key:
                return device
        return None

    # --- Toolbar handlers -----------------------------------------------------

    def _open_add(self) -> None:
        AddEditDeviceDialog(self)

    def _open_edit(self) -> None:
        device = self._selected_device()
        if device is None:
            messagebox.showinfo("Edit Device", "Select a device first.")
            return
        AddEditDeviceDialog(self, existing=device)

    def _delete_selected(self) -> None:
        device = self._selected_device()
        if device is None:
            messagebox.showinfo("Delete Device", "Select a device first.")
            return
        self.config.remove_device(device["ip"], device["port"])
        self._selected_key = None
        self.refresh_list()

    def _connect_selected(self) -> None:
        device = self._selected_device()
        if device is None:
            return
        self._connect_device(device)

    def _connect_device(self, device: dict) -> None:
        # Shared by the Connect button (via _connect_selected) and
        # double-clicking a row.
        self.config.set_last_device(device["ip"], device["port"])
        self.withdraw()
        self._active_window = MainWindow(self, device["ip"], int(device["port"]), device.get("name", ""))

    # --- Called by MainWindow -----------------------------------------------

    def device_saved(
        self, ip: str, port: int, name: str = "", serial: str = "", firmware: str = ""
    ) -> None:
        """Keeps the saved list's name/serial/firmware in sync once the
        device's own NAME/SERIAL/VERSION arrive over the TCP connection --
        the only way a manually-added device (reached by IP, not discovery)
        ever gets these recorded, since discovery is the only other source
        for them."""
        self.config.upsert_device(ip, port, name=name, serial=serial, firmware=firmware)

    def on_child_closed(self) -> None:
        self._active_window = None
        self.refresh_list()
        self.deiconify()
        self.lift()

    # --- Shutdown ---------------------------------------------------------------

    def _on_close(self) -> None:
        if self._after_id is not None:
            self.after_cancel(self._after_id)
        if self._active_window is not None:
            self._active_window.force_close()
        self.destroy()
