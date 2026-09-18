"""Live view of the firmware's DEBUG_SERIAL output for a serial-connected
device. Opened on demand from MainWindow's "Serial Log..." menu item;
MainWindow forwards each "# "-prefixed line it receives here via
append_line(). Not shown at all for a tcp connection -- see main_window.py.
"""

from __future__ import annotations

from typing import Callable

import customtkinter as ctk

MAX_LINES = 1000


class SerialLogWindow(ctk.CTkToplevel):
    def __init__(self, master, on_close: Callable[[], None]) -> None:
        super().__init__(master)
        self.title("Serial Log")
        self.geometry("480x320")
        self.minsize(320, 200)
        self._on_close_cb = on_close
        self._line_count = 0

        self._textbox = ctk.CTkTextbox(self, wrap="none", state="disabled")
        self._textbox.pack(fill="both", expand=True, padx=8, pady=8)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def append_line(self, text: str) -> None:
        self._textbox.configure(state="normal")
        self._textbox.insert("end", text + "\n")
        self._line_count += 1
        if self._line_count > MAX_LINES:
            # Drop the oldest line so this can run indefinitely without
            # unbounded memory growth.
            self._textbox.delete("1.0", "2.0")
            self._line_count -= 1
        self._textbox.see("end")
        self._textbox.configure(state="disabled")

    def _on_close(self) -> None:
        self._on_close_cb()
        self.destroy()
