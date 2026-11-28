"""What a Zero Field run writes to disk: full images, binned images, or
only the mean over the image ("saved image data").

GUI-free; used by ZeroFieldExperiment (reducing each stored plane), the
Zero Field window and queue (settings, size estimate) and by the readers
(analysis/zero_field_averaging.py, the scripts) to tell whether a file holds
images at all.

Modes (``saved_image_mode``):

- ``"full"``: every plane as acquired (the default; the layout as before).
- ``"binned"``: each saved plane averaged over ``bin_factor`` x
  ``bin_factor`` blocks (mean, not sum, so counts/pixel stay comparable).
  Trailing rows/columns that do not fill a block are dropped.
- ``"roi_mean"``: no images. Each plane becomes one value, its mean over the
  whole image (= the acquisition ROI, the region behind the live "Mean
  Fluorescence"), stored as a 1 x 1 plane so the first axis is still the
  field point. Per-frame means are stored alongside (frame_means).

Only what is written changes: acquisition, timing, magnet commands and the
ratio (computed per pixel on the full planes) are the same in every mode.

Full and binned image datasets are written as float32 (STORAGE_DTYPES); a
single full-mode sweep leaves out its ratio, which is exactly data /
reference (omits_sweep_ratio(), OMITTED_DATASETS). Readers get a ratio
through load_ratio() / load_ratio_plane(), stored or recomputed.
"""

import math

import numpy as np

FULL = "full"
BINNED = "binned"
ROI_MEAN = "roi_mean"
MODES = (FULL, BINNED, ROI_MEAN)
BIN_FACTORS = (2, 4, 8)
DEFAULT_MODE = FULL
DEFAULT_BIN_FACTOR = 2

MODE_LABELS = {
    FULL: "Full images",
    BINNED: "Binned images",
    ROI_MEAN: "ROI mean only",
}

NO_IMAGES_MESSAGE = "No images saved in this file (ROI mean mode)."

# Per-point extra datasets holding the per-frame means of one scan, shape
# (field points, scans, frames per point); ROI mean mode only.
FRAME_MEANS = "frame_means"
REFERENCE_FRAME_MEANS = "reference_frame_means"


def validate(mode, bin_factor=None):
    """(mode, bin_factor) normalised; bin_factor is None unless binned.
    Raises ValueError for an unknown mode or factor."""
    if mode not in MODES:
        raise ValueError(f"saved_image_mode must be one of {MODES}, not {mode!r}")
    if mode != BINNED:
        return mode, None
    if isinstance(bin_factor, bool) or bin_factor not in BIN_FACTORS:
        raise ValueError(f"bin_factor must be one of {BIN_FACTORS}, not {bin_factor!r}")
    return mode, int(bin_factor)


def file_mode(metadata):
    """The saved_image_mode a file's metadata records ("full" if absent:
    every file written before the setting existed has full images)."""
    return (metadata or {}).get("saved_image_mode", FULL)


def has_images(metadata):
    return file_mode(metadata) != ROI_MEAN


def require_images(metadata, source="this file"):
    """Raise ValueError with NO_IMAGES_MESSAGE if *metadata* says the file
    holds no images (ROI mean mode)."""
    if not has_images(metadata):
        raise ValueError(f"{source}: {NO_IMAGES_MESSAGE}")


# ---- on-disk dtype and the omitted ratio ---------------------------------

# Image datasets (data, reference, ratio and the direction averages) are
# written as float32 in full and binned modes: ~7 significant digits, far
# below the shot noise of a frame average, at half the bytes. Everything in
# memory (acquisition, ratio, running averages) stays float64; only the
# write casts. ROI mean files are tiny and stay float64.
STORAGE_DTYPES = {FULL: np.float32, BINNED: np.float32, ROI_MEAN: None}

RATIO = "ratio"
REFERENCE = "reference"
# Metadata key naming the datasets a file deliberately does not store, each
# with how to recompute it from the datasets it does store.
OMITTED_DATASETS = "omitted_datasets"
RATIO_RECIPE = (
    "ratio = data / reference per pixel, computed in float64; NaN where "
    "reference == 0. Recomputed by framework.saved_image_data.load_ratio()."
)


def storage_dtype(mode):
    """numpy dtype image datasets are written as in *mode* (None: as is)."""
    return STORAGE_DTYPES[mode]


def omits_sweep_ratio(mode, reference_enabled):
    """Whether a single sweep's ``ratio`` is left out of the file.

    Only in full mode: there each sweep's ratio is exactly data / reference
    of the same file, per pixel. Binned and ROI mean planes are means of the
    per-pixel ratio, which no longer equal a ratio of the saved means, and a
    multi-scan average's ratio is the mean of per-scan ratios, not the ratio
    of the averaged planes; those are always saved."""
    return bool(reference_enabled) and mode == FULL


def ratio_from(signal, reference):
    """Per-pixel signal / reference in float64, NaN where reference is 0:
    the rule ZeroFieldExperiment applies at acquisition."""
    signal = np.asarray(signal, dtype=np.float64)
    reference = np.asarray(reference, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = signal / reference
    ratio[reference == 0] = np.nan
    return ratio


def _ratio_omitted(metadata):
    return RATIO in ((metadata or {}).get(OMITTED_DATASETS) or {})


def load_ratio(cube):
    """A cube's per-point ``ratio`` planes, or None if it has none.

    Returns the stored dataset if present (every older file, averages,
    binned and ROI mean files). If the file says the ratio was omitted
    (OMITTED_DATASETS, single sweeps in full mode) it is recomputed from
    data and reference with ratio_from(). The one loader for every reader
    (the live/completed-scan curves, analysis/zero_field_averaging.py,
    scripts), so they all get the same values."""
    extras = getattr(cube, "extra_datasets", None) or {}
    if RATIO in extras:
        return np.asarray(extras[RATIO])
    if (
        _ratio_omitted(cube.metadata)
        and REFERENCE in extras
        and cube.data is not None
    ):
        return ratio_from(cube.data, extras[REFERENCE])
    return None


def load_ratio_plane(path, index):
    """Plane *index* of an HDF5 file's ratio (stored or recomputed, see
    load_ratio()), or None if the file has none. Reads one plane only."""
    import json

    import h5py

    with h5py.File(path, "r") as handle:
        if RATIO in handle:
            return np.asarray(handle[RATIO][index, ...])
        raw = handle["metadata_json"][()]
        metadata = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        if _ratio_omitted(metadata) and REFERENCE in handle and "data" in handle:
            return ratio_from(handle["data"][index, ...], handle[REFERENCE][index, ...])
    return None


# ---- reducing one plane ---------------------------------------------------

def binned_shape(shape, factor):
    height, width = shape[:2]
    return (height // factor, width // factor)


def cropped_pixels(shape, factor):
    """(rows, columns) dropped because they do not fill a whole block."""
    height, width = shape[:2]
    return (height % factor, width % factor)


def bin_image(image, factor):
    """Mean over factor x factor blocks, float64. Trailing rows/columns that
    don't fill a block are dropped; an image smaller than one block is
    refused (there would be nothing to save)."""
    image = np.asarray(image, dtype=np.float64)
    height, width = binned_shape(image.shape, factor)
    if height < 1 or width < 1:
        raise ValueError(
            f"Image {image.shape[0]} x {image.shape[1]} px is smaller than one "
            f"{factor} x {factor} bin."
        )
    blocks = image[: height * factor, : width * factor]
    return blocks.reshape(height, factor, width, factor).mean(axis=(1, 3))


def reduce_plane(image, mode, bin_factor=None):
    """The plane to store for *image* in *mode*. Full: *image* itself
    (unchanged, no copy). Binned: bin_image(). ROI mean: a 1 x 1 plane
    holding np.mean(image) (NaN pixels, e.g. a ratio's, give NaN, as the
    mean of a full plane would)."""
    if mode == FULL:
        return image
    if mode == BINNED:
        return bin_image(image, bin_factor)
    if mode == ROI_MEAN:
        return np.full((1, 1), np.mean(np.asarray(image, dtype=np.float64)))
    raise ValueError(f"Unknown saved_image_mode {mode!r}")


def reduce_ratio_plane(ratio, mode, bin_factor=None):
    """(plane to store, pixels skipped) for a per-pixel ratio plane.

    Like reduce_plane(), but binned and ROI mean averages skip non-finite
    pixels (NaN where the reference was 0), as the live plot does
    (zero_field_worker.mean_ratio()): one bad pixel no longer makes the
    whole point (or bin) NaN. A bin or image with no finite pixel is NaN.
    Full mode stores the plane unchanged and skips nothing."""
    if mode == FULL:
        return ratio, 0
    ratio = np.asarray(ratio, dtype=np.float64)
    if mode == ROI_MEAN:
        finite = np.isfinite(ratio)
        count = int(np.count_nonzero(finite))
        value = float(ratio[finite].mean()) if count else float("nan")
        return np.full((1, 1), value), int(ratio.size - count)
    if mode == BINNED:
        height, width = binned_shape(ratio.shape, bin_factor)
        if height < 1 or width < 1:
            raise ValueError(
                f"Image {ratio.shape[0]} x {ratio.shape[1]} px is smaller than "
                f"one {bin_factor} x {bin_factor} bin."
            )
        blocks = ratio[: height * bin_factor, : width * bin_factor]
        finite = np.isfinite(blocks)
        shape = (height, bin_factor, width, bin_factor)
        sums = np.where(finite, blocks, 0.0).reshape(shape).sum(axis=(1, 3))
        counts = finite.reshape(shape).sum(axis=(1, 3))
        with np.errstate(divide="ignore", invalid="ignore"):
            plane = np.where(counts > 0, sums / np.maximum(counts, 1), np.nan)
        return plane, int(blocks.size - np.count_nonzero(finite))
    raise ValueError(f"Unknown saved_image_mode {mode!r}")


def saved_shape(shape, mode, bin_factor=None):
    if mode == BINNED:
        return binned_shape(shape, bin_factor)
    if mode == ROI_MEAN:
        return (1, 1)
    return tuple(shape[:2])


def plane_metadata(mode, bin_factor, acquired_shape, acquisition_roi):
    """Metadata describing the stored planes, once the image shape is known."""
    height, width = (int(n) for n in acquired_shape[:2])
    metadata = {
        "saved_image_mode": mode,
        "bin_factor": bin_factor if mode == BINNED else None,
        "image_shape_acquired": [height, width],
        "image_shape_saved": list(saved_shape((height, width), mode, bin_factor)),
    }
    if mode == BINNED:
        metadata["binning_cropped_px"] = list(cropped_pixels((height, width), bin_factor))
    if mode == ROI_MEAN:
        # The region every value is the mean of: the whole acquired image,
        # which is the camera's acquisition ROI (full sensor if None).
        metadata["roi_mean_region_px"] = [0, 0, width, height]
        metadata["roi_mean_acquisition_roi"] = (
            None if acquisition_roi is None else list(acquisition_roi)
        )
    return metadata


DEFINITIONS = {
    BINNED: {
        "saved_image_mode": (
            "'binned': data, reference, ratio (and the direction averages) "
            "are the acquired planes averaged over bin_factor x bin_factor "
            "pixel blocks (mean, so counts/pixel are unchanged). Trailing "
            "rows/columns that did not fill a block (binning_cropped_px: "
            "[rows, columns]) are not saved. ratio is the bin mean of the "
            "per-pixel ratio over its finite pixels (NaN where the reference "
            "was 0 is skipped; NaN only if no pixel of the bin is finite). "
            "Image datasets are float32. image_shape_acquired / "
            "image_shape_saved: [height, width] before / after binning."
        ),
        "ratio_pixels_skipped": (
            "Per point: number of non-finite ratio pixels left out of the bin "
            "means (in field order like data). A multi-scan average holds the "
            "sum over its scans."
        ),
    },
    ROI_MEAN: {
        "saved_image_mode": (
            "'roi_mean': no images saved. data, reference and ratio (and the "
            "direction averages) hold one value per point, shape (points, 1, "
            "1): the mean over the whole acquired image (roi_mean_region_px "
            "[x0, y0, x1, y1] in image pixels, i.e. the acquisition ROI "
            "roi_mean_acquisition_roi in sensor pixels; null = full sensor), "
            "the same region as the live 'Mean Fluorescence'. ratio is the "
            "image mean of the per-pixel signal/reference ratio over its "
            "finite pixels (NaN where the reference was 0 is skipped), the "
            "same value as the live plot; NaN only if no pixel is finite. "
            "Stored as float64."
        ),
        "ratio_pixels_skipped": (
            "Per point: number of non-finite ratio pixels left out of the "
            "ratio's image mean (in field order like data). A multi-scan "
            "average holds the sum over its scans."
        ),
        FRAME_MEANS: (
            "Dataset (roi_mean only): image mean of every single camera frame "
            "of the signal half, shape (points, scans, frames per point), in "
            "the same point order as data; averaged over scans and frames it "
            "equals data. A multi-scan average keeps every completed scan "
            "(axis 1, scan order). reference_frame_means: the same for the "
            "reference half."
        ),
    },
}


# ---- estimated size on disk ----------------------------------------------

# gzip ratios (stored / raw) of float32 planes, measured by re-writing the
# rig's 293 MB file (2026-11-27, 41 x 450 x 516, 20 frames per point) as
# float32 with the same chunking and gzip settings: count planes ~0.50, ratio
# planes ~0.61; 4 x 4 binned planes ~0.59 for both. (As float64 they were
# 0.40 and 0.77.) ROI mean planes are float64 and too small to compress.
_COUNTS_RATIO_FULL = 0.50
_RATIO_RATIO_FULL = 0.62
_RATIO_BINNED = 0.59
# Metadata JSON and HDF5 structure per file (measured in --sim; the
# per-point lists dominate).
_FILE_OVERHEAD_BYTES = 20_000
_FILE_OVERHEAD_PER_POINT = 1_000


def acquired_image_shape(acquisition_roi, binning, camera=None):
    """(height, width) of the frames a run would acquire, or None if not
    known yet. From the acquisition ROI and binning; for the full sensor,
    from the simulator's sensor shape or the camera's last frame. Reads
    cached attributes only (no camera I/O)."""
    try:
        b = max(1, int(binning or 1))
    except (TypeError, ValueError):
        b = 1
    if acquisition_roi is not None:
        try:
            x0, y0, x1, y1 = acquisition_roi
            return (max(1, round((y1 - y0) / b)), max(1, round((x1 - x0) / b)))
        except (TypeError, ValueError):
            return None
    sensor = getattr(camera, "image_shape", None)
    if isinstance(sensor, tuple) and len(sensor) >= 2:
        return (max(1, sensor[0] // b), max(1, sensor[1] // b))
    frame = getattr(camera, "latest_frame", None)
    if isinstance(frame, np.ndarray) and frame.ndim == 2:
        return tuple(int(n) for n in frame.shape)
    return None


def estimate_run_bytes(config, image_shape):
    """Approximate bytes a run with *config* (ZeroFieldWidget.get_config())
    writes, or None if the image shape is unknown (and needed). 0 when
    saving is off. Every file of the run: the single-scan file, or the
    average plus any kept individual scans."""
    if not config.get("save_data", True):
        return 0
    mode = config.get("saved_image_mode", FULL)
    factor = config.get("bin_factor", DEFAULT_BIN_FACTOR)
    points = int(config["field_points"])
    repeats = int(config["averages"])
    scans = int(config["num_scans"]) if config.get("averaging_enabled") else 1
    reference = bool(config.get("reference_enabled"))
    alternate = bool(config.get("alternate_direction")) and scans > 1

    if mode == ROI_MEAN:
        pixels = 1
        counts_ratio = ratio_ratio = 1.0
    else:
        if image_shape is None:
            return None
        shape = saved_shape(image_shape, mode, factor)
        pixels = max(1, shape[0] * shape[1])
        if mode == FULL:
            counts_ratio, ratio_ratio = _COUNTS_RATIO_FULL, _RATIO_RATIO_FULL
        else:
            counts_ratio = ratio_ratio = _RATIO_BINNED
    dtype = storage_dtype(mode)
    value_bytes = 8 if dtype is None else np.dtype(dtype).itemsize
    plane_bytes = points * pixels * value_bytes

    def file_bytes(counts_planes, ratio_planes, frame_scans):
        size = plane_bytes * (counts_planes * counts_ratio + ratio_planes * ratio_ratio)
        if mode == ROI_MEAN:
            size += points * frame_scans * repeats * 8 * (2 if reference else 1)
        return size + _FILE_OVERHEAD_BYTES + _FILE_OVERHEAD_PER_POINT * points

    # A single sweep's file (single-scan run, kept individual scans) has no
    # ratio in full mode: it is recomputed from data / reference.
    sweep_ratio_planes = 0 if omits_sweep_ratio(mode, reference) else int(reference)
    single = file_bytes(1 + reference, sweep_ratio_planes, 1)
    if scans == 1:
        return int(single)
    average = file_bytes(
        1 + reference + (2 if alternate else 0),
        int(reference) * (3 if alternate else 1),
        scans,
    )
    raw = scans * single if config.get("save_raw_scans") else 0
    return int(average + raw)


def format_bytes(size):
    """"≈ 287 MB", "≈ 1.2 GB", "≈ 45 kB"."""
    if size is None:
        return "size unknown"
    units = (("GB", 1e9), ("MB", 1e6), ("kB", 1e3))
    for unit, scale in units:
        if size >= scale:
            value = size / scale
            text = f"{value:.1f}" if value < 10 else f"{value:.0f}"
            return f"≈ {text} {unit}"
    return f"≈ {int(math.ceil(size))} B"
