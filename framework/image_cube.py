"""
=====================================================
Image Cube
-----------------------------------------------------
Standard container for widefield imaging data.
=====================================================
"""

import json
import logging
import zipfile
from pathlib import Path

import h5py
import numpy as np


LOGGER = logging.getLogger(__name__)


# Datasets/attributes not backed by ``ImageCube`` fields (all bookkeeping
# below is derived from these seven names, kept in one place so the HDF5
# save/load pair can't drift apart from each other).
_HDF5_DATA_KEY = "data"
_HDF5_SCAN_AXIS_VALUES_KEY = "scan_axis_values"
_HDF5_METADATA_JSON_KEY = "metadata_json"
_HDF5_AXES_JSON_KEY = "axes_json"

# Name of the ``.npy`` member inside a legacy ``.npz`` archive that holds the
# data array. Kept separate from ``_HDF5_DATA_KEY`` so renaming the HDF5
# dataset can't silently break ``peek_shape``'s ``.npz`` reader — the two
# formats' on-disk names are independent even though they happen to match
# today.
_NPZ_DATA_MEMBER_NAME = "data"

# Names the HDF5 layout already uses; an extra dataset may not take one.
_HDF5_RESERVED_KEYS = frozenset({
    _HDF5_DATA_KEY,
    _HDF5_SCAN_AXIS_VALUES_KEY,
    _HDF5_METADATA_JSON_KEY,
    _HDF5_AXES_JSON_KEY,
})

# Prefix for extra datasets inside a legacy .npz archive, keeping them
# apart from the archive's own fixed member names.
_NPZ_EXTRA_PREFIX = "extra_dataset__"


def _validate_extra_dataset_name(name):
    if (
        not isinstance(name, str)
        or not name
        or "/" in name
        or name in _HDF5_RESERVED_KEYS
    ):
        raise ValueError(f"Invalid ImageCube extra dataset name: {name!r}")


def _decode_h5_string(value):
    """Normalize an h5py-returned string, which may arrive as bytes."""
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _is_hdf5_path(filename):
    return Path(filename).suffix.lower() in (".h5", ".hdf5")


class ImageCube:

    # =====================================================
    # INITIALIZATION
    # =====================================================

    def __init__(
        self,
        data,
        axes=None,
        metadata=None,
        experiment_type="Unknown",
        scan_axis_name=None,
        scan_axis_unit=None,
        scan_axis_values=None,
        expected_planes=None,
        extra_datasets=None,
        storage_dtype=None,
    ):

        # Named arrays saved alongside ``data`` as their own top-level HDF5
        # datasets (e.g. a Zero Field average's forward_average /
        # reverse_average), and read back by load(). Empty for most cubes.
        self.extra_datasets = {} if extra_datasets is None else dict(extra_datasets)

        # dtype that floating-point arrays (data and extra datasets) are
        # written as by save(), e.g. float32 for a Zero Field image file;
        # None writes them as they are. The cube in memory is never cast.
        self.storage_dtype = None if storage_dtype is None else np.dtype(storage_dtype)

        # When the plane count is known upfront (a scan with a fixed number
        # of points), add() fills a buffer allocated once on the first frame
        # instead of re-concatenating the whole cube per frame, which costs
        # O(N^2 * frame size) in copies. See add() and truncate().
        self._expected_planes = (
            int(expected_planes) if expected_planes and expected_planes > 0 else None
        )

        self.data = data

        self.axes = {} if axes is None else axes

        self.metadata = {} if metadata is None else metadata

        self.experiment_type = experiment_type

        # Generic scan-axis metadata.  The attributes are deliberately
        # separate from ``axes`` so legacy ImageCube callers remain valid.
        self.scan_axis_name = scan_axis_name
        self.scan_axis_unit = scan_axis_unit
        self.scan_axis_values = (
            [] if scan_axis_values is None else scan_axis_values
        )

    @property
    def data(self):
        """The acquired frames.

        For a pre-allocated cube this is a view of only the planes filled so
        far, never the unfilled remainder of the buffer -- so callers that
        count frames with ``data.shape[0]`` (e.g. after a stopped scan) see
        exactly what was acquired, with no copy.
        """
        if self._count is None or self._data is None:
            return self._data
        return self._data[:self._count]

    @data.setter
    def data(self, value):
        # Assigning data directly replaces any pre-allocated buffer; the
        # cube then behaves like one constructed from that data.
        self._data = value
        self._count = None

    def add(self, frame):
        """Append one acquired frame along the leading scan dimension."""
        frame = np.asarray(frame)

        if self._expected_planes is not None and self._data is None:
            # First frame reveals the per-plane shape: allocate once.
            self._data = np.empty(
                (self._expected_planes,) + frame.shape, dtype=np.float64
            )
            self._count = 0

        if self._count is not None:
            if self._data.shape[1:] != frame.shape:
                raise ValueError(
                    "All ImageCube frames must have the same shape."
                )
            if self._count < len(self._data):
                self._data[self._count] = frame
                self._count += 1
                return
            # More frames than declared: keep going rather than crash, but
            # say so -- from here on each frame copies the cube again.
            LOGGER.warning(
                "ImageCube received more than its expected %d planes; "
                "falling back to per-frame concatenation.",
                self._expected_planes,
            )
            self.data = self._data[:self._count]

        if self.data is None:
            self.data = frame[np.newaxis, ...]
            return

        # A legacy ImageCube may have been constructed from a single frame
        # rather than an empty acquisition buffer.
        if self.data.shape == frame.shape:
            self.data = np.stack((self.data, frame))
            return

        if self.data.shape[1:] != frame.shape:
            raise ValueError(
                "All ImageCube frames must have the same shape."
            )

        self.data = np.concatenate((self.data, frame[np.newaxis, ...]), axis=0)

    def truncate(self, n):
        """Keep only the first *n* acquired planes of a pre-allocated cube.

        For a scan stopped early. ``data`` already hides unfilled planes, so
        this exists to release the unused part of the buffer: the kept planes
        are copied into an exactly-sized array (a slice would be a view that
        keeps the whole buffer alive). No-op when nothing would be dropped,
        and for a cube that was never pre-allocated (concatenation already
        sizes it exactly).
        """
        if self._count is None or self._data is None:
            return
        n = max(0, min(int(n), self._count))
        if n == len(self._data):
            return
        if n == 0:
            # Match a cube that never received a frame.
            self._data = None
            self._count = None
            return
        self._data = self._data[:n].copy()
        self._count = n

    # =====================================================
    # DATA PROPERTIES
    # =====================================================

    @property
    def shape(self):

        return self.data.shape

    @property
    def ndim(self):

        return self.data.ndim

    # =====================================================
    # SAVE
    # =====================================================

    def save(self, filename):
        """Save to HDF5 (``.h5``/``.hdf5``) or legacy ``.npz`` otherwise."""
        if self.data is None:
            raise ValueError("Cannot save an ImageCube with no data.")
        if _is_hdf5_path(filename):
            self._save_hdf5(filename)
        else:
            self._save_npz(filename)

    def _stored(self, value):
        """*value* as written to disk: cast to storage_dtype if it is a
        floating-point array and a storage dtype is set."""
        value = np.asarray(value)
        if self.storage_dtype is not None and np.issubdtype(value.dtype, np.floating):
            return value.astype(self.storage_dtype, copy=False)
        return value

    def _save_npz(self, filename):

        extras = {}
        for name, value in self.extra_datasets.items():
            _validate_extra_dataset_name(name)
            extras[_NPZ_EXTRA_PREFIX + name] = self._stored(value)
        np.savez(
            filename,
            **extras,
            data=self._stored(self.data),
            axes=np.array(self.axes, dtype=object),
            metadata=np.array(self.metadata, dtype=object),
            experiment_type=self.experiment_type,
            scan_axis_name=self.scan_axis_name,
            scan_axis_unit=self.scan_axis_unit,
            scan_axis_values=np.array(self.scan_axis_values, dtype=object),
        )

    def _save_hdf5(self, filename):
        data = self._stored(self.data)

        # One image plane per chunk, matching plane-wise access: for arrays
        # with multiple leading dimensions, each leading-index combination
        # gets its own image chunk. A 2-D image is one chunk.
        if data.ndim >= 3:
            chunk_shape = (1,) * (data.ndim - 2) + data.shape[-2:]
        else:
            chunk_shape = data.shape
        if not chunk_shape or any(dim == 0 for dim in data.shape):
            chunk_shape = None

        with h5py.File(filename, "w") as handle:
            dataset_kwargs = {}
            if chunk_shape is not None:
                dataset_kwargs.update(
                    chunks=chunk_shape,
                    compression="gzip",
                    compression_opts=4,
                    shuffle=True,
                )
            handle.create_dataset(_HDF5_DATA_KEY, data=data, **dataset_kwargs)

            for name, value in self.extra_datasets.items():
                _validate_extra_dataset_name(name)
                value = self._stored(value)
                extra_kwargs = {}
                if value.ndim >= 3 and all(dim > 0 for dim in value.shape):
                    extra_kwargs.update(
                        chunks=(1,) * (value.ndim - 2) + value.shape[-2:],
                        compression="gzip",
                        compression_opts=4,
                        shuffle=True,
                    )
                handle.create_dataset(name, data=value, **extra_kwargs)

            # ``np.asarray(None, dtype=np.float64)`` silently yields
            # ``array(nan)`` rather than raising, so a ``None`` cube would
            # round-trip as NaN instead of ``None`` without this sentinel.
            scan_axis_values_is_none = self.scan_axis_values is None
            scan_axis_values = np.asarray(
                [] if scan_axis_values_is_none else self.scan_axis_values,
                dtype=np.float64,
            )
            handle.create_dataset(_HDF5_SCAN_AXIS_VALUES_KEY, data=scan_axis_values)
            handle.attrs["scan_axis_values_is_none"] = scan_axis_values_is_none

            handle.create_dataset(
                _HDF5_METADATA_JSON_KEY,
                data=json.dumps(self.metadata),
                dtype=h5py.string_dtype(encoding="utf-8"),
            )
            handle.create_dataset(
                _HDF5_AXES_JSON_KEY,
                data=json.dumps(self.axes),
                dtype=h5py.string_dtype(encoding="utf-8"),
            )

            # h5py cannot store ``None`` in an attribute at all (raises
            # TypeError), so ``experiment_type`` needs the same is-none
            # sentinel already used for ``scan_axis_name``/``scan_axis_unit``.
            handle.attrs["experiment_type_is_none"] = self.experiment_type is None
            handle.attrs["experiment_type"] = self.experiment_type or ""
            handle.attrs["scan_axis_name_is_none"] = self.scan_axis_name is None
            handle.attrs["scan_axis_name"] = self.scan_axis_name or ""
            handle.attrs["scan_axis_unit_is_none"] = self.scan_axis_unit is None
            handle.attrs["scan_axis_unit"] = self.scan_axis_unit or ""

    # =====================================================
    # LOAD
    # =====================================================

    @staticmethod
    def load(filename):
        """Load from HDF5 (``.h5``/``.hdf5``) or legacy ``.npz`` otherwise."""
        if _is_hdf5_path(filename):
            return ImageCube._load_hdf5(filename)
        return ImageCube._load_npz(filename)

    @staticmethod
    def _load_npz(filename):

        with np.load(filename, allow_pickle=True) as saved:

            extra_datasets = {
                key[len(_NPZ_EXTRA_PREFIX):]: saved[key]
                for key in saved.files
                if key.startswith(_NPZ_EXTRA_PREFIX)
            }
            return ImageCube(
                extra_datasets=extra_datasets,
                data=saved["data"],
                axes=saved["axes"].item(),
                metadata=saved["metadata"].item(),
                experiment_type=saved["experiment_type"].item(),
                scan_axis_name=(
                    saved["scan_axis_name"].item()
                    if "scan_axis_name" in saved else None
                ),
                scan_axis_unit=(
                    saved["scan_axis_unit"].item()
                    if "scan_axis_unit" in saved else None
                ),
                scan_axis_values=(
                    saved["scan_axis_values"].tolist()
                    if "scan_axis_values" in saved else []
                ),
            )

    @staticmethod
    def _load_hdf5(filename):
        with h5py.File(filename, "r") as handle:
            # A streaming writer (see ImageCubeStreamWriter) creates the
            # data dataset lazily, on its first write_plane() call, since
            # only the first acquired frame reveals the per-plane shape.  A
            # file interrupted before that call has no dataset at all yet --
            # a legitimate partial state, matching ImageCube(data=None, ...)
            # elsewhere in this class -- not a corrupt file.
            data = handle[_HDF5_DATA_KEY][()] if _HDF5_DATA_KEY in handle else None
            scan_axis_values = (
                None if handle.attrs.get("scan_axis_values_is_none", False)
                else handle[_HDF5_SCAN_AXIS_VALUES_KEY][()].tolist()
            )
            metadata = json.loads(
                _decode_h5_string(handle[_HDF5_METADATA_JSON_KEY][()])
            )
            axes = json.loads(_decode_h5_string(handle[_HDF5_AXES_JSON_KEY][()]))
            extra_datasets = {
                name: handle[name][()]
                for name in handle.keys()
                if name not in _HDF5_RESERVED_KEYS
                and isinstance(handle[name], h5py.Dataset)
            }

            experiment_type = (
                None if handle.attrs.get("experiment_type_is_none", False)
                else _decode_h5_string(
                    handle.attrs.get("experiment_type", "Unknown")
                )
            )
            scan_axis_name = (
                None if handle.attrs.get("scan_axis_name_is_none", False)
                else _decode_h5_string(handle.attrs.get("scan_axis_name", ""))
            )
            scan_axis_unit = (
                None if handle.attrs.get("scan_axis_unit_is_none", False)
                else _decode_h5_string(handle.attrs.get("scan_axis_unit", ""))
            )

        return ImageCube(
            data=data,
            axes=axes,
            metadata=metadata,
            experiment_type=experiment_type,
            scan_axis_name=scan_axis_name,
            scan_axis_unit=scan_axis_unit,
            scan_axis_values=scan_axis_values,
            extra_datasets=extra_datasets,
        )

    # =====================================================
    # STREAMING WRITE (incremental, crash-safe -- HDF5 only)
    # =====================================================

    @staticmethod
    def open_streaming_write(
        filename,
        num_planes,
        axes=None,
        metadata=None,
        experiment_type="Unknown",
        scan_axis_name=None,
        scan_axis_unit=None,
        scan_axis_values=None,
        dtype=None,
    ):
        """Open *filename* for incremental, crash-safe plane-by-plane writes.

        HDF5 only -- see :class:`ImageCubeStreamWriter`. Everything passed
        here is written immediately; the returned writer's ``write_plane()``
        fills in frame data as it's acquired, and ``finalize()`` merges any
        metadata only known once the scan ends and marks the file complete.
        """
        if not _is_hdf5_path(filename):
            raise NotImplementedError(
                "Streaming writes are only supported for HDF5 (.h5/.hdf5) "
                "files; .npz has no incremental write path."
            )
        return ImageCubeStreamWriter(
            filename,
            num_planes,
            axes=axes,
            metadata=metadata,
            experiment_type=experiment_type,
            scan_axis_name=scan_axis_name,
            scan_axis_unit=scan_axis_unit,
            scan_axis_values=scan_axis_values,
            dtype=dtype,
        )

    # =====================================================
    # SHAPE / PLANE-LEVEL ACCESS (no full-cube load)
    # =====================================================

    @staticmethod
    def peek_shape(filename):
        """Return the on-disk data shape without loading any frame data.

        Supported for both HDF5 and ``.npz`` — the ``.npz`` path reads only
        the ``.npy`` array header from within the zip, the same technique
        ``analysis/average_zero_field_scans.py`` already uses to avoid
        materializing whole scans.
        """
        if _is_hdf5_path(filename):
            with h5py.File(filename, "r") as handle:
                return tuple(handle[_HDF5_DATA_KEY].shape)

        with zipfile.ZipFile(filename) as archive:
            with archive.open(f"{_NPZ_DATA_MEMBER_NAME}.npy") as member:
                version = np.lib.format.read_magic(member)
                if version != (1, 0):
                    raise ValueError(
                        f"Unsupported NPY version {version} in {filename!r}."
                    )
                shape, _, _ = np.lib.format.read_array_header_1_0(member)
        return tuple(shape)

    @staticmethod
    def load_plane(filename, index, name=_HDF5_DATA_KEY):
        """Return one frame (``data[index]``, or plane *index* of the extra
        dataset *name*) without loading the full cube.

        HDF5 only.  ``.npz`` has no efficient single-plane read path through
        the public numpy API — ``np.load`` on a zip member materializes the
        whole array on first access, so a lazy read would require the same
        manual zip/byte-offset parsing ``analysis/`` scripts do, which is
        out of scope for ``ImageCube`` itself.
        """
        if not _is_hdf5_path(filename):
            raise NotImplementedError(
                "Plane-level reads are only supported for HDF5 (.h5/.hdf5) "
                "files; .npz has no efficient single-plane read path."
            )
        with h5py.File(filename, "r") as handle:
            return handle[name][index, ...]

    # =====================================================
    # STRING REPRESENTATION
    # =====================================================

    def __repr__(self):

        return (
            "ImageCube("
            f"experiment='{self.experiment_type}', "
            f"shape={self.shape}"
            ")"
        )


def merge_hdf5_metadata(path, metadata):
    """Merge *metadata* into an existing streamed HDF5 file's metadata blob,
    in place, without touching the ``data`` or ``scan_axis_values`` datasets.

    Used when a single-scan run's streamed file is itself the deliverable:
    the writer already closed (correctly marking ``scan_complete``/truncating
    on a stop) before the experiment finishes computing metadata that
    depends on the final in-memory cube (image dimensions, averaging_enabled,
    experiment_complete, ...); this lets that metadata reach the file without
    a second full pixel-data rewrite.

    ``metadata_json`` is a scalar variable-length string dataset, so this
    reassigns its value directly (``dset[()] = ...``) rather than deleting
    and recreating the dataset. Confirmed empirically (grown and shrunk
    in place, reopened with a fresh handle, no leftover datasets) that HDF5's
    vlen storage -- a fixed-size heap pointer plus a separately-allocated
    heap blob -- makes this a single write, unlike del-then-create which
    would leave the file with no metadata dataset at all if the process died
    in between. That matters here because, unlike a redundant raw-scan copy,
    this file is the only copy of the data.
    """
    with h5py.File(path, "a") as handle:
        existing = json.loads(handle[_HDF5_METADATA_JSON_KEY][()])
        existing.update(metadata)
        handle[_HDF5_METADATA_JSON_KEY][()] = json.dumps(existing)
        handle.flush()


class ImageCubeStreamWriter:
    """Incrementally writes an HDF5 ImageCube to disk as planes are acquired.

    Created via :meth:`ImageCube.open_streaming_write`, not directly. The
    data dataset is pre-allocated to ``(num_planes, *frame_shape)`` once the
    first :meth:`write_plane` call reveals ``frame_shape`` -- only the
    camera/ROI determine that, not anything known before acquisition starts,
    matching how :meth:`ImageCube.add` also discovers shape lazily.

    ``metadata`` is a live, growing dict, not a fixed pre-declared list:
    every :meth:`write_plane` call bumps ``metadata["planes_written"]`` and
    rewrites the metadata JSON blob, so a reader can always tell how many
    leading planes are trustworthy versus HDF5's zero-fill for the rest (a
    partially-written file always has the full ``(num_planes, *frame_shape)``
    dataset shape -- HDF5 never allocates unwritten chunks -- so shape alone
    can't distinguish a partial file from a complete one).

    ``metadata["scan_complete"]`` is the authoritative completion flag: it
    starts, and stays, ``False`` until :meth:`finalize` is called, so a file
    left behind by a crash, a forced quit, or a caller that simply forgot to
    finalize is unambiguously marked incomplete rather than requiring a
    reader to infer completeness from plane count, file age, or a clean
    process exit.

    :meth:`write_plane` calls ``flush()`` after every plane (and after the
    metadata rewrite that follows it), which pushes HDF5's internal buffers
    to the OS -- durable against the writing process being killed, but not
    against a power loss or OS crash, which would additionally need
    ``os.fsync()`` at real per-point I/O cost.
    """

    def __init__(
        self,
        filename,
        num_planes,
        axes=None,
        metadata=None,
        experiment_type="Unknown",
        scan_axis_name=None,
        scan_axis_unit=None,
        scan_axis_values=None,
        dtype=None,
    ):
        if num_planes < 1:
            raise ValueError("num_planes must be at least 1.")

        self.filename = filename
        self.num_planes = num_planes
        self.dtype = None if dtype is None else np.dtype(dtype)
        self.axes = {} if axes is None else axes
        self.metadata = dict({} if metadata is None else metadata)
        self.metadata.setdefault("planes_written", 0)
        self.metadata["scan_complete"] = False
        self.experiment_type = experiment_type
        self.scan_axis_name = scan_axis_name
        self.scan_axis_unit = scan_axis_unit
        self.scan_axis_values = (
            [] if scan_axis_values is None else scan_axis_values
        )

        self._dataset = None
        self._frame_shape = None
        # Extra per-plane datasets (see write_extra_plane), by name.
        self._extra_datasets = {}
        self._closed = False
        self._handle = h5py.File(filename, "w")

        scan_axis_values_is_none = self.scan_axis_values is None
        scan_axis_values_array = np.asarray(
            [] if scan_axis_values_is_none else self.scan_axis_values,
            dtype=np.float64,
        )
        self._handle.create_dataset(
            _HDF5_SCAN_AXIS_VALUES_KEY, data=scan_axis_values_array
        )
        self._handle.attrs["scan_axis_values_is_none"] = scan_axis_values_is_none

        self._handle.create_dataset(
            _HDF5_AXES_JSON_KEY,
            data=json.dumps(self.axes),
            dtype=h5py.string_dtype(encoding="utf-8"),
        )

        self._handle.attrs["experiment_type_is_none"] = self.experiment_type is None
        self._handle.attrs["experiment_type"] = self.experiment_type or ""
        self._handle.attrs["scan_axis_name_is_none"] = self.scan_axis_name is None
        self._handle.attrs["scan_axis_name"] = self.scan_axis_name or ""
        self._handle.attrs["scan_axis_unit_is_none"] = self.scan_axis_unit is None
        self._handle.attrs["scan_axis_unit"] = self.scan_axis_unit or ""

        self._write_metadata_json()
        self._handle.flush()

    def _write_metadata_json(self):
        # Rewritten in place after the first write (as merge_hdf5_metadata()
        # does): delete-and-recreate left every old copy as unreclaimed file
        # space -- ~9 kB per plane, which dominated a small (ROI mean) file
        # -- and briefly left the file with no metadata dataset at all.
        if _HDF5_METADATA_JSON_KEY in self._handle:
            self._handle[_HDF5_METADATA_JSON_KEY][()] = json.dumps(self.metadata)
            return
        self._handle.create_dataset(
            _HDF5_METADATA_JSON_KEY,
            data=json.dumps(self.metadata),
            dtype=h5py.string_dtype(encoding="utf-8"),
        )

    def write_plane(self, index, frame):
        """Write one acquired frame at *index* and flush it durably to disk."""
        if self._closed:
            raise ValueError("Cannot write to a closed ImageCubeStreamWriter.")
        if not 0 <= index < self.num_planes:
            raise ValueError(
                f"Plane index {index} is out of range for {self.num_planes} planes."
            )

        frame = np.asarray(frame)
        if self._dataset is None:
            if self.dtype is None:
                self.dtype = frame.dtype
            else:
                frame = frame.astype(self.dtype, copy=False)
            chunk_shape = (1,) + frame.shape
            self._dataset = self._handle.create_dataset(
                _HDF5_DATA_KEY,
                shape=(self.num_planes,) + frame.shape,
                dtype=self.dtype,
                chunks=chunk_shape,
                compression="gzip",
                compression_opts=4,
                shuffle=True,
            )
            self._frame_shape = frame.shape
        else:
            frame = frame.astype(self.dtype, copy=False)
            if frame.shape != self._frame_shape:
                raise ValueError(
                    "All streamed planes must have the same shape "
                    f"(expected {self._frame_shape}, got {frame.shape})."
                )

        self._dataset[index] = frame
        self._handle.flush()

        self.metadata["planes_written"] = max(
            self.metadata.get("planes_written", 0), index + 1
        )
        self._write_metadata_json()
        self._handle.flush()

    def write_extra_plane(self, name, index, frame):
        """Write plane *index* of the extra dataset *name* and flush it.

        For per-plane companions of ``data`` (e.g. a Zero Field scan's
        reference / ratio planes), stored as top-level datasets that
        ImageCube.load() returns in ``extra_datasets``. Created on first use
        with the frame's shape and dtype. Write a point's extra planes
        before its data plane: ``planes_written`` (bumped by write_plane)
        then never counts a plane whose extras are missing, and close()
        truncates every extra to ``planes_written`` like ``data``.
        """
        if self._closed:
            raise ValueError("Cannot write to a closed ImageCubeStreamWriter.")
        if not 0 <= index < self.num_planes:
            raise ValueError(
                f"Plane index {index} is out of range for {self.num_planes} planes."
            )
        _validate_extra_dataset_name(name)
        frame = np.asarray(frame)
        dataset = self._extra_datasets.get(name)
        if dataset is None:
            dataset = self._handle.create_dataset(
                name,
                shape=(self.num_planes,) + frame.shape,
                dtype=frame.dtype,
                chunks=(1,) + frame.shape,
                compression="gzip",
                compression_opts=4,
                shuffle=True,
            )
            self._extra_datasets[name] = dataset
        elif dataset.shape[1:] != frame.shape:
            raise ValueError(
                f"All streamed {name} planes must have the same shape "
                f"(expected {dataset.shape[1:]}, got {frame.shape})."
            )
        dataset[index] = frame.astype(dataset.dtype, copy=False)
        self._handle.flush()

    def update_metadata(self, metadata):
        """Merge *metadata* into the file's metadata without touching
        ``scan_complete`` -- for bookkeeping only known partway through a
        scan (e.g. whether it was stopped by the user).
        """
        if self._closed:
            raise ValueError("Cannot update a closed ImageCubeStreamWriter.")
        self.metadata.update(metadata)
        self._write_metadata_json()
        self._handle.flush()

    def finalize(self, metadata=None):
        """Merge any final metadata, mark the file complete, and close it.

        This is the only method that sets ``scan_complete = True``. A file
        that never reaches this call -- because the process was killed, an
        exception propagated, or a caller simply forgot -- stays marked
        incomplete: completion is never inferred from a clean exit, only
        recorded explicitly.
        """
        if self._closed:
            raise ValueError("Cannot finalize a closed ImageCubeStreamWriter.")
        planes_written = self.metadata.get("planes_written", 0)
        if planes_written != self.num_planes:
            # Guards the same invariant this whole class exists to protect:
            # scan_complete must never be claimed for a file that doesn't
            # actually hold num_planes real frames. Today's only caller
            # (ZeroFieldExperiment) already only calls finalize() once every
            # point has been written, so this should never fire in
            # practice -- it's here to catch a caller bug loudly instead of
            # letting a mismatched "complete" file reach disk.
            raise ValueError(
                f"Cannot finalize: only {planes_written} of {self.num_planes} "
                "planes were written. Call close() instead for a partial scan."
            )
        if metadata:
            self.metadata.update(metadata)
        self.metadata["scan_complete"] = True
        self._write_metadata_json()
        self.close()

    def close(self):
        """Flush and close the file, without changing scan_complete.

        If the writer is closing incomplete (scan_complete is still False),
        truncates the data and scan_axis_values datasets to exactly the
        planes actually written first. Without this, a partial file's data
        dataset stays pre-allocated to num_planes -- HDF5 fills unwritten
        chunks with a fill value (0 for a float dataset) that is byte-
        indistinguishable from real acquired data to any reader that
        doesn't separately check planes_written/scan_complete. A partial
        file must contain only real data, not fabricated frames.
        """
        if self._closed:
            return
        if not self.metadata.get("scan_complete", False):
            self._truncate_to_planes_written()
        self._handle.flush()
        self._handle.close()
        self._closed = True

    def _truncate_to_planes_written(self):
        planes_written = self.metadata.get("planes_written", 0)
        if planes_written != self.num_planes:
            # Extra planes are written before their data plane, so an extra
            # can hold one plane more than planes_written; drop it too.
            for dataset in self._extra_datasets.values():
                dataset.resize((planes_written,) + dataset.shape[1:])
        if self._dataset is None or planes_written == self.num_planes:
            # Nothing written yet (no dataset was ever created), or already
            # full -- nothing to truncate either way.
            return
        # The data dataset is chunked, which is all resize() requires --
        # h5py defaults maxshape to the initial shape when not given
        # explicitly, and that default already permits shrinking (it only
        # blocks growing beyond it), confirmed empirically against this
        # exact creation pattern before relying on it here.
        self._dataset.resize((planes_written,) + self._frame_shape)
        # scan_axis_values is written in full at open time (the complete
        # planned sweep is known upfront) as a plain, non-chunked dataset,
        # so it isn't resizable -- recreate it truncated instead.
        existing = self._handle[_HDF5_SCAN_AXIS_VALUES_KEY][()]
        del self._handle[_HDF5_SCAN_AXIS_VALUES_KEY]
        self._handle.create_dataset(
            _HDF5_SCAN_AXIS_VALUES_KEY, data=existing[:planes_written]
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False
