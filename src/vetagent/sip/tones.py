"""Ringback tone the caller hears while the agent rings the front desk (attended transfer).

North American ringback: 440 Hz + 480 Hz together, 2 s on, 4 s off. 8 kHz, 16-bit signed little-endian mono,
the same format as the agent's speech. Pure Python so it can be tested without pjsua2.
"""

from __future__ import annotations

import math
import struct

from ..speech import SAMPLE_RATE

ON_MS, OFF_MS = 2000, 4000
CYCLE_MS = ON_MS + OFF_MS
LEVEL = 0.12  # each tone's peak, as a fraction of full scale: clearly audible, well below speech


def _cycle() -> bytes:
    on = int(SAMPLE_RATE * ON_MS / 1000)
    off = int(SAMPLE_RATE * OFF_MS / 1000)
    peak = LEVEL * 32767
    samples = [int(peak * (math.sin(2 * math.pi * 440 * n / SAMPLE_RATE) + math.sin(2 * math.pi * 480 * n / SAMPLE_RATE)))
               for n in range(on)]
    return struct.pack(f"<{on}h", *samples) + b"\x00\x00" * off


_CYCLE = _cycle()


def ringback(offset_ms: int, length_ms: int) -> bytes:
    """`length_ms` of ringback starting `offset_ms` into the pattern (it repeats every 6 seconds)."""
    bytes_per_ms = SAMPLE_RATE * 2 // 1000
    start = (offset_ms % CYCLE_MS) * bytes_per_ms
    n = length_ms * bytes_per_ms
    out = bytearray()
    while len(out) < n:
        chunk = _CYCLE[start:start + n - len(out)]
        out += chunk
        start = 0
    return bytes(out)
