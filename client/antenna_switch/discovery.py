"""UDP device discovery.

Local-subnet only: broadcasts a UDP request and collects unicast replies for
a short window. A device behind a routed VLAN or reachable only via a VPN
like Tailscale will not answer a broadcast (see README) -- the UI adds those
to the device list manually instead.
"""

from __future__ import annotations

import queue
import socket
import threading
import time
from dataclasses import dataclass
from typing import Optional

DISCOVERY_PORT = 5001
DISCOVERY_MAGIC = "ANTSWITCH_DISCOVER"
DISCOVERY_TIMEOUT_S = 1.5


@dataclass
class DiscoveredDevice:
    ip: str
    port: int
    name: str
    serial: str
    firmware: str


def _parse_discovery_reply(data: bytes, ip: str) -> Optional[DiscoveredDevice]:
    line = data.decode("ascii", errors="replace").strip()
    if not line.startswith("ANTSWITCH "):
        return None
    parts = line[len("ANTSWITCH ") :].split("|")
    if len(parts) != 4:
        return None
    name, serial, firmware, port_text = parts
    try:
        port = int(port_text)
    except ValueError:
        return None
    return DiscoveredDevice(ip=ip, port=port, name=name, serial=serial, firmware=firmware)


class DiscoveryWorker(threading.Thread):
    """One-shot background scan: broadcasts a discovery request and collects
    replies for `timeout` seconds, then posts the results to `result_queue`
    as {"type": "discovery_done", "devices": [...]} and exits.
    """

    def __init__(
        self, result_queue: "queue.Queue[dict]", timeout: float = DISCOVERY_TIMEOUT_S
    ) -> None:
        super().__init__(daemon=True)
        self._result_queue = result_queue
        self._timeout = timeout

    def run(self) -> None:
        devices: list[DiscoveredDevice] = []
        seen: set[tuple[str, int]] = set()
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.2)
            sock.bind(("", 0))
            sock.sendto(DISCOVERY_MAGIC.encode("ascii"), ("255.255.255.255", DISCOVERY_PORT))

            end = time.monotonic() + self._timeout
            while time.monotonic() < end:
                try:
                    data, addr = sock.recvfrom(256)
                except socket.timeout:
                    continue
                except OSError:
                    break
                device = _parse_discovery_reply(data, addr[0])
                if device is None:
                    continue
                key = (device.ip, device.port)
                if key in seen:
                    continue
                seen.add(key)
                devices.append(device)
        except OSError:
            pass
        finally:
            if sock is not None:
                sock.close()
        self._result_queue.put({"type": "discovery_done", "devices": devices})
