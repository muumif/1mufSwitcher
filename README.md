# Remote Antenna Switch Controller

Remote control for an AT-16-2 6-way coax antenna switch. A Raspberry Pi Pico
with a W5500 Ethernet module switches the AT-16's +12V antenna-select lines
through an 8-channel opto-isolated relay board, and exposes a small TCP
protocol so any number of desktop clients can select an antenna and stay in
sync with each other.

```
[Python client] <--TCP:5000--> [Pico + W5500] --relays--> [AT-16-2] --coax--> [antennas]
```

## 1. Wiring

### 1.1 Pico ↔ W5500 module

| W5500 pin | Pico pin       | Notes                                             |
|-----------|----------------|----------------------------------------------------|
| SCLK      | GP18 (pin 24)  |                                                    |
| MISO      | GP16 (pin 21)  |                                                    |
| MOSI      | GP19 (pin 25)  |                                                    |
| SCS (CS)  | GP17 (pin 22)  | Chip select                                        |
| RST       | GP20 (pin 26)  | Used by firmware to hard-reset the W5500 on boot/link loss |
| INT       | GP21 (pin 27) or unconnected | Optional, unused by this firmware      |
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
   multi-client support, which older 1.x releases don't have.

## 3. Flashing

1. Open `firmware/antenna_switch.ino` in the Arduino IDE (or via
   `arduino-cli`, see below).
2. Before flashing, edit the config block at the top of the file for your
   network: `LOCAL_IP`, `GATEWAY_IP`, `SUBNET_MASK`, and `MAC_ADDR` if you
   need a specific MAC. The values shipped in this repo (`10.0.10.32`,
   gateway `10.0.10.1`, mask `255.255.255.0`) are set for the author's LAN —
   change them to match yours.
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
   (client connects/disconnects, state changes, link events). Set
   `#define DEBUG_SERIAL 0` at the top of the sketch to disable it.

## 4. Running the client

Requires Python 3.10+.

```
pip install customtkinter
python3 client/antenna_switch_client.py
```

On first run it creates a config file with default values at:

- Windows: `%APPDATA%\AntennaSwitch\config.json`
- macOS: `~/Library/Application Support/AntennaSwitch/config.json`
- Linux: `~/.config/AntennaSwitch/config.json` (or `$XDG_CONFIG_HOME` if set)

Use the **Menu** in the top-left of the window (the app's native menu bar)
for:

- **Settings...** — the switch's IP and port (default port `5000`).
- **Edit Labels...** — rename antenna buttons (e.g. "Antenna 3" → "40m
  dipole") — labels persist locally across restarts.
- **Always on Top** — keeps the window above other windows.

There is no "All Off" control: the AT-16-2 always has exactly one antenna
selected, matching the firmware (see below).

## 5. Protocol reference

Plain-text, line-based, one command per line terminated by `\n`. Commands
are case-insensitive; `\r` is tolerated and stripped. There is no "all off"
state — exactly one antenna is always selected. On every boot/reset, the
firmware automatically selects antenna 1 (`DEFAULT_BOOT_ANTENNA` in the
config block).

| Direction | Command | Description |
|---|---|---|
| Client → Server | `SET n` (n = 1–6) | Select antenna `n`, break-before-make |
| Client → Server | `GET` | Request current state |
| Client → Server | `PING` | Keepalive probe |
| Server → Client | `STATE n` (n = 1–6) | Current selection: sent to a client immediately on connect, sent to the *requesting* client in reply to `GET`, and broadcast to **all** connected clients after any successful `SET` |
| Server → Client | `PONG` | Reply to `PING`, sent to the requesting client only |
| Server → Client | `ERR <message>` | Invalid command or argument (including `SET 0` or out-of-range values), sent to the requesting client only |

Notes:

- Re-sending `SET n` for the antenna that's already active is a no-op (no
  relay is touched) but still triggers a `STATE n` broadcast, so all clients
  get a fresh confirmation.
- Switching between two different antennas always de-energizes the old relay,
  waits the configured break-before-make delay (default 50ms), then energizes
  the new one — the two relays are never on at the same time.
- Up to 7 clients can be connected simultaneously (the W5500 has 8 hardware
  sockets total; one is reserved for the listening server).

### Example session (via `nc`)

```
$ nc 10.0.10.32 5000
STATE 1
set 3
STATE 3
get
STATE 3
ping
PONG
set 0
ERR SET requires arg 1-6
set 9
ERR SET requires arg 1-6
```
