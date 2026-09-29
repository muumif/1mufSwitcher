"""Unified Settings window opened from a connected MainWindow: Antenna
labels/active flags, the device's own name, per-antenna band assignments,
hotkeys, and OmniRig rig-control integration, each as a tab of one
CTkTabview.

Antenna and Device are device state (round-trip SETLABEL/SETACTIVE/
SETNAME and require admin auth, like the dialog Antenna replaced); Bands,
Hotkeys, and OmniRig are all local-only client config and don't require
admin login.
"""

from __future__ import annotations

import queue
import tkinter as tk
from typing import TYPE_CHECKING, Optional

import customtkinter as ctk

from .. import omnirig
from ..bands import BAND_NAMES
from ..hotkeys import HotkeyRecorder

if TYPE_CHECKING:
    from .main_window import MainWindow

BAND_COLUMNS = 5


class SettingsWindow(ctk.CTkToplevel):
    def __init__(self, master: "MainWindow") -> None:
        super().__init__(master)
        self.title("Settings")
        self.geometry("420x560")
        self.minsize(380, 440)
        self._master_window = master
        self.transient(master)
        self.grab_set()

        tabview = ctk.CTkTabview(self)
        tabview.pack(fill="both", expand=True, padx=12, pady=12)

        antenna_tab = tabview.add("Antenna")
        device_tab = tabview.add("Device")
        bands_tab = tabview.add("Bands")
        hotkeys_tab = tabview.add("Hotkeys")
        omnirig_tab = tabview.add("OmniRig")

        self._antenna_pane = _AntennaTab(antenna_tab, master)
        self._antenna_pane.pack(fill="both", expand=True)

        self._device_pane = _DeviceTab(device_tab, master)
        self._device_pane.pack(fill="both", expand=True)

        self._bands_pane = _BandsTab(bands_tab, master)
        self._bands_pane.pack(fill="both", expand=True)

        self._hotkeys_pane = _HotkeysTab(hotkeys_tab, master)
        self._hotkeys_pane.pack(fill="both", expand=True)

        self._omnirig_pane = _OmniRigTab(omnirig_tab, master)
        self._omnirig_pane.pack(fill="both", expand=True)

        master._settings_window = self

    def refresh_antenna_tab(self) -> None:
        self._antenna_pane.refresh()

    def refresh_device_tab(self) -> None:
        self._device_pane.refresh()

    def refresh_antenna_labels(self) -> None:
        # Antenna names can change (device echoes back a new LABELS
        # broadcast) while this window is already open; keep the Bands and
        # Hotkeys tabs' antenna names in sync rather than leaving them
        # showing whatever was current when each tab was first built.
        self._bands_pane.refresh_labels()
        self._hotkeys_pane.refresh_labels()

    def refresh_omnirig_status(self) -> None:
        self._omnirig_pane.refresh_status()

    def destroy(self) -> None:
        self._hotkeys_pane.on_close()
        if self._master_window._settings_window is self:
            self._master_window._settings_window = None
        super().destroy()


class _AntennaTab(ctk.CTkFrame):
    """Admin-gated batch editor for the 6 antenna labels/active flags --
    device state, sent via SETLABEL/SETACTIVE. Shows a login prompt in
    place of the form until master.admin_authenticated is True.
    """

    def __init__(self, parent: ctk.CTkBaseClass, master: "MainWindow") -> None:
        super().__init__(parent, fg_color="transparent")
        self._master_window = master
        self._entries: dict[int, ctk.CTkEntry] = {}
        self._active_vars: dict[int, tk.BooleanVar] = {}
        self._form_frame: Optional[ctk.CTkScrollableFrame] = None
        self._gate_frame: Optional[ctk.CTkFrame] = None
        self.refresh()

    def refresh(self) -> None:
        for child in self.winfo_children():
            child.destroy()
        self._entries.clear()
        self._active_vars.clear()
        # Both destroyed above; clear the references too so they don't
        # dangle onto a widget that no longer exists.
        self._gate_frame = None
        self._form_frame = None

        if not self._master_window.admin_authenticated:
            self._build_gate()
        else:
            self._build_form()

    def _build_gate(self) -> None:
        self._gate_frame = ctk.CTkFrame(self, fg_color="transparent")
        self._gate_frame.pack(fill="both", expand=True)
        ctk.CTkLabel(
            self._gate_frame,
            text="Log in as admin to edit antenna labels\nor active status.",
            justify="center",
        ).pack(pady=(40, 12))
        ctk.CTkButton(
            self._gate_frame, text="Admin Login...", command=self._master_window._open_admin_login
        ).pack()

    def _build_form(self) -> None:
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=12)
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack()

        self._form_frame = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self._form_frame.pack(fill="both", expand=True, pady=(0, 8))

        for n in range(1, 7):
            row = ctk.CTkFrame(self._form_frame, fg_color="transparent")
            row.pack(fill="x", pady=(6, 0))
            ctk.CTkLabel(row, text=f"Antenna {n}", anchor="w").pack(side="left")

            active_var = tk.BooleanVar(value=self._master_window.active.get(n, True))
            ctk.CTkCheckBox(row, text="Active", variable=active_var, width=0).pack(side="right")
            self._active_vars[n] = active_var

            entry = ctk.CTkEntry(self._form_frame)
            entry.insert(0, self._master_window.labels[n])
            entry.pack(fill="x", pady=(2, 0))
            self._entries[n] = entry

    def _on_save(self) -> None:
        for n, entry in self._entries.items():
            text = entry.get().strip()
            if text and text != self._master_window.labels[n]:
                self._master_window.send_label_edit(n, text)

            active = self._active_vars[n].get()
            if active != self._master_window.active.get(n, True):
                self._master_window.send_active_edit(n, active)


class _DeviceTab(ctk.CTkFrame):
    """Admin-gated editor for the device's own name -- device state, sent
    via SETNAME and persisted on-device, same as Antenna's labels.

    Renaming a device from the device browser's Edit dialog only ever
    changes this client's local saved-device list (see AddEditDeviceDialog
    in browser.py); it never reaches the device, so a second client
    connecting fresh -- or this same client after a config reset -- still
    sees whatever name was last actually saved on the device. This tab is
    the only place that does, via SETNAME, so the new name broadcasts to
    every currently-connected client and persists for the next one too.
    """

    def __init__(self, parent: ctk.CTkBaseClass, master: "MainWindow") -> None:
        super().__init__(parent, fg_color="transparent")
        self._master_window = master
        self._name_entry: Optional[ctk.CTkEntry] = None
        self._gate_frame: Optional[ctk.CTkFrame] = None
        self._form_frame: Optional[ctk.CTkFrame] = None
        self._status_label: Optional[ctk.CTkLabel] = None
        self.refresh()

    def refresh(self) -> None:
        for child in self.winfo_children():
            child.destroy()
        self._name_entry = None
        self._gate_frame = None
        self._form_frame = None
        self._status_label = None

        if not self._master_window.admin_authenticated:
            self._build_gate()
        else:
            self._build_form()

    def _build_gate(self) -> None:
        self._gate_frame = ctk.CTkFrame(self, fg_color="transparent")
        self._gate_frame.pack(fill="both", expand=True)
        ctk.CTkLabel(
            self._gate_frame,
            text="Log in as admin to rename the device.",
            justify="center",
        ).pack(pady=(40, 12))
        ctk.CTkButton(
            self._gate_frame, text="Admin Login...", command=self._master_window._open_admin_login
        ).pack()

    def _build_form(self) -> None:
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=12)
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack()

        self._status_label = ctk.CTkLabel(self, text="", text_color=("gray30", "gray70"))
        self._status_label.pack(side="bottom", pady=(0, 4))

        self._form_frame = ctk.CTkFrame(self, fg_color="transparent")
        self._form_frame.pack(fill="both", expand=True, pady=(8, 0))

        ctk.CTkLabel(
            self._form_frame,
            text="Renames the device itself, so every client sees\n"
            "the new name -- not just this one's saved list.",
            justify="center",
            text_color=("gray30", "gray70"),
        ).pack(pady=(0, 16))

        ctk.CTkLabel(self._form_frame, text="Device name", anchor="w").pack(fill="x")
        self._name_entry = ctk.CTkEntry(self._form_frame)
        self._name_entry.insert(0, self._master_window.device_name or "")
        self._name_entry.pack(fill="x", pady=(2, 0))

    def _on_save(self) -> None:
        if self._name_entry is None:
            return
        text = self._name_entry.get().strip()
        if not text:
            self._status_label.configure(text="Name cannot be blank", text_color="#e05555")
            return
        if text == (self._master_window.device_name or ""):
            return
        self._master_window.send_name_edit(text)
        self._status_label.configure(text="Saved", text_color=("gray30", "gray70"))


class _BandsTab(ctk.CTkFrame):
    """Local-only: which bands each antenna slot covers, used by
    BandSwitchController to auto-switch on OmniRig frequency changes.
    An antenna can cover any number of bands. Priority breaks ties when
    more than one antenna shares a band.
    """

    def __init__(self, parent: ctk.CTkBaseClass, master: "MainWindow") -> None:
        super().__init__(parent, fg_color="transparent")
        self._master_window = master
        self._band_vars: dict[int, dict[str, ctk.BooleanVar]] = {}
        self._priority_entries: dict[int, ctk.CTkEntry] = {}
        self._label_widgets: dict[int, ctk.CTkLabel] = {}

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=12)
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack()

        ctk.CTkLabel(
            self,
            text="Tick the bands each antenna covers so it's picked\n"
            "automatically when OmniRig reports that band. If more than\n"
            "one antenna shares a band, the higher Priority wins.",
            justify="center",
            text_color=("gray30", "gray70"),
        ).pack(pady=(4, 8))

        form_frame = ctk.CTkScrollableFrame(self, fg_color="transparent")
        form_frame.pack(fill="both", expand=True, pady=(0, 8))

        current = master.config.get_antenna_bands(master.device_key)
        for n in range(1, 7):
            row = ctk.CTkFrame(form_frame, fg_color="transparent")
            row.pack(fill="x", pady=(10 if n > 1 else 4, 0))
            label = ctk.CTkLabel(row, text=master.labels[n], anchor="w", font=ctk.CTkFont(weight="bold"))
            label.pack(side="left", fill="x", expand=True)
            self._label_widgets[n] = label

            priority_entry = ctk.CTkEntry(row, width=40, justify="center")
            priority_entry.insert(0, str(current[n]["priority"]))
            priority_entry.pack(side="right", padx=(0, 6))
            self._priority_entries[n] = priority_entry
            ctk.CTkLabel(row, text="Priority", text_color=("gray30", "gray70")).pack(
                side="right", padx=(0, 6)
            )

            grid = ctk.CTkFrame(form_frame, fg_color="transparent")
            grid.pack(fill="x", padx=(8, 0), pady=(2, 0))
            selected = set(current[n]["bands"])
            self._band_vars[n] = {}
            for i, band in enumerate(BAND_NAMES):
                var = ctk.BooleanVar(value=band in selected)
                self._band_vars[n][band] = var
                ctk.CTkCheckBox(
                    grid, text=band, variable=var, width=60,
                    checkbox_width=18, checkbox_height=18,
                ).grid(row=i // BAND_COLUMNS, column=i % BAND_COLUMNS, sticky="w", padx=(0, 4), pady=2)

    def refresh_labels(self) -> None:
        for n, label in self._label_widgets.items():
            label.configure(text=self._master_window.labels[n])

    def _on_save(self) -> None:
        assignments = {}
        for n in range(1, 7):
            bands = [band for band, var in self._band_vars[n].items() if var.get()]
            try:
                priority = int(self._priority_entries[n].get())
            except ValueError:
                priority = 0
            assignments[n] = {"bands": bands, "priority": priority}
        self._master_window.config.set_antenna_bands(self._master_window.device_key, assignments)
        self._master_window.apply_band_map(assignments)


class _HotkeysTab(ctk.CTkFrame):
    """Local-only editor for the 6 global antenna hotkeys -- moved from
    the old standalone HotkeysDialog, same HotkeyRecorder polling logic.
    """

    def __init__(self, parent: ctk.CTkBaseClass, master: "MainWindow") -> None:
        super().__init__(parent, fg_color="transparent")
        self._master_window = master

        self._pending: dict[int, str] = dict(master.config.get_hotkeys())
        self._combo_labels: dict[int, ctk.CTkLabel] = {}
        self._name_labels: dict[int, ctk.CTkLabel] = {}
        self._recording_n: Optional[int] = None
        self._recorder: Optional[HotkeyRecorder] = None
        self._result_queue: "queue.Queue[dict]" = queue.Queue()
        self._poll_after_id: Optional[str] = None

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=12)
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack()

        self._status_label = ctk.CTkLabel(self, text="", text_color="#e05555")
        self._status_label.pack(side="bottom", pady=(0, 4))

        form_frame = ctk.CTkScrollableFrame(self, fg_color="transparent")
        form_frame.pack(fill="both", expand=True, pady=(0, 8))

        for n in range(1, 7):
            row = ctk.CTkFrame(form_frame, fg_color="transparent")
            row.pack(fill="x", pady=(6, 0))
            name_label = ctk.CTkLabel(row, text=master.labels[n], anchor="w")
            name_label.pack(side="left", fill="x", expand=True)
            self._name_labels[n] = name_label
            combo_label = ctk.CTkLabel(
                row, text=self._pending[n] or "Not set", text_color=("gray30", "gray70")
            )
            combo_label.pack(side="left", padx=(4, 8))
            self._combo_labels[n] = combo_label
            ctk.CTkButton(
                row, text="Record", width=70, command=lambda n=n: self._start_record(n)
            ).pack(side="right", padx=(4, 0))
            ctk.CTkButton(
                row, text="Clear", width=60, command=lambda n=n: self._clear(n)
            ).pack(side="right")

    def refresh_labels(self) -> None:
        for n, label in self._name_labels.items():
            label.configure(text=self._master_window.labels[n])

    def _start_record(self, n: int) -> None:
        if self._recording_n is not None:
            return  # one recording at a time
        self._recorder = HotkeyRecorder(self._result_queue)
        error = self._recorder.start()
        if error is not None:
            self._recorder = None
            self._combo_labels[n].configure(text=self._pending[n] or "Not set")
            self._status_label.configure(text=error, text_color="#e05555")
            return
        self._recording_n = n
        self._status_label.configure(text="")
        self._combo_labels[n].configure(text="Press keys... (Esc to cancel)")
        self._poll_recorder()

    def _poll_recorder(self) -> None:
        try:
            while True:
                msg = self._result_queue.get_nowait()
                self._handle_recorder_message(msg)
        except queue.Empty:
            pass
        if self._recording_n is not None:
            self._poll_after_id = self.after(50, self._poll_recorder)
        else:
            self._poll_after_id = None

    def _handle_recorder_message(self, msg: dict) -> None:
        n = self._recording_n
        if n is None:
            return
        msg_type = msg["type"]
        if msg_type == "captured":
            combo = msg["combo"]
            self._status_label.configure(text="")
            for other_n, other_combo in self._pending.items():
                if other_n != n and other_combo == combo:
                    self._pending[other_n] = ""
                    self._combo_labels[other_n].configure(text="Not set")
                    self._status_label.configure(
                        text=f"Reassigned from Antenna {other_n}", text_color=("gray30", "gray70")
                    )
            self._pending[n] = combo
            self._combo_labels[n].configure(text=combo)
            self._recording_n = None
        elif msg_type == "cancel":
            self._combo_labels[n].configure(text=self._pending[n] or "Not set")
            self._recording_n = None
        elif msg_type == "rejected":
            self._status_label.configure(text=msg["message"], text_color="#e05555")

    def _clear(self, n: int) -> None:
        if self._recording_n == n:
            return
        self._pending[n] = ""
        self._combo_labels[n].configure(text="Not set")

    def _on_save(self) -> None:
        self._stop_recording()
        self._master_window.apply_hotkeys(self._pending)

    def _stop_recording(self) -> None:
        if self._recording_n is not None and self._recorder is not None:
            self._recorder.stop()
            self._recording_n = None
        if self._poll_after_id is not None:
            self.after_cancel(self._poll_after_id)
            self._poll_after_id = None

    def on_close(self) -> None:
        self._stop_recording()


class _OmniRigTab(ctk.CTkFrame):
    """OmniRig integration settings: enable/disable, which rig, band
    debounce, and PTT lockout. Off by default; see omnirig.py.
    """

    def __init__(self, parent: ctk.CTkBaseClass, master: "MainWindow") -> None:
        super().__init__(parent, fg_color="transparent")
        self._master_window = master
        settings = master.config.get_omnirig_settings()

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=12)
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack()

        self._status_label = ctk.CTkLabel(self, text="", text_color=("gray30", "gray70"))
        self._status_label.pack(side="bottom", pady=(0, 4))

        form_frame = ctk.CTkFrame(self, fg_color="transparent")
        form_frame.pack(fill="both", expand=True, pady=(8, 8))

        self._enabled_var = tk.BooleanVar(value=settings["enabled"])
        enabled_cb = ctk.CTkCheckBox(
            form_frame, text="Enable OmniRig integration", variable=self._enabled_var
        )
        enabled_cb.pack(anchor="w", pady=(0, 4))
        if not omnirig.OMNIRIG_AVAILABLE:
            enabled_cb.configure(state="disabled")
            self._enabled_var.set(False)
            ctk.CTkLabel(
                form_frame,
                text="pywin32 / OmniRig not installed on this machine.",
                text_color="#e05555",
            ).pack(anchor="w", pady=(0, 8))

        rig_row = ctk.CTkFrame(form_frame, fg_color="transparent")
        rig_row.pack(fill="x", pady=(4, 4))
        ctk.CTkLabel(rig_row, text="Rig").pack(side="left")
        self._rig_var = ctk.StringVar(value=f"Rig {settings['rig_number']}")
        ctk.CTkOptionMenu(rig_row, values=["Rig 1", "Rig 2"], variable=self._rig_var, width=100).pack(
            side="right"
        )

        debounce_row = ctk.CTkFrame(form_frame, fg_color="transparent")
        debounce_row.pack(fill="x", pady=(4, 4))
        ctk.CTkLabel(debounce_row, text="Band-change debounce (s)").pack(side="left")
        self._debounce_entry = ctk.CTkEntry(debounce_row, width=70)
        self._debounce_entry.insert(0, str(settings["band_debounce_s"]))
        self._debounce_entry.pack(side="right")

        self._ptt_lockout_var = tk.BooleanVar(value=settings["ptt_lockout"])
        ctk.CTkCheckBox(
            form_frame,
            text="Block antenna switching while transmitting",
            variable=self._ptt_lockout_var,
        ).pack(anchor="w", pady=(8, 4))

        self.refresh_status()

    def refresh_status(self) -> None:
        status = self._master_window.omnirig_status
        if not status:
            text = "Not connected"
        elif status == "connected":
            freq = self._master_window.omnirig_freq_hz
            tx = self._master_window.omnirig_tx
            freq_text = f"{freq / 1_000_000:.6f} MHz" if freq else "unknown freq"
            text = f"Connected — {freq_text}" + (" · TX" if tx else "")
        elif status == "unavailable":
            text = "OmniRig unavailable"
        else:
            text = status.capitalize()
        self._status_label.configure(text=text)

    def _on_save(self) -> None:
        try:
            debounce_s = float(self._debounce_entry.get())
        except ValueError:
            debounce_s = 2.0
        rig_number = 2 if self._rig_var.get() == "Rig 2" else 1
        self._master_window.config.set_omnirig_settings(
            enabled=self._enabled_var.get(),
            rig_number=rig_number,
            poll_interval_ms=self._master_window.config.get_omnirig_settings()["poll_interval_ms"],
            band_debounce_s=debounce_s,
            ptt_lockout=self._ptt_lockout_var.get(),
        )
        self._master_window.apply_omnirig_settings()
        self.refresh_status()
