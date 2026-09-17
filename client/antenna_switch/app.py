"""Application entry point."""

from __future__ import annotations

import customtkinter as ctk

from .ui.browser import DeviceBrowserWindow


def main() -> None:
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    app = DeviceBrowserWindow()
    app.mainloop()
