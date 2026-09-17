"""Amateur radio band plan and frequency-to-band lookup.

Used by band_switch.BandSwitchController to turn an OmniRig-reported VFO
frequency into a band name, which is then matched against the operator's
per-antenna band assignments (see ConfigManager.get_antenna_bands).
"""

from __future__ import annotations

from typing import Optional

# (name, low_hz, high_hz) -- generic ITU/IARU allocations, inclusive.
# Not region-specific (some administrations carve out narrower slices,
# e.g. 60m channels); this is a practical default for band identification,
# not a regulatory compliance check.
BAND_PLAN: list[tuple[str, int, int]] = [
    ("160m", 1_800_000, 2_000_000),
    ("80m", 3_500_000, 4_000_000),
    ("60m", 5_330_000, 5_410_000),
    ("40m", 7_000_000, 7_300_000),
    ("30m", 10_100_000, 10_150_000),
    ("20m", 14_000_000, 14_350_000),
    ("17m", 18_068_000, 18_168_000),
    ("15m", 21_000_000, 21_450_000),
    ("12m", 24_890_000, 24_990_000),
    ("10m", 28_000_000, 29_700_000),
    ("6m", 50_000_000, 54_000_000),
    ("2m", 144_000_000, 148_000_000),
    ("70cm", 420_000_000, 450_000_000),
]

BAND_NAMES: list[str] = [name for name, _lo, _hi in BAND_PLAN]


def band_for_frequency(freq_hz: int) -> Optional[str]:
    """Returns the band name containing freq_hz, or None if it falls
    outside every known band (e.g. between allocations, or 0/unset)."""
    for name, lo, hi in BAND_PLAN:
        if lo <= freq_hz <= hi:
            return name
    return None
