"""Looped Pulse Streamer sequences with an exact period.

Used for the lock-in camera reference (Pulse Streamer ch4 -> camera FI2).
Unlike SwabianPulseStreamer.compile_sequence() there is no 1 us tail: one
loop pass is exactly *period_ns* long, so the reference frequency is
exactly 1e9 / period_ns. Every other channel is held at its persistent
level for the whole period (the X/Y/Z polarity relays never toggle, and the
MW switch channel, never persistent-high, stays LOW).

The Pulse Streamer client pads channels only to the longest channel (no
rounding to 8 ns), so any whole number of ns >= 2 works as a period.

Quarter-period triggering (framework/lockin_reference.py): the reference
channel carries 4 x f_ref (the camera divides it by 4: no frequency
synthesis in the camera, so no demodulation slip), so the period P = 1/f_ref
is rounded to a multiple of 4 ns (quarter_period_ns()) and P/4 is a whole
number of ns. A start trigger (period N x P, delayed by an offset) starts
every recording in the same quadrant; start_trigger_problem() keeps its
edges away from the reference's edges. One loop pass is then N x P long.
"""

from __future__ import annotations

import math

DEFAULT_REFERENCE_FREQUENCY_HZ = 1037.0   # not a 50/100 Hz harmonic
MIN_PERIOD_NS = 2

# Quarter-period triggering: P is a multiple of this, so P/4 is whole ns.
QUARTER_PERIOD_STEP_NS = 4
START_TRIGGER_DIVIDER_MIN = 2
START_TRIGGER_DIVIDER_MAX = 64
START_TRIGGER_DIVIDER_DEFAULT = 8
START_TRIGGER_OFFSET_DEFAULT_NS = 60_000
# A start-trigger edge closer than this to a reference edge is refused.
START_TRIGGER_EDGE_GUARD_NS = 5_000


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


def quarter_period_ns(frequency_hz) -> int:
    """P for quarter-period triggering: the multiple of 4 ns closest to
    1 / frequency_hz, so the 4 x f_ref square wave has a whole-ns period P/4.
    (1037.0002 Hz -> 964 320 ns -> 1037.0002 Hz.)"""
    period = reference_period_ns(frequency_hz)
    step = QUARTER_PERIOD_STEP_NS
    period = int(round(1e9 / float(frequency_hz) / step)) * step
    if period < 2 * step:
        raise ValueError(f"Reference frequency {float(frequency_hz):g} Hz is too high for "
                         "quarter-period triggering")
    return period


def reference_edges_ns(period_ns):
    """Edge times (ns) of the 4 x f_ref square wave within one period P:
    rising at k * P/4, falling at k * P/4 + (P/4)//2, k = 0..3."""
    quarter = int(period_ns) // 4
    half = quarter // 2
    return sorted([k * quarter for k in range(4)] + [k * quarter + half for k in range(4)])


def nearest_reference_edge_ns(time_ns, period_ns):
    """Distance (ns) from *time_ns* to the nearest edge of the 4 x f_ref
    square wave (which repeats every P/4)."""
    quarter = int(period_ns) // 4
    t = int(time_ns) % quarter
    edges = (0, quarter // 2, quarter)
    return min(abs(t - e) for e in edges)


def start_trigger_problem(period_ns, divider, offset_ns,
                          guard_ns=START_TRIGGER_EDGE_GUARD_NS):
    """Why the start trigger (period *divider* x P, rising at *offset_ns*,
    50 %) can't be used with the reference period *period_ns*, or None.

    Refused: a divider outside 2-64; P not a multiple of 4 ns; an offset
    < 0 or >= P/2; an offset (rising edge) or its falling edge
    (offset + N x P/2) within *guard_ns* of an edge of the 4 x f_ref
    reference. Since N x P/2 is a multiple of P/4, both edges sit at the
    same place relative to the reference."""
    try:
        divider = int(divider)
        offset_ns = int(offset_ns)
        period_ns = int(period_ns)
    except (TypeError, ValueError):
        return "Start-trigger divider and offset must be whole numbers."
    if not START_TRIGGER_DIVIDER_MIN <= divider <= START_TRIGGER_DIVIDER_MAX:
        return (f"Start-trigger divider N must be {START_TRIGGER_DIVIDER_MIN}-"
                f"{START_TRIGGER_DIVIDER_MAX}, not {divider}.")
    if period_ns <= 0 or period_ns % QUARTER_PERIOD_STEP_NS:
        return (f"Reference period {period_ns} ns is not a multiple of "
                f"{QUARTER_PERIOD_STEP_NS} ns (P/4 must be whole ns).")
    if offset_ns < 0 or offset_ns >= period_ns // 2:
        return (f"Start-trigger offset {offset_ns / 1000:g} µs must be at least 0 and "
                f"below half a reference period (P/2 = {period_ns / 2000:g} µs).")
    quarter = period_ns // 4
    for name, edge in (("rising", offset_ns), ("falling", offset_ns + divider * period_ns // 2)):
        distance = nearest_reference_edge_ns(edge, period_ns)
        if distance < guard_ns:
            return (f"Start-trigger {name} edge at {edge / 1000:g} µs is only "
                    f"{distance / 1000:g} µs from an edge of the 4 x f_ref reference "
                    f"(period P/4 = {quarter / 1000:g} µs; edges every "
                    f"{quarter / 2000:g} µs). Keep it at least {guard_ns / 1000:g} µs "
                    "away, e.g. near a quarter of P/4.")
    return None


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


# Pulse Streamer 8/2 analog outputs: -1 V to +1 V.
ANALOG_MIN_V = -1.0
ANALOG_MAX_V = 1.0


def compile_analog_loop(period_ns, analog_windows):
    """{analog channel: [(duration_ns, volts), ...]} for one loop pass.

    *analog_windows*: {channel: [(start_ns, duration_ns, volts), ...]};
    the channel is at 0 V outside its windows (the Pulse Streamer's idle
    analog level). Each channel's durations sum to exactly *period_ns*.
    Raises ValueError for a level outside +-1 V or a bad window."""
    period_ns = int(period_ns)
    compiled = {}
    for channel, windows in (analog_windows or {}).items():
        spans = sorted((int(s), int(d), float(v)) for s, d, v in windows)
        segments = []
        cursor = 0
        for start, duration, volts in spans:
            if not math.isfinite(volts) or not ANALOG_MIN_V <= volts <= ANALOG_MAX_V:
                raise ValueError(f"Analog channel {channel}: {volts!r} V is outside "
                                 f"{ANALOG_MIN_V:g} to {ANALOG_MAX_V:g} V")
            if duration <= 0 or start < cursor or start + duration > period_ns:
                raise ValueError(
                    f"Analog channel {channel}: window ({start}, {duration}) ns is empty, "
                    f"overlapping or outside the {period_ns} ns period")
            if start > cursor:
                segments.append((start - cursor, 0.0))
            segments.append((duration, volts))
            cursor = start + duration
        if cursor < period_ns:
            segments.append((period_ns - cursor, 0.0))
        compiled[int(channel)] = segments
    return dict(sorted(compiled.items()))


def loop_state(period_ns, high_windows, info=None, analog=None):
    """The description a driver keeps while a loop runs (driver.loop).

    "period_ns" / "frequency_hz" describe one loop pass. *info* (kept as
    "info") describes what the pass carries; a quarter-period loop gives
    "reference_period_ns" (P = 1/f_ref; the pass is N x P) and
    "reference_signal_period_ns" (P/4, on the reference channel). Use
    loop_reference_hz() for f_ref. *analog* ({analog channel: [(start_ns,
    duration_ns, volts)]}, 0 V elsewhere) is kept as "analog" ({} if none)."""
    return {"period_ns": int(period_ns),
            "frequency_hz": frequency_hz(period_ns),
            "windows": {ch: list(w) for ch, w in high_windows.items()},
            "channels": frozenset(high_windows),
            "analog": {ch: list(w) for ch, w in (analog or {}).items()},
            "info": dict(info or {})}


def loop_reference_hz(loop):
    """f_ref of a running loop: 1 / P. P is the pass length, except for a
    quarter-period loop (N periods per pass, see loop_state())."""
    if not loop:
        return None
    period = (loop.get("info") or {}).get("reference_period_ns") or loop["period_ns"]
    return frequency_hz(period)


def loop_signal_hz(loop):
    """Frequency of the square wave on the reference channel: f_ref, or
    4 x f_ref for a quarter-period loop."""
    if not loop:
        return None
    period = (loop.get("info") or {}).get("reference_signal_period_ns") or loop["period_ns"]
    return frequency_hz(period)
