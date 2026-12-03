"""One lock-in burst: I and Q frames plus what the camera was set to.

How the camera delivers a burst (rig, SN 145066, firmware 1.11.0): ONE
multi-part GenTL buffer with 2 x N parts for N frames, one 2-D Mono16 part
(Height x Width) per channel and frame, not one part per channel. Which part
is which is described per part by the camera's chunk data (gen4 feature
description, ChunkDataControl): ChunkPartSelector = k selects part k,
ChunkPartType then reads "I" or "Q" and ChunkPartFrameNo its frame number.
assemble_iq() orders the parts by that metadata. Without it, it falls back
to the layout of Heliotis's own examples (c4DemodSimple.py,
c4DemodAdvanced.ipynb: reshape to (2, N, Height, Width), i.e. all I frames,
then all Q frames) and says so in the burst's part_layout.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from hardware.lockin_camera.settings import (
    RECORDING_TRIGGER_REQUESTED,
    LockInCameraError,
)

PART_TYPES = ("I", "Q")

# part_layout["order"] values.
PLANAR = "planar"            # I0 .. I(N-1), Q0 .. Q(N-1)
INTERLEAVED = "interleaved"  # I0, Q0, I1, Q1, ...
OTHER = "other"

ORDER_TEXT = {
    PLANAR: "all I frames, then all Q frames",
    INTERLEAVED: "I and Q interleaved per frame",
    OTHER: "neither planar nor interleaved",
}

SOURCE_CHUNK = "chunk data (ChunkPartType, ChunkPartFrameNo)"
SOURCE_ASSUMED = ("assumed: Heliotis example layout (2, frames, height, width), "
                  "no part metadata")


def to_10bit(raw):
    """The Heliotis conversion of a Mono16 component to 10-bit 0-1023
    (c4DemodSimple.py: "value % 2**15 // 4")."""
    return np.asarray(raw) % 2**15 // 4


@dataclass(frozen=True)
class PartInfo:
    """One part's chunk metadata: channel ("I"/"Q") and frame number."""

    kind: str
    frame: int


def planar_part_info(frames):
    """The part metadata of the planar layout (what the simulator sends)."""
    return ([PartInfo("I", n) for n in range(frames)]
            + [PartInfo("Q", n) for n in range(frames)])


def _order_of(infos, frames):
    """PLANAR / INTERLEAVED / OTHER for metadata already validated and
    renumbered 0 .. frames-1."""
    if list(infos) == planar_part_info(frames):
        return PLANAR
    interleaved = [PartInfo(kind, n) for n in range(frames) for kind in PART_TYPES]
    if list(infos) == interleaved:
        return INTERLEAVED
    return OTHER


def _shape_problem(index, part, height, width):
    if part is None:
        return f"part {index} is missing (unsupported pixel format?)"
    array = np.asarray(part)
    if array.ndim == 2 and array.shape == (height, width):
        return None
    if array.ndim == 1 and array.size == height * width:
        return None
    return (f"part {index} has shape {array.shape} ({array.size} values), "
            f"expected {height} x {width}")


def _received_text(parts):
    shapes = Counter(None if p is None else tuple(np.asarray(p).shape) for p in parts)
    listed = ", ".join(f"{count} x {shape}" for shape, count in shapes.most_common(4))
    if len(shapes) > 4:
        listed += ", ..."
    return listed or "nothing"


def _check_metadata(infos, frames):
    """Raise LockInCameraError unless *infos* names every (I/Q, frame)
    exactly once. Returns the sorted frame numbers."""
    kinds = Counter(info.kind for info in infos)
    unknown = sorted(set(kinds) - set(PART_TYPES))
    if unknown or any(kinds[kind] != frames for kind in PART_TYPES):
        raise LockInCameraError(
            f"Lock-in burst: part metadata names {dict(kinds)} parts "
            f"(ChunkPartType), expected {frames} 'I' and {frames} 'Q'")
    numbers = {kind: [info.frame for info in infos if info.kind == kind]
               for kind in PART_TYPES}
    for kind, values in numbers.items():
        if len(set(values)) != len(values):
            repeated = sorted(v for v, c in Counter(values).items() if c > 1)
            raise LockInCameraError(
                f"Lock-in burst: frame number(s) {repeated[:5]} appear twice among "
                f"the {kind} parts (ChunkPartFrameNo)")
    if set(numbers["I"]) != set(numbers["Q"]):
        raise LockInCameraError(
            "Lock-in burst: the I and Q parts carry different frame numbers "
            f"(ChunkPartFrameNo): I {sorted(numbers['I'])[:5]}..., "
            f"Q {sorted(numbers['Q'])[:5]}...")
    return sorted(numbers["I"])


def assemble_iq(parts, frames, height, width, part_info=None):
    """The burst's parts -> (i, q, part_layout, raw_max).

    *parts*: the buffer's components' data, in buffer order (2-D or flat
    Mono16). *part_info*: one PartInfo per part from the chunk data, or None
    if it couldn't be read (then the Heliotis layout is assumed, and
    part_layout says so). i and q are uint16 [frame, height, width], 10 bit,
    frames ordered by frame number. Raises LockInCameraError, saying what was
    received, if there aren't 2 x frames parts of height x width each or the
    metadata is inconsistent."""
    parts = list(parts)
    expected = 2 * int(frames)
    if len(parts) != expected:
        raise LockInCameraError(
            f"Lock-in burst: expected 2 x {frames} = {expected} parts (I and Q for "
            f"each of {frames} frames), received {len(parts)} part(s): "
            f"{_received_text(parts)}")
    for index, part in enumerate(parts):
        problem = _shape_problem(index, part, height, width)
        if problem:
            raise LockInCameraError(
                f"Lock-in burst: {problem}; received {len(parts)} parts: "
                f"{_received_text(parts)}")
    raw = np.stack([np.asarray(p).reshape(height, width) for p in parts])
    if part_info is None:
        infos = planar_part_info(frames)
        source = SOURCE_ASSUMED
    else:
        infos = list(part_info)
        if len(infos) != len(parts):
            raise LockInCameraError(
                f"Lock-in burst: part metadata for {len(infos)} parts, "
                f"but {len(parts)} parts received")
        source = SOURCE_CHUNK
    frame_numbers = _check_metadata(infos, frames)
    rank = {number: n for n, number in enumerate(frame_numbers)}
    index = {(info.kind, rank[info.frame]): k for k, info in enumerate(infos)}
    i_index = [index[("I", n)] for n in range(frames)]
    q_index = [index[("Q", n)] for n in range(frames)]
    i = to_10bit(raw[i_index]).astype(np.uint16)
    q = to_10bit(raw[q_index]).astype(np.uint16)
    layout = {
        "part_count": len(parts),
        "order": _order_of([PartInfo(info.kind, rank[info.frame]) for info in infos],
                           frames),
        "order_source": source,
        "first_frame_number": frame_numbers[0],
    }
    return i, q, layout, int(raw.max()) if raw.size else None


def part_layout_text(layout):
    """One line for the window and the log, e.g. "120 parts, all I frames,
    then all Q frames (chunk data (...))"."""
    if not layout:
        return ""
    order = ORDER_TEXT.get(layout.get("order"), str(layout.get("order")))
    return f"{layout.get('part_count')} parts, {order} ({layout.get('order_source')})"


@dataclass
class LockInBurst:
    """I and Q as uint16 arrays [frame, y, x] (10-bit values 0-1023)."""

    i: np.ndarray
    q: np.ndarray
    # Wall time from the software trigger to the buffer (burst + transfer).
    acquire_s: float = 0.0
    frames_discarded: int = 0
    # The settings and read-back the burst was taken with (configure()).
    settings: dict = field(default_factory=dict)
    read_back: dict = field(default_factory=dict)
    raw_max: int | None = None
    # How the buffer's parts were ordered and how that was known
    # (assemble_iq(): part_count, order, order_source, first_frame_number).
    part_layout: dict = field(default_factory=dict)

    @property
    def shape(self):
        return self.i.shape

    def metadata(self) -> dict:
        """Everything but the I/Q arrays, for a saved file or a log.

        recording_trigger (None = off) and recording_trigger_kind ("read
        back" / "requested") say whether the burst started on an edge of
        that input (phase-locked to the reference when it carries it) or
        right after the software trigger. Taken from the read-back; if a
        driver returned none, the requested value, marked "requested"."""
        rb = dict(self.read_back)
        if "recording_trigger" in rb:
            trigger = rb["recording_trigger"]
            kind = rb.get("recording_trigger_kind", RECORDING_TRIGGER_REQUESTED)
        else:
            trigger = self.settings.get("recording_trigger")
            kind = RECORDING_TRIGGER_REQUESTED
        return {
            "shape": [int(n) for n in self.shape],
            "acquire_s": self.acquire_s,
            "frames_discarded": self.frames_discarded,
            "raw_max": self.raw_max,
            "recording_trigger": trigger,
            "recording_trigger_kind": kind,
            "settings": dict(self.settings),
            "read_back": rb,
            "part_layout": dict(self.part_layout),
        }
