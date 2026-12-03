"""Analysis of one lock-in burst (heliCam C4): statistics, bad pixels,
frame means, beat frequency and display images. GUI-free; used by the
Lock-in Camera window and its tests.

Values are the camera's 10-bit I and Q (0-1023), which sit at FS/2 = 512
plus a per-pixel fixed pattern when there is no AC signal.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from hardware.lockin_camera.settings import FULL_SCALE, HALF_SCALE


@dataclass(frozen=True)
class ChannelStatistics:
    minimum: int
    maximum: int
    mean: float
    # Fraction of all values (pixels x frames) at 0 or at full scale.
    fraction_at_zero: float
    fraction_at_full_scale: float
    # Pixels at 0 / full scale in EVERY frame (likely defective), and
    # pixels that touched 0 or full scale at least once.
    stuck_zero_pixels: int
    stuck_full_scale_pixels: int
    pixels_touching_limits: int
    # Fraction of values at 0 or full scale among pixels NOT stuck there in
    # every frame: real saturation, without the defective pixels.
    saturated_fraction_excluding_stuck: float = 0.0

    @property
    def saturated_fraction(self):
        return self.fraction_at_zero + self.fraction_at_full_scale


def channel_statistics(x) -> ChannelStatistics:
    x = np.asarray(x)
    at_zero = x == 0
    at_full = x == FULL_SCALE
    n = x.size or 1
    stuck = (at_zero.all(axis=0) | at_full.all(axis=0)) if x.ndim == 3 else None
    if stuck is not None and stuck.any():
        live = ~stuck
        live_values = int(live.sum()) * x.shape[0]
        live_limits = int(((at_zero | at_full) & live).sum())
        excluding = live_limits / live_values if live_values else 0.0
    else:
        excluding = float(((at_zero | at_full).sum()) / n)
    return ChannelStatistics(
        minimum=int(x.min()), maximum=int(x.max()),
        mean=float(x.mean(dtype=np.float64)),
        fraction_at_zero=float(at_zero.sum() / n),
        fraction_at_full_scale=float(at_full.sum() / n),
        stuck_zero_pixels=int(at_zero.all(axis=0).sum()),
        stuck_full_scale_pixels=int(at_full.all(axis=0).sum()),
        pixels_touching_limits=int((at_zero | at_full).any(axis=0).sum()),
        saturated_fraction_excluding_stuck=float(excluding),
    )


def statistics_text(name, s: ChannelStatistics) -> str:
    text = (f"{name}: {s.minimum}–{s.maximum}, mean {s.mean:.1f}; saturated "
            f"{100 * s.fraction_at_zero:.4f} % at 0, "
            f"{100 * s.fraction_at_full_scale:.4f} % at {FULL_SCALE}")
    bad = s.stuck_zero_pixels + s.stuck_full_scale_pixels
    if bad or s.pixels_touching_limits:
        text += (f"; {bad} pixel(s) stuck at a limit in every frame (likely "
                 f"defective), {s.pixels_touching_limits} touching a limit")
    return text


def frame_means(i, q):
    """Full-frame mean of I and of Q per frame (float64)."""
    i = np.asarray(i)
    q = np.asarray(q)
    return (i.reshape(len(i), -1).mean(axis=1, dtype=np.float64),
            q.reshape(len(q), -1).mean(axis=1, dtype=np.float64))


@dataclass(frozen=True)
class BeatFit:
    cycles_per_frame: float   # signed: the direction I/Q rotate
    amplitude: float          # counts (of the frame mean)
    residual_rms: float

    def hz(self, frame_rate_hz):
        return self.cycles_per_frame * frame_rate_hz


def _residual(z, n, f):
    a = np.column_stack([np.ones_like(n, dtype=complex), np.exp(2j * np.pi * f * n)])
    coef, *_ = np.linalg.lstsq(a, z, rcond=None)
    return float(np.sum(np.abs(z - a @ coef) ** 2)), coef


def fit_beat(mean_i, mean_q) -> BeatFit | None:
    """Fit mean I + i·mean Q = c0 + c1·exp(2πi·f·n) over frame index n.

    Grid search over f in (-0.5, 0.5] cycles/frame, then a fine search
    around the best point. Works with only ~1.5 cycles in the burst (where
    an FFT bin is too coarse). None for fewer than 4 frames."""
    z = np.asarray(mean_i, dtype=float) + 1j * np.asarray(mean_q, dtype=float)
    count = len(z)
    if count < 4:
        return None
    n = np.arange(count, dtype=float)
    coarse = np.linspace(-0.5, 0.5, 20 * count + 1)
    best = min(coarse, key=lambda f: _residual(z, n, f)[0])
    step = coarse[1] - coarse[0]
    fine = np.linspace(best - step, best + step, 201)
    residuals = [_residual(z, n, f) for f in fine]
    k = int(np.argmin([r for r, _ in residuals]))
    residual, coef = residuals[k]
    return BeatFit(float(fine[k]), float(abs(coef[1])),
                   float(np.sqrt(residual / count)))


IMAGE_KINDS = ("I (time mean)", "Q (time mean)", "Amplitude", "Phase", "Beat RMS")


def display_image(kind, i, q):
    """A 2-D image of one burst for display.

    I / Q: time means. Amplitude / Phase: of the time means about the
    nominal offset FS/2 = 512 (not offset-corrected per pixel, so the fixed
    pattern shows). Beat RMS: sqrt(mean((I-Ī)² + (Q-Q̄)²)), the AC part with
    each pixel's time mean removed (the LED beat)."""
    i = np.asarray(i, dtype=np.float32)
    q = np.asarray(q, dtype=np.float32)
    mi = i.mean(axis=0)
    mq = q.mean(axis=0)
    if kind == IMAGE_KINDS[0]:
        return mi
    if kind == IMAGE_KINDS[1]:
        return mq
    if kind == IMAGE_KINDS[2]:
        return np.hypot(mi - HALF_SCALE, mq - HALF_SCALE)
    if kind == IMAGE_KINDS[3]:
        return np.degrees(np.arctan2(mq - HALF_SCALE, mi - HALF_SCALE))
    if kind == IMAGE_KINDS[4]:
        return np.sqrt(((i - mi) ** 2 + (q - mq) ** 2).mean(axis=0))
    raise ValueError(f"Unknown image kind {kind!r}")
