# Remote Antenna Switch Controller

Remote control for an AT-16-2 6-way coax antenna switch. A Raspberry Pi Pico
with a W5500 Ethernet module switches the AT-16's +12V antenna-select lines
through an 8-channel opto-isolated relay board, and exposes a small
line-based protocol — over TCP, and over the Pico's USB serial port — so any
number of desktop clients can select an antenna and stay in sync with each
other.

```
[Python client] <--TCP:5000--> [Pico + W5500] --relays--> [AT-16-2] --coax--> [antennas]
       ^                             |
       '----- UDP:5001 discovery ----'      (same subnet only)
[Python client] <---USB serial---> [same Pico, same protocol]
```

## 1. Wiring

### 1.1 Pico ↔ W5500 module

| W5500 pin | Pico pin       | Notes                                             |
|-----------|----------------|----------------------------------------------------|
| SCLK      | GP18 (pin 24)  |                                                    |
| MISO      | GP16 (pin 21)  |                                                    |
| MOSI      | GP19 (pin 25)  |                                                    |
| SCS (CS)  | GP17 (pin 22)  | Chip select                                        |
| RST       | GP21 (pin 27)  | Used by firmware to hard-reset the W5500 on boot/link loss |
| INT       | GP20 (pin 26) or unconnected | Optional, unused by this firmware      |
| 3.3V      | 3V3 OUT (pin 36) | Use this **or** 5V, not both                     |
| 5V        | VBUS (pin 40)  | Only if the module has its own onboard 3.3V regulator |
| GND       | GND (pin 38)   | Either GND pin — they're internally joined         |
| GND       | GND (any)      | Second ground, optional                            |

### 1.2 Pico ↔ relay board

| Relay board pin        | Pico pin        | Notes                                          |
|-------------------------|-----------------|-------------------------------------------------|
| VCC                     | 3V3 OUT (pin 36) | Powers the optocoupler LEDs                     |
| GND                     | Any Pico GND    |                                                   |
| IN1 – IN6               | GP2 – GP7       | Active-LOW: GPIO low energizes the relay         |
| JD-VCC                  | VBUS (pin 40)   | 5V for the relay coils — **remove the JD-VCC jumper first** |
| GND (next to JD-VCC)    | Any Pico GND    | If your board exposes a separate ground for the coil side once the jumper is removed, tie it to Pico GND as well — check your board's silkscreen/schematic |

**JD-VCC jumper note:** most 8-channel opto-isolated relay boards ship with a
jumper bridging JD-VCC to VCC, which defeats the optical isolation between
the logic side and the relay-coil side. Remove that jumper and power JD-VCC
separately from Pico VBUS (5V) as shown above, so the coil-drive side is
properly isolated from the Pico's logic supply.

**Recommended hardware safeguard:** add a 10kΩ pull-up resistor from each
relay IN pin to 3.3V. The firmware drives all relay pins HIGH (off) as the
very first statements in `setup()`, but there is a brief window between
power-on and `setup()` running where the Pico's GPIOs are floating; a
pull-up ensures the relay board sees "off" even during that window.

### 1.3 Relay contacts ↔ AT-16-2 control lines

| Relay channel | Contacts used | AT-16-2 line   |
|----------------|----------------|-----------------|
| 1              | NO + COM       | Antenna 1 select |
| 2              | NO + COM       | Antenna 2 select |
| 3              | NO + COM       | Antenna 3 select |
| 4              | NO + COM       | Antenna 4 select |
| 5              | NO + COM       | Antenna 5 select |
| 6              | NO + COM       | Antenna 6 select |

Wire each relay's **NO** (normally open) and **COM** contacts in series with
an external +12V supply and the corresponding AT-16-2 control line, so that
energizing the relay closes the contact and applies +12V to that line.
Channels 7 and 8 on the relay board are unused.

The +12V supply is external — it is **not** sourced from the Pico. Its
negative/return must share a common ground with the Pico and the AT-16-2
chassis; the relay contacts isolate the switching action, but the +12V
circuit itself still needs a common ground reference to work correctly.

## 2. Arduino IDE setup

1. **Board package**: File → Preferences → "Additional Boards Manager URLs",
   add:
   ```
   https://github.com/earlephilhower/arduino-pico/releases/download/global/package_rp2040_index.json
   ```
   Then Tools → Board → Boards Manager, search "Raspberry Pi Pico/RP2040",
   install the package by **Earle Philhower**.
2. **Board selection**: Tools → Board → Raspberry Pi RP2040 Boards →
   "Raspberry Pi Pico".
3. **Library**: Tools → Manage Libraries, install **"Ethernet"** (the
   standard Arduino Ethernet library) — **version 2.0.0 or later is
   required**, since this firmware uses `EthernetServer::accept()` for
   multi-client support, which older 1.x releases don't have. `EEPROM.h`
   (used to persist antenna labels in flash) ships with the RP2040 board
   package itself, so no separate install is needed for it.

## 3. Flashing

1. Open `firmware/antenna_switch.ino` in the Arduino IDE (or via
   `arduino-cli`, see below).
2. Before flashing, edit the config block at the top of the file for your
   network: `LOCAL_IP`, `GATEWAY_IP`, `SUBNET_MASK`, and `MAC_ADDR` if you
   need a specific MAC. The values shipped in this repo (`10.0.10.32`,
   gateway `10.0.10.1`, mask `255.255.255.0`) are set for the author's LAN —
   change them to match yours. `DEFAULT_ADMIN_PASSWORD` (default `"admin"`)
   is only used the first time the device boots with a blank EEPROM; change
   it from the client (**Change Admin Password...**, see below) once the
   device is on the network rather than relying on this default.
   **Bump `FIRMWARE_VERSION`** whenever you change anything protocol-visible
   — a new command, a changed reply format, a changed validation rule — so
   `python3 tools/mock_switch_server.py --firmware <version>` and the
   version shown in the client's device browser (via `VERSION`/discovery)
   actually reflect what's running on the device. See CLAUDE.md.
3. Connect the Pico via USB. If it doesn't enumerate as a serial port, hold
   BOOTSEL while plugging it in (or while pressing the reset button) to
   force it into USB mass-storage bootloader mode.
4. Upload:
   - **Arduino IDE**: select the correct Serial port under Tools → Port,
     then Sketch → Upload.
   - **arduino-cli**:
     ```
     arduino-cli compile --fqbn rp2040:rp2040:rpipico firmware/antenna_switch.ino
     arduino-cli upload -p <port> --fqbn rp2040:rp2040:rpipico firmware/antenna_switch.ino
     ```
5. Open a serial monitor at **115200 baud** to see boot/debug output
   (client connects/disconnects, state changes, link events) — every debug
   line is prefixed `"# "`, since this same port also carries the command
   protocol (see **USB serial protocol** in §5); set `#define DEBUG_SERIAL 0`
   at the top of the sketch to disable debug output entirely. Only one
   process can hold the port at a time, so a serial monitor left open here
   will prevent the antenna switch client from connecting to this device
   over USB (its TCP/network connection is unaffected).

## 4. Running the client

Requires Python 3.10+.

```
pip install customtkinter pynput pyserial
python3 client/antenna_switch_client.py
```

Optional, Windows only: `pip install pywin32` enables [OmniRig](http://dxatlas.com/omnirig/)
rig-control integration (see **OmniRig integration** below). Without it the
app runs exactly as before — the OmniRig settings tab just shows itself as
unavailable.

On first run it creates a config file with default values at:

- Windows: `%APPDATA%\AntennaSwitch\config.json`
- macOS: `~/Library/Application Support/AntennaSwitch/config.json`
- Linux: `~/.config/AntennaSwitch/config.json` (or `$XDG_CONFIG_HOME` if set)

The client's source lives in `client/antenna_switch/` (config, network,
discovery, hotkeys, the OmniRig poller and band-plan/auto-switch logic, and
`ui/` for the windows/dialogs); `client/antenna_switch_client.py` is a thin
launcher — run that file directly.

### Packaged builds

Standalone executables (no Python install needed) are built on demand via
GitHub Actions rather than committed to the repo:

1. In the GitHub repo, open the **Actions** tab → **Build client** →
   **Run workflow**, and enter a version (e.g. `0.1.0`).
2. Once it finishes, a GitHub **Release** tagged `v0.1.0` appears with
   `1mufSwitcher-windows-x64-setup.exe` (Windows installer) and
   `1mufSwitcher-macos-arm64.zip` (macOS, Apple Silicon only — Intel Macs
   aren't built) attached.
3. Distribute those files manually; there's no auto-update, so users
   re-download a new release themselves when one is needed.

**Windows installer.** A per-user installer (no admin prompt) that installs
to `%LOCALAPPDATA%\Programs\1mufSwitcher`, adds a Start menu entry, and
offers two optional checkboxes (both off by default): start on Windows
sign-in, and a desktop shortcut. Running a newer setup over an existing
install upgrades it in place (closing the running app first); settings in
`%APPDATA%\AntennaSwitch` (saved devices, hotkeys, band assignments,
OmniRig settings) are kept across upgrades and uninstalls. It replaces the
older single `1mufSwitcher.exe` download: that onefile exe re-extracted its
whole bundle to `%TEMP%` on every launch, which was most of its startup
time; the installer does that extraction once. If you used the old exe,
just delete it and run the installer — settings carry over.

The build itself is `packaging/antenna_switch.spec` (a PyInstaller spec,
onedir on both platforms) plus, on Windows, `installer/1mufSwitcher.iss`
(an [Inno Setup 6](https://jrsoftware.org/isinfo.php) script), both driven
by `.github/workflows/build.yml`. To build locally instead:
`pip install -r client/requirements.txt pyinstaller && pyinstaller
packaging/antenna_switch.spec` — output lands in `dist/` (`dist/1mufSwitcher/`
on Windows, `dist/1mufSwitcher.app` on macOS). On Windows, then build the
installer with Inno Setup 6 installed:
```
"%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" /DAppVersion=0.1.0 installer\1mufSwitcher.iss
```
which writes `dist\1mufSwitcher-Setup-0.1.0.exe`. PyInstaller doesn't
cross-compile, so a given machine can only build for its own OS.

### Device browser

The app opens on a device list, not directly on a control screen, since a
LAN can have more than one switch on it:

- On open (and whenever you click **Refresh**), it broadcasts a discovery
  request on the local subnet *and* probes any USB-connected switch, and
  lists whatever answers — name, IP or serial port, serial number, and
  firmware version — tagged **Local**. Found devices are saved
  automatically, so they're still listed (without the **Local** tag) even
  before the next scan finds them again.
- The same **Refresh** (and the initial scan on open) also checks every
  saved network device directly — a raw TCP connect attempt to its IP and
  port — since broadcast alone can't confirm reachability for a device
  outside the local subnet. A saved USB switch counts as reachable only if
  this scan's serial probe found it. Anything that fails its check is
  tagged **Offline** and greyed out; **Connect >** and double-click are
  both disabled for it until a later Refresh finds it again.
- **+** adds a device manually, either by IP (**Network**) or by picking a
  USB serial port from a dropdown (**USB Serial**) — the IP path is needed
  for anything discovery can't reach: a different VLAN, or a switch
  reachable only over a VPN like Tailscale (see **Device discovery** below
  for why); the serial path is a fallback for when a connected switch isn't
  auto-detected (see **USB serial protocol** in §5). **Edit** and
  **Delete** manage the selected entry; these only change this client's
  local list, never the device itself.
- **Connect >** opens the control screen for the selected device (or just
  double-click the device's row). Closing that window (or **Menu → Back to
  Devices...**) returns here rather than quitting the app.

Once connected, use the **Menu** in the top-left of the control window for:

- **Settings...** — opens a single tabbed window covering everything below
  that used to be two separate dialogs, plus the new OmniRig integration:
  - **Antenna** tab — rename antenna buttons (e.g. "Antenna 3" → "40m
    dipole") and mark antennas **active**/**inactive**. Both live **on the
    device**, not in this client — saving here sends the changes to the
    switch, which persists them in flash and broadcasts them to every other
    connected client. A brand-new client that has never seen this switch
    before still gets the real names and active ports as soon as it
    connects. **Requires an admin login** (see below) — the tab shows a
    login prompt in place of the form until you're authenticated.
  - **Device** tab — rename the device itself. This is different from
    renaming a saved entry from **+ → Edit** in the device browser, which
    only relabels it in this client's own local list; this tab actually
    sends the new name to the device, which persists it in flash and
    broadcasts it to every other connected client, so a client that's
    never connected before still sees the real name. **Requires an admin
    login**, same as Antenna.
  - **Bands** tab — tick one or more bands (160m–70cm) for each antenna
    slot and give it a **Priority**, used by OmniRig auto-switching (see **OmniRig
    integration** below) to pick the right antenna for the rig's current
    frequency, and to break ties when more than one antenna covers the
    same band. Local to this client machine, like Hotkeys; no admin login
    needed.
  - **Hotkeys** tab — assign a global keyboard shortcut per antenna (click
    **Record**, then press the key combination; **Esc** cancels; **Clear**
    unassigns). Hotkeys are local to this client machine — they aren't sent
    to the device and aren't shared with other clients — and work even when
    the app's window isn't focused (see the **Global hotkeys** section
    below for how and its platform caveats). A combination must include at
    least one modifier (Ctrl/Alt/Shift/Cmd); assigning one already used by
    another antenna clears it from that antenna.
  - **OmniRig** tab — enable/disable rig-control integration and configure
    it (which rig, band-change debounce, PTT lockout). See **OmniRig
    integration** below.
- **Admin Login...** — authenticate against the device's admin password.
  Required before the Antenna tab or the admin password itself can be
  changed. The device forgets this per TCP connection, so you'll need to log
  in again after every reconnect.
- **Change Admin Password...** — set a new admin password on the device
  (requires being logged in already). **Change this from the shipped
  default (`admin`) as soon as the device is on the network** — see the
  security note below.
- **Back to Devices...** — disconnects and returns to the device browser.
- **Always on Top** — keeps the window above other windows.

An antenna marked **inactive** (nothing physically connected to that port)
has its button removed from the UI entirely, not just disabled, and the
device itself refuses `SET` to it — so no client, admin or not, can
accidentally key into an open/unterminated port. Use Antenna Settings to
mark a port inactive as soon as you disconnect an antenna from it, and
active again once something is plugged back in.

There is no "All Off" control: the AT-16-2 always has exactly one antenna
selected, matching the firmware (see below). If every antenna is marked
inactive, the firmware still boots onto the configured default (there is no
"nothing selected" state at the hardware level) — mark at least one antenna
active for normal use.

### Security note on the admin password

The admin password gates accidental changes (a co-operator renaming a port
or flipping active/inactive by mistake) — it is **not** protection against a
hostile actor. It's sent in plaintext over TCP with no encryption, matching
the rest of this protocol, which is designed for a private LAN. Don't expose
port `5000` to an untrusted network.

### Device discovery

Discovery is a bespoke UDP broadcast/response protocol (see the protocol
reference below), the same style as the rest of this project's plaintext
TCP protocol — not mDNS/Bonjour/Avahi. The client broadcasts a small
request on the local subnet; every switch that hears it replies directly
with its name, serial, firmware version, and TCP port.

**This only finds devices on the same subnet/broadcast domain as the
client.** Broadcast traffic does not cross a router between VLANs, and a
VPN mesh like Tailscale does not forward broadcast or multicast between
peers at all — even through a subnet router advertising the device's LAN.
This is a networking fact that applies to *any* broadcast- or
multicast-based discovery (mDNS/Avahi/Bonjour included), not something a
different protocol choice would fix. A switch reachable only through a
routed VLAN or a Tailscale subnet route still works completely normally
once you **add it manually by IP** (the **+** button) — ordinary unicast
TCP doesn't have this limitation, only broadcast-based discovery does.

**USB serial auto-detection** works differently, and separately from the
above: the client enumerates the system's serial ports, filters to ones
matching the Pico's USB VID/PID, and confirms each match by opening it and
reading the same connect banner a TCP client gets — no broadcast involved,
so it isn't affected by any of the VLAN/VPN limitations above. If a switch
doesn't show up automatically (e.g. it reports a different VID/PID than
expected — run `python3 -m serial.tools.list_ports -v` with it plugged in
to check), add it manually via **+ → USB Serial**, which lists every
detected port rather than only VID/PID matches.

Once connected over USB serial, **Menu → Serial Log...** opens a small
window streaming the firmware's `DEBUG_SERIAL` output live (see **USB
serial protocol** in §5) — not shown for a network connection, since that
output only ever goes to the USB port.

### Global hotkeys

Hotkeys are implemented with [pynput](https://pynput.readthedocs.io/), which
hooks the OS input layer directly, so a hotkey fires no matter which
application has focus — not a Tk key binding, which only sees keystrokes
while this app's window is focused. That reach comes with per-platform
setup:

- **macOS**: the process running the client (Terminal, iTerm, or the
  interpreter itself, depending on how you launch it) needs **Accessibility**
  or **Input Monitoring** permission — System Settings → Privacy & Security
  → Accessibility/Input Monitoring → enable it. This matters more than it
  sounds like it should: on macOS, constructing a pynput listener *without*
  this permission can hard-crash the whole process (`trace trap`/`SIGTRAP`
  in the terminal) rather than fail gracefully, because the crash happens
  inside the OS's event-tap machinery, below anything Python can catch —
  and granting the permission *while the client is still running* doesn't
  reliably make it safe to construct one either, so retrying in the same
  process can crash again even right after you grant it. Because of that,
  the client checks permission before ever constructing a listener, and
  once this process has seen itself as untrusted even once, it never
  attempts a real one again for the rest of that run: clicking **Record**
  without permission triggers macOS's own permission prompt and shows a
  "needs permission" message instead of starting anything; clicking it
  again after granting shows "permission granted — quit and relaunch"
  instead of retrying in place. **You must fully quit and relaunch the
  client for a freshly-granted permission to actually take effect** — this
  isn't optional the way it might look, it's what avoids the crash.
- **macOS also has a second, separate crash** (confirmed from an actual
  crash report, not theoretical) that has nothing to do with permission:
  pynput's listener queries the current keyboard layout via Carbon/Text
  Input Source `ctypes` calls from its own background thread, and on newer
  macOS versions those calls assert they're on the main dispatch queue and
  abort the whole process when they're not
  (`dispatch_assert_queue_fail`/`SIGTRAP`, from
  `TSMGetInputSourceProperty`). `client/antenna_switch/hotkeys.py` works
  around this at import time by computing that value once, on the main
  thread (the one place it's safe), and patching pynput to reuse it instead
  of ever recomputing it from a background thread — see the module
  docstring there for the mechanism. If a future `pynput` release changes
  its internal module layout, this workaround fails safe (leaves pynput's
  original behavior in place, so the crash could reappear) rather than
  raising an import error.
- **Windows**: works out of the box via a low-level keyboard hook.
- **Linux**: requires an X11 session (via `python-xlib`, a `pynput`
  dependency); it does not work under a pure Wayland session.

Hotkeys are stored in `config.json` (see below) and are local to this
client/machine — connecting from a different computer, or a different user
account, starts with no hotkeys assigned.

### OmniRig integration

Optional, **off by default**, Windows only. [OmniRig](http://dxatlas.com/omnirig/)
is a small rig-control broker most logging/contest software already talks
to; when enabled (Settings → OmniRig tab), this client polls it for the
rig's VFO frequency and PTT (transmit) state — entirely client-side, nothing
about it is sent to or known by the antenna switch itself.

- **Band-based auto-switching.** Tick the bands each antenna covers in the
  Settings → Bands tab (e.g. antenna 3 → 40m, antenna 4 → 20m + 15m + 10m
  for a tribander). When OmniRig reports a
  frequency in that band, this client sends the matching `SET`
  automatically, the same as if you'd clicked the button. If more than one
  antenna is assigned to the same band (e.g. two different 40m antennas),
  each antenna's **Priority** in the Bands tab breaks the tie — the
  highest priority wins; equal (including the default of all zero) falls
  back to the lowest-numbered antenna, so the choice is always the same
  from one run to the next.
- **Debounced band changes.** A band change only takes effect after the new
  band has held steady for the configured debounce window (default 2s,
  adjustable in the OmniRig tab). This is deliberate: VFO-tuning back and
  forth across a band edge (e.g. dithering around 7.000 MHz) would otherwise
  flip the antenna relay rapidly every time the reported band toggles.
  Dithering back to the original band before the debounce window elapses
  cancels the pending switch entirely rather than queuing it.
- **PTT lockout.** While OmniRig reports the rig as transmitting, this
  client refuses to switch antennas — manual button clicks, hotkeys, *and*
  the auto band-switch above — since break-before-make relay switching
  under RF load isn't safe. The control window shows a red **TX** indicator
  and disables the antenna buttons while this is active. A debounced band
  change that lands during TX is deferred and applied automatically the
  moment TX clears, rather than dropped. This can be turned off in the
  OmniRig tab (**Block antenna switching while transmitting**) if you'd
  rather it never hold a switch back.
- OmniRig supports controlling two independent rigs (**Rig 1**/**Rig 2** in
  its own UI); the OmniRig tab lets you pick which one this client polls.

Requires `pip install pywin32` (see **Running the client** above) and the
OmniRig application itself installed and configured with your rig. If
either is missing, the **Enable OmniRig integration** checkbox stays
disabled and the tab explains why — every other feature in this app is
unaffected.

## 5. Protocol reference

Plain-text, line-based, one command per line terminated by `\n`. Commands
are case-insensitive; `\r` is tolerated and stripped. There is no "all off"
state — exactly one antenna is always selected. On every boot/reset, the
firmware automatically selects antenna 1 (`DEFAULT_BOOT_ANTENNA` in the
config block).

The protocol itself is identical over both transports the firmware
supports — TCP (below) and USB serial (**USB serial protocol** below) —
only how a client connects differs. Every table/note in this section
applies to both unless stated otherwise.

Antenna labels, active flags, the device name, and the admin password all
live on the device, persisted in flash-backed EEPROM emulation, so any
client — including one that has never connected to this switch before —
learns the real names and which ports are safe to select as soon as it
connects.

Commands that change device config (`SETLABEL`, `SETACTIVE`,
`SETNAME`, `SETPASSWORD`) require the connection to have authenticated with
`AUTH` first; normal antenna switching (`SET`) does not. Authentication is
per-connection (per-TCP-connection, or for the one USB serial connection)
and is not remembered across reconnects; a serial client's `AUTH` has no
effect on any TCP client's auth state, or vice versa — they're tracked
completely separately.

| Direction | Command | Description |
|---|---|---|
| Client → Server | `SET n` (n = 1–6) | Select antenna `n`, break-before-make. Refused with `ERR antenna not active` if `n` is marked inactive |
| Client → Server | `GET` | Request current state |
| Client → Server | `LABELS` | Request current antenna labels and active flags |
| Client → Server | `NAME` | Request the device's own name |
| Client → Server | `SERIAL` | Request the device's own serial number |
| Client → Server | `VERSION` | Request the device's own firmware version |
| Client → Server | `AUTH <password>` | Authenticate this connection as admin (password: single token, no spaces) |
| Client → Server | `SETLABEL n <text>` (n = 1–6) | **Admin only.** Rename antenna `n` to `<text>` (rest of the line, spaces allowed); persisted on-device |
| Client → Server | `SETACTIVE n <0\|1>` (n = 1–6) | **Admin only.** Mark antenna `n` active (`1`) or inactive (`0`); persisted on-device |
| Client → Server | `SETNAME <text>` | **Admin only.** Rename the device itself (rest of the line, spaces allowed); persisted on-device |
| Client → Server | `SETPASSWORD <text>` | **Admin only.** Change the admin password (single token, no spaces); persisted on-device |
| Client → Server | `PING` | Keepalive probe |
| Server → Client | `STATE n` (n = 1–6) | Current selection: sent to a client immediately on connect, sent to the *requesting* client in reply to `GET`, and broadcast to **all** connected clients after any successful `SET` |
| Server → Client | `LABELS l1\|l2\|l3\|l4\|l5\|l6` | Current antenna labels, `\|`-separated: sent to a client immediately on connect, sent to the *requesting* client in reply to `LABELS`, and broadcast to **all** connected clients after any successful `SETLABEL` |
| Server → Client | `ACTIVE a1\|a2\|a3\|a4\|a5\|a6` | Current active flags (each `0` or `1`), `\|`-separated: sent to a client immediately on connect, sent to the *requesting* client in reply to `LABELS`, and broadcast to **all** connected clients after any successful `SETACTIVE` |
| Server → Client | `NAME <text>` | Current device name: sent to a client immediately on connect, sent to the *requesting* client in reply to `NAME`, and broadcast to **all** connected clients after any successful `SETNAME` |
| Server → Client | `SERIAL <text>` | Device serial number (same value the UDP discovery reply carries — see below): sent to a client immediately on connect, and to the *requesting* client in reply to `SERIAL`. It never changes at runtime (derived from the MAC at boot), so unlike `NAME` there's no `SETSERIAL` and no broadcast. This is the only way a client that reached the device by manually-added IP (not discovery) ever learns its serial |
| Server → Client | `VERSION <text>` | Firmware version (`FIRMWARE_VERSION` in the config block; same value UDP discovery carries): sent to a client immediately on connect, and to the *requesting* client in reply to `VERSION`. It's a compile-time constant, so like `SERIAL` there's no `SETVERSION` and no broadcast — this is the only way a manually-added client ever learns it |
| Server → Client | `AUTHOK` | `AUTH` succeeded; this connection is now authenticated |
| Server → Client | `AUTHERR <message>` | `AUTH` failed (wrong password) |
| Server → Client | `PWOK` | `SETPASSWORD` succeeded |
| Server → Client | `PONG` | Reply to `PING`, sent to the requesting client only |
| Server → Client | `ERR <message>` | Invalid command or argument (including `SET 0`, out-of-range values, `SET` to an inactive antenna, or an admin command sent without authenticating first), sent to the requesting client only |

Notes:

- Re-sending `SET n` for the antenna that's already active is a no-op (no
  relay is touched) but still triggers a `STATE n` broadcast, so all clients
  get a fresh confirmation.
- Switching between two different antennas always de-energizes the old relay,
  waits the configured break-before-make delay (default 50ms), then energizes
  the new one — the two relays are never on at the same time.
- A label or device name can't contain `|` (the wire delimiter); the
  firmware silently replaces it with `-`. Labels and the device name are
  capped at 24 characters and longer text is truncated.
- Passwords are capped at 32 characters and cannot contain spaces.
- If `DEFAULT_BOOT_ANTENNA` is inactive at boot, the firmware selects the
  first active antenna instead; if every antenna is inactive, it boots onto
  `DEFAULT_BOOT_ANTENNA` anyway (there is no "all off" state).
- Up to 6 TCP clients can be connected simultaneously (the W5500 has 8
  hardware sockets total: one reserved for the listening TCP server, one
  reserved for the UDP discovery responder below), plus one USB serial
  client at the same time — the two transports don't share this limit.

### USB serial protocol

The same line-based protocol above also runs over the Pico's USB (native
CDC) serial port, at 115200 baud — a value native USB CDC ignores entirely
(it always runs at full USB speed), required only because most serial APIs
need *some* baud rate passed in.

Opening the port (asserting DTR, which most serial libraries — including
Python's `pyserial`, which the client uses — do automatically on open) is
the serial equivalent of a TCP client connecting: the firmware immediately
sends the same connect banner (`STATE`/`LABELS`/`ACTIVE`/`NAME`/`SERIAL`/
`VERSION`) a new TCP client gets on accept, and resets that connection's
auth state. Closing the port is the equivalent of disconnecting. Only one
USB serial client can be connected at a time (there's exactly one Serial
peripheral); a second attempt to open the port fails at the OS/driver level
before ever reaching the firmware.

Firmware debug output (`DEBUG_SERIAL` in the config block, on by default)
shares this same port, so every debug line is prefixed `"# "` — a prefix no
protocol reply/broadcast ever starts with — so a client reading the port
can always tell debug text from a protocol line, regardless of whether
`DEBUG_SERIAL` is compiled in. The client shows these lines live in a
"Serial Log" window (see **Device discovery** above) rather than displaying
or misinterpreting them as protocol traffic.

### UDP discovery protocol

Separate from the TCP protocol above, and used only to find a device's IP —
see **Device discovery** above for what it can and can't reach.

| Direction | Message | Description |
|---|---|---|
| Client → Server | `ANTSWITCH_DISCOVER` | UDP broadcast to port `5001`. Any string other than this exact one is ignored (the responder doesn't answer arbitrary traffic on the port) |
| Server → Client | `ANTSWITCH name\|serial\|firmware\|tcp_port` | UDP reply, unicast straight back to the sender. `serial` is derived from the device's MAC address (e.g. `EF-10-32`) and is stable across reboots and IP changes, which is how the client recognizes a rediscovered device even after a DHCP renewal |

This exchange is connectionless and unauthenticated by design — the reply
carries nothing sensitive (the same information `GET`/`LABELS`/`NAME` would
give any client anyway).

### Example session (via `nc`)

```
$ nc 10.0.10.32 5000
STATE 1
LABELS Antenna 1|Antenna 2|Antenna 3|Antenna 4|Antenna 5|Antenna 6
ACTIVE 1|1|1|1|1|1
NAME Antenna Switch
SERIAL EF-10-32
VERSION 1.1.0
set 3
STATE 3
get
STATE 3
setlabel 3 40m dipole
ERR not authorized
auth admin
AUTHOK
setlabel 3 40m dipole
LABELS Antenna 1|Antenna 2|40m dipole|Antenna 4|Antenna 5|Antenna 6
setactive 5 0
ACTIVE 1|1|1|1|0|1
set 5
ERR antenna not active
ping
PONG
set 0
ERR SET requires arg 1-6
set 9
ERR SET requires arg 1-6
```

## 6. Testing without hardware

`tools/mock_switch_server.py` re-implements the TCP protocol and UDP
discovery responder above closely enough to exercise the full client
against it — connecting/reconnecting, antenna selection and the
active-flag enforcement, labels, device name/serial, admin login/password,
and discovery — without a Pico on the bench. Stdlib-only (no `customtkinter`/
`pynput` needed), state is in-memory and resets on restart.

**It does not mock the USB serial transport** — there's no virtual/pty
serial port stood up, so `SerialClient` and serial auto-detection can only
be exercised against real hardware.

```
python3 tools/mock_switch_server.py
```

Then point the client's device browser at it: **+ → Add Device**, IP
`127.0.0.1`, port `5000`. Useful flags:

```
python3 tools/mock_switch_server.py --port 5050 --password letmein -v
```

- `-v` / `--verbose` logs every command/reply/discovery exchange to stderr.
- `--no-discovery` disables the UDP responder, to test the client's
  manual-add path in isolation.
- `--max-clients` (default `6`) matches the real device's socket budget —
  a 7th simultaneous connection is refused immediately, same as hardware.
- `--name`, `--password`, `--serial`, `--firmware` set the initial values
  the mock device reports.

Run `python3 tools/mock_switch_server.py --help` for the full list.
