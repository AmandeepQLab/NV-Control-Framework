"""Save raw camera frames from the live view as TIFF + JSON sidecar.

GUI-free: the main window's "Save frame" button collects the frame(s) and
calls save_frame(). What is written is the frame exactly as the camera
driver delivered it (raw counts, baseline not subtracted, no display
scaling or colormap), or the mean of N such frames.

TIFF dtype (Pillow, lossless):
- integer frames whose values all fit 0..65535 (the Andor's Mono16 uint16)
  -> 16-bit unsigned TIFF, bit for bit;
- anything else (float frames such as the simulator's, the mean of N > 1
  frames, other integers) -> 32-bit float TIFF. float32 holds every integer
  up to 2**24 exactly; a mean of 16-bit counts keeps ~0.004 counts of
  resolution.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

from framework.count_statistics import format_roi, frame_sample

LOGGER = logging.getLogger(__name__)

FRAME_FILE_TEMPLATE = "{camera}_frame_{stamp}"
FRAME_TIMESTAMP_FORMAT = "%Y%m%d_%H%M%S"

# Sidecar keys always present (tests check them).
SIDECAR_FIELDS = (
    "camera",
    "camera_driver",
    "timestamp",
    "exposure_s",
    "exposure_requested_s",
    "binning",
    "roi_sensor_px",
    "roi_binned_px",
    "readout",
    "frames_averaged",
    "shape",
    "raw_dtype",
    "saved_dtype",
    "min",
    "max",
    "baseline_counts",
    "baseline_subtracted",
    "tiff_file",
    "notes",
)


def camera_label(camera):
    """Short file-name label of a camera driver: its `frame_file_label`
    ("andor_neo", "sim_camera"), else its class name in lower case."""
    label = getattr(camera, "frame_file_label", None)
    return str(label) if label else type(camera).__name__.lower()


def tiff_array(frame):
    """The array written to the TIFF: uint16 if lossless, else float32."""
    array = np.asarray(frame)
    if array.ndim != 2:
        raise ValueError(f"A frame must be 2-D, got shape {array.shape}")
    if np.issubdtype(array.dtype, np.integer) or array.dtype == np.bool_:
        if array.size == 0 or (array.min() >= 0 and array.max() <= 65535):
            return array.astype(np.uint16, copy=False)
    as_float = array.astype(np.float32)
    if np.issubdtype(array.dtype, np.integer) and not np.array_equal(
            as_float.astype(array.dtype), array):
        LOGGER.warning("Frame values exceed float32's exact integer range; "
                       "the TIFF is rounded")
    return np.ascontiguousarray(as_float)


def frame_paths(directory, camera, when):
    """(tif, json) paths for a frame saved at *when*; never an existing name
    (a second save in the same second gets "_2", "_3", ...)."""
    directory = Path(directory)
    base = FRAME_FILE_TEMPLATE.format(
        camera=camera, stamp=when.strftime(FRAME_TIMESTAMP_FORMAT))
    name, n = base, 1
    while (directory / f"{name}.tif").exists() or (directory / f"{name}.json").exists():
        n += 1
        name = f"{base}_{n}"
    return directory / f"{name}.tif", directory / f"{name}.json"


def _finite_or_none(value):
    value = float(value)
    return value if math.isfinite(value) else None


def save_frame(frame, directory, camera, metadata, when=None, raw_dtype=None):
    """Write *frame* as TIFF plus JSON sidecar; return (tif_path, json_path).

    *metadata* is merged into the sidecar (camera settings, see
    SIDECAR_FIELDS); shape, dtypes, min/max, file name and timestamp are
    filled in here. *raw_dtype*: the camera's dtype when *frame* is a mean.
    """
    when = when or datetime.now()
    data = tiff_array(frame)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    tif_path, json_path = frame_paths(directory, camera, when)

    sidecar = dict(metadata)
    sidecar.update({
        "camera": camera,
        "timestamp": when.isoformat(timespec="milliseconds"),
        "shape": [int(v) for v in data.shape],
        "raw_dtype": str(raw_dtype or np.asarray(frame).dtype),
        "saved_dtype": str(data.dtype),
        "min": _finite_or_none(np.nanmin(data)) if data.size else None,
        "max": _finite_or_none(np.nanmax(data)) if data.size else None,
        "tiff_file": tif_path.name,
    })

    Image.fromarray(data).save(tif_path, format="TIFF")
    try:
        with open(json_path, "w", encoding="utf-8") as handle:
            json.dump(sidecar, handle, indent=2)
            handle.write("\n")
    except OSError:
        LOGGER.exception("Frame saved to %s, but its sidecar could not be written", tif_path)
        raise
    return tif_path, json_path


def read_tiff(path):
    """The saved frame as a numpy array (for tests and analysis)."""
    with Image.open(path) as image:
        return np.array(image)


def frame_metadata(camera, acquisition_state, frames_averaged, notes=""):
    """Sidecar fields describing the camera settings of a saved frame.

    Cached values only (no camera I/O): exposure is the driver's read-back
    (`exposure_time`, what the SDK reported when it was set), binning and
    ROI the main window's acquisition state, readout the driver's
    `readout_settings` (None when the driver has none).
    """
    readback = getattr(camera, "exposure_time", None)
    roi = acquisition_state.acquisition_roi
    effective = acquisition_state.effective_roi
    return {
        "camera_driver": type(camera).__name__,
        "exposure_s": None if readback is None else float(readback),
        "exposure_requested_s": float(acquisition_state.exposure_s),
        "binning": int(acquisition_state.binning),
        "roi_sensor_px": None if roi is None else [int(v) for v in roi],
        "roi_binned_px": None if effective is None else [int(v) for v in effective],
        "roi": format_roi(roi),
        "readout": getattr(camera, "readout_settings", None),
        "frames_averaged": int(frames_averaged),
        "baseline_counts": float(acquisition_state.baseline_counts),
        "baseline_subtracted": False,
        "notes": notes or (
            "Raw counts as delivered by the camera driver: no baseline "
            "subtraction, display scaling or colormap. ROI in sensor pixels "
            "[x0, y0, x1, y1] (null = full sensor); roi_binned_px in "
            "binned pixels. Exposure: driver read-back."),
    }


class FrameAverager:
    """Collects N consecutive distinct live-view frames and averages them.

    The live view polls get_latest_frame(), which can return the same frame
    twice; a frame whose fingerprint (framework.count_statistics.
    frame_sample) equals the previous one is ignored. *ignore* is a frame
    not to count (the one on screen when the button was pressed, so only
    frames delivered after the click are used). The sum is float64.
    """

    def __init__(self, count, ignore=None):
        if count < 1:
            raise ValueError("count must be at least 1")
        self.count = int(count)
        self.collected = 0
        self._sum = None
        self._shape = None
        self.raw_dtype = None
        self.first_frame = None
        self._last_fingerprint = None if ignore is None else frame_sample(ignore)[1]

    @property
    def complete(self):
        return self.collected >= self.count

    def add(self, frame):
        """Count *frame* unless it repeats the previous one; True if counted.

        Raises ValueError if its shape differs from the first frame's."""
        if self.complete:
            return False
        array = np.asarray(frame)
        fingerprint = frame_sample(array)[1]
        if fingerprint == self._last_fingerprint:
            return False
        self._last_fingerprint = fingerprint
        if self._shape is None:
            self._shape = array.shape
            self.raw_dtype = array.dtype
            self.first_frame = array
            self._sum = array.astype(np.float64)
        elif array.shape != self._shape:
            raise ValueError(
                f"frame shape changed from {self._shape} to {array.shape}")
        else:
            self._sum += array
        self.collected += 1
        return True

    def result(self):
        """The raw frame for N = 1 (dtype unchanged), else the float64 mean."""
        if not self.complete:
            raise RuntimeError(f"only {self.collected} of {self.count} frames collected")
        if self.count == 1:
            return self.first_frame
        return self._sum / self.count
