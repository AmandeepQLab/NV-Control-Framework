"""Background subtraction for lock-in bursts (heliCam C4). GUI-free.

A background is the per-pixel time mean of I and Q of one burst taken with
the LED test module's modulation off (SignalGeneratorModulationMode Off,
Heliotis manual 3.5.2.1: only the constant Offset remains; the camera
refuses an amplitude below 1 %, so amplitude 0 is never written) but its DC
level (Offset) kept: the C4's pixel offset depends on the total DC light on each
pixel (Heliotis user manual 3.6.1.2), so the background must see the same
DC light as the bursts it is subtracted from. Subtracting it from a
burst's time means removes the offset FS/2 = 512 and the per-pixel fixed
pattern, leaving the demodulated signal:

    dI = mean_t(I) - I_bg,   dQ = mean_t(Q) - Q_bg,
    R  = sqrt(dI^2 + dQ^2)   (counts),
    phase = atan2(dQ, dI)    (degrees, -180..180).

All four are time-mean based: a signal that rotates in the I/Q plane
during the burst (the LED test beat) averages towards zero.

A background is only valid for bursts taken with the same lock-in settings
(the fixed pattern and the signal scale depend on them): reference source,
frequency, periods per frame, sensitivity and coupling, and with an
External reference also the input and the expected deviation (which sets
the exposure per quarter period); and with the same LED DC level (LED on
or off, and its Offset), since the offset depends on the DC light. The
LED's modulation amplitude and frequency are not compared: removing the
modulation is the point of the background. mismatch() lists what differs;
the window then marks the background stale and does not subtract.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime

import numpy as np

I_MINUS_BACKGROUND = "I - background"
Q_MINUS_BACKGROUND = "Q - background"
AMPLITUDE_R = "Amplitude R = sqrt(dI^2 + dQ^2)"
PHASE_DIQ = "Phase atan2(dQ, dI)"
# Image kinds that need a valid background (the Lock-in Camera window's
# image selector, after analysis.IMAGE_KINDS).
BACKGROUND_KINDS = (I_MINUS_BACKGROUND, Q_MINUS_BACKGROUND, AMPLITUDE_R, PHASE_DIQ)

# (settings key, name shown) compared for every background ...
COMPARED_FIELDS = (
    ("reference_source", "reference"),
    ("reference_frequency_hz", "frequency"),
    ("n_periods", "periods/frame"),
    ("sensitivity", "sensitivity"),
    ("coupling", "coupling"),
)
# ... and in addition when the reference is External.
COMPARED_EXTERNAL_FIELDS = (
    ("reference_input", "reference input"),
    ("expected_deviation_percent", "deviation"),
)

R_PERCENTILES = (5.0, 50.0, 95.0, 99.0)


def _settings_dict(settings):
    if hasattr(settings, "to_dict"):
        return settings.to_dict()
    return dict(settings or {})


def _same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
    return a == b


def led_dc_level(settings):
    """The LED test module's DC level in % of its range (its Offset), or
    None with the LED off. The modulation is not part of it."""
    led = _settings_dict(settings).get("led") or {}
    if not led.get("enabled"):
        return None
    return led.get("offset_percent")


def background_led(led):
    """The LED settings for a background burst: the same LED, DC level
    (Offset) and frequency kept, modulation off (ModulationMode Off; the
    amplitude is left as it is and not written). An LED that is off stays
    off."""
    return replace(led, modulation=False) if led.enabled else led


def mismatch(background_settings, settings):
    """Names of the compared lock-in settings that differ between a
    background's settings and *settings* (LockInSettings or their
    to_dict()); [] when the background applies."""
    bg = _settings_dict(background_settings)
    now = _settings_dict(settings)
    fields = list(COMPARED_FIELDS)
    if bg.get("reference_source") == "External" or now.get("reference_source") == "External":
        fields += list(COMPARED_EXTERNAL_FIELDS)
    differ = [name for key, name in fields if not _same(bg.get(key), now.get(key))]
    if not _same(led_dc_level(bg), led_dc_level(now)):
        differ.append("LED DC level")
    return differ


def settings_text(settings):
    """"Internal 1037 Hz, 10 periods/frame, sensitivity 0.05, AC" (External
    adds the input and deviation)."""
    s = _settings_dict(settings)
    source = s.get("reference_source", "?")
    if source == "External":
        source += f" on {s.get('reference_input', '?')} (deviation {s.get('expected_deviation_percent', '?')} %)"
    frequency = s.get("reference_frequency_hz")
    frequency = "?" if frequency is None else f"{frequency:.4f}".rstrip("0").rstrip(".")
    sensitivity = s.get("sensitivity")
    sensitivity = "?" if sensitivity is None else f"{sensitivity:g}"
    dc = led_dc_level(s)
    led = "LED off" if dc is None else f"LED DC {dc:g} %"
    return (f"{source} {frequency} Hz, {s.get('n_periods', '?')} periods/frame, "
            f"sensitivity {sensitivity}, {s.get('coupling', '?')}, {led}")


@dataclass(frozen=True)
class LockInBackground:
    """Per-pixel time means of a burst taken with the LED modulation off
    (DC level kept)."""

    mean_i: np.ndarray            # float64 [y, x]
    mean_q: np.ndarray            # float64 [y, x]
    settings: dict                # LockInSettings.to_dict() it was taken with
    timestamp: datetime
    frames: int
    read_back: dict = field(default_factory=dict)
    # SignalGeneratorModulationMode read back for the background burst, and
    # the residual modulation amplitude (%) if the mode could not be
    # switched off and the amplitude minimum was used instead (else None).
    led_modulation_mode: str | None = None
    residual_modulation_percent: float | None = None

    @property
    def shape(self):
        return self.mean_i.shape

    def timestamp_text(self):
        return self.timestamp.strftime("%Y-%m-%d %H:%M:%S")

    def label_text(self):
        return f"Background: {self.timestamp_text()}, {settings_text(self.settings)}"

    def metadata(self):
        """For a saved burst's JSON."""
        return {
            "timestamp": self.timestamp.isoformat(timespec="milliseconds"),
            "settings": self.settings,
            "frames": int(self.frames),
            "shape": [int(v) for v in self.shape],
            "read_back": self.read_back,
            "led": ("modulation off (SignalGeneratorModulationMode Off) while the "
                    "background was taken; DC level (offset) and frequency as in "
                    "settings.led" if self.residual_modulation_percent is None else
                    "ModulationMode could not be switched off: the amplitude minimum "
                    f"{self.residual_modulation_percent:g} % was used, so the background "
                    "contains that residual modulation"),
            "led_modulation_mode": self.led_modulation_mode,
            "residual_modulation_percent": self.residual_modulation_percent,
        }


def time_means(i, q):
    """Per-pixel time means of I and Q [frame, y, x], float64."""
    return (np.asarray(i).mean(axis=0, dtype=np.float64),
            np.asarray(q).mean(axis=0, dtype=np.float64))


def background_from(i, q, settings, when=None, read_back=None):
    """A LockInBackground from a burst's I and Q [frame, y, x]."""
    mean_i, mean_q = time_means(i, q)
    read_back = dict(read_back or {})
    return LockInBackground(mean_i=mean_i, mean_q=mean_q, settings=_settings_dict(settings),
                            timestamp=when or datetime.now(), frames=int(np.asarray(i).shape[0]),
                            read_back=read_back,
                            led_modulation_mode=read_back.get("led_modulation_mode"),
                            residual_modulation_percent=read_back.get(
                                "led_residual_amplitude_percent"))


def subtract(mean_i, mean_q, background: LockInBackground):
    """(dI, dQ) = time means minus the background; ValueError on a shape
    mismatch."""
    mean_i = np.asarray(mean_i, dtype=np.float64)
    mean_q = np.asarray(mean_q, dtype=np.float64)
    if mean_i.shape != background.shape or mean_q.shape != background.shape:
        raise ValueError(f"Background shape {background.shape} does not match the "
                         f"burst's {mean_i.shape}")
    return mean_i - background.mean_i, mean_q - background.mean_q


def amplitude(d_i, d_q):
    """R = sqrt(dI^2 + dQ^2), counts."""
    return np.hypot(d_i, d_q)


def phase_degrees(d_i, d_q):
    """atan2(dQ, dI) in degrees, -180..180."""
    return np.degrees(np.arctan2(d_q, d_i))


def background_image(kind, mean_i, mean_q, background):
    """The 2-D image of a BACKGROUND_KINDS entry (float64)."""
    d_i, d_q = subtract(mean_i, mean_q, background)
    if kind == I_MINUS_BACKGROUND:
        return d_i
    if kind == Q_MINUS_BACKGROUND:
        return d_q
    if kind == AMPLITUDE_R:
        return amplitude(d_i, d_q)
    if kind == PHASE_DIQ:
        return phase_degrees(d_i, d_q)
    raise ValueError(f"Unknown background image kind {kind!r}")


def r_statistics(r, percentiles=R_PERCENTILES):
    """Mean and percentiles of R over its finite pixels:
    {"mean", "percentiles": {p: value}, "pixels"}; None without any."""
    values = np.asarray(r, dtype=np.float64).ravel()
    values = values[np.isfinite(values)]
    if values.size == 0:
        return None
    return {
        "mean": float(values.mean()),
        "percentiles": {float(p): float(v)
                        for p, v in zip(percentiles, np.percentile(values, percentiles))},
        "pixels": int(values.size),
    }


def r_statistics_text(stats):
    if stats is None:
        return "— (no finite pixel)"
    parts = ", ".join(f"{p:g} % {v:.2f}" for p, v in stats["percentiles"].items())
    return f"mean {stats['mean']:.2f} counts; percentiles {parts}"
