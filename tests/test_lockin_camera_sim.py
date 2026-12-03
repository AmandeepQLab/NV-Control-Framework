"""SimLockInCamera and framework/lockin_analysis.py (no hardware)."""

import unittest

import numpy as np

from framework import lockin_analysis as analysis
from hardware.lockin_camera.heliCam_c4 import EXACT, UPPER_LIMIT
from hardware.lockin_camera.settings import LockInSettings, LockInTimeout, frame_periods
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer

CHANNELS = {"greenLaser": 1, "MW": 2, "flipMF_X": 6, "lockInReference": 4}


def _camera(**kw):
    pulse = SimPulseStreamer(channel_map=CHANNELS)
    pulse.connect()
    camera = SimLockInCamera(pulse_streamer=pulse, channel_map=CHANNELS, shape=(30, 20), **kw)
    camera.connect()
    return camera, pulse


def _led_settings(**kw):
    base = LockInSettings(settle_s=0, burst_frames=60, coupling="DC",
                          reference_frequency_hz=10_000.0)
    base = base.with_led(enabled=True, frequency_hz=9975.0)
    from dataclasses import replace
    return replace(base, **kw)


class SimLockInCameraTests(unittest.TestCase):
    def test_internal_led_beat_like_the_rig(self):
        camera, _ = _camera()
        settings = _led_settings()
        rb = camera.configure(settings)
        self.assertEqual(rb["reference_frequency_kind"], EXACT)
        burst = camera.acquire_burst()
        self.assertEqual(burst.i.shape, (60, 30, 20))
        self.assertEqual(burst.i.dtype, np.uint16)
        self.assertLessEqual(int(burst.i.max()), 1023)
        mean_i, mean_q = analysis.frame_means(burst.i, burst.q)
        beat = analysis.fit_beat(mean_i, mean_q)
        rate = 10_000.0 / frame_periods(settings)
        self.assertAlmostEqual(abs(beat.hz(rate)), 25.0, places=2)
        self.assertAlmostEqual(beat.amplitude, 55.0, delta=2.0)

    def test_external_without_loop_times_out(self):
        camera, _ = _camera()
        camera.configure(_led_settings(reference_source="External", fetch_timeout_s=0.05))
        with self.assertRaisesRegex(LockInTimeout, r"no reference on FI2\?"):
            camera.acquire_burst()

    def test_external_follows_the_pulse_streamer_loop(self):
        camera, pulse = _camera()
        actual = pulse.start_reference_loop(10_025.0, 4)
        settings = _led_settings(reference_source="External", reference_frequency_hz=actual,
                                 expected_deviation_percent=10)
        rb = camera.configure(settings)
        self.assertEqual(rb["reference_frequency_kind"], UPPER_LIMIT)
        self.assertAlmostEqual(rb["reference_frequency_hz"], actual * 1.10, places=6)
        burst = camera.acquire_burst()
        beat = analysis.fit_beat(*analysis.frame_means(burst.i, burst.q))
        self.assertAlmostEqual(abs(beat.hz(actual / frame_periods(settings))), 50.0, places=1)

    def test_loop_on_another_channel_is_no_reference(self):
        camera, pulse = _camera()
        pulse.start_reference_loop(1037.0, 1)
        camera.configure(_led_settings(reference_source="External",
                                       reference_frequency_hz=1037.0, fetch_timeout_s=0.05))
        with self.assertRaises(LockInTimeout):
            camera.acquire_burst()

    def test_dead_pixels_are_reported_not_saturation(self):
        camera, _ = _camera(dead_pixels=2)
        camera.configure(LockInSettings(settle_s=0))
        burst = camera.acquire_burst()
        stats = analysis.channel_statistics(burst.i)
        self.assertEqual(stats.minimum, 0)
        self.assertEqual(stats.stuck_zero_pixels, 2)
        self.assertGreater(stats.fraction_at_zero, 0)
        self.assertEqual(stats.saturated_fraction_excluding_stuck, 0.0)
        self.assertIn("likely defective", analysis.statistics_text("I", stats))

    def test_close_is_idempotent_and_led_off(self):
        camera, _ = _camera()
        camera.configure(_led_settings())
        camera.close()
        camera.close()
        self.assertFalse(camera.led.enabled)
        self.assertFalse(camera.connected)


class AnalysisTests(unittest.TestCase):
    def test_fit_beat_signed_with_few_cycles(self):
        n = np.arange(60)
        for f in (0.025, -0.025, 0.05, 0.2):
            z = 512 + 40 * np.exp(2j * np.pi * f * n)
            beat = analysis.fit_beat(z.real, z.imag)
            self.assertAlmostEqual(beat.cycles_per_frame, f, places=5)
            self.assertAlmostEqual(beat.amplitude, 40.0, places=3)
        self.assertIsNone(analysis.fit_beat([1, 2], [1, 2]))

    def test_display_images(self):
        rng = np.random.default_rng(0)
        i = rng.integers(500, 520, (10, 4, 3)).astype(np.uint16)
        q = rng.integers(500, 520, (10, 4, 3)).astype(np.uint16)
        for kind in analysis.IMAGE_KINDS:
            self.assertEqual(analysis.display_image(kind, i, q).shape, (4, 3))
        np.testing.assert_allclose(analysis.display_image("I (time mean)", i, q), i.mean(axis=0))
        with self.assertRaises(ValueError):
            analysis.display_image("nonsense", i, q)

    def test_saturation_counts(self):
        x = np.full((4, 2, 2), 512, dtype=np.uint16)
        x[:, 0, 0] = 1023          # stuck at full scale
        x[1, 1, 1] = 0             # one real saturated value
        stats = analysis.channel_statistics(x)
        self.assertEqual(stats.stuck_full_scale_pixels, 1)
        self.assertEqual(stats.pixels_touching_limits, 2)
        self.assertAlmostEqual(stats.saturated_fraction_excluding_stuck, 1 / 12)


if __name__ == "__main__":
    unittest.main()
