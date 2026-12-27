"""Lock-in ODMR sweep (framework/lockin_odmr.py, gui/lockin_odmr_sweep.py).

GUI-free: the frequency list with dense points, the background schedule,
theta (auto / manual), the ROI, R, the fit and the HDF5 file. Window, on the
simulators (SimLockInCamera with its NV Lorentzian at 2.8714 GHz under the
MW chop): no Pulse Streamer re-stream between points, backgrounds, stop,
restoring the MW chop or stopping the reference, the locks, closing.
"""

import json
import math
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest.mock import patch

import h5py
import numpy as np
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import lockin_background as bgmod  # noqa: E402
from framework import lockin_odmr as lo  # noqa: E402
from framework import mw_chop as chop  # noqa: E402
from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.lockin_camera_window import LockInCameraWindow  # noqa: E402
from gui.lockin_odmr_sweep import SWEEP_IMAGE_KIND  # noqa: E402
from hardware.lockin_camera import sim_lockin_camera as simcam  # noqa: E402
from hardware.lockin_camera.settings import LockInSettings  # noqa: E402
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.microwave.sim_microwave import SimMicrowave  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

CHANNELS = {"greenLaser": 1, "MW": 2, "flipMF_X": 6, "lockInReference": 4}
SHAPE = (24, 20)


def _wait(predicate, timeout_s=20.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.002)
    _APP.processEvents()
    return predicate()


def _background(shape=(4, 5)):
    return bgmod.LockInBackground(np.full(shape, 512.0), np.full(shape, 511.0),
                                  LockInSettings().to_dict(), datetime(2026, 12, 15, 12), 20,
                                  method=bgmod.METHOD_MW_CHOP_OFF, mw_chop={"enabled": True})


class FrequencyListTests(unittest.TestCase):

    def test_even_grid(self):
        f = lo.frequency_list(lo.SweepSettings())
        self.assertEqual(len(f), 41)
        self.assertEqual(f[0], 2.82e9)
        self.assertEqual(f[-1], 2.92e9)
        np.testing.assert_allclose(np.diff(f), 2.5e6)

    def test_dense_points_merged_sorted_inside_the_range(self):
        s = lo.SweepSettings(dense=True, dense_centre_hz=2.871354e9, dense_width_hz=20e6,
                             dense_points=20)
        f = lo.frequency_list(s)
        self.assertTrue(np.all(np.diff(f) > 0))
        grid = np.linspace(2.82e9, 2.92e9, 41)
        dense = np.linspace(2.861354e9, 2.881354e9, 20)
        for value in np.concatenate([grid, dense]):
            self.assertTrue(np.any(np.isclose(f, value, rtol=0, atol=1e-3)), value)
        self.assertEqual(len(f), 61)

    def test_dense_points_outside_and_duplicates(self):
        s = lo.SweepSettings(start_hz=2.86e9, stop_hz=2.88e9, points=3, dense=True,
                             dense_centre_hz=2.88e9, dense_width_hz=20e6, dense_points=3)
        f = lo.frequency_list(s)
        # dense 2.87, 2.88, 2.89: 2.89 is outside, 2.87 and 2.88 are already on the grid
        np.testing.assert_allclose(f, [2.86e9, 2.87e9, 2.88e9])

    def test_settings_problems(self):
        self.assertIsNone(lo.settings_problem(lo.SweepSettings()))
        self.assertIn("stop", lo.settings_problem(lo.SweepSettings(start_hz=2.9e9,
                                                                   stop_hz=2.8e9)))
        self.assertIn("2 points", lo.settings_problem(lo.SweepSettings(points=1)))

    def test_background_schedule(self):
        due = [k for k in range(12) if lo.background_due(k, 0)]
        self.assertEqual(due, [0])
        due = [k for k in range(12) if lo.background_due(k, 5)]
        self.assertEqual(due, [0, 5, 10])
        self.assertEqual(lo.background_count(11, 1, 5), 3)
        self.assertEqual(lo.background_count(4, 3, 0), 1)


class SweepDataTests(unittest.TestCase):

    def _data(self, theta_mode=lo.THETA_AUTO):
        data = lo.SweepData([1e9, 2e9, 3e9], 2, theta_mode=theta_mode, theta_deg=90.0)
        data.add_background(_background())
        return data

    def test_auto_theta_from_largest_point_fixed_after_first_sweep(self):
        data = self._data()
        shape = (4, 5)
        data.add_point(0, 0, np.full(shape, 1.0), np.full(shape, 0.0), 0)
        self.assertAlmostEqual(data.theta(), 0.0)
        data.add_point(0, 1, np.full(shape, 0.0), np.full(shape, -10.0), 0)
        self.assertAlmostEqual(data.theta(), -90.0)
        data.add_point(0, 2, np.full(shape, 2.0), np.full(shape, 2.0), 0)
        data.sweep_completed(0)
        self.assertTrue(data.theta_fixed)
        data.add_point(1, 0, np.full(shape, 50.0), np.full(shape, 0.0), 0)   # larger
        self.assertAlmostEqual(data.theta(), -90.0)
        np.testing.assert_allclose(data.roi_signal()[0], [0.0, 10.0, -2.0], atol=1e-9)
        self.assertIn("fixed", data.theta_text())

    def test_manual_theta_and_signal(self):
        data = self._data(lo.THETA_MANUAL)
        shape = (4, 5)
        data.add_point(0, 0, np.full(shape, 3.0), np.full(shape, 4.0), 0)
        self.assertAlmostEqual(data.roi_signal()[0, 0], 4.0)          # 90°
        data.set_theta(lo.THETA_MANUAL, 0.0)
        self.assertAlmostEqual(data.roi_signal()[0, 0], 3.0)
        self.assertAlmostEqual(data.roi_mean_r[0, 0], 5.0)
        np.testing.assert_allclose(data.s_image(0), np.full(shape, 3.0))
        self.assertIsNone(data.s_image(2))

    def test_roi_changes_means_and_auto_theta(self):
        data = self._data()
        d_i = np.zeros((4, 5))
        d_q = np.zeros((4, 5))
        d_i[0, 0] = 40.0          # outside the ROI below
        d_q[2:4, 2:4] = 8.0       # inside
        data.add_point(0, 0, d_i, d_q, 0)
        self.assertAlmostEqual(data.roi_mean_i[0, 0], 2.0)
        self.assertAlmostEqual(data.theta(), math.degrees(math.atan2(32 / 20, 2.0)))
        data.set_roi((2, 2, 4, 4))
        self.assertEqual(data.roi, (2, 2, 4, 4))
        self.assertEqual(data.roi_pixels(), 4)
        self.assertAlmostEqual(data.roi_mean_i[0, 0], 0.0)
        self.assertAlmostEqual(data.roi_mean_q[0, 0], 8.0)
        self.assertAlmostEqual(data.theta(), 90.0)
        self.assertEqual(lo.clip_roi((-5, -5, 100, 2), (4, 5)), (0, 0, 5, 2))
        self.assertIsNone(lo.clip_roi((3, 3, 3, 9), (4, 5)))

    def test_averaged_spectrum_uses_completed_sweeps(self):
        data = self._data(lo.THETA_MANUAL)
        data.set_theta(lo.THETA_MANUAL, 0.0)
        shape = (4, 5)
        for p, v in enumerate((1.0, 2.0, 3.0)):
            data.add_point(0, p, np.full(shape, v), np.zeros(shape), 0)
        self.assertTrue(np.all(np.isnan(data.averaged_spectrum())))
        data.sweep_completed(0)
        data.add_point(1, 0, np.full(shape, 5.0), np.zeros(shape), 0)
        np.testing.assert_allclose(data.averaged_spectrum(), [1.0, 2.0, 3.0])
        data.add_point(1, 1, np.full(shape, 4.0), np.zeros(shape), 0)
        data.add_point(1, 2, np.full(shape, 5.0), np.zeros(shape), 0)
        data.sweep_completed(1)
        np.testing.assert_allclose(data.averaged_spectrum(), [3.0, 3.0, 4.0])


class FitTests(unittest.TestCase):

    def _spectrum(self, amplitude):
        f = np.linspace(2.84e9, 2.90e9, 61)
        x = (f - 2.8714e9) / 3e6
        return f, 1.5 + amplitude / (1 + x * x)

    def test_dip_and_peak(self):
        for amplitude in (-20.0, 20.0):
            f, y = self._spectrum(amplitude)
            fit = lo.fit_lorentzian(f, y)
            self.assertAlmostEqual(fit["f0_hz"], 2.8714e9, delta=1e3)
            self.assertAlmostEqual(fit["fwhm_hz"], 6e6, delta=1e3)
            self.assertAlmostEqual(fit["amplitude_counts"], amplitude, places=3)
            self.assertAlmostEqual(fit["baseline_counts"], 1.5, places=3)
            np.testing.assert_allclose(lo.lorentzian(f, fit), y, atol=1e-6)
            self.assertIn("FWHM = 6.000 MHz", lo.fit_text(fit))

    def test_too_few_points(self):
        with self.assertRaises(ValueError):
            lo.fit_lorentzian([1, 2, 3], [1, np.nan, 2])


class SavingTests(unittest.TestCase):

    def test_hdf5_content(self):
        data = lo.SweepData([2.86e9, 2.87e9, 2.88e9], 2)
        data.add_background(_background())
        data.add_background(_background())
        for p in range(3):
            data.add_point(0, p, np.full((4, 5), p, float), np.ones((4, 5)), 0, time_s=p,
                           frequency_read_back_hz=2.86e9 + p * 1e7)
        data.sweep_completed(0)
        data.add_point(1, 0, np.ones((4, 5)), np.ones((4, 5)), 1)
        data.set_roi((1, 1, 3, 3))
        with tempfile.TemporaryDirectory() as directory:
            h5_path, json_path = lo.save_sweep(directory, data, {"lockin_settings": {"x": 1}})
            second, _ = lo.save_sweep(directory, data, {})
            self.assertNotEqual(second, h5_path)
            with h5py.File(h5_path, "r") as f:
                np.testing.assert_allclose(f["frequency_hz"][:], [2.86e9, 2.87e9, 2.88e9])
                self.assertEqual(f["dI"].shape, (2, 3, 4, 5))
                self.assertEqual(f["dI"].dtype, np.float32)
                self.assertEqual(f["dQ"].dtype, np.float32)
                self.assertTrue(np.isnan(f["dI"][1, 2]).all())
                np.testing.assert_allclose(f["dI"][0, 2], 2.0)
                np.testing.assert_array_equal(f["background_index"][:], [[0, 0, 0], [1, -1, -1]])
                self.assertEqual(f["backgrounds/I"].shape, (2, 4, 5))
                self.assertEqual(f["backgrounds/timestamps"].shape, (2,))
                self.assertEqual(f["roi_mean_S"].shape, (2, 3))
                np.testing.assert_array_equal(f.attrs["roi_px"], [1, 1, 3, 3])
                meta = json.loads(f.attrs["metadata_json"])
            self.assertEqual(meta["roi_px"], [1, 1, 3, 3])
            self.assertEqual(meta["lockin_settings"], {"x": 1})
            self.assertEqual(meta["sweeps_completed"], 1)
            self.assertEqual(meta["points_measured"], 4)
            self.assertAlmostEqual(meta["theta_deg"], data.theta())
            sidecar = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(sidecar["h5_file"], h5_path.name)
            self.assertEqual(sidecar["background_count"], 2)


class WindowTests(unittest.TestCase):

    def setUp(self):
        pulse_streamer_use.reset()
        self._dir = tempfile.TemporaryDirectory()
        self.mw = SimMicrowave()
        self.mw.connect()
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=CHANNELS,
                                      shape=SHAPE, microwave=self.mw)
        self.camera.connect()
        self.streams = []
        start_loop = self.pulse.start_loop
        self.pulse.start_loop = lambda period, windows: (
            self.streams.append(frozenset(windows)), start_loop(period, windows))[1]
        self.frequencies_set = []
        set_frequency = self.mw.set_frequency
        self.mw.set_frequency = lambda f: (self.frequencies_set.append(f), set_frequency(f))[1]
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "microwave": self.mw, "channels": CHANNELS}
        self.window = LockInCameraWindow(hardware, data_directory=self._dir.name)
        w = self.window
        w.settle_spin.setValue(0)
        w.reference_combo.setCurrentText("External")
        w.sweep.settle_spin.setValue(0)
        w.sweep.points_spin.setValue(11)
        w.sweep.start_spin.setValue(2.861)
        w.sweep.stop_spin.setValue(2.881)
        w.show()

    def tearDown(self):
        window = self.window
        _wait(lambda: not window.busy())
        close_confirmation.close_without_confirmation(window)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pulse_streamer_use.reset()
        self._dir.cleanup()

    def _run(self):
        self.assertTrue(self.window.sweep.start())
        self.assertTrue(_wait(lambda: not self.window.busy()))
        return self.window.sweep

    def test_section_controls_and_tooltips(self):
        s = self.window.sweep
        self.assertFalse(s.section.is_expanded())
        self.assertIn("11 points 2.8610–2.8810 GHz × 1 sweep", s.section.summary())
        fresh = lo.SweepSettings()
        self.assertEqual((fresh.start_hz, fresh.stop_hz, fresh.points), (2.82e9, 2.92e9, 41))
        self.assertAlmostEqual(s.dense_centre_spin.value(), 2.871354)
        self.assertEqual(s.dense_width_spin.value(), 20.0)
        self.assertEqual(s.dense_points_spin.value(), 20)
        self.assertEqual(s.settings().sweeps, 1)
        self.assertEqual(s.background_every_spin.value(), 0)
        self.assertEqual(s.settle_spin.suffix(), " ms")
        for widget in (s.start_spin, s.stop_spin, s.points_spin, s.dense_check,
                       s.dense_centre_spin, s.dense_width_spin, s.dense_points_spin,
                       s.sweeps_spin, s.settle_spin, s.background_every_spin, s.theta_combo,
                       s.theta_spin, s.save_check, s.start_button, s.progress,
                       s.eta_label, s.roi_check, s.fit_button, s.plot):
            self.assertTrue(widget.toolTip(), widget)
        self.window.mw_frequency_spin.setValue(2.8705)     # dense centre follows
        self.assertAlmostEqual(s.dense_centre_spin.value(), 2.8705)

    def test_sweep_no_restream_between_points_and_restore_by_stopping(self):
        s = self._run()
        n = 11
        # chop start, then background: MW switch off, chop again; nothing else
        full = frozenset({4, 2, 1})
        self.assertEqual(self.streams, [full, frozenset({4, 1}), full])
        self.assertEqual(self.frequencies_set[0], 2.871354e9)           # chop start
        np.testing.assert_allclose(self.frequencies_set[1:], s.data.frequencies)
        self.assertEqual(len(s.data.frequencies), n)
        self.assertEqual(int(s.data.measured().sum()), n)
        self.assertEqual(len(s.data.backgrounds), 1)
        self.assertEqual(s.data.backgrounds[0].method, "MW chop off")
        # the sweep started the reference: stopped, RF off, claim released
        self.assertIsNone(self.pulse.loop)
        self.assertFalse(self.mw.is_rf_on())
        self.assertIsNone(pulse_streamer_use.owner(self.pulse))
        self.assertIn("reference stopped, RF off", self.window.status_label.text())
        self.assertEqual(s.progress.value(), n)

    def test_running_chop_is_kept_and_its_frequency_restored(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        w.reference_loop_button.setChecked(True)
        s = self._run()
        self.assertTrue(self.mw.is_rf_on())
        self.assertEqual(self.mw.frequency, 2.871354e9)
        self.assertEqual(self.pulse.loop["channels"], frozenset({4, 2, 1}))
        self.assertIn("MW chop back at 2.871354 GHz", w.status_label.text())
        self.assertFalse(s.started_reference)
        w.reference_loop_button.setChecked(False)
        self.assertFalse(self.mw.is_rf_on())

    def test_backgrounds_every_n_points_and_sweeps(self):
        s = self.window.sweep
        s.background_every_spin.setValue(5)
        s.sweeps_spin.setValue(2)
        s = self._run()
        # 22 points: backgrounds before points 0, 5, 10, 15, 20 (over the run)
        self.assertEqual(len(s.data.backgrounds), 5)
        np.testing.assert_array_equal(
            s.data.background_index[0], [0] * 5 + [1] * 5 + [2])
        np.testing.assert_array_equal(
            s.data.background_index[1], [2] * 4 + [3] * 5 + [4] * 2)
        restreams = [x for x in self.streams if x != frozenset({4, 2, 1})]
        self.assertEqual(len(restreams), 5)                       # only backgrounds
        self.assertEqual(len(self.streams), 1 + 2 * 5)
        self.assertEqual(s.data.completed_sweeps, 2)

    def test_stop_after_the_current_burst(self):
        s = self.window.sweep
        s.settle_spin.setValue(1)
        calls = []

        def sleep(_seconds):
            calls.append(_seconds)
            # One per point (the background's waits are loop settles, on
            # loop_sleep): stop during point 3.
            if len(calls) == 3:
                s.worker.request_stop()
        s.sleep = sleep
        s = self._run()
        self.assertEqual(int(s.data.measured().sum()), 3)
        self.assertTrue(s.summary["stopped"])
        self.assertIn("stopped after 3 of 11 points", self.window.status_label.text())
        self.assertFalse(self.mw.is_rf_on())
        with h5py.File(s.saved_paths[0], "r") as f:
            meta = json.loads(f.attrs["metadata_json"])
        self.assertTrue(meta["stopped"])
        self.assertEqual(meta["points_measured"], 3)

    def test_failure_still_restores(self):
        with patch.object(self.camera, "acquire_burst", side_effect=RuntimeError("no data")):
            s = self._run()
        self.assertIn("failed (no data)", self.window.status_label.text())
        self.assertIsNone(self.pulse.loop)
        self.assertFalse(self.mw.is_rf_on())
        self.assertEqual(self.streams[-1], frozenset({4, 2, 1}))  # chop restored first
        self.assertIsNone(s.saved_paths)

    def test_locks(self):
        seen = []
        s = self.window.sweep
        s.settle_spin.setValue(1)
        s.sleep = lambda _t: seen.append(pulse_streamer_use.busy_reason(self.pulse))
        self._run()
        self.assertTrue(seen and all(seen))           # ODMR / Zero Field would refuse
        self.window.on_experiment_started("ODMR")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(self.window.sweep.start())
        warning.assert_called_once()
        self.assertFalse(self.mw.is_rf_on())

    def test_refused_with_internal_reference_or_led_on(self):
        w = self.window
        w.reference_combo.setCurrentText("Internal")
        with patch.object(QMessageBox, "critical") as critical:
            self.assertFalse(w.sweep.start())
        self.assertIn("External", critical.call_args[0][2])
        w.reference_combo.setCurrentText("External")
        w.led_check.setChecked(True)
        with patch.object(QMessageBox, "critical") as critical:
            self.assertFalse(w.sweep.start())
        self.assertIn("LED", critical.call_args[0][2])
        self.assertIsNone(self.pulse.loop)

    def test_controls_locked_and_close_confirmation_during_a_sweep(self):
        w = self.window
        s = w.sweep
        s.settle_spin.setValue(1)
        self.assertTrue(s.start())
        # right after start (thread running): GUI state
        self.assertTrue(w.busy())
        self.assertIs(w.worker_thread(), s.thread)
        self.assertFalse(w.reference_loop_button.isEnabled())
        self.assertFalse(w.burst_button.isEnabled())
        self.assertFalse(w.take_background_button.isEnabled())
        self.assertTrue(s.start_button.isEnabled())          # the toggle: "Stop sweep"
        self.assertEqual(s.start_button.text(), "Stop sweep")
        confirmation = w.close_confirmation()
        self.assertEqual(confirmation.confirm_text, "Stop and Close")
        self.assertIn("lock-in ODMR sweep is running", " ".join(confirmation.facts))
        w.close()            # NV_CONTROL_AUTO_CONFIRM_CLOSE answers yes
        self.assertTrue(_wait(lambda: not w.busy() and not w.isVisible()))
        self.assertFalse(self.mw.is_rf_on())
        self.assertIsNone(self.pulse.loop)

    def test_auto_theta_fit_and_selected_image(self):
        s = self.window.sweep
        s.points_spin.setValue(41)
        s.start_spin.setValue(2.85)
        s.stop_spin.setValue(2.89)
        s = self._run()
        expected = (simcam.SIM_NV_PHASE_DEG + 180.0 + 180.0) % 360.0 - 180.0   # -150
        self.assertAlmostEqual(s.data.theta(), expected, delta=3.0)
        self.assertTrue(s.data.theta_fixed)
        fit = s.fit_spectrum()
        self.assertAlmostEqual(fit["f0_hz"], simcam.SIM_NV_F0_HZ, delta=0.3e6)
        self.assertAlmostEqual(fit["fwhm_hz"], simcam.SIM_NV_FWHM_HZ, delta=1e6)
        self.assertGreater(fit["amplitude_counts"], 5.0)        # a peak in S
        self.assertIn("f0 = 2.87", s.fit_label.text())
        point = s.data.nearest_point(simcam.SIM_NV_F0_HZ)
        s.select_point(point)
        self.assertEqual(self.window.image_combo.currentText(), SWEEP_IMAGE_KIND)
        image = s.selected_image()
        self.assertEqual(image.shape, SHAPE)
        self.assertGreater(float(image[SHAPE[0] // 2, SHAPE[1] // 2]), 20.0)  # spot centre
        # manual theta = auto + 180: the spectrum flips sign
        before = s.data.averaged_spectrum()[point]
        s.theta_combo.setCurrentIndex(1)
        s.theta_spin.setValue(((s.data.theta_auto_deg + 360.0) % 360.0) - 180.0)
        self.assertAlmostEqual(s.data.averaged_spectrum()[point], -before, delta=0.5)

    def test_chop_phase_180_moves_theta(self):
        self.window.mw_phase_combo.setCurrentIndex(1)
        s = self._run()
        self.assertAlmostEqual(s.data.theta(), simcam.SIM_NV_PHASE_DEG, delta=3.0)

    def test_roi_and_hdf5_from_the_window(self):
        s = self.window.sweep
        s.set_roi((7, 9, 13, 15))
        s = self._run()
        self.assertEqual(s.data.roi, (7, 9, 13, 15))
        point = s.data.nearest_point(simcam.SIM_NV_F0_HZ)
        roi_signal = s.data.roi_signal()[0, point]
        s.set_roi(None)
        whole = s.data.roi_signal()[0, point]
        self.assertGreater(roi_signal, whole)          # the spot's centre is brighter
        self.assertIn("whole frame", s.roi_label.text())
        h5_path, json_path = s.saved_paths
        with h5py.File(h5_path, "r") as f:
            self.assertEqual(f["dI"].shape, (1, 11, *SHAPE))
            self.assertEqual(f["dI"].dtype, np.float32)
            self.assertEqual(f["backgrounds/I"].shape, (1, *SHAPE))
            np.testing.assert_array_equal(f.attrs["roi_px"], [7, 9, 13, 15])
            np.testing.assert_allclose(f["frequency_read_back_hz"][0], f["frequency_hz"][:])
            meta = json.loads(f.attrs["metadata_json"])
        self.assertEqual(meta["lockin_settings"]["reference_source"], "External")
        self.assertTrue(meta["mw_chop"]["enabled"])
        self.assertEqual(meta["mw_chop"]["frequency_source"], "read back")
        self.assertIn("reference_frequency_hz", meta["read_back"])
        self.assertEqual(meta["sweep_settings"]["points"], 11)
        self.assertTrue(meta["reference_started_by_sweep"])
        self.assertEqual(meta["backgrounds"][0]["method"], "MW chop off")
        self.assertTrue(json_path.exists())


if __name__ == "__main__":
    unittest.main()
