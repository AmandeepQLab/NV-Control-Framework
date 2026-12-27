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
frequency, periods per frame, sensitivity, coupling and frames per burst,
quarter-period triggering on/off and its start-trigger divider N, the
reference time shift, and with an
External reference also the input and the expected deviation (which sets
the exposure per quarter period); and with the same LED DC level (LED on
or off, and its Offset), since the offset depends on the DC light. The
LED's modulation amplitude and frequency are not compared: removing the
modulation is the point of the background. mismatch() lists what differs;
the window then marks the background stale and does not subtract.

With MW chop running (framework/mw_chop.py) the background is taken with
the MW switch held off instead (reference and laser unchanged), and with the
LED's modulation off too if the LED is on; `method` records which
("MW chop off", "LED modulation off", both, or "no modulation source").
The laser gate (held on by the MW chop) changes the DC light like the LED's
offset, so mismatch() also compares it when the caller passes it.

In the FM lock-in mode (framework/fm_modulation.py) the background is taken
with A0 at 0 V: the carrier constant and the MW on ("FM off (A0 0 V, MW
on)"). The MW is on for an FM background and off for a chop background,
which changes the DC fluorescence, so mismatch() also compares the
modulation mode ("MW modulation (chop / FM)") when the caller passes it.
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
    ("burst_frames", "frames"),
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


def quarter_period_on(settings):
    """Quarter-period triggering on (False for settings saved before it
    existed)."""
    return bool((_settings_dict(settings).get("quarter_period") or {}).get("enabled"))


def start_trigger_divider(settings):
    """The start-trigger divider N with quarter-period triggering on, else
    None."""
    if not quarter_period_on(settings):
        return None
    return (_settings_dict(settings).get("quarter_period") or {}).get("divider")


def time_shift_us(settings):
    """LockInReferenceTimeShift in µs (0 for settings saved before it existed)."""
    return float(_settings_dict(settings).get("time_shift_us") or 0.0)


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


# How a background removed the modulation (LockInBackground.method).
METHOD_MW_CHOP_OFF = "MW chop off"
METHOD_LED_MODULATION_OFF = "LED modulation off"
METHOD_BOTH = "MW chop off, LED modulation off"
METHOD_NONE = "no modulation source (LED off, no MW chop)"
METHOD_FM_OFF = "FM off (A0 0 V, MW on)"
METHOD_FM_BOTH = "FM off (A0 0 V, MW on), LED modulation off"


def background_method(mw_chop_running, led_enabled, fm=False):
    if mw_chop_running and fm:
        return METHOD_FM_BOTH if led_enabled else METHOD_FM_OFF
    if mw_chop_running:
        return METHOD_BOTH if led_enabled else METHOD_MW_CHOP_OFF
    return METHOD_LED_MODULATION_OFF if led_enabled else METHOD_NONE


def mismatch(background_settings, settings, background_laser=None, laser=None,
             background_modulation=False, modulation=False):
    """Names of the compared lock-in settings that differ between a
    background's settings and *settings* (LockInSettings or their
    to_dict()); [] when the background applies. With both *background_laser*
    and *laser* given (laser gate held on by the MW chop, True/False), a
    difference is listed as "laser (MW chop)". With both
    *background_modulation* and *modulation* given ("chop" / "fm"), a
    difference is listed as "MW modulation (chop / FM)" (modulation on vs
    off is the laser comparison's)."""
    bg = _settings_dict(background_settings)
    now = _settings_dict(settings)
    fields = list(COMPARED_FIELDS)
    if bg.get("reference_source") == "External" or now.get("reference_source") == "External":
        fields += list(COMPARED_EXTERNAL_FIELDS)
    differ = [name for key, name in fields if not _same(bg.get(key), now.get(key))]
    # Both change the demodulation phase (DivideBy4 vs the camera's own
    # reference; the time shift moves the demodulation window).
    if quarter_period_on(bg) != quarter_period_on(now):
        differ.append("quarter-period triggering")
    elif not _same(start_trigger_divider(bg), start_trigger_divider(now)):
        differ.append("start-trigger divider N")
    if not _same(time_shift_us(bg), time_shift_us(now)):
        differ.append("reference time shift")
    if not _same(led_dc_level(bg), led_dc_level(now)):
        differ.append("LED DC level")
    if background_laser is not None and laser is not None and bool(background_laser) != bool(laser):
        differ.append("laser (MW chop)")
    if background_modulation and modulation and background_modulation != modulation:
        differ.append("MW modulation (chop / FM)")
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
    text = (f"{source} {frequency} Hz, {s.get('n_periods', '?')} periods/frame, "
            f"sensitivity {sensitivity}, {s.get('coupling', '?')}, {led}")
    if quarter_period_on(s):
        text += ", quarter-period triggering"
    if time_shift_us(s):
        text += f", time shift {time_shift_us(s):g} µs"
    return text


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
    # How the modulation was removed (METHOD_*), and the MW chop state
    # during the background burst (framework/mw_chop.py record; enabled
    # False without MW chop).
    method: str = METHOD_LED_MODULATION_OFF
    mw_chop: dict = field(default_factory=dict)

    @property
    def laser_on(self):
        return bool(self.mw_chop.get("enabled") and self.mw_chop.get("laser_held_on"))

    @property
    def shape(self):
        return self.mean_i.shape

    def timestamp_text(self):
        return self.timestamp.strftime("%Y-%m-%d %H:%M:%S")

    def label_text(self):
        mw = ""
        if self.mw_chop.get("enabled"):
            mw = (", FM off for it (A0 0 V, MW on, laser on)"
                  if self.mw_chop.get("mode") == "fm" else ", MW chop off for it (laser on)")
        return f"Background: {self.timestamp_text()}, {settings_text(self.settings)}{mw}"

    def metadata(self):
        """For a saved burst's JSON."""
        led_on = bool((self.settings.get("led") or {}).get("enabled"))
        if not led_on:
            led_text = "LED off"
        elif self.residual_modulation_percent is None:
            led_text = ("modulation off (SignalGeneratorModulationMode Off) while the "
                        "background was taken; DC level (offset) and frequency as in "
                        "settings.led")
        else:
            led_text = ("ModulationMode could not be switched off: the amplitude minimum "
                        f"{self.residual_modulation_percent:g} % was used, so the background "
                        "contains that residual modulation")
        return {
            "background": self.method,
            "mw_chop": dict(self.mw_chop),
            "timestamp": self.timestamp.isoformat(timespec="milliseconds"),
            "settings": self.settings,
            "frames": int(self.frames),
            "shape": [int(v) for v in self.shape],
            "read_back": self.read_back,
            "led": led_text,
            "led_modulation_mode": self.led_modulation_mode,
            "residual_modulation_percent": self.residual_modulation_percent,
        }


def time_means(i, q):
    """Per-pixel time means of I and Q [frame, y, x], float64."""
    return (np.asarray(i).mean(axis=0, dtype=np.float64),
            np.asarray(q).mean(axis=0, dtype=np.float64))


def background_from(i, q, settings, when=None, read_back=None, method=None, mw_chop=None):
    """A LockInBackground from a burst's I and Q [frame, y, x]. *method*
    defaults to "LED modulation off" with the LED on, else "no modulation
    source"."""
    if method is None:
        led = _settings_dict(settings).get("led") or {}
        method = background_method(False, bool(led.get("enabled")))
    mean_i, mean_q = time_means(i, q)
    read_back = dict(read_back or {})
    return LockInBackground(mean_i=mean_i, mean_q=mean_q, settings=_settings_dict(settings),
                            timestamp=when or datetime.now(), frames=int(np.asarray(i).shape[0]),
                            read_back=read_back,
                            led_modulation_mode=read_back.get("led_modulation_mode"),
                            residual_modulation_percent=read_back.get(
                                "led_residual_amplitude_percent"),
                            method=method, mw_chop=dict(mw_chop or {"enabled": False}))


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


# ---------------------------------------------------------------------------
# Per-frame ROI series (the Lock-in Camera window's "ROI phase per frame")
# ---------------------------------------------------------------------------

ROI_FRAMES_DESCRIPTION = {
    "frame_index": "frame number in the burst, 0-based",
    "frame_time_s": "nominal frame start time, s: frame_index * frame_period_s",
    "roi_dI": "counts: ROI mean of I(frame) - I_bg",
    "roi_dQ": "counts: ROI mean of Q(frame) - Q_bg",
    "phase_deg": "degrees, atan2(roi_dQ, roi_dI), wrapped to -180..180 (not unwrapped)",
    "magnitude": "counts, sqrt(roi_dI^2 + roi_dQ^2): the magnitude of the ROI-mean "
                 "vector, not the ROI mean of R",
    "roi_px": "[x0, y0, x1, y1) image pixels, x = column",
}


def roi_frame_series(i, q, background: LockInBackground, roi, frame_period_s=None):
    """Per frame, the ROI means of dI = I - I_bg and dQ = Q - Q_bg, and
    from them phase atan2(dQ, dI) (degrees, -180..180) and magnitude.

    *i*, *q*: [frame, y, x]; *roi*: (x0, y0, x1, y1) image pixels, x =
    column, end exclusive (clipped to the image; ValueError if empty);
    *frame_period_s*: nominal frame period for frame_time_s (None: no
    times). Returns a dict of float64 arrays plus roi_px and
    frame_period_s; ValueError on a shape mismatch with the background."""
    i = np.asarray(i)
    q = np.asarray(q)
    if i.shape != q.shape or i.ndim != 3:
        raise ValueError(f"I and Q must be [frame, y, x] of one shape, got {i.shape}, {q.shape}")
    if i.shape[1:] != background.shape:
        raise ValueError(f"Background shape {background.shape} does not match the "
                         f"burst's {i.shape[1:]}")
    height, width = background.shape
    x0, y0, x1, y1 = (int(round(v)) for v in roi)
    x0, x1 = max(0, min(x0, width)), max(0, min(x1, width))
    y0, y1 = max(0, min(y0, height)), max(0, min(y1, height))
    if x1 <= x0 or y1 <= y0:
        raise ValueError(f"ROI {tuple(roi)} is empty inside the {height} x {width} image")
    rows, cols = slice(y0, y1), slice(x0, x1)
    roi_i = i[:, rows, cols].mean(axis=(1, 2), dtype=np.float64)
    roi_q = q[:, rows, cols].mean(axis=(1, 2), dtype=np.float64)
    d_i = roi_i - float(background.mean_i[rows, cols].mean())
    d_q = roi_q - float(background.mean_q[rows, cols].mean())
    index = np.arange(i.shape[0])
    return {
        "frame_index": index,
        "frame_time_s": None if frame_period_s is None else index * float(frame_period_s),
        "frame_period_s": None if frame_period_s is None else float(frame_period_s),
        "roi_dI": d_i,
        "roi_dQ": d_q,
        "phase_deg": phase_degrees(d_i, d_q),
        "magnitude": amplitude(d_i, d_q),
        "roi_px": [x0, y0, x1, y1],
    }


def roi_frames_record(series, frame_time_source=None, background=None):
    """*series* (roi_frame_series()) as plain JSON values, with units."""
    record = {"available": True}
    for key, value in series.items():
        record[key] = value.tolist() if isinstance(value, np.ndarray) else value
    record["frame_time_source"] = frame_time_source
    if background is not None:
        record["background_timestamp"] = background.timestamp.isoformat(timespec="milliseconds")
    record["definitions"] = dict(ROI_FRAMES_DESCRIPTION)
    return record
