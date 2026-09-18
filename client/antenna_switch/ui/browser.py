"""Startup screen: lists known/discovered antenna switches."""

from __future__ import annotations

import queue
import socket
from tkinter import messagebox
from typing import Callable, Optional

import customtkinter as ctk
from serial.tools import list_ports

from ..config import ConfigManager
from ..discovery import DiscoveryWorker, TcpProbeWorker
from ..serial_discovery import SerialDiscoveryWorker, probe_port
from .main_window import MainWindow


def _device_key(device: dict) -> str:
    """Transport-aware identity key used to key rows/selection state in this
    window -- a serial device has no (ip, port), and a tcp device has no
    serial guaranteed, so the two need different key shapes."""
    if device.get("transport") == "serial":
        return f"serial:{device.get('serial', '')}"
    return f"tcp:{device['ip']}:{device['port']}"


class AddEditDeviceDialog(ctk.CTkToplevel):
    """Adds a device by IP or by picking a USB serial port, or edits a saved
    entry's name (network entries also allow editing IP/port).

    A manually-added network device has no serial until it either answers a
    broadcast (same subnet) or, once connected, its own NAME message backs
    it into the saved list with a serial -- see MainWindow._handle_message.
    A serial device's identity/port are auto-managed (probed on Add,
    re-resolved every scan) and aren't user-editable.
    """

    def __init__(self, master: "DeviceBrowserWindow", existing: Optional[dict] = None) -> None:
        super().__init__(master)
        self._master_window = master
        self._existing = existing
        self._editing_serial = bool(existing) and existing.get("transport") == "serial"
        self.title("Edit Device" if existing else "Add Device")
        self.geometry("320x260" if self._editing_serial else "320x360")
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

        self._transport_var = ctk.StringVar(value="Network")
        if existing is None:
            ctk.CTkSegmentedButton(
                self,
                values=["Network", "USB Serial"],
                variable=self._transport_var,
                command=self._on_transport_change,
            ).pack(pady=(16, 4))

        ctk.CTkLabel(self, text="Name (optional)").pack(pady=(16 if existing else 8, 4))
        self._name_entry = ctk.CTkEntry(self, width=220)
        if existing:
            self._name_entry.insert(0, existing.get("name", ""))
        self._name_entry.pack()

        # --- Network fields (hidden entirely when editing a serial entry) ---
        self._network_frame = ctk.CTkFrame(self, fg_color="transparent")
        ctk.CTkLabel(self._network_frame, text="IP address").pack(pady=(12, 4))
        self._ip_entry = ctk.CTkEntry(self._network_frame, width=220)
        if existing and not self._editing_serial:
            self._ip_entry.insert(0, existing["ip"])
        self._ip_entry.pack()

        ctk.CTkLabel(self._network_frame, text="Port").pack(pady=(12, 4))
        self._port_entry = ctk.CTkEntry(self._network_frame, width=220)
        self._port_entry.insert(0, str(existing["port"]) if existing and not self._editing_serial else "5000")
        self._port_entry.pack()

        # --- Serial fields (only shown adding via "USB Serial") ---
        self._serial_frame = ctk.CTkFrame(self, fg_color="transparent")
        ctk.CTkLabel(self._serial_frame, text="Serial port").pack(pady=(12, 4))
        self._port_var = ctk.StringVar(value="")
        self._port_menu = ctk.CTkOptionMenu(self._serial_frame, variable=self._port_var, values=["-"], width=180)
        self._port_menu.pack()
        ctk.CTkButton(self._serial_frame, text="Rescan", width=90, command=self._rescan_ports).pack(pady=(8, 0))

        if self._editing_serial:
            pass  # only Name is editable; neither frame is shown
        else:
            self._network_frame.pack()
            self._rescan_ports()

    def _on_transport_change(self, value: str) -> None:
        self._error_label.configure(text="")
        if value == "USB Serial":
            self._network_frame.pack_forget()
            self._serial_frame.pack()
        else:
            self._serial_frame.pack_forget()
            self._network_frame.pack()

    def _rescan_ports(self) -> None:
        ports = [p.device for p in list_ports.comports()]
        self._port_menu.configure(values=ports or ["-"])
        self._port_var.set(ports[0] if ports else "-")

    def _on_save(self) -> None:
        name = self._name_entry.get().strip()
        config = self._master_window.config

        if self._editing_serial:
            config.upsert_serial_device(
                serial=self._existing.get("serial", ""),
                port_path=self._existing.get("port_path", ""),
                name=name,
                firmware=self._existing.get("firmware", ""),
            )
            self._master_window.refresh_list()
            self.destroy()
            return

        if self._existing is None and self._transport_var.get() == "USB Serial":
            self._save_new_serial(name)
            return

        self._save_network(name)

    def _save_new_serial(self, name: str) -> None:
        port_path = self._port_var.get().strip()
        if not port_path or port_path == "-":
            self._error_label.configure(text="No serial ports found")
            return

        self._error_label.configure(text="Probing device...")
        self.update_idletasks()
        result = probe_port(port_path, timeout=1.5)
        if result is None:
            self._error_label.configure(
                text="Could not detect an antenna switch on that port"
            )
            return

        config = self._master_window.config
        config.upsert_serial_device(
            serial=result.serial, port_path=port_path, name=name or result.name, firmware=result.firmware
        )
        self._master_window.refresh_list()
        self.destroy()

    def _save_network(self, name: str) -> None:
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

    "Local" marks a device that was found by this session's most recent
    scan (UDP broadcast for network devices, VID/PID + handshake probe for
    serial ones); devices only ever added manually, or found on a previous
    run, show without it.
    """

    def __init__(
        self,
        master,
        device: dict,
        is_local: bool,
        offline: bool,
        on_select: Callable[[dict], None],
        on_connect: Optional[Callable[[dict], None]] = None,
    ) -> None:
        super().__init__(master, corner_radius=6)
        self.device = device
        self.offline = offline
        self._on_select = on_select
        self._on_connect = on_connect
        self._default_fg = self.cget("fg_color")
        self._selected_fg = "#2fa572"

        name = device.get("name") or "Unnamed switch"
        if device.get("transport") == "serial":
            detail = f"USB · {device.get('port_path') or '?'}   S/N {device.get('serial') or '—'}"
        else:
            detail = f"{device['ip']}:{device['port']}   S/N {device.get('serial') or '—'}"
        if device.get("firmware"):
            detail += f"   fw {device['firmware']}"

        name_color = ("gray55", "gray50") if offline else None
        name_kwargs = {"text_color": name_color} if name_color else {}
        name_label = ctk.CTkLabel(
            self, text=name, anchor="w", font=("", 14, "bold"), **name_kwargs
        )
        name_label.pack(fill="x", padx=10, pady=(8, 0))

        detail_label = ctk.CTkLabel(self, text=detail, anchor="w", text_color=("gray30", "gray70"))
        detail_label.pack(fill="x", padx=10, pady=(0, 8))

        for widget in (self, name_label, detail_label):
            widget.bind("<Button-1>", self._select)
            widget.bind("<Double-Button-1>", self._connect)

        if offline:
            ctk.CTkLabel(self, text="Offline", text_color=("#b03a3a", "#e07a7a")).place(
                relx=1.0, rely=0.0, anchor="ne", x=-8, y=8
            )
        elif is_local:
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

        self._rows: dict[str, DeviceRow] = {}
        self._local_keys: set[str] = set()
        self._tcp_reachable_keys: set[str] = set()
        self._tcp_checked = False
        self._serial_checked = False
        self._selected_key: Optional[str] = None
        self._active_window: Optional[MainWindow] = None
        self._scan_pending: set[str] = set()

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
                "No devices yet.\n\nClick Refresh to search this network\n"
                "and any connected USB switches,\nor + to add one manually."
            ),
            text_color=("gray30", "gray70"),
            justify="center",
        )

    # --- Discovery -------------------------------------------------------------

    def _start_discovery(self) -> None:
        """Kicks off all three scans -- UDP broadcast for network devices,
        a VID/PID + handshake probe for USB serial ones, and a direct TCP
        reachability probe of every saved network device (the offline/
        online check; broadcast alone misses devices off the local subnet
        -- see TcpProbeWorker) -- under one Refresh/startup action. The
        button re-enables once all three report back (_scan_done)."""
        self._scan_pending |= {"udp", "serial", "tcp_probe"}
        self._refresh_button.configure(state="disabled", text="Scanning...")
        DiscoveryWorker(self.ui_queue).start()
        SerialDiscoveryWorker(self.ui_queue).start()
        tcp_targets = [
            (d["ip"], d["port"])
            for d in self.config.get_devices()
            if d.get("transport", "tcp") == "tcp"
        ]
        TcpProbeWorker(tcp_targets, self.ui_queue).start()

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
            self._local_keys -= {k for k in self._local_keys if k.startswith("tcp:")}
            for device in msg["devices"]:
                self.config.upsert_device(
                    device.ip,
                    device.port,
                    name=device.name,
                    serial=device.serial,
                    firmware=device.firmware,
                )
                self._local_keys.add(f"tcp:{device.ip}:{device.port}")
            self._scan_done("udp")
        elif msg["type"] == "serial_discovery_done":
            self._local_keys -= {k for k in self._local_keys if k.startswith("serial:")}
            for device in msg["devices"]:
                self.config.upsert_serial_device(
                    serial=device.serial,
                    port_path=device.port_path,
                    name=device.name,
                    firmware=device.firmware,
                )
                self._local_keys.add(f"serial:{device.serial}")
            self._serial_checked = True
            self._scan_done("serial")
        elif msg["type"] == "tcp_probe_done":
            self._tcp_reachable_keys = {f"tcp:{ip}:{port}" for ip, port in msg["reachable"]}
            self._tcp_checked = True
            self._scan_done("tcp_probe")

    def _scan_done(self, which: str) -> None:
        self._scan_pending.discard(which)
        if not self._scan_pending:
            self._refresh_button.configure(state="normal", text="Refresh")
        self.refresh_list()

    # --- List rendering ----------------------------------------------------------

    def _device_online(self, device: dict) -> Optional[bool]:
        """True/False once this device's transport has been checked at
        least once this session, None if a check hasn't completed yet
        (e.g. the very first render, before startup's scan reports back)
        -- callers treat None as "don't know", not as offline, so a device
        is never wrongly blocked before it's had a chance to be checked."""
        key = _device_key(device)
        if device.get("transport") == "serial":
            if not self._serial_checked:
                return None
            return key in self._local_keys
        if not self._tcp_checked:
            return None
        return key in self._tcp_reachable_keys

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
            key = _device_key(device)
            row = DeviceRow(
                self._list_frame,
                device,
                key in self._local_keys,
                self._device_online(device) is False,
                self._on_select_device,
                on_connect=self._connect_device,
            )
            row.pack(fill="x", pady=4)
            self._rows[key] = row

        if self._selected_key in self._rows:
            row = self._rows[self._selected_key]
            row.set_selected(True)
            self._connect_button.configure(state="disabled" if row.offline else "normal")
        else:
            self._selected_key = None
            self._connect_button.configure(state="disabled")

    def _preselect_last_device(self) -> None:
        last = self.config.get_last_device()
        if last is None:
            return
        for device in self.config.get_devices():
            if last["transport"] == "serial":
                match = device.get("transport") == "serial" and device.get("serial") == last["serial"]
            else:
                match = device.get("transport", "tcp") == "tcp" and (device["ip"], device["port"]) == (
                    last["ip"],
                    last["port"],
                )
            if match:
                self._on_select_device(device)
                return

    def _on_select_device(self, device: dict) -> None:
        key = _device_key(device)
        if self._selected_key is not None and self._selected_key in self._rows:
            self._rows[self._selected_key].set_selected(False)
        self._selected_key = key
        if key in self._rows:
            self._rows[key].set_selected(True)
        offline = self._device_online(device) is False
        self._connect_button.configure(state="disabled" if offline else "normal")

    def _selected_device(self) -> Optional[dict]:
        if self._selected_key is None:
            return None
        for device in self.config.get_devices():
            if _device_key(device) == self._selected_key:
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
        if device.get("transport") == "serial":
            self.config.remove_serial_device(device.get("serial", ""))
        else:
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
        # double-clicking a row. Guards offline devices here rather than
        # only disabling the Connect button, since a double-click on an
        # offline row reaches this directly without going through it.
        if self._device_online(device) is False:
            return
        self.config.set_last_device(device)
        self.withdraw()
        self._active_window = MainWindow(self, device)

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

    def device_saved_serial(
        self, port_path: str, name: str = "", serial: str = "", firmware: str = ""
    ) -> None:
        """Serial counterpart to device_saved(): keeps the saved list's
        name/firmware in sync as they arrive over a serial connection, and
        records the device's serial number the first time it's learned (a
        serial device that was manually added via a picked port has no
        identity to save it under until this fires)."""
        if not serial:
            return
        self.config.upsert_serial_device(serial=serial, port_path=port_path, name=name, firmware=firmware)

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
