"""Lock-in Camera window: per-frame ROI phase and magnitude of a burst.

GUI-free maths (framework/lockin_background.roi_frame_series()) on
synthetic bursts, including phase wrapping, and the window on the simulated
heliCam C4: the "Frame plot" selector, disabled (with the reason in its
tooltip) without a background or without an ROI, the arrays in the burst
result, and the saved burst JSON.
"""

import json
import sys
import tempfile
import time
import unittest
from datetime import datetime

import numpy as np

from PyQt6.QtCore import QCoreApplication, QEvent, Qt
from PyQt6.QtWidgets import QApplication

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import lockin_background as bgmod  # noqa: E402
from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.lockin_camera_window import (  # noqa: E402
    FRAME_PLOT_MEANS, FRAME_PLOT_ROI_PHASE, LockInCameraWindow,
)
from hardware.lockin_camera.settings import LockInSettings, frame_periods  # noqa: E402
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

CHANNELS = {"greenLaser": 1, "MW": 2, "flipMF_X": 6, "lockInReference": 4}
SHAPE = (24, 20)
ROI = (4, 6, 14, 18)   # x0, y0, x1, y1


def _wait(predicate, timeout_s=10.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.005)
    _APP.processEvents()
    return predicate()


def _background(shape, seed=2):
    rng = np.random.default_rng(seed)
    return bgmod.LockInBackground(512 + rng.normal(0, 5, shape), 512 + rng.normal(0, 5, shape),
                                  LockInSettings().to_dict(), datetime(2026, 12, 15, 9, 0, 0),
                                  20)


def _rotating_burst(background, phases_deg, r=30.0):
    """I/Q [frame, y, x]: the background plus a vector of length *r* at
    phases_deg[frame] in every pixel."""
    phi = np.radians(np.asarray(phases_deg, dtype=float))[:, None, None]
    i = background.mean_i[None] + r * np.cos(phi)
    q = background.mean_q[None] + r * np.sin(phi)
    return i, q


class MathsTests(unittest.TestCase):

    def test_arrays_are_roi_means_minus_the_background(self):
        rng = np.random.default_rng(5)
        background = _background((12, 10))
        i = rng.integers(400, 700, (7, 12, 10)).astype(np.uint16)
        q = rng.integers(400, 700, (7, 12, 10)).astype(np.uint16)
        series = bgmod.roi_frame_series(i, q, background, (2, 3, 8, 9), frame_period_s=0.01)
        rows, cols = slice(3, 9), slice(2, 8)
        want_i = i[:, rows, cols].mean(axis=(1, 2)) - background.mean_i[rows, cols].mean()
        want_q = q[:, rows, cols].mean(axis=(1, 2)) - background.mean_q[rows, cols].mean()
        np.testing.assert_allclose(series["roi_dI"], want_i)
        np.testing.assert_allclose(series["roi_dQ"], want_q)
        np.testing.assert_allclose(series["magnitude"], np.hypot(want_i, want_q))
        np.testing.assert_allclose(series["phase_deg"], np.degrees(np.arctan2(want_q, want_i)))
        np.testing.assert_array_equal(series["frame_index"], np.arange(7))
        np.testing.assert_allclose(series["frame_time_s"], np.arange(7) * 0.01)
        self.assertEqual(series["roi_px"], [2, 3, 8, 9])
        self.assertEqual(series["frame_period_s"], 0.01)
        # Without a period: no times.
        self.assertIsNone(bgmod.roi_frame_series(i, q, background, (2, 3, 8, 9))["frame_time_s"])

    def test_known_phase_and_magnitude(self):
        background = _background((8, 8))
        phases = [0.0, 45.0, 90.0, -135.0]
        i, q = _rotating_burst(background, phases, r=20.0)
        series = bgmod.roi_frame_series(i, q, background, (0, 0, 8, 8))
        np.testing.assert_allclose(series["phase_deg"], phases, atol=1e-9)
        np.testing.assert_allclose(series["magnitude"], 20.0, atol=1e-9)

    def test_phase_wraps_to_plus_minus_180(self):
        background = _background((6, 6))
        # A phase rotating steadily through +180: stored wrapped, not unwrapped.
        phases = np.arange(155.0, 235.0, 10.0)
        i, q = _rotating_burst(background, phases)
        got = bgmod.roi_frame_series(i, q, background, (0, 0, 6, 6))["phase_deg"]
        self.assertTrue(np.all(got > -180.0) and np.all(got <= 180.0 + 1e-9))
        np.testing.assert_allclose(got, (phases + 180.0) % 360.0 - 180.0 + 0.0, atol=1e-9,
                                   err_msg="wrapped")
        self.assertGreater(np.max(np.abs(np.diff(got))), 300.0)   # the wrap jump
        np.testing.assert_allclose(np.unwrap(np.radians(got)), np.radians(phases), atol=1e-9)

    def test_roi_is_clipped_and_an_empty_roi_or_shape_mismatch_refused(self):
        background = _background((6, 6))
        i, q = _rotating_burst(background, [0.0, 10.0])
        self.assertEqual(bgmod.roi_frame_series(i, q, background, (-3, 2, 99, 5))["roi_px"],
                         [0, 2, 6, 5])
        with self.assertRaises(ValueError):
            bgmod.roi_frame_series(i, q, background, (3, 3, 3, 5))
        with self.assertRaises(ValueError):
            bgmod.roi_frame_series(i[:, :5], q[:, :5], background, (0, 0, 4, 4))

    def test_record_is_plain_json_with_definitions(self):
        background = _background((6, 6))
        i, q = _rotating_burst(background, [0.0, 90.0, 180.0])
        series = bgmod.roi_frame_series(i, q, background, (0, 0, 6, 6), frame_period_s=0.02)
        record = bgmod.roi_frames_record(series, "nominal", background)
        text = json.dumps(record)      # nothing numpy left
        again = json.loads(text)
        self.assertTrue(again["available"])
        self.assertEqual(again["frame_index"], [0, 1, 2])
        self.assertEqual(again["frame_time_s"], [0.0, 0.02, 0.04])
        self.assertEqual(again["background_timestamp"], "2026-12-15T09:00:00.000")
        for key in ("roi_dI", "roi_dQ", "phase_deg", "magnitude", "frame_index",
                    "frame_time_s", "roi_px"):
            self.assertIn(key, again["definitions"])


class WindowTests(unittest.TestCase):

    def setUp(self):
        pulse_streamer_use.reset()
        self._dir = tempfile.TemporaryDirectory()
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=CHANNELS,
                                      shape=SHAPE)
        self.camera.connect()
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "channels": CHANNELS}
        self.window = LockInCameraWindow(hardware, data_directory=self._dir.name)
        self.window.settle_spin.setValue(0)
        self.window.show()

    def tearDown(self):
        window = self.window
        _wait(lambda: not window.burst_running())
        close_confirmation.close_without_confirmation(window)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pulse_streamer_use.reset()
        self._dir.cleanup()

    def _run(self, start):
        self.assertTrue(start())
        self.assertTrue(_wait(lambda: not self.window.burst_running()))

    def _led(self, beat_hz=0.0):
        w = self.window
        w.led_check.setChecked(True)
        w.led_frequency_spin.setValue(w.frequency_spin.value() - beat_hz)

    def _roi_item(self):
        combo = self.window.frame_plot_combo
        index = combo.findText(FRAME_PLOT_ROI_PHASE)
        return combo.model().item(index), combo.itemData(index, Qt.ItemDataRole.ToolTipRole)

    def test_selector_and_plots_have_tooltips(self):
        w = self.window
        self.assertEqual([w.frame_plot_combo.itemText(k) for k in range(2)],
                         [FRAME_PLOT_MEANS, FRAME_PLOT_ROI_PHASE])
        tip = w.frame_plot_combo.toolTip()
        for word in ("atan2(dQ, dI)", "degrees", "magnitude", "background", "ROI rectangle"):
            self.assertIn(word, tip)
        self.assertTrue(w.roi_phase_plot.toolTip())
        self.assertTrue(w.roi_magnitude_plot.toolTip())
        self.assertEqual(w.frame_plot_combo.currentText(), FRAME_PLOT_MEANS)

    def test_disabled_without_background_or_without_roi(self):
        w = self.window
        item, tip = self._roi_item()
        self.assertFalse(item.isEnabled())
        self.assertIn("No burst yet", tip)
        self._led()
        self._run(w.start_burst)
        item, tip = self._roi_item()
        self.assertFalse(item.isEnabled())
        self.assertIn("No background", tip)
        self.assertIsNone(w.last_result["roi_frames"])
        self._run(w.take_background)
        item, tip = self._roi_item()
        self.assertFalse(item.isEnabled())
        self.assertIn("No ROI", tip)
        self.assertIn("ROI rectangle", tip)
        w.sweep.set_roi(ROI)
        item, tip = self._roi_item()
        self.assertTrue(item.isEnabled())
        w.frame_plot_combo.setCurrentText(FRAME_PLOT_ROI_PHASE)
        self.assertTrue(w.roi_phase_plot.isVisible())
        self.assertTrue(w.roi_magnitude_plot.isVisible())
        self.assertFalse(w.means_plot.isVisible())
        # Removing the ROI disables it again and falls back to the frame means.
        w.sweep.set_roi(None)
        item, tip = self._roi_item()
        self.assertFalse(item.isEnabled())
        self.assertEqual(w.frame_plot_combo.currentText(), FRAME_PLOT_MEANS)
        self.assertTrue(w.means_plot.isVisible())
        # A stale background (sensitivity changed for the next burst) too.
        w.sweep.set_roi(ROI)
        w.sensitivity_spin.setValue(0.1)
        self._run(w.start_burst)
        item, tip = self._roi_item()
        self.assertFalse(item.isEnabled())
        self.assertIn("stale", tip)
        w.save_frames_check.setChecked(False)
        meta = json.loads(w.save_burst()[1].read_text(encoding="utf-8"))
        self.assertFalse(meta["roi_frames"]["available"])
        self.assertIn("stale", meta["roi_frames"]["reason"])

    def test_arrays_in_the_burst_result_and_on_the_plots(self):
        w = self.window
        self._led(beat_hz=10.0)
        self._run(w.take_background)
        self._run(w.start_burst)
        w.sweep.set_roi(ROI)
        series = w.last_result["roi_frames"]
        burst = w.last_result["burst"]
        x0, y0, x1, y1 = ROI
        want_i = (burst.i[:, y0:y1, x0:x1].mean(axis=(1, 2))
                  - w.background.mean_i[y0:y1, x0:x1].mean())
        want_q = (burst.q[:, y0:y1, x0:x1].mean(axis=(1, 2))
                  - w.background.mean_q[y0:y1, x0:x1].mean())
        np.testing.assert_allclose(series["roi_dI"], want_i)
        np.testing.assert_allclose(series["roi_dQ"], want_q)
        frames = w.frames_spin.value()
        self.assertEqual(len(series["phase_deg"]), frames)
        period = series["frame_period_s"]
        self.assertAlmostEqual(period, frame_periods(w.get_settings()) / w.frequency_spin.value())
        np.testing.assert_allclose(series["frame_time_s"], np.arange(frames) * period)
        # The simulated LED 10 Hz off the reference: the ROI vector rotates
        # at 10 Hz with ~55 counts, so the unwrapped phase steps by
        # 360° x 10 Hz x frame period per frame.
        np.testing.assert_allclose(series["magnitude"], 55.0, rtol=0.1)
        steps = np.diff(np.degrees(np.unwrap(np.radians(series["phase_deg"]))))
        self.assertAlmostEqual(abs(float(np.median(steps))), 360.0 * 10.0 * period, delta=2.0)
        self.assertTrue(np.all(np.abs(series["phase_deg"]) <= 180.0))
        w.frame_plot_combo.setCurrentText(FRAME_PLOT_ROI_PHASE)
        x, y = w.roi_phase_curve.getData()
        np.testing.assert_allclose(y, series["phase_deg"])
        x, y = w.roi_magnitude_curve.getData()
        np.testing.assert_allclose(y, series["magnitude"])
        # Moving the ROI recomputes the arrays.
        w.sweep.set_roi((0, 0, 5, 5))
        self.assertEqual(w.last_result["roi_frames"]["roi_px"], [0, 0, 5, 5])
        np.testing.assert_allclose(
            w.last_result["roi_frames"]["roi_dI"],
            burst.i[:, 0:5, 0:5].mean(axis=(1, 2)) - w.background.mean_i[0:5, 0:5].mean())

    def test_saved_json_holds_the_arrays_without_all_frames(self):
        w = self.window
        self._led(beat_hz=10.0)
        self._run(w.take_background)
        self._run(w.start_burst)
        w.sweep.set_roi(ROI)
        self.assertFalse(w.save_frames_check.isChecked())
        paths = w.save_burst()
        self.assertEqual(len(paths), 2)          # TIFF + JSON, no frame files
        meta = json.loads(paths[1].read_text(encoding="utf-8"))
        record = meta["roi_frames"]
        series = w.last_result["roi_frames"]
        self.assertTrue(record["available"])
        self.assertEqual(record["roi_px"], list(ROI))
        self.assertEqual(record["frame_index"], list(range(w.frames_spin.value())))
        for key in ("roi_dI", "roi_dQ", "phase_deg", "magnitude", "frame_time_s"):
            np.testing.assert_allclose(record[key], series[key], err_msg=key)
        self.assertAlmostEqual(record["frame_period_s"], series["frame_period_s"])
        self.assertIn("nominal", record["frame_time_source"])
        self.assertEqual(record["background_timestamp"],
                         w.background.timestamp.isoformat(timespec="milliseconds"))
        self.assertIn("wrapped", record["definitions"]["phase_deg"])


if __name__ == "__main__":
    unittest.main()
