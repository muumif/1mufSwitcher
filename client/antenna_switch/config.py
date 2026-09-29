"""Persistence for config.json: saved devices, last-selected device,
global hotkeys, OmniRig settings, and per-device antenna->band mappings.
See README.md for the file's location on each platform.
"""

from __future__ import annotations

import json
import os
import platform
from typing import Optional

APP_NAME = "AntennaSwitch"

DEFAULT_CONFIG = {
    # Saved/discovered devices. Each entry: {"transport", "ip", "port",
    # "port_path", "name", "serial", "firmware"}. "transport" is "tcp" or
    # "serial" ("tcp" for every entry saved before serial support existed).
    # "serial" (derived from the device's MAC) is how a rediscovered tcp
    # device is recognized even if DHCP gave it a new IP, and is the *only*
    # identity a serial device has -- "port_path" is just the last-known OS
    # path, informational, since serial re-resolves the current path fresh
    # every scan (unlike an IP, a COM/tty path isn't a stable identity).
    "devices": [],
    # Preselected in the device browser on startup, purely a convenience.
    # {"transport", "ip", "port", "serial"} -- fields irrelevant to the
    # stored transport are blank.
    "last_device": {"transport": "tcp", "ip": "", "port": 5000, "serial": ""},
    # Global hotkeys are a local, per-machine preference (unlike labels and
    # active flags, which live on the device), so they're stored here.
    "hotkeys": {
        "1": "",
        "2": "",
        "3": "",
        "4": "",
        "5": "",
        "6": "",
    },
    # OmniRig rig-control integration. Off by default; see omnirig.py.
    "omnirig": {
        "enabled": False,
        "rig_number": 1,
        "poll_interval_ms": 250,
        "band_debounce_s": 2.0,
        "ptt_lockout": True,
    },
    # Per-device antenna->band assignments for OmniRig auto-switching, e.g.
    # {"192.168.1.50:5000": {"1": {"bands": ["40m", "20m"], "priority": 0}, ...}}.
    # An antenna may cover any number of bands. "priority" breaks ties when
    # more than one antenna is assigned to the same band (higher wins; see band_switch.BandSwitchController). Local-
    # only, like hotkeys, and keyed by "ip:port" rather than device serial
    # -- simpler than replicating upsert_device's serial-first matching, at
    # the cost of a mapping going stale if a device's IP changes before
    # it's rediscovered.
    "antenna_bands": {},
}


def _normalize_device(raw: dict) -> Optional[dict]:
    """Validates/coerces a device dict loaded from disk. Returns None if it
    isn't usable (e.g. hand-edited config.json missing required fields)."""
    if not isinstance(raw, dict):
        return None
    transport = raw.get("transport") if raw.get("transport") in ("tcp", "serial") else "tcp"

    if transport == "serial":
        serial_no = str(raw.get("serial", ""))
        if not serial_no:
            # A serial device with no known serial number has no identity
            # at all -- there's nothing to reconnect it by, so it isn't
            # usable as a saved entry.
            return None
        return {
            "transport": "serial",
            "ip": "",
            "port": 0,
            "port_path": str(raw.get("port_path", "")),
            "name": str(raw.get("name", "")),
            "serial": serial_no,
            "firmware": str(raw.get("firmware", "")),
        }

    if "ip" not in raw:
        return None
    try:
        port = int(raw.get("port", 5000))
    except (TypeError, ValueError):
        return None
    return {
        "transport": "tcp",
        "ip": str(raw["ip"]),
        "port": port,
        "port_path": "",
        "name": str(raw.get("name", "")),
        "serial": str(raw.get("serial", "")),
        "firmware": str(raw.get("firmware", "")),
    }


class ConfigManager:
    """Loads/saves config.json in the platform-appropriate user config dir."""

    def __init__(self) -> None:
        self._dir = self._config_dir()
        self._path = os.path.join(self._dir, "config.json")
        self._config = self._load()

    @staticmethod
    def _config_dir() -> str:
        system = platform.system()
        if system == "Windows":
            base = os.environ.get("APPDATA", os.path.expanduser("~"))
            return os.path.join(base, APP_NAME)
        if system == "Darwin":
            return os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
        base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        return os.path.join(base, APP_NAME)

    def _load(self) -> dict:
        os.makedirs(self._dir, exist_ok=True)

        if not os.path.exists(self._path):
            config = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
            self._write(config)
            return config

        try:
            with open(self._path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except (OSError, json.JSONDecodeError):
            try:
                os.replace(self._path, self._path + ".bak")
            except OSError:
                pass
            config = json.loads(json.dumps(DEFAULT_CONFIG))
            self._write(config)
            return config

        # Merge over defaults so a config from an older version (missing
        # keys) doesn't crash the app.
        config = json.loads(json.dumps(DEFAULT_CONFIG))
        if isinstance(loaded, dict):
            loaded_devices = loaded.get("devices")
            if isinstance(loaded_devices, list):
                config["devices"] = [
                    d for d in (_normalize_device(raw) for raw in loaded_devices) if d
                ]
            elif "ip" in loaded and "port" in loaded:
                # Migrates a pre-device-list config (a single configured
                # device) into the new devices list, so upgrading doesn't
                # lose the user's existing connection.
                migrated = _normalize_device(loaded)
                if migrated:
                    config["devices"] = [migrated]
                    config["last_device"] = {
                        "transport": "tcp",
                        "ip": migrated["ip"],
                        "port": migrated["port"],
                        "serial": "",
                    }

            loaded_last = loaded.get("last_device")
            if isinstance(loaded_last, dict):
                transport = (
                    loaded_last.get("transport") if loaded_last.get("transport") in ("tcp", "serial") else "tcp"
                )
                if transport == "serial" and loaded_last.get("serial"):
                    config["last_device"] = {
                        "transport": "serial",
                        "ip": "",
                        "port": 0,
                        "serial": str(loaded_last["serial"]),
                    }
                elif transport == "tcp" and loaded_last.get("ip"):
                    try:
                        config["last_device"] = {
                            "transport": "tcp",
                            "ip": str(loaded_last["ip"]),
                            "port": int(loaded_last.get("port", 5000)),
                            "serial": "",
                        }
                    except (TypeError, ValueError):
                        pass

            loaded_hotkeys = loaded.get("hotkeys")
            if isinstance(loaded_hotkeys, dict):
                for key in config["hotkeys"]:
                    value = loaded_hotkeys.get(key)
                    if isinstance(value, str):
                        config["hotkeys"][key] = value

            loaded_omnirig = loaded.get("omnirig")
            if isinstance(loaded_omnirig, dict):
                for key, default in config["omnirig"].items():
                    value = loaded_omnirig.get(key)
                    if isinstance(default, bool):
                        if isinstance(value, bool):
                            config["omnirig"][key] = value
                    elif isinstance(default, (int, float)):
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            config["omnirig"][key] = value

            loaded_bands = loaded.get("antenna_bands")
            if isinstance(loaded_bands, dict):
                for device_key, mapping in loaded_bands.items():
                    if not isinstance(device_key, str) or not isinstance(mapping, dict):
                        continue
                    clean = {}
                    for n in range(1, 7):
                        entry = mapping.get(str(n))
                        if not isinstance(entry, dict):
                            continue
                        bands = entry.get("bands")
                        if bands is None:
                            # Pre-multi-band configs stored a single
                            # "band" string per antenna.
                            legacy = entry.get("band", "")
                            bands = [legacy] if legacy else []
                        if not isinstance(bands, list):
                            bands = []
                        bands = [b for b in bands if isinstance(b, str) and b]
                        priority = entry.get("priority", 0)
                        if not isinstance(priority, int) or isinstance(priority, bool):
                            priority = 0
                        clean[str(n)] = {"bands": bands, "priority": priority}
                    if clean:
                        config["antenna_bands"][device_key] = clean
        return config

    def _write(self, config: dict) -> None:
        tmp_path = self._path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
        os.replace(tmp_path, self._path)

    def save(self) -> None:
        self._write(self._config)

    # --- Devices --------------------------------------------------------------

    def get_devices(self) -> list[dict]:
        return [dict(d) for d in self._config["devices"]]

    def upsert_device(
        self, ip: str, port: int, name: str = "", serial: str = "", firmware: str = ""
    ) -> None:
        """Adds a network (tcp) device, or updates an existing tcp entry
        matched by serial (so a rediscovered device is recognized even
        after a DHCP IP change) or by (ip, port). Blank fields never
        overwrite previously known ones. Only ever matches "tcp" entries --
        a serial entry with a coincidentally-equal serial (the same
        physical device reached both ways) is left alone; see
        upsert_serial_device for its counterpart.
        """
        devices = self._config["devices"]
        for d in devices:
            if d.get("transport", "tcp") == "serial":
                continue
            matches_serial = bool(serial) and d.get("serial") == serial
            matches_ip_port = d["ip"] == ip and int(d["port"]) == port
            if matches_serial or matches_ip_port:
                d["ip"] = ip
                d["port"] = int(port)
                if name:
                    d["name"] = name
                if serial:
                    d["serial"] = serial
                if firmware:
                    d["firmware"] = firmware
                self.save()
                return
        devices.append(
            {
                "transport": "tcp",
                "ip": ip,
                "port": int(port),
                "port_path": "",
                "name": name,
                "serial": serial,
                "firmware": firmware,
            }
        )
        self.save()

    def remove_device(self, ip: str, port: int) -> None:
        self._config["devices"] = [
            d
            for d in self._config["devices"]
            if not (d.get("transport", "tcp") == "tcp" and d["ip"] == ip and int(d["port"]) == port)
        ]
        self.save()

    def upsert_serial_device(
        self, serial: str, port_path: str, name: str = "", firmware: str = ""
    ) -> None:
        """Adds a USB serial device, or updates an existing serial entry
        matched by serial number (its only identity -- port_path is
        re-resolved fresh every scan, not stable). Blank fields never
        overwrite previously known ones. `serial` must be non-empty: a
        serial device that hasn't answered a handshake yet has no identity
        to save it under.
        """
        if not serial:
            return
        devices = self._config["devices"]
        for d in devices:
            if d.get("transport", "tcp") != "serial":
                continue
            if d.get("serial") == serial:
                d["port_path"] = port_path
                if name:
                    d["name"] = name
                if firmware:
                    d["firmware"] = firmware
                self.save()
                return
        devices.append(
            {
                "transport": "serial",
                "ip": "",
                "port": 0,
                "port_path": port_path,
                "name": name,
                "serial": serial,
                "firmware": firmware,
            }
        )
        self.save()

    def remove_serial_device(self, serial: str) -> None:
        self._config["devices"] = [
            d
            for d in self._config["devices"]
            if not (d.get("transport", "tcp") == "serial" and d.get("serial") == serial)
        ]
        self.save()

    def get_last_device(self) -> Optional[dict]:
        """Returns {"transport", "ip", "port", "serial"} for the device to
        preselect on startup, or None if there isn't one."""
        last = self._config.get("last_device") or {}
        transport = last.get("transport") if last.get("transport") in ("tcp", "serial") else "tcp"
        if transport == "serial":
            if not last.get("serial"):
                return None
            return {"transport": "serial", "ip": "", "port": 0, "serial": str(last["serial"])}
        if not last.get("ip"):
            return None
        return {
            "transport": "tcp",
            "ip": str(last["ip"]),
            "port": int(last.get("port", 5000)),
            "serial": "",
        }

    def set_last_device(self, device: dict) -> None:
        if device.get("transport") == "serial":
            self._config["last_device"] = {
                "transport": "serial",
                "ip": "",
                "port": 0,
                "serial": device.get("serial", ""),
            }
        else:
            self._config["last_device"] = {
                "transport": "tcp",
                "ip": device["ip"],
                "port": int(device["port"]),
                "serial": "",
            }
        self.save()

    # --- Hotkeys ----------------------------------------------------------------

    def get_hotkeys(self) -> dict[int, str]:
        return {int(k): v for k, v in self._config["hotkeys"].items()}

    def set_hotkeys(self, hotkeys: dict[int, str]) -> None:
        self._config["hotkeys"] = {str(n): hotkeys.get(n, "") for n in range(1, 7)}
        self.save()

    # --- OmniRig ------------------------------------------------------------

    def get_omnirig_settings(self) -> dict:
        return dict(self._config["omnirig"])

    def set_omnirig_settings(
        self,
        enabled: bool,
        rig_number: int,
        poll_interval_ms: int,
        band_debounce_s: float,
        ptt_lockout: bool,
    ) -> None:
        self._config["omnirig"] = {
            "enabled": bool(enabled),
            "rig_number": 2 if int(rig_number) == 2 else 1,
            "poll_interval_ms": max(50, int(poll_interval_ms)),
            "band_debounce_s": max(0.0, float(band_debounce_s)),
            "ptt_lockout": bool(ptt_lockout),
        }
        self.save()

    # --- Antenna bands --------------------------------------------------------

    @staticmethod
    def device_key(ip: str, port: int) -> str:
        return f"{ip}:{port}"

    @staticmethod
    def serial_device_key(serial: str) -> str:
        return f"serial:{serial}"

    def get_antenna_bands(self, device_key: str) -> dict[int, dict]:
        """Returns {n: {"bands": list[str], "priority": int}} for antennas 1-6.
        "priority" breaks ties when more than one antenna is assigned to
        the same band -- higher wins (see BandSwitchController)."""
        mapping = self._config["antenna_bands"].get(device_key, {})
        return {
            n: {
                "bands": list(mapping.get(str(n), {}).get("bands", [])),
                "priority": mapping.get(str(n), {}).get("priority", 0),
            }
            for n in range(1, 7)
        }

    def set_antenna_bands(self, device_key: str, assignments: dict[int, dict]) -> None:
        self._config["antenna_bands"][device_key] = {
            str(n): {
                "bands": [str(b) for b in assignments.get(n, {}).get("bands", []) if b],
                "priority": int(assignments.get(n, {}).get("priority", 0)),
            }
            for n in range(1, 7)
        }
        self.save()
