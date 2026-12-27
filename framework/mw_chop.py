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

FM lock-in (MwChopSettings.mode == MODE_FM, framework/fm_modulation.py):
the same loop, but the MW switch is HIGH all the time and the Pulse
Streamer's analog output A0 ("fmModulation" in pulseGenerator.
analogchannelNames) steps between +V_fm and -V_fm every half period into
the SG386's MOD IN; the SG386 runs external DC FM (TYPE 1, MFNC 5, COUP 1,
FDEV = deviation x 1 V / V_fm, MODL 1), so the carrier alternates between
f + deviation and f - deviation and the camera demodulates
S(f + dev) - S(f - dev). Background: A0 at 0 V (carrier constant, MW on).
Every stop sends MODL 0; the chop mode sends MODL 0 before it starts.
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass

from framework import fm_modulation as fmmod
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
# FM: the MW switch is held on; the gate is A0.
FM_MODULATING = "held on, FM modulating"
FM_HELD = "held on, FM off (A0 0 V, background)"

# Modulation modes.
MODE_CHOP = "chop"
MODE_FM = "fm"
MODES = (MODE_CHOP, MODE_FM)
MODE_TEXT = {MODE_CHOP: "MW on/off chop", MODE_FM: "FM between two slopes"}


@dataclass(frozen=True)
class MwChopSettings:
    enabled: bool = False
    frequency_hz: float = DEFAULT_MW_FREQUENCY_HZ
    power_dbm: float = DEFAULT_MW_POWER_DBM
    phase_deg: int = 0
    mode: str = MODE_CHOP
    fm_deviation_hz: float = fmmod.DEFAULT_DEVIATION_HZ
    fm_amplitude_v: float = fmmod.DEFAULT_AMPLITUDE_V

    @property
    def fm(self):
        return self.mode == MODE_FM

    @property
    def fdev_hz(self):
        """The SG386's FDEV for FM (deviation at +-1 V on MOD IN)."""
        return fmmod.fdev_setting_hz(self.fm_deviation_hz, self.fm_amplitude_v)

    def to_dict(self):
        d = asdict(self)
        if self.fm:
            d["fm_fdev_setting_hz"] = self.fdev_hz
        return d

    def text(self):
        """"2.871354 GHz, -10.0 dBm, phase 0°" (chop) or "FM ±8.061 MHz
        (A0 ±1 V), 2.871354 GHz, -10.0 dBm, phase 0°"."""
        base = (f"{self.frequency_hz / 1e9:.6f} GHz, {self.power_dbm:.1f} dBm, "
                f"phase {self.phase_deg}°")
        if self.fm:
            return (f"FM ±{self.fm_deviation_hz / 1e6:.4g} MHz (A0 ±{self.fm_amplitude_v:g} V), "
                    + base)
        return base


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
    if settings.mode not in MODES:
        return f"Unknown MW modulation mode {settings.mode!r}."
    if settings.fm:
        return fmmod.fm_problem(settings.fm_deviation_hz, settings.fm_amplitude_v, [f])
    return None


def fm_unavailable_reason(microwave, analog_channel_map):
    """Why the FM mode can't run (beyond unavailable_reason()), or None."""
    if (analog_channel_map or {}).get(fmmod.FM_CHANNEL_NAME) is None:
        return (f"No \"{fmmod.FM_CHANNEL_NAME}\" analog channel: add \"{fmmod.FM_CHANNEL_NAME}\" "
                "with the analog output wired to the SG386's rear-panel MOD IN (0 for A0) "
                "to pulseGenerator.analogchannelNames / analogchannelValues in "
                "setupInfo.json.")
    if microwave is not None and not fmmod.supports_fm(microwave):
        return "The microwave driver has no FM commands."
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
    if record.get("mode") == MODE_FM:
        return _fm_record_text(record)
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


def _fm_record_text(record):
    def value(key, fmt):
        v = record.get(key)
        return "?" if v is None else format(v, fmt)
    def src(key):
        return " (read back)" if record.get(key) == "read back" else " (requested)"
    rf = record.get("rf_on")
    rf_text = "?" if rf is None else ("on" if rf else "OFF")
    laser = record.get("laser_channel")
    laser_text = f"laser ch{laser} held on" if laser is not None else "no laser channel"
    a0 = ("A0 0 V (background)" if record.get("gate") == FM_HELD
          else f"A0 ±{value('fm_amplitude_v', 'g')} V")
    return (f"MW FM on: {value('frequency_ghz', '.6f')} GHz{src('frequency_source')}, "
            f"{value('power_dbm', '.1f')} dBm{src('power_source')}, RF {rf_text}, "
            f"FM ±{value('fm_deviation_mhz', '.6g')} MHz via {a0} on "
            f"A{record.get('fm_channel')}, {fmmod.read_back_text(record.get('sg386_modulation'))}, "
            f"phase {record.get('phase_deg')}°, MW switch ch{record.get('mw_channel')} held on, "
            f"{laser_text}")


class MwChop:
    """One MW chop: SG386 CW + the Pulse Streamer pattern. The window
    builds one per "Run reference" and drops it at "Stop reference"."""

    def __init__(self, microwave, pulse, channel_map, settings: MwChopSettings,
                 quarter: QuarterPeriodSettings = None, analog_channel_map=None):
        self.microwave = microwave
        self.pulse = pulse
        self.settings = settings
        # FM: the analog channel into the SG386's MOD IN (None in chop mode).
        self.fm_channel = ((analog_channel_map or {}).get(fmmod.FM_CHANNEL_NAME)
                           if settings.fm else None)
        # SG386 modulation read back after configuring (FM) / MODL 0 (chop).
        self.modulation_read_back = None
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
            laser_channel=self.laser_channel, phase_deg=self.settings.phase_deg, mw_on=mw_on,
            fm_channel=self.fm_channel,
            fm_volts=self.settings.fm_amplitude_v if self.settings.fm else None)

    @property
    def fm(self):
        return self.settings.fm

    @property
    def pass_ns(self):
        """Length of one looped pass (P, or N x P with quarter-period)."""
        return self.pattern().length_ns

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
        if self.fm:
            reason = fm_unavailable_reason(self.microwave,
                                           {fmmod.FM_CHANNEL_NAME: self.fm_channel})
            if reason:
                raise RuntimeError(reason)
        self.period_ns = period_for(reference_frequency_hz, self.quarter.enabled)
        pattern = self.pattern()   # checks channels and start trigger before anything is sent
        try:
            self.microwave.set_frequency(float(self.settings.frequency_hz))
            self.microwave.set_power(float(self.settings.power_dbm))
            if self.fm:
                fmmod.configure_fm(self.microwave, self.settings.fdev_hz)
                self.modulation_read_back = fmmod.read_modulation(self.microwave)
                problem = fmmod.fm_read_back_problem(self.modulation_read_back,
                                                     self.settings.fdev_hz)
                if problem:
                    raise RuntimeError(f"SG386 FM not configured as requested: {problem}")
                LOGGER.info("SG386 external FM configured: %s",
                            fmmod.read_back_text(self.modulation_read_back))
            else:
                # Chop mode: no FM left from a previous session.
                if fmmod.modulation_off(self.microwave, "before the MW chop") is False:
                    raise RuntimeError("SG386 MODL 0 failed before the MW chop")
                self.modulation_read_back = fmmod.read_modulation(self.microwave)
            self.microwave.rf_on()
            pattern.start(self.pulse)
        except Exception:
            LOGGER.error("Starting the MW %s failed; switching RF off again",
                         "FM" if self.fm else "chop")
            self._stop_steps()
            raise
        self.active = True
        self.gate = FM_MODULATING if self.fm else CHOPPING
        LOGGER.info("MW %s started: %s, reference %.4f Hz on ch%s, MW switch ch%s%s, "
                    "laser %s%s", "FM" if self.fm else "chop", self.settings.text(),
                    self.frequency_hz, self.reference_channel, self.mw_channel,
                    f" held on, FM on A{self.fm_channel}" if self.fm else "",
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
        if fmmod.modulation_off(self.microwave, "MW modulation stopped") is False:
            problems.append("SG386 MODL 0 failed")
        return problems

    def stop(self):
        """Loop off (MW switch and laser LOW, relays held), RF off. Returns
        the problems ([] if none); each step is attempted."""
        problems = self._stop_steps()
        self.active = False
        self.gate = None
        rf, _ = _read(self.microwave, "is_rf_on")
        modl = fmmod.read_modulation(self.microwave).get("MODL")
        LOGGER.info("MW %s stopped: loop ended, RF %s, MODL %s", "FM" if self.fm else "chop",
                    "?" if rf is None else ("still ON" if rf else "off (read back)"),
                    "?" if modl is None else f"{modl} (read back)")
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
        fmmod.modulation_off(self.microwave, "the loop was replaced")

    # ---- background -------------------------------------------------------

    def gate_off(self):
        """Chop: MW switch held LOW, reference and laser unchanged. FM: A0
        at 0 V (carrier constant, MW still on)."""
        self.pattern(mw_on=False).start(self.pulse)
        if self.fm:
            self.gate = FM_HELD
            LOGGER.info("MW FM: A0 held at 0 V for the background (carrier %.6f GHz "
                        "constant, MW on; reference %.4f Hz still running)",
                        self.settings.frequency_hz / 1e9, self.frequency_hz)
            return
        self.gate = HELD_OFF
        LOGGER.info("MW chop: MW switch held off for the background (reference "
                    "%.4f Hz still running)", self.frequency_hz)

    def gate_on(self):
        """The modulation again (after gate_off())."""
        self.pattern(mw_on=True).start(self.pulse)
        if self.fm:
            self.gate = FM_MODULATING
            LOGGER.info("MW FM: A0 ±%g V restored after the background (phase %d°)",
                        self.settings.fm_amplitude_v, self.settings.phase_deg)
            return
        self.gate = CHOPPING
        LOGGER.info("MW chop: chop restored after the background (MW switch ch%s, "
                    "phase %d°)", self.mw_channel, self.settings.phase_deg)

    @property
    def held_off(self):
        """The modulation is held off for a background."""
        return self.gate in (HELD_OFF, FM_HELD)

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
        record = {
            "enabled": True,
            "mode": self.settings.mode,
            "mode_text": MODE_TEXT[self.settings.mode],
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
            "reference_loop": self.pattern(mw_on=not self.held_off).record(),
            "sg386_modulation": fmmod.read_modulation(self.microwave),
        }
        if self.fm:
            record.update({
                "phase_meaning": ("f + deviation (A0 +V) while the reference is high"
                                  if self.settings.phase_deg == 0 else
                                  "f - deviation (A0 -V) while the reference is high"),
                "fm_deviation_hz": float(self.settings.fm_deviation_hz),
                "fm_deviation_mhz": float(self.settings.fm_deviation_hz) / 1e6,
                "fm_amplitude_v": float(self.settings.fm_amplitude_v),
                "fm_fdev_setting_hz": float(self.settings.fdev_hz),
                "fm_channel": self.fm_channel,
                "fm_signal": "S(f + deviation) - S(f - deviation) (phase 0°)",
                "fm_wiring": "Pulse Streamer analog A%s -> SG386 rear-panel MOD IN "
                             "(+-1 V = FDEV)" % self.fm_channel,
            })
        return record


def modulation_of(record):
    """"chop" / "fm" of a record with the modulation on, else None (old
    records without "mode" were chop)."""
    if not record or not record.get("enabled"):
        return None
    return record.get("mode") or MODE_CHOP


def modulation_record(record):
    """The MW modulation of a burst / sweep for metadata: "mode" ("chop",
    "fm" or None), and in FM the deviation, V_fm, FDEV, the A0 channel;
    always the SG386 modulation read-back (MODL/TYPE/MFNC/FDEV/COUP)."""
    mode = modulation_of(record)
    out = {"mode": mode, "mode_text": MODE_TEXT.get(mode, "MW modulation off")}
    if mode == MODE_FM:
        out.update({
            "fm_deviation_hz": record.get("fm_deviation_hz"),
            "fm_amplitude_v": record.get("fm_amplitude_v"),
            "fm_fdev_setting_hz": record.get("fm_fdev_setting_hz"),
            "fm_channel": record.get("fm_channel"),
            "fm_driven": record.get("gate") == FM_MODULATING,
            "signal": "S(f + deviation) - S(f - deviation) at the carrier f (phase 0°)",
        })
    out["sg386_modulation"] = (record or {}).get("sg386_modulation")
    return out


def laser_on(record):
    """Whether the laser gate was held on (MW chop running) per a record."""
    return bool(record and record.get("enabled") and record.get("laser_held_on"))
