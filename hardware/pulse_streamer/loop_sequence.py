"""Looped Pulse Streamer sequences with an exact period.

Used for the lock-in camera reference (Pulse Streamer ch4 -> camera FI2).
Unlike SwabianPulseStreamer.compile_sequence() there is no 1 us tail: one
loop pass is exactly *period_ns* long, so the reference frequency is
exactly 1e9 / period_ns. Every other channel is held at its persistent
level for the whole period (the X/Y/Z polarity relays never toggle, and the
MW switch channel, never persistent-high, stays LOW).

The Pulse Streamer client pads channels only to the longest channel (no
rounding to 8 ns), so any whole number of ns >= 2 works as a period.
"""

from __future__ import annotations

import math

DEFAULT_REFERENCE_FREQUENCY_HZ = 1037.0   # not a 50/100 Hz harmonic
MIN_PERIOD_NS = 2


def reference_period_ns(frequency_hz) -> int:
    """Whole-ns period closest to 1 / frequency_hz."""
    try:
        f = float(frequency_hz)
    except (TypeError, ValueError):
        raise ValueError(f"Reference frequency must be a number, not {frequency_hz!r}") from None
    if not math.isfinite(f) or f <= 0:
        raise ValueError(f"Reference frequency must be positive, not {frequency_hz!r}")
    period = int(round(1e9 / f))
    if period < MIN_PERIOD_NS:
        raise ValueError(f"Reference frequency {f:g} Hz is too high for the Pulse Streamer")
    return period


def frequency_hz(period_ns) -> float:
    return 1e9 / float(period_ns)


def square_wave(period_ns) -> list:
    """High windows of a 50 % square wave starting high at t = 0."""
    return [(0, period_ns // 2)]


def compile_loop(period_ns, high_windows, persistent_outputs):
    """{channel: [(duration_ns, level), ...]} for one loop pass.

    *high_windows*: {channel: [(start_ns, duration_ns), ...]} driven HIGH
    inside the period (LOW elsewhere). Every channel in *persistent_outputs*
    not named there is held at its persistent level. A channel that is
    persistently HIGH (a polarity relay) can't be given windows: that would
    toggle it. Each channel's durations sum to exactly *period_ns*.
    """
    period_ns = int(period_ns)
    if period_ns < MIN_PERIOD_NS:
        raise ValueError(f"Period must be at least {MIN_PERIOD_NS} ns, not {period_ns}")
    compiled = {}
    for channel, windows in high_windows.items():
        if persistent_outputs.get(channel, False):
            raise ValueError(
                f"Channel {channel} is held HIGH as a persistent output (a relay?); "
                "it can't be pulsed in a loop")
        spans = sorted((int(s), int(d)) for s, d in windows)
        edges = []
        cursor = 0
        for start, duration in spans:
            if duration <= 0 or start < cursor or start + duration > period_ns:
                raise ValueError(
                    f"Channel {channel}: window ({start}, {duration}) ns is empty, "
                    f"overlapping or outside the {period_ns} ns period")
            if start > cursor:
                edges.append((start - cursor, 0))
            edges.append((duration, 1))
            cursor = start + duration
        if cursor < period_ns:
            edges.append((period_ns - cursor, 0))
        compiled[channel] = edges
    for channel, level in persistent_outputs.items():
        if channel not in compiled:
            compiled[channel] = [(period_ns, int(bool(level)))]
    return dict(sorted(compiled.items()))


def loop_state(period_ns, high_windows):
    """The description a driver keeps while a loop runs (driver.loop)."""
    return {"period_ns": int(period_ns),
            "frequency_hz": frequency_hz(period_ns),
            "windows": {ch: list(w) for ch, w in high_windows.items()},
            "channels": frozenset(high_windows)}
