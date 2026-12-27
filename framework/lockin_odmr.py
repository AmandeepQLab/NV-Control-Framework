"""Lock-in ODMR sweep with the heliCam C4 and the MW chop. GUI-free.

The MW chop (framework/mw_chop.py) keeps the Pulse Streamer loop running
for the whole sweep: the reference on ch4, the MW switch chopped at the
reference frequency, the laser gate held on. Between bursts only the SG386
frequency changes. The Pulse Streamer is re-streamed only for the
background bursts (MW switch held off, MwChop.gate_off()/gate_on()).

Per point, the burst's per-pixel time means of I and Q minus the latest
background give dI, dQ (counts). The signed signal per pixel is

    S = dI cos(theta) + dQ sin(theta)

with theta either manual (degrees) or "auto": the angle of
sum_ROI (dI + i dQ) at the point where |sum_ROI (dI + i dQ)| is largest,
fixed once the first sweep is complete. R = sqrt(dI^2 + dQ^2) per pixel is
kept as well. The ROI is the whole frame or a rectangle (x0, y0, x1, y1)
in image pixels (x = column, y = row; x1/y1 exclusive).

Frequencies: an even grid start..stop with *points* points, plus, with
"dense points near dip", *dense_points* more evenly over centre +- width/2
(only those inside start..stop), merged and sorted (as the ODMR window
builds its list; swept in ascending order here, not shuffled).

Backgrounds: one before the first point, then one before every N-th point
(N = background_every, counted over the whole run; 0 = only at the
start). Each point is subtracted with the latest background.
"""

from __future__ import annotations

import json
import logging
import math
import warnings
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

LOGGER = logging.getLogger(__name__)

THETA_AUTO = "auto"
THETA_MANUAL = "manual"
FILE_TEMPLATE = "lockin_odmr_{stamp}"
FORMAT = "nv_control.lockin_odmr"
FORMAT_VERSION = 1
# Frequencies closer than this (Hz) are the same point.
FREQUENCY_RESOLUTION_HZ = 1e-3


@dataclass(frozen=True)
class SweepSettings:
    start_hz: float = 2.82e9
    stop_hz: float = 2.92e9
    points: int = 41
    dense: bool = False
    dense_centre_hz: float = 2.871354e9
    dense_width_hz: float = 20e6
    dense_points: int = 20
    sweeps: int = 1
    settle_ms: float = 50.0
    background_every: int = 0
    theta_mode: str = THETA_AUTO
    theta_deg: float = 0.0

    def to_dict(self):
        return asdict(self)


def settings_problem(s: SweepSettings):
    """Why the sweep settings can't be used, or None."""
    for name in ("start_hz", "stop_hz", "dense_centre_hz", "dense_width_hz",
                 "settle_ms", "theta_deg"):
        value = getattr(s, name)
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return f"{name} must be a finite number, not {value!r}."
    if not s.stop_hz > s.start_hz:
        return "The stop frequency must be above the start frequency."
    if s.points < 2:
        return "A sweep needs at least 2 points."
    if s.sweeps < 1:
        return "At least 1 sweep."
    if s.settle_ms < 0 or s.background_every < 0:
        return "Settle time and background interval can't be negative."
    if s.dense and (s.dense_points < 2 or s.dense_width_hz <= 0):
        return "Dense points need at least 2 points and a positive width."
    if s.theta_mode not in (THETA_AUTO, THETA_MANUAL):
        return f"Unknown phase mode {s.theta_mode!r}."
    return None


def frequency_list(s: SweepSettings) -> np.ndarray:
    """Sorted unique frequencies (Hz) of one sweep."""
    grid = [np.linspace(s.start_hz, s.stop_hz, int(s.points))]
    if s.dense:
        dense = np.linspace(s.dense_centre_hz - s.dense_width_hz / 2,
                            s.dense_centre_hz + s.dense_width_hz / 2, int(s.dense_points))
        grid.append(dense[(dense >= s.start_hz) & (dense <= s.stop_hz)])
    merged = np.sort(np.concatenate(grid))
    keep = np.concatenate(([True], np.diff(merged) > FREQUENCY_RESOLUTION_HZ))
    return merged[keep]


def background_due(point_counter, every):
    """A background before this point (counted over the run, from 0)?"""
    return point_counter == 0 or (every > 0 and point_counter % every == 0)


def background_count(n_points, sweeps, every):
    total = n_points * sweeps
    return sum(1 for k in range(total) if background_due(k, every))


def duration_text(seconds):
    if seconds is None or not math.isfinite(seconds):
        return "—"
    seconds = int(round(max(seconds, 0)))
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def clip_roi(roi, shape):
    """(x0, y0, x1, y1) clipped to an image of *shape* (rows, cols); None =
    whole frame. A ROI with no pixel inside gives None."""
    if roi is None:
        return None
    height, width = shape
    x0, y0, x1, y1 = (int(round(v)) for v in roi)
    x0, x1 = sorted((max(0, min(width, x0)), max(0, min(width, x1))))
    y0, y1 = sorted((max(0, min(height, y0)), max(0, min(height, y1))))
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0, y0, x1, y1)


def roi_slice(roi):
    if roi is None:
        return (slice(None), slice(None))
    x0, y0, x1, y1 = roi
    return (slice(y0, y1), slice(x0, x1))


def signal(d_i, d_q, theta_deg):
    """S = dI cos(theta) + dQ sin(theta)."""
    t = math.radians(theta_deg)
    return np.asarray(d_i) * math.cos(t) + np.asarray(d_q) * math.sin(t)


def _finite_mean(a):
    a = np.asarray(a, dtype=np.float64)
    finite = np.isfinite(a)
    return float(a[finite].mean()) if finite.any() else math.nan


class SweepData:
    """Everything measured in one lock-in ODMR run, in memory.

    d_i / d_q: per sweep a float32 [point, y, x] array (NaN = not yet
    measured), allocated when the sweep's first point arrives."""

    def __init__(self, frequencies, sweeps, theta_mode=THETA_AUTO, theta_deg=0.0, roi=None):
        self.frequencies = np.asarray(frequencies, dtype=np.float64)
        self.sweeps = int(sweeps)
        self.shape = None
        self.d_i = []
        self.d_q = []
        n = (self.sweeps, len(self.frequencies))
        self.background_index = np.full(n, -1, dtype=np.int32)
        self.point_time_s = np.full(n, np.nan)
        self.frequency_read_back_hz = np.full(n, np.nan)
        self.roi_mean_i = np.full(n, np.nan)
        self.roi_mean_q = np.full(n, np.nan)
        self.roi_mean_r = np.full(n, np.nan)
        self.backgrounds = []
        self.completed_sweeps = 0
        self.theta_mode = theta_mode
        self.theta_manual_deg = float(theta_deg)
        self.theta_auto_deg = None
        self.theta_auto_point = None    # (sweep, point) it came from
        self.theta_fixed = False
        self._roi = roi

    # ---- filling ------------------------------------------------------------

    @property
    def n_points(self):
        return len(self.frequencies)

    def add_background(self, background):
        self.backgrounds.append(background)
        return len(self.backgrounds) - 1

    def add_point(self, sweep, point, d_i, d_q, background_index=-1, time_s=math.nan,
                  frequency_read_back_hz=math.nan):
        d_i = np.asarray(d_i, dtype=np.float32)
        d_q = np.asarray(d_q, dtype=np.float32)
        if self.shape is None:
            self.shape = d_i.shape
            self._roi = clip_roi(self._roi, self.shape)
        if d_i.shape != self.shape or d_q.shape != self.shape:
            raise ValueError(f"Image {d_i.shape} differs from the sweep's {self.shape}")
        while len(self.d_i) <= sweep:
            self.d_i.append(np.full((self.n_points, *self.shape), np.nan, dtype=np.float32))
            self.d_q.append(np.full((self.n_points, *self.shape), np.nan, dtype=np.float32))
        self.d_i[sweep][point] = d_i
        self.d_q[sweep][point] = d_q
        self.background_index[sweep, point] = background_index
        self.point_time_s[sweep, point] = time_s
        self.frequency_read_back_hz[sweep, point] = frequency_read_back_hz
        self._update_roi_means(sweep, point)
        self._update_auto_theta()

    def sweep_completed(self, sweep):
        self.completed_sweeps = max(self.completed_sweeps, sweep + 1)
        if sweep == 0 and self.theta_mode == THETA_AUTO:
            self.theta_fixed = True

    def measured(self):
        """[sweep, point] True where a point was measured."""
        return self.background_index >= 0

    # ---- ROI and theta -------------------------------------------------------

    @property
    def roi(self):
        return self._roi

    def set_roi(self, roi):
        """New ROI (None = whole frame): ROI means recomputed for every point;
        auto theta re-picked unless already fixed."""
        self._roi = clip_roi(roi, self.shape) if self.shape is not None else roi
        for sweep, point in zip(*np.nonzero(self.measured())):
            self._update_roi_means(sweep, point)
        if not self.theta_fixed:
            self.theta_auto_deg = None
            self.theta_auto_point = None
        self._update_auto_theta()

    def roi_pixels(self):
        if self.shape is None:
            return 0
        if self._roi is None:
            return self.shape[0] * self.shape[1]
        x0, y0, x1, y1 = self._roi
        return (x1 - x0) * (y1 - y0)

    def _update_roi_means(self, sweep, point):
        window = roi_slice(self._roi)
        d_i = self.d_i[sweep][point][window]
        d_q = self.d_q[sweep][point][window]
        self.roi_mean_i[sweep, point] = _finite_mean(d_i)
        self.roi_mean_q[sweep, point] = _finite_mean(d_q)
        self.roi_mean_r[sweep, point] = _finite_mean(np.hypot(d_i, d_q))

    def _update_auto_theta(self):
        """theta = angle of sum_ROI(dI + i dQ) at the point where its modulus
        is largest, over the points measured so far; frozen after sweep 1."""
        if self.theta_fixed:
            return
        z = self.roi_mean_i + 1j * self.roi_mean_q
        modulus = np.where(np.isfinite(z), np.abs(z), -1.0)
        if modulus.max() < 0:
            return
        sweep, point = np.unravel_index(int(np.argmax(modulus)), modulus.shape)
        self.theta_auto_point = (int(sweep), int(point))
        self.theta_auto_deg = math.degrees(math.atan2(z[sweep, point].imag, z[sweep, point].real))

    def set_theta(self, mode, manual_deg=None):
        self.theta_mode = mode
        if manual_deg is not None:
            self.theta_manual_deg = float(manual_deg)
        if mode == THETA_AUTO and not self.theta_fixed:
            self._update_auto_theta()

    def theta(self):
        """The theta in use (degrees); auto before any point: 0."""
        if self.theta_mode == THETA_MANUAL:
            return self.theta_manual_deg
        return 0.0 if self.theta_auto_deg is None else self.theta_auto_deg

    def theta_text(self):
        if self.theta_mode == THETA_MANUAL:
            return f"θ = {self.theta_manual_deg:.1f}° (manual)"
        if self.theta_auto_deg is None:
            return "θ: auto (no point yet)"
        sweep, point = self.theta_auto_point
        state = "fixed" if self.theta_fixed else "until sweep 1 ends"
        return (f"θ = {self.theta_auto_deg:.1f}° (auto, from "
                f"{self.frequencies[point] / 1e9:.6f} GHz, {state})")

    # ---- results -------------------------------------------------------------

    def roi_signal(self):
        """ROI mean of S [sweep, point] with the current theta."""
        return signal(self.roi_mean_i, self.roi_mean_q, self.theta())

    def averaged_spectrum(self):
        """Mean of ROI S over the completed sweeps (NaN where none)."""
        if self.completed_sweeps == 0:
            return np.full(self.n_points, np.nan)
        s = self.roi_signal()[:self.completed_sweeps]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)   # all-NaN columns
            return np.nanmean(s, axis=0)

    def sweep_spectrum(self, sweep):
        return self.roi_signal()[sweep]

    def s_image(self, point):
        """S at *point*, the mean over the sweeps that measured it (None if
        none)."""
        sweeps = [s for s in range(len(self.d_i)) if self.background_index[s, point] >= 0]
        if not sweeps:
            return None
        d_i = np.mean([self.d_i[s][point] for s in sweeps], axis=0, dtype=np.float64)
        d_q = np.mean([self.d_q[s][point] for s in sweeps], axis=0, dtype=np.float64)
        return signal(d_i, d_q, self.theta())

    def nearest_point(self, frequency_hz):
        return int(np.argmin(np.abs(self.frequencies - frequency_hz)))


# ---------------------------------------------------------------------------
# fit
# ---------------------------------------------------------------------------

def fit_lorentzian(frequencies_hz, values):
    """Single Lorentzian through the spectrum with the ODMR window's fitter
    (analysis.odmr_fit.fit_single_lorentzian, in GHz). The fitter fits a
    dip; a peak is fitted on -S. Returns {"f0_hz", "fwhm_hz",
    "amplitude_counts" (signed: negative = dip), "baseline_counts",
    "fit_x_hz", "fit_y", "r2"}; ValueError with fewer than 4 finite points,
    RuntimeError if the fit fails."""
    from analysis.odmr_fit import fit_single_lorentzian

    x = np.asarray(frequencies_hz, dtype=np.float64)
    y = np.asarray(values, dtype=np.float64)
    finite = np.isfinite(x) & np.isfinite(y)
    x, y = x[finite], y[finite]
    if len(x) < 4:
        raise ValueError("Fit needs at least 4 measured points.")
    median = float(np.median(y))
    peak = (y.max() - median) > (median - y.min())
    sign = -1.0 if peak else 1.0
    try:
        result = fit_single_lorentzian(x / 1e9, sign * y)
    except Exception as error:
        raise RuntimeError(f"Lorentzian fit failed: {error}") from error
    order = np.argsort(x)
    return {
        "f0_hz": float(result["f0"]) * 1e9,
        "fwhm_hz": float(result["fwhm"]) * 1e9,
        # the fitter's amp is the dip depth of sign*y: a dip in S is negative
        "amplitude_counts": float(-sign * result["contrast"]),
        "baseline_counts": float(sign * result["baseline"]),
        "fit_x_hz": x[order],
        "fit_y": sign * np.asarray(result["fit_y"])[order],
        "r2": float(result.get("r2", math.nan)),
        "shape": "peak" if peak else "dip",
    }


def lorentzian(frequencies_hz, fit):
    """The fitted curve: baseline + amplitude / (1 + ((f - f0) / (FWHM/2))^2)."""
    x = (np.asarray(frequencies_hz, dtype=np.float64) - fit["f0_hz"]) / (fit["fwhm_hz"] / 2)
    return fit["baseline_counts"] + fit["amplitude_counts"] / (1 + x * x)


def fit_text(fit):
    return (f"f0 = {fit['f0_hz'] / 1e9:.6f} GHz, FWHM = {fit['fwhm_hz'] / 1e6:.3f} MHz, "
            f"amplitude = {fit['amplitude_counts']:+.2f} counts ({fit['shape']}), "
            f"baseline {fit['baseline_counts']:+.2f} counts")


# ---------------------------------------------------------------------------
# saving
# ---------------------------------------------------------------------------

def file_paths(directory, when=None):
    """(h5, json) paths, with _2, _3 ... if the name is taken."""
    directory = Path(directory)
    stamp = (when or datetime.now()).strftime("%Y%m%d_%H%M%S")
    base = FILE_TEMPLATE.format(stamp=stamp)
    n = 1
    while True:
        name = base if n == 1 else f"{base}_{n}"
        h5, js = directory / f"{name}.h5", directory / f"{name}.json"
        if not h5.exists() and not js.exists():
            return h5, js
        n += 1


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, np.ndarray):
        return _jsonable(value.tolist())
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, datetime):
        return value.isoformat(timespec="milliseconds")
    if hasattr(value, "to_dict"):
        return _jsonable(value.to_dict())
    return value


DATASET_DESCRIPTIONS = {
    "frequency_hz": "SG386 frequency of each point (requested), Hz",
    "frequency_read_back_hz": "SG386 frequency read back after setting it [sweep, point], "
                              "Hz (NaN: not measured / not readable)",
    "dI": "per-pixel time mean of I minus the background, counts, float32 "
          "[sweep, point, y, x]; NaN = point not measured",
    "dQ": "as dI for Q",
    "roi_mean_dI": "mean of dI over the ROI [sweep, point]",
    "roi_mean_dQ": "mean of dQ over the ROI [sweep, point]",
    "roi_mean_R": "mean over the ROI of R = sqrt(dI^2 + dQ^2) per pixel [sweep, point]",
    "roi_mean_S": "mean over the ROI of S = dI cos(theta) + dQ sin(theta) [sweep, point]",
    "background_index": "index into backgrounds/ of the background subtracted "
                        "[sweep, point]; -1 = not measured",
    "point_time_s": "time of each burst, s since the run started [sweep, point]",
    "backgrounds/I": "background per-pixel time mean of I (MW switch held off), float32 "
                     "[background, y, x]",
    "backgrounds/Q": "as backgrounds/I for Q",
    "backgrounds/timestamps": "ISO time of each background",
}


def save_sweep(directory, data: SweepData, metadata, when=None):
    """Write data/lockin_odmr_<ts>.h5 and its .json sidecar; return both
    paths. *metadata*: lock-in settings, sweep settings, MW chop record,
    read-back, camera identity, ... (stored as JSON in the file's
    metadata_json attribute and in the sidecar)."""
    import h5py

    if data.shape is None:
        raise ValueError("Nothing measured yet.")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    h5_path, json_path = file_paths(directory, when)
    sweeps = len(data.d_i)
    roi = data.roi
    meta = dict(metadata or {})
    meta.update({
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "theta_deg": data.theta(),
        "theta_mode": data.theta_mode,
        "theta_auto_point": data.theta_auto_point,
        "theta_fixed": data.theta_fixed,
        "roi_px": None if roi is None else list(roi),
        "roi_definition": "[x0, y0, x1, y1] image pixels (x = column, y = row), x1/y1 "
                          "exclusive; null = whole frame",
        "roi_pixels": data.roi_pixels(),
        "sweeps_started": sweeps,
        "sweeps_completed": data.completed_sweeps,
        "points_measured": int(data.measured().sum()),
        "image_shape": list(data.shape),
        "background_count": len(data.backgrounds),
        "backgrounds": [{"timestamp": bg.timestamp, "frames": bg.frames,
                         "method": bg.method, "mw_chop": bg.mw_chop} for bg in data.backgrounds],
        "datasets": DATASET_DESCRIPTIONS,
        "signal_definition": "S = dI cos(theta) + dQ sin(theta), dI/dQ = burst time "
                             "means minus the latest background",
    })
    meta = _jsonable(meta)
    text = json.dumps(meta, indent=2, ensure_ascii=False)
    n = data.n_points
    chunks = (1, 1, *data.shape)
    with h5py.File(h5_path, "w") as f:
        f.create_dataset("frequency_hz", data=data.frequencies)
        f.create_dataset("frequency_read_back_hz", data=data.frequency_read_back_hz[:sweeps])
        for name, arrays in (("dI", data.d_i), ("dQ", data.d_q)):
            ds = f.create_dataset(name, shape=(sweeps, n, *data.shape), dtype="float32",
                                  chunks=chunks, compression="gzip", compression_opts=4)
            for s, cube in enumerate(arrays):
                ds[s] = cube
        f.create_dataset("roi_mean_dI", data=data.roi_mean_i[:sweeps])
        f.create_dataset("roi_mean_dQ", data=data.roi_mean_q[:sweeps])
        f.create_dataset("roi_mean_R", data=data.roi_mean_r[:sweeps])
        f.create_dataset("roi_mean_S", data=data.roi_signal()[:sweeps])
        f.create_dataset("background_index", data=data.background_index[:sweeps])
        f.create_dataset("point_time_s", data=data.point_time_s[:sweeps])
        group = f.create_group("backgrounds")
        if data.backgrounds:
            group.create_dataset("I", data=np.stack([b.mean_i for b in data.backgrounds])
                                 .astype(np.float32), compression="gzip")
            group.create_dataset("Q", data=np.stack([b.mean_q for b in data.backgrounds])
                                 .astype(np.float32), compression="gzip")
        group.create_dataset("timestamps", data=np.array(
            [b.timestamp.isoformat(timespec="milliseconds") for b in data.backgrounds],
            dtype=h5py.string_dtype()))
        f.attrs["metadata_json"] = text
        f.attrs["theta_deg"] = data.theta()
        f.attrs["roi_px"] = np.array(roi if roi is not None else [-1, -1, -1, -1])
        # The MW modulation (chop / FM), also in metadata_json["modulation"].
        modulation = meta.get("modulation") or {}
        f.attrs["modulation_mode"] = str(modulation.get("mode") or "none")
        if modulation.get("mode") == "fm":
            f.attrs["fm_deviation_hz"] = float(modulation.get("fm_deviation_hz"))
            f.attrs["fm_amplitude_v"] = float(modulation.get("fm_amplitude_v"))
            f.attrs["fm_fdev_setting_hz"] = float(modulation.get("fm_fdev_setting_hz"))
    sidecar = dict(meta)
    sidecar["h5_file"] = h5_path.name
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(sidecar, handle, indent=2, ensure_ascii=False)
    return h5_path, json_path
