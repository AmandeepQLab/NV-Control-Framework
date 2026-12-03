"""SimLockInCamera and framework/lockin_analysis.py (no hardware)."""

import unittest
from unittest import mock

import numpy as np

from framework import lockin_analysis as analysis
from hardware.lockin_camera import burst as burst_module
from hardware.lockin_camera.burst import PartInfo
from hardware.lockin_camera.heliCam_c4 import EXACT, UPPER_LIMIT
from hardware.lockin_camera.settings import (
    RECORDING_TRIGGER_READ_BACK, RECORDING_TRIGGER_REQUESTED, LockInSettings, LockInTimeout,
    frame_periods, recording_trigger_text,
)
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

    def test_recording_trigger_in_log_line_read_back_and_burst_metadata(self):
        camera, pulse = _camera()
        actual = pulse.start_reference_loop(10_025.0, 4)
        settings = _led_settings(reference_source="External", reference_frequency_hz=actual,
                                 recording_trigger="FI2")
        with self.assertLogs("hardware.lockin_camera.sim_lockin_camera", "INFO") as logs:
            rb = camera.configure(settings)
        self.assertIn("External on FI2, recording trigger FI2", logs.output[-1])
        self.assertEqual(rb["recording_trigger"], "FI2")
        self.assertEqual(rb["recording_trigger_kind"], RECORDING_TRIGGER_READ_BACK)
        meta = camera.acquire_burst().metadata()
        self.assertEqual((meta["recording_trigger"], meta["recording_trigger_kind"]),
                         ("FI2", RECORDING_TRIGGER_READ_BACK))

        with self.assertLogs("hardware.lockin_camera.sim_lockin_camera", "INFO") as logs:
            camera.configure(_led_settings())
        self.assertIn("Internal, recording trigger off", logs.output[-1])
        meta = camera.acquire_burst().metadata()
        self.assertIsNone(meta["recording_trigger"])

    def test_burst_metadata_without_read_back_marks_the_request(self):
        burst = burst_module.LockInBurst(i=np.zeros((2, 3, 4), np.uint16),
                                         q=np.zeros((2, 3, 4), np.uint16),
                                         settings={"recording_trigger": "FI2"})
        meta = burst.metadata()
        self.assertEqual((meta["recording_trigger"], meta["recording_trigger_kind"]),
                         ("FI2", RECORDING_TRIGGER_REQUESTED))
        self.assertEqual(recording_trigger_text(meta), "recording trigger FI2 (requested)")
        self.assertEqual(recording_trigger_text({"recording_trigger": None,
                                                 "recording_trigger_kind": "read back"}),
                         "recording trigger off")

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

    def test_burst_goes_through_the_real_cameras_part_layout(self):
        """The simulator builds the buffer the real camera sends (2 x N
        Mono16 parts with chunk metadata) and assembles it with the driver's
        assemble_iq(), so a 2-part assumption would fail here too."""
        camera, _ = _camera()
        calls = []
        real = burst_module.assemble_iq

        def spy(parts, frames, height, width, part_info=None):
            calls.append((len(parts), {np.asarray(p).shape for p in parts}, part_info))
            return real(parts, frames, height, width, part_info=part_info)

        with mock.patch("hardware.lockin_camera.sim_lockin_camera.assemble_iq", spy):
            camera.configure(_led_settings(burst_frames=60))
            burst = camera.acquire_burst()
        (count, shapes, part_info), = calls
        self.assertEqual(count, 120)
        self.assertEqual(shapes, {(30, 20)})
        self.assertEqual(part_info[:2], [PartInfo("I", 0), PartInfo("I", 1)])
        self.assertEqual(part_info[60], PartInfo("Q", 0))
        self.assertEqual(burst.i.shape, (60, 30, 20))
        self.assertEqual(burst.part_layout["part_count"], 120)
        self.assertEqual(burst.part_layout["order"], burst_module.PLANAR)
        self.assertEqual(burst.part_layout["order_source"], burst_module.SOURCE_CHUNK)
        self.assertEqual(burst.raw_max, 4 * int(max(burst.i.max(), burst.q.max())))

    def test_buffer_parts_round_trip(self):
        rng = np.random.default_rng(1)
        i = rng.integers(0, 1024, (4, 3, 2)).astype(np.uint16)
        q = rng.integers(0, 1024, (4, 3, 2)).astype(np.uint16)
        parts, info = SimLockInCamera.buffer_parts(i, q)
        self.assertEqual(len(parts), 8)
        i2, q2, layout, _ = burst_module.assemble_iq(parts, 4, 3, 2, part_info=info)
        np.testing.assert_array_equal(i2, i)
        np.testing.assert_array_equal(q2, q)
        self.assertEqual(layout["order"], burst_module.PLANAR)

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
