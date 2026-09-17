"""Background poller for OmniRig (Windows-only COM rig-control broker).

Optional feature: OMNIRIG_AVAILABLE is False if pywin32 isn't installed,
so callers (the settings UI, MainWindow) can check it without needing
their own try/except. When unavailable, OmniRigClient is never
constructed.

OmniRig's automation interface (OmniRig.OmniRigX, see
https://github.com/VE3NEA/OmniRig/blob/master/OmniRig.ridl) is polled
rather than driven by its COM events -- simpler threading (no message
pump needed on this thread beyond CoInitialize/CoUninitialize) and more
than fast enough for band tracking / PTT lockout at a ~250ms cadence.
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Optional

try:
    import pythoncom
    import win32com.client

    OMNIRIG_AVAILABLE = True
except ImportError:
    OMNIRIG_AVAILABLE = False

# RigParamX.PM_TX, from OmniRig.ridl -- Rig.Tx reads back either this or
# PM_RX depending on current transmit state.
PM_TX = 0x00400000

BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 5.0


class OmniRigStatus:
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    UNAVAILABLE = "unavailable"
    STOPPED = "stopped"


class OmniRigClient(threading.Thread):
    """Background thread polling one OmniRig-managed rig (Rig1 or Rig2)
    for frequency and PTT state. All communication with the UI goes
    through `ui_queue`, same pattern as NetworkClient/DiscoveryWorker --
    no Tk calls are made from this thread.
    """

    def __init__(
        self,
        ui_queue: "queue.Queue[dict]",
        rig_number: int = 1,
        poll_interval_ms: int = 250,
    ) -> None:
        super().__init__(daemon=True)
        self._ui_queue = ui_queue
        self._rig_number = rig_number
        self._poll_interval_s = max(poll_interval_ms, 50) / 1000.0
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        if not OMNIRIG_AVAILABLE:
            self._post_status(OmniRigStatus.UNAVAILABLE, "pywin32 not installed")
            return

        pythoncom.CoInitialize()
        try:
            self._run_locked()
        finally:
            pythoncom.CoUninitialize()

    def _run_locked(self) -> None:
        backoff = BACKOFF_INITIAL_S
        while not self._stop_event.is_set():
            self._post_status(OmniRigStatus.CONNECTING)
            omnirig = self._try_dispatch()
            if omnirig is None:
                self._post_status(
                    OmniRigStatus.UNAVAILABLE, "OmniRig is not installed or not registered"
                )
                return  # not going to resolve itself; don't spin retrying

            rig = omnirig.Rig1 if self._rig_number == 1 else omnirig.Rig2
            self._post_status(OmniRigStatus.CONNECTED)
            self._poll_rig(rig)
            backoff = BACKOFF_INITIAL_S

            if self._stop_event.is_set():
                break
            self._post_status(OmniRigStatus.RECONNECTING)
            if self._wait_backoff(backoff):
                break
            backoff = min(backoff * 2, BACKOFF_MAX_S)

        self._post_status(OmniRigStatus.STOPPED)

    def _try_dispatch(self):
        try:
            return win32com.client.Dispatch("OmniRig.OmniRigX")
        except Exception:
            return None

    def _poll_rig(self, rig) -> None:
        """Polls until a COM error occurs (OmniRig closed, rig
        disconnected in its UI, etc.), then returns so the caller can
        re-enter the reconnect/backoff loop."""
        while not self._stop_event.is_set():
            try:
                freq_hz = int(rig.Freq or rig.GetRxFrequency() or 0)
                tx = bool(rig.Tx == PM_TX)
            except Exception:
                return
            self._ui_queue.put({"type": "omnirig_data", "freq_hz": freq_hz, "tx": tx})
            if self._wait_poll_interval():
                return

    def _wait_poll_interval(self) -> bool:
        """Sleeps up to the poll interval in small increments. Returns
        True if stop was requested during the wait."""
        end = time.monotonic() + self._poll_interval_s
        while time.monotonic() < end:
            if self._stop_event.is_set():
                return True
            time.sleep(min(0.05, self._poll_interval_s))
        return self._stop_event.is_set()

    def _wait_backoff(self, backoff: float) -> bool:
        end = time.monotonic() + backoff
        while time.monotonic() < end:
            if self._stop_event.is_set():
                return True
            time.sleep(0.1)
        return self._stop_event.is_set()

    def _post_status(self, value: str, message: Optional[str] = None) -> None:
        self._ui_queue.put({"type": "omnirig_status", "value": value, "message": message or ""})
