"""Dialogs opened from a connected MainWindow: admin login and admin
password change. (Antenna label/active editing and hotkey recording moved
into settings_window.py's tabs.)
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import customtkinter as ctk

if TYPE_CHECKING:
    from .main_window import MainWindow


class AdminLoginDialog(ctk.CTkToplevel):
    """Prompts for the admin password and sends AUTH to the device.

    Registers itself on the master window so the async AUTHOK/AUTHERR reply
    (arriving later via the UI queue) can be routed back to it.
    """

    def __init__(self, master: "MainWindow") -> None:
        super().__init__(master)
        self.title("Admin Login")
        self.geometry("300x220")
        self.resizable(False, False)
        self._master_window = master
        self.transient(master)
        self.grab_set()

        # Packed to the bottom first, so it always stays visible regardless
        # of window height (see DeviceBrowserWindow's toolbar for the same
        # fix and why it's needed).
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=16)
        ctk.CTkButton(btn_frame, text="Cancel", width=90, command=self.destroy).pack(
            side="left", padx=8
        )
        ctk.CTkButton(btn_frame, text="Login", width=90, command=self._on_login).pack(
            side="left", padx=8
        )

        self._status_label = ctk.CTkLabel(self, text="")
        self._status_label.pack(side="bottom", pady=(8, 0))

        ctk.CTkLabel(self, text="Admin password").pack(pady=(20, 4))
        self._pw_entry = ctk.CTkEntry(self, width=220, show="*")
        self._pw_entry.pack()
        self._pw_entry.bind("<Return>", lambda _e: self._on_login())

        ctk.CTkLabel(self, text="(no spaces)", text_color=("gray45", "gray60")).pack(
            pady=(2, 0)
        )

        master._auth_dialog = self
        self._pw_entry.focus_set()

    def _on_login(self) -> None:
        password = self._pw_entry.get()
        if not password or " " in password:
            self._status_label.configure(text="Password required, no spaces", text_color="#e05555")
            return
        self._status_label.configure(text="Authenticating...", text_color=("gray30", "gray70"))
        self._master_window.network.send_command(f"AUTH {password}\n")

    def handle_result(self, success: bool, message: str) -> None:
        if success:
            self._status_label.configure(text=message, text_color="#3ecb70")
            self.after(400, self.destroy)
        else:
            self._status_label.configure(text=message, text_color="#e05555")

    def destroy(self) -> None:
        if self._master_window._auth_dialog is self:
            self._master_window._auth_dialog = None
        super().destroy()


class ChangePasswordDialog(ctk.CTkToplevel):
    """Admin-only: changes the device's admin password via SETPASSWORD."""

    def __init__(self, master: "MainWindow") -> None:
        super().__init__(master)
        self.title("Change Admin Password")
        self.geometry("300x300")
        self.resizable(False, False)
        self._master_window = master
        self.transient(master)
        self.grab_set()

        # Packed to the bottom first, so it always stays visible regardless
        # of window height (see DeviceBrowserWindow's toolbar for the same
        # fix and why it's needed).
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=16)
        ctk.CTkButton(btn_frame, text="Cancel", width=90, command=self.destroy).pack(
            side="left", padx=8
        )
        ctk.CTkButton(btn_frame, text="Save", width=90, command=self._on_save).pack(
            side="left", padx=8
        )

        self._status_label = ctk.CTkLabel(self, text="")
        self._status_label.pack(side="bottom", pady=(8, 0))

        ctk.CTkLabel(self, text="New password (no spaces)").pack(pady=(20, 4))
        self._pw_entry = ctk.CTkEntry(self, width=220, show="*")
        self._pw_entry.pack()

        ctk.CTkLabel(self, text="Confirm new password").pack(pady=(12, 4))
        self._confirm_entry = ctk.CTkEntry(self, width=220, show="*")
        self._confirm_entry.pack()

        master._pwchange_dialog = self

    def _on_save(self) -> None:
        password = self._pw_entry.get()
        confirm = self._confirm_entry.get()
        if not password or " " in password:
            self._status_label.configure(text="Password required, no spaces", text_color="#e05555")
            return
        if password != confirm:
            self._status_label.configure(text="Passwords don't match", text_color="#e05555")
            return
        self._status_label.configure(text="Saving...", text_color=("gray30", "gray70"))
        self._master_window.network.send_command(f"SETPASSWORD {password}\n")

    def handle_result(self, success: bool, message: str) -> None:
        if success:
            self._status_label.configure(text=message, text_color="#3ecb70")
            self.after(400, self.destroy)
        else:
            self._status_label.configure(text=message, text_color="#e05555")

    def destroy(self) -> None:
        if self._master_window._pwchange_dialog is self:
            self._master_window._pwchange_dialog = None
        super().destroy()
