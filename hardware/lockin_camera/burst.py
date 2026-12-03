"""One lock-in burst: I and Q frames plus what the camera was set to."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


def to_10bit(raw):
    """The Heliotis conversion of a Mono16 component to 10-bit 0-1023
    (c4DemodSimple.py: "value % 2**15 // 4")."""
    return np.asarray(raw) % 2**15 // 4


@dataclass
class LockInBurst:
    """I and Q as uint16 arrays [frame, y, x] (10-bit values 0-1023)."""

    i: np.ndarray
    q: np.ndarray
    # Wall time from the software trigger to the buffer (burst + transfer).
    acquire_s: float = 0.0
    frames_discarded: int = 0
    # The settings and read-back the burst was taken with (configure()).
    settings: dict = field(default_factory=dict)
    read_back: dict = field(default_factory=dict)
    raw_max: int | None = None

    @property
    def shape(self):
        return self.i.shape
