"""Global (system-wide) antenna-select hotkeys.

Hotkeys use pynput, which hooks the OS input layer directly (a low-level
keyboard hook on Windows, Quartz event taps on macOS, X11 on Linux), so they
fire regardless of which window has focus -- unlike a Tk key binding, which
only sees keys while this app's window is focused. This does mean:
  - macOS: the process needs "Accessibility" (or "Input Monitoring")
    permission in System Settings. Critically, constructing a pynput
    Listener/GlobalHotKeys *without* that permission can hard-crash the
    whole process on some macOS versions (SIGTRAP, from an Objective-C-level
    assertion, not a catchable Python exception) rather than just failing
    quietly -- so permission MUST be checked before ever constructing one,
    not caught around it. Worse: granting the permission *while the process
    is still running* doesn't reliably make it safe to construct one either
    -- the first real construction attempt in a process that started out
    untrusted can still crash even after a live re-check reports trusted.
    So once this process has ever observed itself as untrusted, it never
    attempts a real construction again for the rest of this run; a full
    quit-and-relaunch is required, matching how macOS itself only seems to
    apply a freshly-granted permission to a new process. See
    `_safe_to_construct_listener()` below.
  - Linux: requires X11; does not work under a pure Wayland session.

  - macOS also has a second, unrelated, *confirmed* crash (from an actual
    crash report, not theoretical): pynput's `Listener._run()` calls its
    own `keycode_context()` -- which queries the current keyboard layout
    via Carbon/Text-Input-Source `ctypes` calls
    (`TISCopyCurrentKeyboardInputSource` et al.) -- from pynput's own
    background listener thread. On newer macOS versions those calls assert
    they're running on the main dispatch queue and abort the whole process
    (`SIGTRAP` / `dispatch_assert_queue_fail`) when they're not. Since that
    value (keyboard type + layout bytes for the *current* layout) doesn't
    change during a run, `_install_keycode_context_workaround()` below
    computes it once, on the main thread at import time (safe -- that's
    exactly where the OS demands it run from), and patches pynput to reuse
    that cached value instead of ever recomputing it from a background
    thread. This runs unconditionally at import time, before any Listener
    can possibly be constructed.
See README.md for details.
"""

from __future__ import annotations

import contextlib
import platform
import queue
from typing import Callable, Optional

from pynput import keyboard as pk

# Modifier keys, in the canonical (side-independent) form pynput.Listener's
# `canonical()` normalizes both left/right variants to.
_MODIFIER_KEYS = (pk.Key.ctrl, pk.Key.alt, pk.Key.alt_gr, pk.Key.shift, pk.Key.cmd)


def _install_keycode_context_workaround() -> None:
    """See the module docstring. Must run on the main thread, before any
    pynput Listener/GlobalHotKeys is ever constructed -- both this module's
    classes below only ever construct one after this module has finished
    importing, so calling this at the bottom of the import is early enough.
    """
    if platform.system() != "Darwin":
        return
    try:
        from pynput._util.darwin import keycode_context as real_keycode_context
        import pynput.keyboard._darwin as pynput_darwin
    except ImportError:
        return  # pynput's internals changed; leave the original alone

    try:
        with real_keycode_context() as ctx:
            cached_ctx = ctx
    except Exception:
        return  # couldn't warm it up on the main thread; nothing safe to do

    @contextlib.contextmanager
    def _cached_keycode_context():
        yield cached_ctx

    pynput_darwin.keycode_context = _cached_keycode_context


_install_keycode_context_workaround()

# Sticky for the process's lifetime: once True, no code in this module
# attempts a real listener construction again until the app is restarted.
# See the module docstring for why a live re-check isn't good enough.
_ever_seen_untrusted = False


def _macos_trusted_now(prompt: bool = False) -> bool:
    """A live, uncached permission check (and, if `prompt`, OS prompt),
    via the same ApplicationServices API macOS itself uses. Always safe to
    call, any time, regardless of `_ever_seen_untrusted` -- it only
    queries/prompts, it never installs an event tap, so it carries none of
    the crash risk described in the module docstring. Always True on
    non-macOS platforms.
    """
    if platform.system() != "Darwin":
        return True
    try:
        import ApplicationServices as AS
    except ImportError:
        return True  # can't check; let the normal pynput path handle it
    try:
        if prompt:
            return bool(AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: True}))
        return bool(AS.AXIsProcessTrusted())
    except Exception:
        return True  # fail open rather than block hotkeys over a check failure


def _safe_to_construct_listener(prompt: bool = False) -> bool:
    """The gate actually used before constructing a pynput Listener/
    GlobalHotKeys. Once this returns False, it returns False for the rest
    of the process's life -- see the module docstring."""
    global _ever_seen_untrusted
    if platform.system() != "Darwin":
        return True
    if _ever_seen_untrusted:
        return False
    if _macos_trusted_now(prompt=prompt):
        return True
    _ever_seen_untrusted = True
    return False


def _hotkey_token(key) -> Optional[str]:
    """Converts a single (already-canonicalized) non-modifier key to the
    token format pynput.keyboard.HotKey.parse() expects: a bare character
    for printable keys, or "<name>" for named keys (e.g. "<f1>", "<space>").
    Returns None for keys with no usable representation.
    """
    if isinstance(key, pk.KeyCode):
        if key.char is None:
            return None
        return key.char.lower()
    return f"<{key.name}>"


class HotkeyRecorder:
    """Captures the next key combination the user presses and reports it.

    Runs its own pynput listener thread; results are delivered through
    `result_queue` so the Tk dialog polls for them via `after()` instead of
    touching Tk from a background thread. Requires at least one modifier
    key, so a hotkey can never be a single bare key that would hijack normal
    typing in every other application.
    """

    def __init__(self, result_queue: "queue.Queue[dict]") -> None:
        self._result_queue = result_queue
        self._held_modifiers: set = set()
        self._listener = pk.Listener(on_press=self._on_press, on_release=self._on_release)

    def start(self) -> Optional[str]:
        """Returns None on success. On macOS, if starting isn't safe right
        now (see the module docstring), starts nothing and returns a
        message to show the user instead -- distinguishing "permission not
        granted yet" from "granted, but this process needs a restart to use
        it safely", since a live check can tell those apart even though
        it's not safe to act on the second one within this process.
        """
        if _safe_to_construct_listener(prompt=True):
            self._listener.start()
            return None
        if _macos_trusted_now():
            return "Permission granted -- quit and relaunch the app to use hotkeys."
        return "Needs macOS Accessibility/Input Monitoring permission (see README)."

    def stop(self) -> None:
        self._listener.stop()

    def _on_press(self, key) -> Optional[bool]:
        key = self._listener.canonical(key)

        if key in _MODIFIER_KEYS:
            self._held_modifiers.add(key)
            return None

        if key == pk.Key.esc and not self._held_modifiers:
            self._result_queue.put({"type": "cancel"})
            return False  # stop the listener

        if not self._held_modifiers:
            self._result_queue.put(
                {"type": "rejected", "message": "Must include Ctrl/Alt/Shift/Cmd"}
            )
            return None  # keep listening

        token = _hotkey_token(key)
        if token is None:
            self._result_queue.put({"type": "rejected", "message": "Unsupported key"})
            return None

        combo = "+".join(f"<{m.name}>" for m in _MODIFIER_KEYS if m in self._held_modifiers)
        combo += "+" + token
        self._result_queue.put({"type": "captured", "combo": combo})
        return False  # stop the listener

    def _on_release(self, key) -> None:
        self._held_modifiers.discard(self._listener.canonical(key))


class GlobalHotkeyManager:
    """Owns the live pynput global-hotkey listener.

    Rebuilt from scratch (via `apply()`) whenever the hotkey mapping
    changes, since pynput's GlobalHotKeys doesn't support remapping a live
    listener. `on_trigger` fires on pynput's own thread, not Tk's, so it
    must only do thread-safe things (sending a command through
    NetworkClient's queue is fine; touching widgets directly is not).
    """

    def __init__(self, on_trigger: Callable[[int], None]) -> None:
        self._on_trigger = on_trigger
        self._listener: Optional[pk.GlobalHotKeys] = None

    def apply(self, hotkeys: dict[int, str]) -> None:
        self.stop()
        mapping = {combo: (lambda n=n: self._on_trigger(n)) for n, combo in hotkeys.items() if combo}
        if not mapping:
            return
        if not _safe_to_construct_listener():
            # Fail soft without ever constructing a listener: on macOS,
            # doing so when unsafe can hard-crash the whole process (see
            # the module docstring) rather than raise something the except
            # below could catch. No prompt here since this runs on every
            # connect, not from an explicit user action.
            self._listener = None
            return
        try:
            self._listener = pk.GlobalHotKeys(mapping)
            self._listener.start()
        except Exception:
            # Malformed hotkey string (e.g. hand-edited config.json) or the
            # platform backend otherwise failed to install its hook. Fail
            # soft: the app still works via mouse/UI, just without global
            # hotkeys.
            self._listener = None

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None
