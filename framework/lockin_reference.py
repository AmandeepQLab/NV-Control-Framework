"""The Pulse Streamer pattern of the lock-in camera's reference. GUI-free.

One builder (build_reference_loop()) for every reference loop of the
Lock-in Camera window: "Run reference" without and with the MW chop
(framework/mw_chop.py), the MW chop's background (MW switch held LOW) and
the lock-in ODMR sweep, which runs under the MW chop.

Normal mode (quarter-period triggering off), unchanged from before: one
pass is one reference period P (the whole-ns period closest to 1/f_ref):
  * "lockInReference" (ch4 -> camera FI2): 50 % square wave of period P;
  * with the MW chop: "MW" (ch2) high in the first (0°) or second (180°)
    half of P, "greenLaser" (ch1) high for the whole pass;
  * "lockInStartTrigger" (ch0) is not driven: it holds its persistent
    level, LOW.

Quarter-period triggering (verified in heliViewer on 2026-12-22: phase
slope +0.001 °/s instead of -5.8 °/s, 5/5 acquisitions in the same
quadrant): P is rounded to a multiple of 4 ns (loop_sequence.
quarter_period_ns()) and one pass is N x P:
  * "lockInReference": 50 % square wave of period P/4 (4 x f_ref); the
    camera divides it by 4 (LockInReferenceFrequencyScaler = DivideBy4), so
    it synthesises no frequency and the demodulation does not slip;
  * "MW": as in normal mode, repeated every P; each of its edges is a
    rising edge of the reference (both start at t = 0);
  * "greenLaser": high for the whole pass, as in normal mode;
  * "lockInStartTrigger" (-> camera FI3, RecordingStart): 50 % square wave
    of period N x P, rising at t_off, so every recording starts in the same
    quadrant. Its edges are kept >= 5 µs from every reference edge
    (loop_sequence.start_trigger_problem()).

FM lock-in (framework/fm_modulation.py; *fm_channel* given), normal or
quarter-period as above, instead of the MW chop:
  * "MW": HIGH for the whole pass (MW on all the time);
  * "greenLaser": HIGH for the whole pass;
  * analog "fmModulation" (A0 -> SG386 MOD IN): +V_fm in the first half of
    every period P and -V_fm in the second (phase 0°; 180°: inverted), each
    step on a reference rising edge, like the MW switch's edges in chop
    mode. Background (*mw_on* False): A0 at 0 V, MW still on (carrier
    constant).
Without FM the analog outputs are not driven (0 V).

Channel numbers always come from the channel map (setupInfo.json's
pulseGenerator.channelNames / channelValues); none is hard-coded.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hardware.lockin_camera.settings import QuarterPeriodSettings
from hardware.pulse_streamer.loop_sequence import (
    frequency_hz,
    quarter_period_ns,
    reference_period_ns,
    square_wave,
    start_trigger_problem,
)

REFERENCE_CHANNEL_NAME = "lockInReference"
START_TRIGGER_CHANNEL_NAME = "lockInStartTrigger"
MW_CHANNEL_NAME = "MW"
LASER_CHANNEL_NAME = "greenLaser"

QUARTER_PERIOD = "quarter-period"
NORMAL = "normal"


def mw_windows(period_ns, phase_deg):
    """High windows of the MW switch within one period: the first half (0°,
    with the reference's high half) or the second half (180°)."""
    period_ns = int(period_ns)
    half = period_ns // 2
    if phase_deg == 0:
        return [(0, half)]
    if phase_deg == 180:
        return [(half, period_ns - half)]
    raise ValueError(f"MW chop phase must be 0 or 180°, not {phase_deg!r}")


def fm_levels(period_ns, phase_deg, volts):
    """A0 windows [(start_ns, duration_ns, volts)] within one period: +V in
    the first half and -V in the second (0°), or the reverse (180°)."""
    period_ns = int(period_ns)
    half = period_ns // 2
    volts = float(volts)
    if phase_deg == 0:
        first, second = volts, -volts
    elif phase_deg == 180:
        first, second = -volts, volts
    else:
        raise ValueError(f"FM phase must be 0 or 180°, not {phase_deg!r}")
    return [(0, half, first), (half, period_ns - half, second)]


def period_for(frequency, quarter_period=False):
    """P (ns) for *frequency* Hz: a multiple of 4 ns with quarter-period
    triggering, else the closest whole ns."""
    return quarter_period_ns(frequency) if quarter_period else reference_period_ns(frequency)


def quarter_period_unavailable(channel_map):
    """Why quarter-period triggering can't be used with this channel map,
    or None."""
    channel_map = channel_map or {}
    missing = [name for name in (REFERENCE_CHANNEL_NAME, START_TRIGGER_CHANNEL_NAME)
               if channel_map.get(name) is None]
    if missing:
        return (f"Quarter-period triggering needs a {' and a '.join(repr(m) for m in missing)} "
                "entry in pulseGenerator.channelNames / channelValues (setupInfo.json): "
                "\"lockInStartTrigger\" is the Pulse Streamer output wired to the "
                "camera's FI3 (recording start), \"lockInReference\" the one wired to "
                "FI2 (reference).")
    return None


# Wait after a loop was (re)started, before the next burst: at least
# LOOP_SETTLE_MIN_S and at least LOOP_SETTLE_PASSES passes of the looped
# sequence (a quarter-period pass is N x P), so the camera sees a steady
# reference (and start trigger) again. Used when an action starts the loop
# and after every gate change (MwChop.gate_off()/gate_on()), which re-streams
# it.
LOOP_SETTLE_MIN_S = 0.05
LOOP_SETTLE_PASSES = 4


def loop_settle_s(pass_ns):
    """Settle time (s) after starting a loop whose pass is *pass_ns* long."""
    return max(LOOP_SETTLE_MIN_S, LOOP_SETTLE_PASSES * float(pass_ns or 0) * 1e-9)


@dataclass(frozen=True)
class ReferenceLoop:
    """One loop pass: what start_loop() needs, and its description."""

    period_ns: int                 # P = 1 / f_ref
    length_ns: int                 # one pass: P, or N x P (quarter-period)
    windows: dict                  # {channel: [(start_ns, duration_ns)]}
    reference_channel: int
    quarter_period: bool = False
    divider: int | None = None
    offset_ns: int | None = None
    start_channel: int | None = None
    mw_channel: int | None = None
    laser_channel: int | None = None
    channels_used: tuple = field(default_factory=tuple)
    # FM lock-in: {analog channel: [(start_ns, duration_ns, volts)]} ({} = 0 V).
    analog: dict = field(default_factory=dict)
    fm_channel: int | None = None
    fm_volts: float | None = None
    phase_deg: int = 0

    @property
    def reference_hz(self):
        """f_ref = 1 / P (the frequency the camera demodulates at)."""
        return frequency_hz(self.period_ns)

    @property
    def signal_period_ns(self):
        """Period of the square wave on the reference channel."""
        return self.period_ns // 4 if self.quarter_period else self.period_ns

    def info(self):
        """For start_loop(info=...): the loop's description (driver.loop["info"])."""
        if not self.quarter_period:
            return None
        return {"mode": QUARTER_PERIOD,
                "reference_period_ns": self.period_ns,
                "reference_signal_period_ns": self.signal_period_ns,
                "reference_channel": self.reference_channel,
                "start_trigger_channel": self.start_channel,
                "start_trigger_divider": self.divider,
                "start_trigger_period_ns": self.length_ns,
                "start_trigger_offset_ns": self.offset_ns,
                "text": self.text()}

    def start(self, pulse):
        """Stream it (normal mode: start_loop(period, windows), exactly as
        before quarter-period triggering existed)."""
        info = self.info()
        if self.fm_channel is not None:
            # FM: the analog pattern too (A0 at 0 V for a background).
            return pulse.start_loop(self.length_ns, self.windows, info=info,
                                    analog=self.analog)
        if info is None:
            return pulse.start_loop(self.length_ns, self.windows)
        return pulse.start_loop(self.length_ns, self.windows, info=info)

    @property
    def modulation(self):
        """"fm", "chop" or None (reference only)."""
        if self.fm_channel is not None:
            return "fm"
        return "chop" if self.mw_channel is not None else None

    def text(self):
        """One line for logs and the window."""
        fm = ""
        if self.fm_channel is not None:
            fm = (f"; FM on A{self.fm_channel} +-{self.fm_volts:g} V" if self.analog
                  else f"; FM A{self.fm_channel} at 0 V (background)")
        if not self.quarter_period:
            return (f"reference {self.reference_hz:.4f} Hz (period {self.period_ns} ns) "
                    f"on ch{self.reference_channel}{fm}")
        return (f"quarter-period: f_ref {self.reference_hz:.4f} Hz (P {self.period_ns} ns), "
                f"ch{self.reference_channel} at 4 x f_ref ({4 * self.reference_hz:.4f} Hz, "
                f"P/4 {self.signal_period_ns} ns), start trigger ch{self.start_channel} every "
                f"{self.divider} P ({self.length_ns} ns) at +{self.offset_ns / 1000:g} µs{fm}")

    def record(self):
        """Metadata of the pattern (burst JSON, sweep HDF5)."""
        return {
            "mode": QUARTER_PERIOD if self.quarter_period else NORMAL,
            "reference_frequency_hz": self.reference_hz,
            "reference_period_ns": self.period_ns,
            "reference_channel": self.reference_channel,
            "reference_signal_period_ns": self.signal_period_ns,
            "reference_signal_frequency_hz": frequency_hz(self.signal_period_ns),
            "loop_length_ns": self.length_ns,
            "start_trigger_channel": self.start_channel,
            "start_trigger_divider": self.divider,
            "start_trigger_period_ns": self.length_ns if self.quarter_period else None,
            "start_trigger_offset_ns": self.offset_ns,
            "mw_channel": self.mw_channel,
            "laser_channel": self.laser_channel,
            "modulation": self.modulation,
            "fm_channel": self.fm_channel,
            "fm_amplitude_v": self.fm_volts if self.fm_channel is not None else None,
            "fm_driven": bool(self.analog) if self.fm_channel is not None else None,
            "fm_phase_deg": self.phase_deg if self.fm_channel is not None else None,
            "definitions": {
                "reference_period_ns": "P = 1 / f_ref (a multiple of 4 ns with "
                                       "quarter-period triggering)",
                "reference_signal_period_ns": "period of the square wave on the reference "
                                              "channel: P, or P/4 with quarter-period "
                                              "triggering (the camera divides it by 4)",
                "loop_length_ns": "one pass of the looped Pulse Streamer pattern",
                "start_trigger_offset_ns": "rising edge of the start trigger (camera FI3, "
                                           "RecordingStart) after the pattern's start",
                "fm_amplitude_v": "FM lock-in: A0 (-> SG386 MOD IN) is +V in the first "
                                  "half of every period P and -V in the second (phase "
                                  "0°; inverted at 180°); 0 V when fm_driven is false "
                                  "(background)",
            },
        }


def build_reference_loop(period_ns, reference_channel, *, quarter: QuarterPeriodSettings = None,
                         start_channel=None, mw_channel=None, laser_channel=None,
                         phase_deg=0, mw_on=True, fm_channel=None, fm_volts=None):
    """The pattern for one loop pass (see the module docstring).

    *mw_channel* None: no MW chop (reference only, and in quarter-period
    mode the start trigger). With a MW channel, *mw_on* False holds the MW
    switch at its persistent level (LOW) for a background; the reference,
    the start trigger and the laser are unchanged.

    *fm_channel* (an analog channel; needs *mw_channel*): FM lock-in, the
    MW switch held HIGH and A0 at +-*fm_volts* (fm_levels()); *mw_on*
    False holds A0 at 0 V instead (background). Raises ValueError
    (nothing is sent) for a bad channel set or start trigger."""
    if reference_channel is None:
        raise ValueError("No lock-in reference channel")
    period_ns = int(period_ns)
    quarter = quarter or QuarterPeriodSettings()
    used = [c for c in (reference_channel, mw_channel, laser_channel,
                        start_channel if quarter.enabled else None) if c is not None]
    if len(set(used)) != len(used):
        raise ValueError(f"Reference, MW switch, laser and start trigger must be different "
                         f"channels: {used}")
    fm = fm_channel is not None
    if fm:
        if mw_channel is None:
            raise ValueError("FM lock-in needs the MW switch channel")
        if fm_volts is None:
            raise ValueError("FM lock-in needs the A0 amplitude V_fm")
        fm_levels(period_ns, phase_deg, fm_volts)   # checks phase
    fm_fields = dict(fm_channel=fm_channel, fm_volts=None if not fm else float(fm_volts),
                     phase_deg=int(phase_deg) if phase_deg in (0, 180) else 0)
    if not quarter.enabled:
        windows = {reference_channel: square_wave(period_ns)}
        analog = {}
        if fm:
            windows[mw_channel] = [(0, period_ns)]
            if mw_on:
                analog = {fm_channel: fm_levels(period_ns, phase_deg, fm_volts)}
        elif mw_channel is not None and mw_on:
            windows[mw_channel] = mw_windows(period_ns, phase_deg)
        if mw_channel is not None and laser_channel is not None:
            windows[laser_channel] = [(0, period_ns)]
        return ReferenceLoop(period_ns, period_ns, windows, reference_channel,
                             mw_channel=mw_channel, laser_channel=laser_channel,
                             channels_used=tuple(used), analog=analog, **fm_fields)
    if start_channel is None:
        raise ValueError(quarter_period_unavailable({REFERENCE_CHANNEL_NAME: reference_channel}))
    problem = start_trigger_problem(period_ns, quarter.divider, quarter.offset_ns)
    if problem:
        raise ValueError(problem)
    divider, offset = int(quarter.divider), int(quarter.offset_ns)
    length = divider * period_ns
    signal = period_ns // 4
    windows = {reference_channel: [(k * signal, signal // 2) for k in range(4 * divider)]}
    analog = {}
    if fm:
        windows[mw_channel] = [(0, length)]
        if mw_on:
            analog = {fm_channel: [(j * period_ns + start, duration, volts)
                                   for j in range(divider)
                                   for start, duration, volts in
                                   fm_levels(period_ns, phase_deg, fm_volts)]}
        if laser_channel is not None:
            windows[laser_channel] = [(0, length)]
    elif mw_channel is not None:
        if mw_on:
            windows[mw_channel] = [(j * period_ns + start, duration)
                                   for j in range(divider)
                                   for start, duration in mw_windows(period_ns, phase_deg)]
        if laser_channel is not None:
            windows[laser_channel] = [(0, length)]
    windows[start_channel] = [(offset, length // 2)]
    return ReferenceLoop(period_ns, length, windows, reference_channel, quarter_period=True,
                         divider=divider, offset_ns=offset, start_channel=start_channel,
                         mw_channel=mw_channel, laser_channel=laser_channel,
                         channels_used=tuple(used), analog=analog, **fm_fields)
