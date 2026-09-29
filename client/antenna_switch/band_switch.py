"""Decision logic for OmniRig-driven auto antenna switching and PTT lockout.

Deliberately free of Tk/COM dependencies so it can be exercised with plain
Python (feed it synthetic frequencies/timestamps) without a real OmniRig
install or a display. MainWindow drives it from omnirig ui_queue messages
(on_frequency/on_tx) and from its existing 75ms poll loop (tick()).
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from .bands import band_for_frequency


class BandSwitchController:
    """Tracks the current band from a stream of frequency readings, and
    decides when/whether to switch antennas.

    Band changes are debounced: on_frequency() only starts (or restarts) a
    debounce window when the candidate band changes, and tick() only
    commits the switch once that window has elapsed without the candidate
    changing again. This absorbs VFO dithering across a band edge without
    flapping the relay.

    A committed switch is deferred rather than dropped if the rig is
    transmitting at the moment it would fire; on_tx(False) returns it once
    TX clears.

    When more than one antenna is assigned to the same band, `priorities`
    breaks the tie (higher wins; see _antenna_for_band).
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self.enabled = False
        self.debounce_s = 2.0
        self.band_map: dict[int, set[str]] = {}
        self.priorities: dict[int, int] = {}
        self.ptt_lockout = True
        self.tx_active = False

        self._current_band: Optional[str] = None
        self._candidate_band: Optional[str] = None
        self._candidate_since: Optional[float] = None
        self._deferred_switch: Optional[int] = None

    def configure(
        self,
        enabled: bool,
        debounce_s: float,
        band_map: dict[int, list[str]],
        priorities: Optional[dict[int, int]] = None,
        ptt_lockout: bool = True,
    ) -> None:
        self.enabled = enabled
        self.debounce_s = debounce_s
        self.ptt_lockout = ptt_lockout
        # Each antenna may cover several bands. Only keep antennas that
        # name at least one; an empty list means that antenna isn't
        # auto-switch eligible.
        self.band_map = {n: set(bands) - {""} for n, bands in band_map.items() if any(bands)}
        self.priorities = dict(priorities) if priorities else {}
        if not enabled:
            self._candidate_band = None
            self._candidate_since = None
            self._deferred_switch = None
            # No poller feeding on_tx() while disabled, so nothing would
            # ever clear a stale True -- treat "disabled" as "not transmitting"
            # rather than risk permanently locking out manual switching.
            self.tx_active = False

    def on_frequency(self, freq_hz: int) -> None:
        if not self.enabled:
            return
        band = band_for_frequency(freq_hz)
        if band == self._current_band:
            # Back to the already-applied band -- cancel any pending switch.
            self._candidate_band = None
            self._candidate_since = None
            return
        if band != self._candidate_band:
            self._candidate_band = band
            self._candidate_since = self._now()

    def on_tx(self, tx: bool) -> Optional[int]:
        """Returns an antenna number to switch to now if TX just cleared
        and a switch had been deferred waiting on it, else None."""
        self.tx_active = tx
        if not tx and self._deferred_switch is not None:
            n = self._deferred_switch
            self._deferred_switch = None
            return n
        return None

    def tick(self) -> Optional[int]:
        """Call periodically. Returns an antenna number to switch to now,
        or None. Commits the debounced candidate band once it's held
        stable for debounce_s; if TX is active at that moment the switch
        is deferred instead of returned (see on_tx)."""
        if not self.enabled or self._candidate_band is None:
            return None
        assert self._candidate_since is not None
        if self._now() - self._candidate_since < self.debounce_s:
            return None

        band = self._candidate_band
        self._candidate_band = None
        self._candidate_since = None
        self._current_band = band

        antenna = self._antenna_for_band(band)
        if antenna is None:
            return None
        if self.tx_active and self.ptt_lockout:
            self._deferred_switch = antenna
            return None
        return antenna

    def manual_switch_allowed(self) -> bool:
        return not (self.tx_active and self.ptt_lockout)

    def _antenna_for_band(self, band: str) -> Optional[int]:
        # If more than one antenna is assigned to this band, the one with
        # the highest priority wins; ties (including the common case where
        # neither has an explicit priority) fall back to the lowest antenna
        # number, so the choice is always deterministic.
        candidates = [n for n in self.band_map if band in self.band_map[n]]
        if not candidates:
            return None
        return max(candidates, key=lambda n: (self.priorities.get(n, 0), -n))
