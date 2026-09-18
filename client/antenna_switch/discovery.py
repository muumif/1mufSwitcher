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
TCP_PROBE_TIMEOUT_S = 1.0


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


class TcpProbeWorker(threading.Thread):
    """One-shot background reachability check for saved tcp devices.

    The UDP broadcast scan (DiscoveryWorker) only ever hears back from
    devices on the local subnet -- a manually-added device reached by IP
    across a VLAN or VPN (see module docstring) never answers it, so
    broadcast silence alone can't tell "offline" apart from "just not on
    this subnet". A direct TCP connect attempt is transport-agnostic and
    is the same test NetworkClient itself performs to connect, so it's
    used here as the actual reachability check the device browser bases
    its offline/online status on.

    Each target is probed on its own short-lived thread rather than one
    after another: connecting to an unreachable device can take the full
    `timeout` before it gives up, and with several offline devices saved a
    sequential loop's worst case is their sum -- long enough for the
    device browser's Refresh/Connect buttons, which stay disabled for the
    whole scan (see DeviceBrowserWindow._scan_pending), to look hung.
    Probing in parallel bounds the whole scan to about one `timeout`
    regardless of how many devices are saved. `run()` is wrapped in a
    catch-all so a single misbehaving probe can never stop the
    "tcp_probe_done" message from being posted -- without it, the browser
    would wait on a scan that never reports back and Refresh would stay
    stuck on "Scanning..." indefinitely.
    """

    def __init__(
        self,
        targets: list[tuple[str, int]],
        result_queue: "queue.Queue[dict]",
        timeout: float = TCP_PROBE_TIMEOUT_S,
    ) -> None:
        super().__init__(daemon=True)
        self._targets = targets
        self._result_queue = result_queue
        self._timeout = timeout

    def _probe_one(self, ip: str, port: int, reachable: set, lock: threading.Lock) -> None:
        try:
            sock = socket.create_connection((ip, port), timeout=self._timeout)
        except OSError:
            return
        try:
            sock.close()
        except OSError:
            pass
        with lock:
            reachable.add((ip, port))

    def run(self) -> None:
        reachable: set[tuple[str, int]] = set()
        try:
            lock = threading.Lock()
            probe_threads = [
                threading.Thread(target=self._probe_one, args=(ip, port, reachable, lock), daemon=True)
                for ip, port in self._targets
            ]
            for t in probe_threads:
                t.start()
            # Bounded by timeout plus slack for connect/close overhead, not
            # timeout * len(targets) -- every probe is already running
            # concurrently, so this just waits for the slowest one.
            deadline = time.monotonic() + self._timeout + 1.0
            for t in probe_threads:
                remaining = deadline - time.monotonic()
                t.join(timeout=max(0.0, remaining))
        except Exception:
            pass
        self._result_queue.put({"type": "tcp_probe_done", "reachable": reachable})
