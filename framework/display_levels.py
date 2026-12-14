"""Display levels (colour-scale range) of an image view: GUI-free maths.

Display only: nothing here changes acquired, saved or analysed data.

Auto levels are robust percentiles of the displayed image (default 0.5 %
and 99.5 %), ignoring NaN and +-inf, so a few hot or dead pixels don't
squeeze the colour scale and a changed signal level is followed at once.
For large frames the percentiles are taken on a fixed subsample, every
s-th pixel in x and y with s chosen so that at most SUBSAMPLE_TARGET
pixels are used (s = 4 for a full 2560 x 2160 Neo frame), so the live view
does not slow down. "Symmetric around 0" turns (low, high) into
(-m, +m) with m = max(|low|, |high|), for signed data with a diverging
colour map.
"""

from __future__ import annotations

import math

import numpy as np

AUTO = "auto"
MANUAL = "manual"
HOLD = "hold"
MODES = (AUTO, MANUAL, HOLD)

DEFAULT_PERCENTILES = (0.5, 99.5)
# (text, low %, high %)
PERCENTILE_PRESETS = (
    ("Min / max", 0.0, 100.0),
    ("0.1 – 99.9 %", 0.1, 99.9),
    ("0.5 – 99.5 %", 0.5, 99.5),
    ("1 – 99 %", 1.0, 99.0),
    ("2 – 98 %", 2.0, 98.0),
)

# At most this many pixels go into the percentile calculation.
SUBSAMPLE_TARGET = 400_000


def subsample_stride(shape):
    """Step in x and y so that the subsample has <= SUBSAMPLE_TARGET pixels."""
    size = int(np.prod(shape)) if len(shape) else 0
    if size <= SUBSAMPLE_TARGET:
        return 1
    return int(math.ceil(math.sqrt(size / SUBSAMPLE_TARGET)))


def subsample(image):
    """Every s-th pixel in the last two axes (a view, no copy)."""
    array = np.asarray(image)
    if array.ndim < 2:
        return array
    step = subsample_stride(array.shape)
    if step == 1:
        return array
    return array[..., ::step, ::step]


def finite_values(array):
    """The finite values of *array*, flattened (integers are always finite)."""
    flat = np.asarray(array).reshape(-1)
    if np.issubdtype(flat.dtype, np.integer) or flat.dtype == np.bool_:
        return flat
    return flat[np.isfinite(flat)]


def check_percentiles(low, high):
    low, high = float(low), float(high)
    if not (0.0 <= low < high <= 100.0):
        raise ValueError(f"percentiles must satisfy 0 <= low < high <= 100, got {low}, {high}")
    return low, high


def widen(low, high):
    """A usable (low < high) range: a flat image gets a tiny padding."""
    low, high = float(low), float(high)
    if high < low:
        low, high = high, low
    if low == high:
        padding = max(abs(low) * 1.0e-6, 1.0e-12)
        low, high = low - padding, high + padding
    return low, high


def symmetric(levels):
    """(-m, +m), m = max(|low|, |high|)."""
    low, high = levels
    m = max(abs(float(low)), abs(float(high)))
    return widen(-m, m)


def percentile_levels(image, low=DEFAULT_PERCENTILES[0], high=DEFAULT_PERCENTILES[1],
                      symmetric_around_zero=False):
    """Auto display range of *image*: (low-th, high-th percentile) of its
    finite pixels (subsampled for large images), optionally symmetric
    around 0. None when no pixel is finite."""
    low, high = check_percentiles(low, high)
    values = finite_values(subsample(image))
    if values.size == 0:
        return None
    if low == 0.0 and high == 100.0:
        levels = (float(values.min()), float(values.max()))
    else:
        found = np.percentile(values, (low, high))
        levels = (float(found[0]), float(found[1]))
    if symmetric_around_zero:
        return symmetric(levels)
    return widen(*levels)


def preset_name(low, high):
    """The preset text for (low, high), or None for a custom pair."""
    for text, preset_low, preset_high in PERCENTILE_PRESETS:
        if math.isclose(low, preset_low, abs_tol=1e-9) and math.isclose(
                high, preset_high, abs_tol=1e-9):
            return text
    return None


def format_value(value):
    return f"{value:.4g}"


def percentiles_text(low, high):
    if low == 0.0 and high == 100.0:
        return "min/max"
    return f"{low:g}–{high:g} %"


def levels_text(mode, levels, low, high, symmetric_around_zero=False):
    """E.g. "Levels: 312 – 829 (auto 0.5–99.5 %)"."""
    if levels is None:
        values = "–"
    else:
        values = f"{format_value(levels[0])} – {format_value(levels[1])}"
    if mode == AUTO:
        how = f"auto {percentiles_text(low, high)}"
        if symmetric_around_zero:
            how += ", symmetric"
    elif mode == MANUAL:
        how = "manual"
    else:
        how = "held"
    return f"Levels: {values} ({how})"
