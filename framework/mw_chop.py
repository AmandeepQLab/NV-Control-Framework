"""MW chop for the lock-in camera: microwave switched on and off at the
lock-in reference frequency, so the camera demodulates the ODMR contrast.
GUI-free.

While the Lock-in Camera window's reference runs with MW chop on:
  * the SG386 is in CW at the chosen frequency and power, RF on;
  * the Pulse Streamer loops one exact period (loop_sequence.compile_loop):
      - the lock-in reference channel ("lockInReference", ch4): the same 50 %
        square wave as without MW chop, high in the first half period;
      - the MW switch channel (the ODMR's "MW", ch2): a 50 % square wave with
        the same period, high in the first half (phase 0 deg: MW on while the
        reference is high) or in the second half (180 deg: MW on while the
        reference is low);
      - the laser channel (the ODMR's "greenLaser", ch1): HIGH for the whole
        period. During a CW ODMR frame the ODMR holds the laser gate high for
        the whole frame (build_sequence()), so the laser is on throughout, as
        in CW ODMR;
      - every other channel at its persistent level (magnet relays held).
Channel numbers come from the hardware's channel map, i.e. setupInfo.json's
pulseGenerator.channelNames / channelValues (the same names the ODMR uses).

Stopping: the loop ends (stop_loop(): every channel back to its persistent
level, so the MW switch and the laser gate LOW) and the RF output is
switched off, each step attempted even if the other fails.

Background: gate_off() re-streams the loop with the MW switch held LOW
(reference and laser unchanged); gate_on() restores the chop. Re-streaming
restarts the pattern at t = 0, so the reference has one phase jump at each
transition (the camera's settle time follows it).

Quarter-period triggering (MwChop(quarter=...), framework/lockin_reference.py):
the reference channel carries 4 x f_ref, the MW switch and the laser are as
above (repeated every period P, each MW edge on a reference rising edge), the
"lockInStartTrigger" channel starts the camera's recordings, and one pass is
N x P. The background holds only the MW switch LOW; the reference and the
start trigger run on unchanged.
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass

from framework.lockin_reference import (
    START_TRIGGER_CHANNEL_NAME,
    build_reference_loop,
    mw_windows,
    period_for,
    quarter_period_unavailable,
)
from hardware.lockin_camera.settings import QuarterPeriodSettings
from hardware.pulse_streamer.loop_sequence import frequency_hz, square_wave

LOGGER = logging.getLogger(__name__)

# Channel names in setupInfo.json's pulseGenerator.channelNames (as the ODMR uses them).
MW_CHANNEL_NAME = "MW"
LASER_CHANNEL_NAME = "greenLaser"
REFERENCE_CHANNEL_NAME = "lockInReference"

DEFAULT_MW_FREQUENCY_HZ = 2.871354e9
DEFAULT_MW_POWER_DBM = -10.0      # the ODMR window's default MW power
PHASES_DEG = (0, 180)
# SG386 limits (Type-N output; the ODMR window's power range).
MW_FREQUENCY_MIN_HZ = 950e3
MW_FREQUENCY_MAX_HZ = 6.075e9
MW_POWER_MIN_DBM = -100.0
MW_POWER_MAX_DBM = 20.0

# Gate states recorded in the metadata.
CHOPPING = "chopping"
HELD_OFF = "held off (background)"


@dataclass(frozen=True)
class MwChopSettings:
    enabled: bool = False
    frequency_hz: float = DEFAULT_MW_FREQUENCY_HZ
    power_dbm: float = DEFAULT_MW_POWER_DBM
    phase_deg: int = 0

    def to_dict(self):
        return asdict(self)

    def text(self):
        """"2.871354 GHz, -10.0 dBm, phase 0°"."""
        return (f"{self.frequency_hz / 1e9:.6f} GHz, {self.power_dbm:.1f} dBm, "
                f"phase {self.phase_deg}°")


def settings_problem(settings: MwChopSettings):
    """Why these MW chop settings can't be used, or None."""
    f = settings.frequency_hz
    if not isinstance(f, (int, float)) or not math.isfinite(f) or not (
            MW_FREQUENCY_MIN_HZ <= f <= MW_FREQUENCY_MAX_HZ):
        return (f"MW frequency {f!r} Hz is outside the SG386 range "
                f"{MW_FREQUENCY_MIN_HZ / 1e9:g}-{MW_FREQUENCY_MAX_HZ / 1e9:g} GHz.")
    p = settings.power_dbm
    if not isinstance(p, (int, float)) or not math.isfinite(p) or not (
            MW_POWER_MIN_DBM <= p <= MW_POWER_MAX_DBM):
        return (f"MW power {p!r} dBm is outside {MW_POWER_MIN_DBM:g} to "
                f"{MW_POWER_MAX_DBM:g} dBm.")
    if settings.phase_deg not in PHASES_DEG:
        return f"MW chop phase must be 0 or 180°, not {settings.phase_deg!r}."
    return None


def chop_windows(period_ns, reference_channel, mw_channel, laser_channel=None,
                 phase_deg=0, mw_on=True):
    """{channel: [(start_ns, duration_ns)]} of one loop pass: the reference
    square wave, the MW switch square wave (omitted with *mw_on* False: the
    switch then holds its persistent level, LOW) and the laser held HIGH for
    the whole period (if there is a laser channel)."""
    used = [c for c in (reference_channel, mw_channel, laser_channel) if c is not None]
    if reference_channel is None or mw_channel is None:
        raise ValueError("MW chop needs the lock-in reference and the MW switch channels")
    if len(set(used)) != len(used):
        raise ValueError(f"Reference, MW switch and laser must be different channels: {used}")
    period_ns = int(period_ns)
    windows = {reference_channel: square_wave(period_ns)}
    if mw_on:
        windows[mw_channel] = mw_windows(period_ns, phase_deg)
    if laser_channel is not None:
        windows[laser_channel] = [(0, period_ns)]
    return windows


def channels_from(channel_map):
    """(reference, MW switch, laser) channel numbers from the hardware's
    channel map (setupInfo.json names); None where a name is missing."""
    channel_map = channel_map or {}
    return (channel_map.get(REFERENCE_CHANNEL_NAME), channel_map.get(MW_CHANNEL_NAME),
            channel_map.get(LASER_CHANNEL_NAME))


def unavailable_reason(microwave, pulse, channel_map):
    """Why MW chop can't run with this hardware, or None."""
    if microwave is None:
        return "No SG386 (microwave source) connected."
    if pulse is None or not hasattr(pulse, "start_loop"):
        return "No Pulse Streamer connected."
    reference, mw, _laser = channels_from(channel_map)
    missing = [name for name, ch in ((REFERENCE_CHANNEL_NAME, reference),
                                     (MW_CHANNEL_NAME, mw)) if ch is None]
    if missing:
        return (f"No {' / '.join(repr(m) for m in missing)} channel in "
                "pulseGenerator.channelNames (setupInfo.json).")
    return None


def _read(device, name):
    reader = getattr(device, name, None)
    if not callable(reader):
        return None, "not readable"
    try:
        return reader(), "read back"
    except Exception as error:
        LOGGER.warning("SG386 %s failed: %r", name, error)
        return None, f"read-back failed: {error!r}"


def off_record():
    """The metadata of "MW chop off"."""
    return {"enabled": False, "gate": None}


def record_text(record):
    """One line for the console configure line and the window."""
    if not record or not record.get("enabled"):
        return "MW chop off"
    def value(key, fmt):
        v = record.get(key)
        return "?" if v is None else format(v, fmt)
    def src(key):
        return " (read back)" if record.get(key) == "read back" else " (requested)"
    rf = record.get("rf_on")
    rf_text = "?" if rf is None else ("on" if rf else "OFF")
    laser = record.get("laser_channel")
    laser_text = f"laser ch{laser} held on" if laser is not None else "no laser channel"
    return (f"MW chop on: {value('frequency_ghz', '.6f')} GHz{src('frequency_source')}, "
            f"{value('power_dbm', '.1f')} dBm{src('power_source')}, RF {rf_text}, phase "
            f"{record.get('phase_deg')}°, MW switch ch{record.get('mw_channel')} "
            f"{record.get('gate')}, {laser_text}")


class MwChop:
    """One MW chop: SG386 CW + the Pulse Streamer pattern. The window
    builds one per "Run reference" and drops it at "Stop reference"."""

    def __init__(self, microwave, pulse, channel_map, settings: MwChopSettings,
                 quarter: QuarterPeriodSettings = None):
        self.microwave = microwave
        self.pulse = pulse
        self.settings = settings
        self.reference_channel, self.mw_channel, self.laser_channel = channels_from(channel_map)
        # Quarter-period triggering (off: the pattern is as before it existed).
        self.quarter = quarter or QuarterPeriodSettings()
        self.start_channel = (channel_map or {}).get(START_TRIGGER_CHANNEL_NAME)
        self.period_ns = None
        self.gate = None          # CHOPPING / HELD_OFF while running, else None
        self.active = False

    # ---- pattern ---------------------------------------------------------

    def pattern(self, mw_on=True):
        """The loop pass (framework/lockin_reference.ReferenceLoop)."""
        return build_reference_loop(
            self.period_ns, self.reference_channel, quarter=self.quarter,
            start_channel=self.start_channel, mw_channel=self.mw_channel,
            laser_channel=self.laser_channel, phase_deg=self.settings.phase_deg, mw_on=mw_on)

    def windows(self, mw_on=True):
        return self.pattern(mw_on).windows

    @property
    def frequency_hz(self):
        return None if self.period_ns is None else frequency_hz(self.period_ns)

    # ---- start / stop ------------------------------------------------------

    def start(self, reference_frequency_hz):
        """SG386 CW at the settings, RF on, then the loop. Returns the exact
        reference frequency. On a failure RF is switched off again and the
        loop stopped, then the error is raised."""
        problem = settings_problem(self.settings)
        if problem:
            raise ValueError(problem)
        reason = unavailable_reason(self.microwave, self.pulse,
                                    {REFERENCE_CHANNEL_NAME: self.reference_channel,
                                     MW_CHANNEL_NAME: self.mw_channel})
        if reason:
            raise RuntimeError(reason)
        if self.quarter.enabled and self.start_channel is None:
            raise RuntimeError(quarter_period_unavailable(
                {"lockInReference": self.reference_channel}))
        self.period_ns = period_for(reference_frequency_hz, self.quarter.enabled)
        pattern = self.pattern()   # checks channels and start trigger before anything is sent
        try:
            self.microwave.set_frequency(float(self.settings.frequency_hz))
            self.microwave.set_power(float(self.settings.power_dbm))
            self.microwave.rf_on()
            pattern.start(self.pulse)
        except Exception:
            LOGGER.error("Starting the MW chop failed; switching RF off again")
            self._stop_steps()
            raise
        self.active = True
        self.gate = CHOPPING
        LOGGER.info("MW chop started: %s, reference %.4f Hz on ch%s, MW switch ch%s, "
                    "laser %s%s", self.settings.text(), self.frequency_hz,
                    self.reference_channel, self.mw_channel,
                    f"ch{self.laser_channel} held on" if self.laser_channel is not None
                    else "channel not configured",
                    f"; {pattern.text()}" if self.quarter.enabled else "")
        return self.frequency_hz

    def _stop_steps(self):
        problems = []
        try:
            if getattr(self.pulse, "loop", None):
                self.pulse.stop_loop()
        except Exception as error:
            LOGGER.error("Stopping the MW chop loop failed: %r", error)
            problems.append(f"Pulse Streamer: {error}")
        try:
            self.microwave.rf_off()
        except Exception as error:
            LOGGER.error("Switching the SG386 RF off after the MW chop failed: %r", error)
            problems.append(f"SG386 RF off: {error}")
        return problems

    def stop(self):
        """Loop off (MW switch and laser LOW, relays held), RF off. Returns
        the problems ([] if none); each step is attempted."""
        problems = self._stop_steps()
        self.active = False
        self.gate = None
        rf, _ = _read(self.microwave, "is_rf_on")
        LOGGER.info("MW chop stopped: loop ended, RF %s", "?" if rf is None else
                    ("still ON" if rf else "off (read back)"))
        return problems

    def abandon_rf_off(self):
        """The loop was replaced by someone else's sequence: switch RF off
        (the loop is no longer ours to stop)."""
        self.active = False
        self.gate = None
        try:
            self.microwave.rf_off()
        except Exception as error:
            LOGGER.error("Switching the SG386 RF off failed: %r", error)

    # ---- background -------------------------------------------------------

    def gate_off(self):
        """MW switch held LOW, reference and laser unchanged."""
        self.pattern(mw_on=False).start(self.pulse)
        self.gate = HELD_OFF
        LOGGER.info("MW chop: MW switch held off for the background (reference "
                    "%.4f Hz still running)", self.frequency_hz)

    def gate_on(self):
        """The chop again (after gate_off())."""
        self.pattern(mw_on=True).start(self.pulse)
        self.gate = CHOPPING
        LOGGER.info("MW chop: chop restored after the background (MW switch ch%s, "
                    "phase %d°)", self.mw_channel, self.settings.phase_deg)

    # ---- metadata -----------------------------------------------------------

    def record(self):
        """The MW chop state for metadata, read back from the SG386 where it
        can be (frequency, power, RF state)."""
        if not self.active:
            return off_record()
        frequency, f_source = _read(self.microwave, "get_frequency")
        power, p_source = _read(self.microwave, "get_power")
        rf, rf_source = _read(self.microwave, "is_rf_on")
        if frequency is None:
            frequency, f_source = self.settings.frequency_hz, "requested"
        if power is None:
            power, p_source = self.settings.power_dbm, "requested"
        return {
            "enabled": True,
            "gate": self.gate,
            "frequency_hz": float(frequency),
            "frequency_ghz": float(frequency) / 1e9,
            "frequency_source": f_source,
            "frequency_requested_hz": float(self.settings.frequency_hz),
            "power_dbm": float(power),
            "power_source": p_source,
            "power_requested_dbm": float(self.settings.power_dbm),
            "rf_on": None if rf is None else bool(rf),
            "rf_state_source": rf_source,
            "phase_deg": int(self.settings.phase_deg),
            "phase_meaning": ("MW on while the reference is high" if self.settings.phase_deg == 0
                              else "MW on while the reference is low"),
            "reference_frequency_hz": self.frequency_hz,
            "period_ns": self.period_ns,
            "reference_channel": self.reference_channel,
            "mw_channel": self.mw_channel,
            "laser_channel": self.laser_channel,
            "laser_held_on": self.laser_channel is not None,
            "quarter_period": bool(self.quarter.enabled),
            "reference_loop": self.pattern(mw_on=self.gate != HELD_OFF).record(),
        }


def laser_on(record):
    """Whether the laser gate was held on (MW chop running) per a record."""
    return bool(record and record.get("enabled") and record.get("laser_held_on"))
