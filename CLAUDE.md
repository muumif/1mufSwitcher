# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

Remote control for an AT-16-2 6-way coax antenna switch: a Raspberry Pi
Pico + W5500 Ethernet module (`firmware/`) drives a relay board and speaks
a small hand-rolled plaintext TCP protocol; a CustomTkinter desktop app
(`client/`) controls it. `tools/mock_switch_server.py` is a hardware-free
stand-in for the firmware, for testing the client. See `README.md` for
wiring, flashing, the full client walkthrough, and the complete protocol
reference (§5) — it's kept accurate and is the source of truth for the
wire protocol, not repeated here.

## Commands

**Firmware** (Arduino, `firmware/antenna_switch.ino`):
```
arduino-cli compile --fqbn rp2040:rp2040:rpipico firmware/antenna_switch.ino
arduino-cli upload -p <port> --fqbn rp2040:rp2040:rpipico firmware/antenna_switch.ino
```
Requires the `rp2040:rp2040` core (Earle Philhower) and the Arduino
`Ethernet` library ≥2.0.0; see README.md §2 for board-manager setup.

**Client** (Python 3.10+, `client/`):
```
pip install customtkinter pynput
python3 client/antenna_switch_client.py
```
Optional, Windows only: `pip install pywin32` enables OmniRig rig-control
integration (`client/antenna_switch/omnirig.py`) — off by default, and the
rest of the app runs identically without it.

**Mock server** (stdlib only, no client deps needed):
```
python3 tools/mock_switch_server.py [-v] [--port N] [--password P] [--no-discovery]
```

There is no linter, formatter, or automated test suite configured in this
repo. Correctness is currently verified by compiling the firmware with
`arduino-cli` and by exercising the client against `tools/mock_switch_server.py`
(directly, or by driving `client/antenna_switch/network.py`'s
`NetworkClient` against it over a real socket).

## Architecture

**One protocol, three independent implementations.** The wire protocol
(TCP control + UDP discovery, both documented in README.md §5) is not
defined in any shared code — it's independently implemented once in the
firmware (C++), once in the client (`client/antenna_switch/network.py` +
`discovery.py`), and once in `tools/mock_switch_server.py` (Python
asyncio, written from scratch rather than importing either). **Changing
the protocol means updating all three by hand**, plus the README table.

**Firmware is single-threaded and cooperative** (`loop()`, no RTOS/ISR
command handling). Every connected client's incoming lines get parsed into
a `QueuedCommand` and pushed onto one global FIFO (`cmdQueue`); `loop()`
dequeues and executes exactly one per iteration. This serialization is
why `doSwitch()`'s blocking break-before-make `delay()` is safe — no two
switch operations can ever interleave. The W5500 has a hard 8-socket
budget: 1 for the listening TCP server + 1 for the UDP discovery
responder, leaving `MAX_CLIENTS` (6) for connected clients — this is a
hardware ceiling, not a tunable to raise casually.

**Device config is EEPROM-persisted with a magic-byte version guard.**
`antennaLabels`, `antennaActive`, `adminPassword`, and `deviceName` are
loaded/saved together as one blob in `loadDeviceConfig()`/
`saveDeviceConfig()`. `EEPROM_MAGIC_BYTE` must be bumped whenever this
blob's layout changes (a field added/resized), so firmware upgraded
in-place reinitializes to defaults instead of misreading old bytes as a
field that didn't exist yet. `EEPROM_SIZE` and both load/save functions
must be updated together when adding a persisted field.

**Admin auth is per-TCP-connection, RAM-only, never persisted**
(`clientAuthed[]`, indexed by client slot). `SETLABEL`/`SETACTIVE`/
`SETNAME`/`SETPASSWORD` require a prior `AUTH`; plain `SET`/`GET` don't.
Reconnecting always requires re-authenticating. This gates *accidental*
changes by other operators on the LAN, not a hostile actor — the password
is plaintext over an unencrypted socket by design (see README's security
note).

**Client background threads never touch Tk directly.** `NetworkClient`
(one TCP connection), `DiscoveryWorker` (one-shot UDP broadcast scan),
`OmniRigClient` (`omnirig.py`, polls OmniRig's COM interface), and
`HotkeyRecorder`/`GlobalHotkeyManager` (pynput, its own OS-level listener
thread) all communicate to the UI exclusively by pushing dicts onto a
`queue.Queue`, which the relevant Tk window drains on a `self.after(75,
...)` timer. A hotkey/network callback firing on a background thread is
only ever allowed to queue data or call `NetworkClient.send_command()`
(itself thread-safe) — never touch a widget. `OmniRigClient` follows the
same rule and additionally owns its own COM apartment (`pythoncom.
CoInitialize()`/`CoUninitialize()` bracket its `run()`), since COM objects
aren't safe to share across threads.

**OmniRig-driven auto-switching and PTT lockout are decided by
`band_switch.BandSwitchController`, deliberately free of Tk/COM
dependencies.** `MainWindow` feeds it `omnirig_data` messages
(`on_frequency()`/`on_tx()`) and polls `tick()` from its existing 75ms
queue-poll loop rather than using a separate timer. Keeping this class
Tk/COM-free means the debounce (absorbing VFO dithering across a band
edge without flapping the relay — see README's **OmniRig integration**
section) and PTT-lockout/deferred-switch logic can be exercised with
plain Python and a fake clock, with no real OmniRig install, rig, or
display needed — see how `tick()`/`on_frequency()`/`on_tx()` are driven
independently of the UI if you're changing this logic.

**Window ownership**: `ui/browser.py`'s `DeviceBrowserWindow` is the real
Tk root (`ctk.CTk`) and owns the single `ConfigManager` instance for the
whole app session. `ui/main_window.py`'s `MainWindow` is a
`ctk.CTkToplevel` it spawns per connected device (`browser.config` is
passed through, not re-instantiated), so config — including hotkeys, which
are local/global rather than per-device — stays consistent across
connecting to multiple devices in one run. Closing a `MainWindow` (or
"Back to Devices...") tears down its `NetworkClient`/hotkeys and reveals
the browser again rather than quitting; closing the browser force-closes
any open `MainWindow` first (`force_close()` vs. the normal `_on_close()`
path — the former skips notifying a browser that's already tearing down).

**Device identity favors the MAC-derived serial over (ip, port).**
`ConfigManager.upsert_device()` matches an existing saved entry by serial
first, falling back to `(ip, port)`, so a device rediscovered after a DHCP
IP change updates in place instead of creating a duplicate. This same
method is the merge point for three different call sites: discovery
results, the Add/Edit device dialog, and `MainWindow._sync_device_identity()`
learning the device's `NAME`/`SERIAL`/`VERSION` one at a time after
connecting to a manually-added entry — discovery is the *only* other
source for serial/firmware, so without this path a manually-added device
(reached by IP because discovery couldn't find it) would show blank S/N
and firmware in the browser forever. `ConfigManager`'s antenna-band map
(`antenna_bands`, used by `BandSwitchController`) deliberately does **not**
follow this pattern — it's keyed by `"{ip}:{port}"` only, with no
serial-first fallback, so a mapping goes stale if a device's IP changes via
DHCP before it's rediscovered. This was a conscious simplification (see
README's **OmniRig integration** section) rather than an oversight; don't
"fix" it to match `upsert_device` without weighing the added complexity.

**Firmware versioning: bump `FIRMWARE_VERSION` with every
protocol-visible firmware change.** "Protocol-visible" means: a new
command, a changed reply format, a changed validation/error message, a
changed default, anything a client could observe. It's reported over both
the TCP protocol (`VERSION`) and UDP discovery, and shown in the client's
device browser — it is the only way to tell, from the client side, which
firmware build a given device is actually running, so a change that isn't
followed by a version bump defeats that. It's independent of
`EEPROM_MAGIC_BYTE` (which only tracks the on-flash config layout) — bump
each for its own reason; a change can need either, both, or neither. Use
semver: bump the minor version for additive/backward-compatible protocol
changes (a new command clients can ignore if they don't know it), the
major version for anything that breaks an existing client's assumptions
(a changed reply format, a removed command, a changed default a client
was relying on). When bumping it, also update `tools/mock_switch_server.py`'s
`--firmware` default to match, so the mock server's version reflects the
same firmware generation it's standing in for.

**No optimistic UI updates.** Clicking an antenna button, editing a label,
or flipping an active flag never changes what's rendered immediately — the
UI only updates once the device echoes the change back over the
connection (`STATE`/`LABELS`/`ACTIVE`/`NAME`). This is applied
consistently across `ui/main_window.py` and is worth preserving in any new
device-config feature.

**`hotkeys.py` monkeypatches `pynput` at import time — don't remove this
as dead-looking code.** `_install_keycode_context_workaround()` runs
unconditionally when the module loads, patching `pynput.keyboard._darwin
.keycode_context` to return a value cached from the main thread instead of
recomputing it from pynput's own background listener thread. This works
around a confirmed macOS crash (`SIGTRAP`/`dispatch_assert_queue_fail` from
Carbon Text-Input-Source calls made off the main thread — see README's
Global Hotkeys section) that is unrelated to, and not fixed by, the
Accessibility-permission gating (`_safe_to_construct_listener()`) in the
same file. Both protections are necessary; neither alone is sufficient.
