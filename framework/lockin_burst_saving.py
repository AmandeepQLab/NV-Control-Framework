"""Save a lock-in burst (heliCam C4) as a multi-page TIFF + JSON. GUI-free.

Files, in the given directory (the app: data/):
- c4_burst_<YYYYMMDD_HHMMSS>.tif: multi-page float32 TIFF, one 2-D page
  [y, x] each: I_mean, Q_mean (per-pixel time means), and with a valid
  background also I_bg, Q_bg, dI, dQ, R, phase (degrees). The page order
  and names are in the JSON ("pages"); the TIFF's own pages carry no names.
- c4_burst_<...>.json: lock-in settings (incl. the LED test module), the
  camera's read-back (reference frequency and its kind, frame rate,
  temperatures), frame count, camera identity, the burst's part layout,
  the background (timestamp, settings) or why none was used, R statistics.
- With "also save all frames": c4_burst_<...>_I_frames.tif and
  _Q_frames.tif, multi-page uint16 TIFFs with every frame of I and Q as
  delivered (10-bit values 0-1023), page n = frame n.

A second save within the same second gets "_2", "_3", ... (never
overwrites).
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

from framework import lockin_background as bgmod

LOGGER = logging.getLogger(__name__)

BURST_FILE_TEMPLATE = "c4_burst_{stamp}"
BURST_TIMESTAMP_FORMAT = "%Y%m%d_%H%M%S"
MEAN_PAGES = ("I_mean", "Q_mean")
BACKGROUND_PAGES = ("I_bg", "Q_bg", "dI", "dQ", "R", "phase")

# JSON keys always present (tests check them).
JSON_FIELDS = (
    "timestamp",
    "tiff_file",
    "pages",
    "page_units",
    "tiff_dtype",
    "shape",
    "frame_count",
    "lockin_settings",
    "led_settings",
    "read_back",
    "temperatures_c",
    "camera",
    "acquire_s",
    "part_layout",
    "background",
    "background_used",
    "background_note",
    "r_statistics",
    "frames_saved",
    "frame_files",
    "notes",
)

PAGE_UNITS = {
    "I_mean": "10-bit counts (0-1023), time mean",
    "Q_mean": "10-bit counts (0-1023), time mean",
    "I_bg": "10-bit counts, background time mean (LED ModulationMode Off, DC kept)",
    "Q_bg": "10-bit counts, background time mean (LED ModulationMode Off, DC kept)",
    "dI": "counts, I_mean - I_bg",
    "dQ": "counts, Q_mean - Q_bg",
    "R": "counts, sqrt(dI^2 + dQ^2)",
    "phase": "degrees, atan2(dQ, dI), -180..180",
}


def burst_paths(directory, when):
    """(tif, json, base name) for a burst saved at *when*; never an
    existing name."""
    directory = Path(directory)
    base = BURST_FILE_TEMPLATE.format(stamp=when.strftime(BURST_TIMESTAMP_FORMAT))
    name, n = base, 1
    while any((directory / f"{name}{suffix}").exists()
              for suffix in (".tif", ".json", "_I_frames.tif", "_Q_frames.tif")):
        n += 1
        name = f"{base}_{n}"
    return directory / f"{name}.tif", directory / f"{name}.json", name


def write_pages(path, pages, dtype):
    """A multi-page TIFF, one 2-D array per page, in *dtype*."""
    images = [Image.fromarray(np.ascontiguousarray(np.asarray(p).astype(dtype)))
              for p in pages]
    images[0].save(path, format="TIFF", save_all=True, append_images=images[1:])


def read_pages(path):
    """Every page of a multi-page TIFF as a list of arrays."""
    pages = []
    with Image.open(path) as image:
        for index in range(getattr(image, "n_frames", 1)):
            image.seek(index)
            pages.append(np.array(image))
    return pages


def _jsonable(value):
    """Plain JSON types (numpy scalars, tuples, non-finite floats -> None)."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def save_burst(directory, burst, settings, background=None, background_note="",
               save_frames=False, camera_identity=None, when=None, extra=None):
    """Write the files described above; return the list of paths written
    (TIFF, JSON, then the frame stacks if any).

    *burst*: a LockInBurst; *settings*: the LockInSettings it was taken
    with; *background*: a LockInBackground valid for it, or None (then
    *background_note* says why, e.g. "none taken" or "stale: ...").
    """
    when = when or datetime.now()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    tif_path, json_path, name = burst_paths(directory, when)

    mean_i, mean_q = bgmod.time_means(burst.i, burst.q)
    names = list(MEAN_PAGES)
    pages = [mean_i, mean_q]
    r_stats = None
    if background is not None:
        d_i, d_q = bgmod.subtract(mean_i, mean_q, background)
        r = bgmod.amplitude(d_i, d_q)
        names += list(BACKGROUND_PAGES)
        pages += [background.mean_i, background.mean_q, d_i, d_q, r,
                  bgmod.phase_degrees(d_i, d_q)]
        r_stats = bgmod.r_statistics(r)
    write_pages(tif_path, pages, np.float32)
    written = [tif_path]

    frame_files = []
    if save_frames:
        for channel, data in (("I", burst.i), ("Q", burst.q)):
            path = directory / f"{name}_{channel}_frames.tif"
            write_pages(path, list(np.asarray(data)), np.uint16)
            frame_files.append(path.name)
    settings_dict = settings.to_dict() if hasattr(settings, "to_dict") else dict(settings)
    read_back = dict(burst.read_back or {})
    meta = {
        "timestamp": when.isoformat(timespec="milliseconds"),
        "tiff_file": tif_path.name,
        "pages": names,
        "page_units": {n: PAGE_UNITS[n] for n in names},
        "tiff_dtype": "float32",
        "shape": [int(v) for v in mean_i.shape],
        "frame_count": int(np.asarray(burst.i).shape[0]),
        "lockin_settings": settings_dict,
        "led_settings": settings_dict.get("led"),
        "read_back": read_back,
        "temperatures_c": read_back.get("temperatures_c"),
        "camera": dict(camera_identity or {}),
        "acquire_s": float(burst.acquire_s),
        "part_layout": dict(burst.part_layout or {}),
        "background": None if background is None else background.metadata(),
        "background_used": background is not None,
        "background_note": background_note or ("subtracted" if background is not None else "none"),
        "r_statistics": r_stats,
        "frames_saved": bool(save_frames),
        "frame_files": frame_files,
        "frame_files_dtype": "uint16 (10-bit values 0-1023), page n = frame n" if save_frames else None,
        "notes": ("I/Q pages are per-pixel time means of the burst; the background is the "
                  "time mean of a burst with the LED test module's modulation off (its DC "
                  "level kept, as the pixel offset depends on it) and the same lock-in "
                  "settings. Read-back frequencies with an External reference are upper "
                  "limits, not measurements (see read_back's *_kind keys)."),
    }
    meta.update(extra or {})
    try:
        with open(json_path, "w", encoding="utf-8") as handle:
            json.dump(_jsonable(meta), handle, indent=2)
            handle.write("\n")
    except OSError:
        LOGGER.exception("Burst saved to %s, but its JSON could not be written", tif_path)
        raise
    written.append(json_path)
    written += [directory / f for f in frame_files]
    return written
