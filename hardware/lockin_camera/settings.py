"""Lock-in camera settings, their validation, and timing formulas.

GUI-free and shared by the driver (heliCam_c4.py), the simulator
(sim_lockin_camera.py) and the Lock-in Camera window. Feature names and
ranges are from the Heliotis feature description (C4Utility 1.11.0,
doc/ftrDesc) and the heliCam C4 user manual.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, replace

from hardware.pulse_streamer.loop_sequence import (
    START_TRIGGER_DIVIDER_DEFAULT,
    START_TRIGGER_OFFSET_DEFAULT_NS,
    quarter_period_ns,
    start_trigger_problem,
)

# Output format: 10-bit I and Q (the "% 2**15 // 4" conversion).
FULL_SCALE = 1023
HALF_SCALE = 512           # FS/2: where I and Q sit with no AC signal

# Reference frequency (user manual: internal 305 Hz - 135 kHz, external
# up to 135 kHz; RTIO6/7 only below 10 kHz).
INTERNAL_REFERENCE_MIN_HZ = 305.0
REFERENCE_MAX_HZ = 135_000.0
RTIO_REFERENCE_MAX_HZ = 10_000.0
BURST_FRAMES_MIN = 4
BURST_FRAMES_MAX = 900
# Frame-rate limit of the C4 (Heliotis c4DemodAdvanced notebook): above it
# the camera transfers no data and the fetch times out.
FRAME_RATE_LIMIT_HZ = 4960.0

REFERENCE_SOURCES = ("Internal", "External")
COUPLINGS = ("AC", "DC")
REFERENCE_INPUTS = ("FI2", "FI3", "RTIO6", "RTIO7")
# RecordingStart trigger: None = Off (recording starts right after the
# software FrameStart), else the input whose first rising edge starts it.
RECORDING_TRIGGER_INPUTS = (None, "FI2", "FI3", "RTIO6", "RTIO7")
# How the recording trigger in a read-back dict is known
# ("recording_trigger_kind"): read from the camera's TriggerMode /
# TriggerSource[RecordingStart], or only the value that was requested,
# because the camera's could not be read.
RECORDING_TRIGGER_READ_BACK = "read back"
RECORDING_TRIGGER_REQUESTED = "requested"

# LockInReferenceFrequencyScaler values (Heliotis feature description).
SCALER_OFF = "Off"
SCALER_DIVIDE_BY_4 = "DivideBy4"
# Quarter-period triggering's fixed camera inputs: the 4 x f_ref reference
# (Pulse Streamer "lockInReference") on FI2, the recording start trigger
# (Pulse Streamer "lockInStartTrigger") on FI3.
QUARTER_PERIOD_REFERENCE_INPUT = "FI2"
QUARTER_PERIOD_RECORDING_INPUT = "FI3"
# LockInReferenceTimeShift range (µs), as heliViewer offers it.
TIME_SHIFT_MIN_US = 0.0
TIME_SHIFT_MAX_US = 489.6


def triggering_text(read_back: dict) -> str:
    """"scaler DivideBy4, time shift 0 µs, RecordingStart On FI3 RisingEdge,
    start trigger N 8, t_off 60 µs" from a read-back dict ("?" for a value
    that could not be read). The start trigger part only in quarter-period
    mode (it comes from the Pulse Streamer, not the camera)."""
    rb = read_back or {}

    def value(key, fmt="{}"):
        v = rb.get(key)
        return "?" if v is None else fmt.format(v)

    text = (f"scaler {value('reference_frequency_scaler')}, time shift "
            f"{value('reference_time_shift_us', '{:g}')} µs, RecordingStart "
            f"{value('recording_trigger_mode')}")
    if rb.get("recording_trigger_mode") == "On":
        text += f" {value('recording_trigger_source')} {value('recording_trigger_activation')}"
    if rb.get("quarter_period"):
        text += (f", start trigger N {value('start_trigger_divider')}, t_off "
                 f"{value('start_trigger_offset_ns', '{:g}')} ns")
    return text


def recording_trigger_text(read_back: dict) -> str:
    """"recording trigger FI2" / "recording trigger off", with
    " (requested)" when the camera's value could not be read back.
    Whether a burst started on a reference edge (phase-locked) or right
    after the software trigger."""
    rb = read_back or {}
    if "recording_trigger" not in rb:
        return "recording trigger ?"
    text = f"recording trigger {rb.get('recording_trigger') or 'off'}"
    if rb.get("recording_trigger_kind") == RECORDING_TRIGGER_REQUESTED:
        text += " (requested)"
    return text


def reference_text(read_back: dict) -> str:
    """"External on FI2" / "Internal" from a read-back dict."""
    rb = read_back or {}
    text = str(rb.get("reference_source") or "?")
    if rb.get("reference_input"):
        text += f" on {rb['reference_input']}"
    return text


class LockInCameraError(RuntimeError):
    """A lock-in camera command failed."""


class LockInTimeout(LockInCameraError):
    """No burst arrived within the fetch timeout."""


def is_invalid_handle(error):
    """The GenTL handle to the camera is no longer valid (rig 2026-12-27:
    InvalidHandleException "WriteRemoteMemory failed", ID -1006, on the stop
    after a burst that timed out mid-sweep): nothing more can be written to
    the device until it is released and opened again."""
    text = f"{type(error).__name__} {error}"
    return ("invalidhandle" in type(error).__name__.lower()
            or "WriteRemoteMemory failed" in text or "(ID: -1006)" in text)


@dataclass(frozen=True)
class LedSettings:
    """The Heliotis LED test module, driven by the camera's own signal
    generator (commissioning only; LightController0)."""

    enabled: bool = False
    frequency_hz: float = 1027.0
    amplitude_percent: float = 10.0
    offset_percent: float = 20.0
    # False: SignalGeneratorModulationMode Off, "the oscillating portion is
    # disabled such that only a constant, non-zero Offset remains" (Heliotis
    # user manual 3.5.2.1); the amplitude is then not written. Used for the
    # background burst. The camera refuses an amplitude below 1 %, so an
    # amplitude of 0 can never switch the modulation off.
    modulation: bool = True


# The LED generator's nodes, per LedSettings field (their ranges are read
# from the camera at connect: NodeLimits).
LED_NODES = {
    "amplitude_percent": "SignalGeneratorAmplitude",
    "offset_percent": "SignalGeneratorOffset",
    "frequency_hz": "SignalGeneratorFrequency",
}
LED_FIELD_TEXT = {
    "amplitude_percent": ("LED amplitude", "%"),
    "offset_percent": ("LED offset", "%"),
    "frequency_hz": ("LED frequency", "Hz"),
}


@dataclass(frozen=True)
class NodeLimits:
    """A camera node's range as the camera reports it (min, max, and the
    increment if the node has one)."""

    minimum: float
    maximum: float
    increment: float | None = None

    def contains(self, value) -> bool:
        return self.minimum <= float(value) <= self.maximum


def led_problem(led: LedSettings, limits: dict | None) -> str | None:
    """Why *led* can't be written to a camera with these node *limits*
    ({LedSettings field: NodeLimits}), or None. Only fields that would be
    written are checked: nothing with the LED off, no amplitude with the
    modulation off."""
    if not led.enabled or not limits:
        return None
    fields = ["offset_percent", "frequency_hz"]
    if led.modulation:
        fields.insert(0, "amplitude_percent")
    for name in fields:
        limit = limits.get(name)
        value = getattr(led, name)
        if limit is None:
            continue
        if not math.isfinite(float(value)) or not limit.contains(value):
            text, unit = LED_FIELD_TEXT[name]
            return (f"{text} {value:g} {unit} is outside the camera's range "
                    f"{limit.minimum:g}-{limit.maximum:g} {unit} ({LED_NODES[name]}); "
                    "not sent to the camera.")
    return None


def validate_led(led: LedSettings, limits: dict | None) -> None:
    """Raise ValueError (nothing is written) for an LED setting outside the
    camera's node ranges."""
    problem = led_problem(led, limits)
    if problem:
        raise ValueError(problem)


@dataclass(frozen=True)
class QuarterPeriodSettings:
    """Quarter-period triggering (slip-free, deterministic lock-in phase).

    On: the Pulse Streamer's reference channel carries a 4 x f_ref square
    wave into FI2 and the camera divides it by 4
    (LockInReferenceFrequencyScaler = DivideBy4), so it synthesises no
    frequency of its own and the demodulation does not slip; the Pulse
    Streamer's "lockInStartTrigger" channel (into FI3) is a square wave of
    period divider x P (P = 1/f_ref), rising *offset_ns* after the pattern's
    start, and starts each recording (RecordingStart on FI3), so every burst
    starts in the same quadrant. Verified in heliViewer on 2026-12-22."""

    enabled: bool = False
    divider: int = START_TRIGGER_DIVIDER_DEFAULT
    offset_ns: int = START_TRIGGER_OFFSET_DEFAULT_NS

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class LockInSettings:
    """One lock-in configuration (the camera's "target" values)."""

    reference_source: str = "Internal"
    reference_frequency_hz: float = 1037.0
    n_periods: int = 10
    blank_periods: int = 0
    burst_frames: int = 20
    sensitivity: float = 0.05
    coupling: str = "AC"
    expected_deviation_percent: int = 2
    reference_input: str = "FI2"
    recording_trigger: str | None = None
    fetch_timeout_s: float = 10.0
    settle_s: float = 2.5
    led: LedSettings = field(default_factory=LedSettings)
    # LockInReferenceTimeShift (µs), written in every mode.
    time_shift_us: float = 0.0
    quarter_period: QuarterPeriodSettings = field(default_factory=QuarterPeriodSettings)

    @property
    def external(self) -> bool:
        return self.reference_source == "External"

    @property
    def scaler(self) -> str:
        """LockInReferenceFrequencyScaler to write."""
        return SCALER_DIVIDE_BY_4 if self.quarter_period.enabled else SCALER_OFF

    def with_quarter_period(self, enabled=True, **changes) -> "LockInSettings":
        """These settings with quarter-period triggering on (its fixed inputs:
        External reference on FI2, recording trigger FI3) or off (the rest
        unchanged)."""
        quarter = replace(self.quarter_period, enabled=bool(enabled), **changes)
        if not enabled:
            return replace(self, quarter_period=quarter)
        return replace(self, quarter_period=quarter, reference_source="External",
                       reference_input=QUARTER_PERIOD_REFERENCE_INPUT,
                       recording_trigger=QUARTER_PERIOD_RECORDING_INPUT)

    def with_led(self, **changes) -> "LockInSettings":
        return replace(self, led=replace(self.led, **changes))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_config(cls, defaults: dict | None) -> "LockInSettings":
        """From setupInfo.json lockInCamera.defaults (missing keys: class
        defaults); referenceInput / recordingTriggerInput may come from the
        section itself, see HardwareManager."""
        d = dict(defaults or {})
        base = cls()
        return cls(
            reference_source=str(d.get("referenceSource", base.reference_source)),
            reference_frequency_hz=float(d.get("referenceFrequencyHz", base.reference_frequency_hz)),
            n_periods=int(d.get("timeConstantNPeriods", base.n_periods)),
            blank_periods=int(d.get("blankDurationNPeriods", base.blank_periods)),
            burst_frames=int(d.get("burstFrameCount", base.burst_frames)),
            sensitivity=float(d.get("sensitivity", base.sensitivity)),
            coupling=str(d.get("coupling", base.coupling)),
            expected_deviation_percent=int(
                d.get("expectedFrequencyDeviationPercent", base.expected_deviation_percent)),
            reference_input=str(d.get("referenceInput", base.reference_input)),
            recording_trigger=d.get("recordingTriggerInput", base.recording_trigger),
            fetch_timeout_s=float(d.get("fetchTimeoutS", base.fetch_timeout_s)),
            settle_s=float(d.get("settleS", base.settle_s)),
        )


def frame_periods(settings: LockInSettings) -> int:
    """Reference periods per frame: demodulated + blank (+1 with AC
    coupling, whose first period per frame measures the background)."""
    return settings.n_periods + settings.blank_periods + (1 if settings.coupling == "AC" else 0)


def nominal_frame_period_s(settings: LockInSettings, reference_hz: float) -> float:
    """(NP + NB [+1 AC]) / f_ref. A nominal value: at the rig an external-
    reference frame was found to last slightly longer, so measure it before
    relying on it (CLAUDE.md)."""
    return frame_periods(settings) / float(reference_hz)


def frame_rate_problem(settings: LockInSettings, limit_hz: float = FRAME_RATE_LIMIT_HZ):
    """The vendor's frame-rate check (c4DemodAdvanced; user manual ch. 3).
    Returns a message if the settings would exceed the camera's frame rate
    (it then sends no data), else None."""
    n = settings.n_periods + settings.blank_periods - 0.5
    ac = 1 if settings.coupling == "AC" else 0
    dev = settings.expected_deviation_percent / 100.0 if settings.external else 0.0
    left = (n + ac) / (settings.reference_frequency_hz * (1 + dev)) - n * 6.3e-6
    if left > 1.0 / limit_hz:
        return None
    return (f"Frame rate too high: {settings.reference_frequency_hz:g} Hz with "
            f"{settings.n_periods} + {settings.blank_periods} periods per frame "
            f"exceeds the camera's {limit_hz:g} frames/s limit (it would send no "
            "data). Use more periods per frame or a lower reference frequency.")


def validate(settings: LockInSettings) -> None:
    """Raise ValueError for a setting the camera can't take."""
    s = settings
    if s.reference_source not in REFERENCE_SOURCES:
        raise ValueError(f"Reference source must be one of {REFERENCE_SOURCES}, not {s.reference_source!r}")
    f = s.reference_frequency_hz
    if not math.isfinite(f) or f <= 0:
        raise ValueError(f"Reference frequency must be a positive number, not {f!r}")
    if f > REFERENCE_MAX_HZ:
        raise ValueError(f"Reference frequency {f:g} Hz is above the camera's {REFERENCE_MAX_HZ:g} Hz")
    if not s.external and f < INTERNAL_REFERENCE_MIN_HZ:
        raise ValueError(f"Internal reference frequency {f:g} Hz is below {INTERNAL_REFERENCE_MIN_HZ:g} Hz")
    if not 1 <= s.n_periods <= 100:
        raise ValueError(f"Periods per frame must be 1-100, not {s.n_periods}")
    if not 0 <= s.blank_periods <= 100:
        raise ValueError(f"Blank periods must be 0-100, not {s.blank_periods}")
    if not BURST_FRAMES_MIN <= s.burst_frames <= BURST_FRAMES_MAX or s.burst_frames % 2:
        raise ValueError(f"Frames per burst must be even and {BURST_FRAMES_MIN}-{BURST_FRAMES_MAX}, "
                         f"not {s.burst_frames}")
    if not 0.0 <= s.sensitivity <= 1.0:
        raise ValueError(f"Sensitivity must be 0-1, not {s.sensitivity}")
    if s.coupling not in COUPLINGS:
        raise ValueError(f"Coupling must be AC or DC, not {s.coupling!r}")
    if not 0 <= s.expected_deviation_percent <= 100:
        raise ValueError(f"Expected deviation must be 0-100 %, not {s.expected_deviation_percent}")
    if s.reference_input not in REFERENCE_INPUTS:
        raise ValueError(f"Reference input must be one of {REFERENCE_INPUTS}, not {s.reference_input!r}")
    if s.external and s.reference_input.startswith("RTIO") and f >= RTIO_REFERENCE_MAX_HZ:
        raise ValueError(f"{s.reference_input} works only below {RTIO_REFERENCE_MAX_HZ:g} Hz; use FI2")
    if s.recording_trigger not in RECORDING_TRIGGER_INPUTS:
        raise ValueError(f"Recording trigger must be one of {RECORDING_TRIGGER_INPUTS}, "
                         f"not {s.recording_trigger!r}")
    if not s.fetch_timeout_s > 0:
        raise ValueError("Fetch timeout must be positive")
    if s.settle_s < 0:
        raise ValueError("Settle time must not be negative")
    shift = s.time_shift_us
    if (not isinstance(shift, (int, float)) or not math.isfinite(shift)
            or not TIME_SHIFT_MIN_US <= shift <= TIME_SHIFT_MAX_US):
        raise ValueError(f"Reference time shift must be {TIME_SHIFT_MIN_US:g}-"
                         f"{TIME_SHIFT_MAX_US:g} µs, not {shift!r}")
    problem = quarter_period_problem(s)
    if problem:
        raise ValueError(problem)
    problem = frame_rate_problem(s)
    if problem:
        raise ValueError(problem)


def quarter_period_problem(settings: LockInSettings):
    """Why the quarter-period settings can't be used, or None (also None
    with the mode off)."""
    q = settings.quarter_period
    if not q.enabled:
        return None
    if not settings.external:
        return ("Quarter-period triggering needs an External reference (the camera "
                "divides the Pulse Streamer's 4 x f_ref square wave by 4).")
    if settings.reference_input != QUARTER_PERIOD_REFERENCE_INPUT:
        return (f"Quarter-period triggering takes the reference on "
                f"{QUARTER_PERIOD_REFERENCE_INPUT}, not {settings.reference_input}.")
    if settings.recording_trigger != QUARTER_PERIOD_RECORDING_INPUT:
        return (f"Quarter-period triggering starts the recording on "
                f"{QUARTER_PERIOD_RECORDING_INPUT} (the Pulse Streamer's start trigger), "
                f"not {settings.recording_trigger or 'off'}.")
    try:
        period = quarter_period_ns(settings.reference_frequency_hz)
    except ValueError as error:
        return str(error)
    return start_trigger_problem(period, q.divider, q.offset_ns)


def no_reference_message(settings: LockInSettings, timeout_s: float) -> str:
    """The timeout message: in External mode the usual cause is a missing
    reference (the camera then waits and sends nothing)."""
    if settings.external:
        return (f"No lock-in data within {timeout_s:g} s: no reference on "
                f"{settings.reference_input}? The camera waits for the external "
                "reference and sends nothing without it (is the Pulse Streamer "
                "reference running? cable/level at the input?)")
    return (f"No lock-in data within {timeout_s:g} s with the internal reference "
            "(frame-rate violation, or a camera/network problem; see the log)")
