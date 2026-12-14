"""Live view "Save frame" (framework/frame_saving.py, MainWindow) and the
pyqtgraph Export dialog without HDF5 for image views (gui/pyqtgraph_export.py).

The MainWindow tests use the real MainWindow(sim=True) with a temporary
frame directory, so nothing is written to data/.
"""

import json
import re
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

import pyqtgraph as pg  # noqa: E402
from pyqtgraph.GraphicsScene.exportDialog import ExportDialog  # noqa: E402

import gui  # noqa: E402,F401  (installs the export filter)
from framework.acquisition_state import AcquisitionState  # noqa: E402
from framework.camera_ownership import exclusive_camera_access  # noqa: E402
from framework.frame_saving import (  # noqa: E402
    SIDECAR_FIELDS,
    FrameAverager,
    frame_metadata,
    read_tiff,
    save_frame,
    tiff_array,
)

HDF5_NAME = "HDF5 Export: plot (x,y)"
IMAGE_NAME = "Image File (PNG, TIF, JPG, ...)"
SVG_NAME = "Scalable Vector Graphics (SVG)"
FILE_PATTERN = re.compile(r"^(?P<camera>[a-z0-9_]+)_frame_\d{8}_\d{6}(_\d+)?\.tif$")


def _pump(seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _APP.processEvents()
        time.sleep(0.005)


def _pump_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _APP.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    return condition()


class _FakeCamera:
    frame_file_label = "fake_cam"
    exposure_time = 0.0099
    readout_settings = {"pixel_readout_rate": "280 MHz"}


# ---------------------------------------------------------------------------
# GUI-free saving
# ---------------------------------------------------------------------------

class FrameSavingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.state = AcquisitionState(
            acquisition_roi=(100, 200, 612, 712), exposure_s=0.01,
            binning=2, baseline_counts=120)

    def _save(self, frame, **kwargs):
        meta = frame_metadata(_FakeCamera(), self.state, kwargs.pop("count", 1))
        return save_frame(frame, self.dir, "fake_cam", meta,
                          when=datetime(2026, 12, 14, 9, 30, 5), **kwargs)

    def test_uint16_frame_is_saved_bit_for_bit_as_16_bit_tiff(self):
        frame = np.random.default_rng(1).integers(0, 65536, (37, 53), dtype=np.uint16)
        tif, js = self._save(frame)
        self.assertEqual(tif.name, "fake_cam_frame_20261214_093005.tif")
        self.assertEqual(js.name, "fake_cam_frame_20261214_093005.json")
        saved = read_tiff(tif)
        self.assertEqual(saved.dtype, np.uint16)
        self.assertEqual(saved.shape, frame.shape)
        np.testing.assert_array_equal(saved, frame)

    def test_float_frame_is_saved_as_float32_tiff(self):
        frame = np.random.default_rng(2).normal(1000, 5, (20, 30))
        tif, js = self._save(frame)
        saved = read_tiff(tif)
        self.assertEqual(saved.dtype, np.float32)
        np.testing.assert_array_equal(saved, frame.astype(np.float32))
        sidecar = json.loads(js.read_text(encoding="utf-8"))
        self.assertEqual(sidecar["raw_dtype"], "float64")
        self.assertEqual(sidecar["saved_dtype"], "float32")

    def test_integers_outside_16_bit_become_float32(self):
        self.assertEqual(tiff_array(np.array([[-1, 5]], dtype=np.int32)).dtype, np.float32)
        self.assertEqual(tiff_array(np.array([[0, 70000]], dtype=np.int64)).dtype, np.float32)
        self.assertEqual(tiff_array(np.array([[0, 255]], dtype=np.uint8)).dtype, np.uint16)
        with self.assertRaises(ValueError):
            tiff_array(np.zeros((2, 2, 2)))

    def test_sidecar_has_the_fields(self):
        frame = np.arange(12, dtype=np.uint16).reshape(3, 4) + 7
        _, js = self._save(frame)
        sidecar = json.loads(js.read_text(encoding="utf-8"))
        for field in SIDECAR_FIELDS:
            self.assertIn(field, sidecar)
        self.assertEqual(sidecar["camera"], "fake_cam")
        self.assertEqual(sidecar["camera_driver"], "_FakeCamera")
        self.assertEqual(sidecar["exposure_s"], 0.0099)
        self.assertEqual(sidecar["exposure_requested_s"], 0.01)
        self.assertEqual(sidecar["binning"], 2)
        self.assertEqual(sidecar["roi_sensor_px"], [100, 200, 612, 712])
        self.assertEqual(sidecar["roi_binned_px"], [50, 100, 306, 356])
        self.assertEqual(sidecar["readout"], {"pixel_readout_rate": "280 MHz"})
        self.assertEqual(sidecar["frames_averaged"], 1)
        self.assertEqual(sidecar["shape"], [3, 4])
        self.assertEqual(sidecar["min"], 7)
        self.assertEqual(sidecar["max"], 18)
        self.assertEqual(sidecar["baseline_counts"], 120)
        self.assertFalse(sidecar["baseline_subtracted"])
        self.assertEqual(sidecar["timestamp"], "2026-12-14T09:30:05.000")
        self.assertEqual(sidecar["tiff_file"], "fake_cam_frame_20261214_093005.tif")

    def test_second_save_in_the_same_second_gets_a_new_name(self):
        frame = np.ones((4, 4), dtype=np.uint16)
        first, _ = self._save(frame)
        second, second_js = self._save(frame)
        self.assertNotEqual(first, second)
        self.assertEqual(second.name, "fake_cam_frame_20261214_093005_2.tif")
        self.assertEqual(second_js.name, "fake_cam_frame_20261214_093005_2.json")

    def test_averager_skips_repeats_and_averages(self):
        rng = np.random.default_rng(3)
        frames = [rng.integers(0, 4000, (8, 9), dtype=np.uint16) for _ in range(4)]
        averager = FrameAverager(3, ignore=frames[0])
        self.assertFalse(averager.add(frames[0]))      # the one on screen
        self.assertTrue(averager.add(frames[1]))
        self.assertFalse(averager.add(frames[1].copy()))  # returned again
        self.assertTrue(averager.add(frames[2]))
        self.assertTrue(averager.add(frames[3]))
        self.assertTrue(averager.complete)
        self.assertEqual(averager.raw_dtype, np.uint16)
        expected = np.mean(np.stack(frames[1:]).astype(np.float64), axis=0)
        np.testing.assert_allclose(averager.result(), expected, rtol=0, atol=1e-12)

    def test_averager_of_one_returns_the_raw_frame(self):
        frame = np.full((3, 3), 9, dtype=np.uint16)
        averager = FrameAverager(1)
        averager.add(frame)
        self.assertIs(averager.result(), frame)

    def test_averager_refuses_a_shape_change(self):
        averager = FrameAverager(2)
        averager.add(np.zeros((4, 4)))
        with self.assertRaises(ValueError):
            averager.add(np.ones((4, 5)))


# ---------------------------------------------------------------------------
# Export dialog: no HDF5 for image views
# ---------------------------------------------------------------------------

def _offered_formats(scene, select):
    """Format names the Export dialog lists for each item in its tree."""
    dialog = ExportDialog(scene)
    try:
        dialog.show(select)
        offered = {}
        tree = dialog.ui.itemTree
        items = [tree.topLevelItem(0)]
        while items:
            tree_item = items.pop()
            tree.setCurrentItem(tree_item)
            offered[tree_item.gitem] = [
                dialog.ui.formatList.item(row).text()
                for row in range(dialog.ui.formatList.count())]
            items.extend(tree_item.child(i) for i in range(tree_item.childCount()))
        return offered, dialog.ui.formatList.currentRow()
    finally:
        dialog.close()
        dialog.deleteLater()


class ExportDialogTests(unittest.TestCase):
    def _assert_no_hdf5(self, offered):
        self.assertTrue(offered)
        for item, names in offered.items():
            self.assertNotIn(HDF5_NAME, names, item)
            self.assertIn(IMAGE_NAME, names, item)
            self.assertIn(SVG_NAME, names, item)

    def test_image_view_with_plot_item_offers_no_hdf5(self):
        # The live view's shape: ImageView(view=PlotItem).
        view = pg.ImageView(view=pg.PlotItem(), name="ExportTestPlotImage")
        self.addCleanup(view.deleteLater)
        view.setImage(np.random.default_rng(4).random((20, 30)))
        offered, current = _offered_formats(view.scene, view.view)
        self._assert_no_hdf5(offered)
        self.assertGreaterEqual(current, 0)

    def test_plain_image_view_offers_no_hdf5(self):
        # The lock-in / Zero Field shape: ImageView with its own ViewBox.
        view = pg.ImageView(name="ExportTestImage")
        self.addCleanup(view.deleteLater)
        view.setImage(np.random.default_rng(5).random((20, 30)))
        offered, _ = _offered_formats(view.scene, view.view)
        self._assert_no_hdf5(offered)

    def test_plot_with_curves_still_offers_hdf5(self):
        widget = pg.PlotWidget()
        self.addCleanup(widget.deleteLater)
        plot = widget.getPlotItem()
        plot.plot([0, 1, 2], [3, 1, 2])
        offered, _ = _offered_formats(widget.scene(), plot)
        self.assertIn(HDF5_NAME, offered[plot])
        self.assertNotIn(HDF5_NAME, offered[widget.scene()])  # entire scene


# ---------------------------------------------------------------------------
# The real MainWindow on --sim hardware
# ---------------------------------------------------------------------------

class MainWindowSaveFrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from gui.main_window import MainWindow
        cls._tmp = tempfile.TemporaryDirectory()
        cls.main = MainWindow(sim=True, frame_directory=cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        main = cls.main
        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.Yes):
            main.close()
        main.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        cls._tmp.cleanup()

    def setUp(self):
        self.dir = Path(self._tmp.name)
        for path in self.dir.iterdir():
            path.unlink()
        self.main.average_frames_spin.setValue(1)
        self.addCleanup(self.main.stop_stream)

    def _saved(self):
        return sorted(self.dir.glob("*.tif"))

    def _record_frames(self, source=None):
        """Wrap get_latest_frame so the test sees every frame the live view got."""
        camera = self.main.camera
        original = source or camera.get_latest_frame
        seen = []

        def get_latest_frame():
            frame = original()
            if frame is not None:
                seen.append(frame.copy())
            return frame

        patcher = patch.object(camera, "get_latest_frame", side_effect=get_latest_frame)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def _uint16_source(self):
        """Distinct uint16 frames of the sim camera's shape, each returned twice."""
        shape = self.main.camera.get_latest_frame()
        shape = (64, 64) if shape is None else shape.shape
        rng = np.random.default_rng(6)
        state = {"n": 0, "frame": None}

        def next_frame():
            if state["n"] % 2 == 0:
                state["frame"] = rng.integers(100, 30000, shape, dtype=np.uint16)
            state["n"] += 1
            return state["frame"].copy()
        return next_frame

    def _click_and_wait(self):
        self.main.save_frame_button.click()
        self.assertTrue(_pump_until(
            lambda: self.main.statusBar().currentMessage().startswith(
                ("Frame saved", "Save frame failed", "Save frame cancelled"))))
        return self.main.statusBar().currentMessage()

    def test_controls_have_tooltips(self):
        self.assertTrue(self.main.save_frame_button.toolTip())
        self.assertTrue(self.main.average_frames_spin.toolTip())
        self.assertEqual(self.main.average_frames_spin.value(), 1)

    def test_saves_the_raw_sim_frame_with_sidecar(self):
        seen = self._record_frames()
        self.main.start_stream()
        _pump(0.2)
        message = self._click_and_wait()
        saved = self._saved()
        self.assertEqual(len(saved), 1)
        tif = saved[0]
        self.assertEqual(message, f"Frame saved: {tif}")
        match = FILE_PATTERN.match(tif.name)
        self.assertIsNotNone(match)
        self.assertEqual(match["camera"], "sim_camera")
        data = read_tiff(tif)
        # The sim camera's frames are float64: saved as float32, unscaled.
        self.assertEqual(seen[-1].dtype, np.float64)
        self.assertEqual(data.dtype, np.float32)
        self.assertEqual(data.shape, seen[-1].shape)
        self.assertTrue(any(np.array_equal(data, f.astype(np.float32)) for f in seen))
        sidecar = json.loads(tif.with_suffix(".json").read_text(encoding="utf-8"))
        for field in SIDECAR_FIELDS:
            self.assertIn(field, sidecar)
        state = self.main.acquisition_state
        self.assertEqual(sidecar["camera"], "sim_camera")
        self.assertEqual(sidecar["camera_driver"], "SimCamera")
        self.assertEqual(sidecar["binning"], state.binning)
        self.assertEqual(sidecar["exposure_requested_s"], state.exposure_s)
        self.assertEqual(sidecar["exposure_s"], self.main.camera.exposure_time)
        self.assertEqual(sidecar["frames_averaged"], 1)
        self.assertEqual(sidecar["shape"], list(data.shape))
        self.assertEqual(sidecar["raw_dtype"], "float64")
        self.assertEqual(sidecar["min"], float(data.min()))
        self.assertEqual(sidecar["max"], float(data.max()))
        self.assertIsNone(sidecar["readout"])

    def test_uint16_frame_saved_exactly_as_16_bit(self):
        seen = self._record_frames(self._uint16_source())
        self.main.start_stream()
        _pump(0.2)
        clicked_at = len(seen)
        self._click_and_wait()
        (tif,) = self._saved()
        data = read_tiff(tif)
        self.assertEqual(data.dtype, np.uint16)
        # The first distinct frame delivered after the click.
        after = [f for f in seen[clicked_at:] if not np.array_equal(f, seen[clicked_at - 1])]
        np.testing.assert_array_equal(data, after[0])
        sidecar = json.loads(tif.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["raw_dtype"], "uint16")
        self.assertEqual(sidecar["saved_dtype"], "uint16")

    def test_average_of_n_frames(self):
        seen = self._record_frames(self._uint16_source())
        self.main.start_stream()
        _pump(0.2)
        self.main.average_frames_spin.setValue(4)
        clicked_at = len(seen)
        on_screen = seen[clicked_at - 1]
        self.main.save_frame_button.click()
        self.assertFalse(self.main.save_frame_button.isEnabled())
        self.assertTrue(_pump_until(
            lambda: self.main.statusBar().currentMessage().startswith("Frame saved")))
        self.assertTrue(self.main.save_frame_button.isEnabled())
        (tif,) = self._saved()
        data = read_tiff(tif)
        distinct = []
        for frame in seen[clicked_at:]:
            previous = distinct[-1] if distinct else on_screen
            if not np.array_equal(frame, previous):
                distinct.append(frame)
        expected = np.mean(np.stack(distinct[:4]).astype(np.float64), axis=0)
        self.assertEqual(data.dtype, np.float32)
        np.testing.assert_allclose(data, expected.astype(np.float32), rtol=0, atol=0)
        sidecar = json.loads(tif.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["frames_averaged"], 4)
        self.assertEqual(sidecar["raw_dtype"], "uint16")
        self.assertEqual(sidecar["saved_dtype"], "float32")

    def test_stream_stopped_saves_the_frame_on_screen(self):
        seen = self._record_frames()
        self.main.start_stream()
        _pump(0.2)
        self.main.stop_stream()
        _pump(0.05)
        on_screen = self.main._last_live_frame
        np.testing.assert_array_equal(on_screen, seen[-1])
        self.main.save_frame_button.click()
        (tif,) = self._saved()
        np.testing.assert_array_equal(read_tiff(tif), on_screen.astype(np.float32))

    def test_stream_stopped_refuses_averaging(self):
        self.main.start_stream()
        _pump(0.1)
        self.main.stop_stream()
        self.main.average_frames_spin.setValue(3)
        self.main.save_frame_button.click()
        self.assertIn("needs the stream running", self.main.statusBar().currentMessage())
        self.assertEqual(self._saved(), [])

    def test_stopping_the_stream_cancels_an_average(self):
        self.main.start_stream()
        _pump(0.1)
        self.main.average_frames_spin.setValue(1000)
        self.main.save_frame_button.click()
        _pump(0.1)
        self.main.stop_stream()
        self.assertTrue(_pump_until(
            lambda: "cancelled" in self.main.statusBar().currentMessage()))
        self.assertIn("Nothing saved", self.main.statusBar().currentMessage())
        self.assertTrue(self.main.save_frame_button.isEnabled())
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_refused_while_an_experiment_owns_the_camera(self):
        self.main.start_stream()
        _pump(0.1)
        with exclusive_camera_access(self.main.camera):
            self.main.save_frame_button.click()
            self.assertIn("experiment", self.main.statusBar().currentMessage())
        self.assertEqual(self._saved(), [])

    def test_live_view_export_dialog_has_no_hdf5(self):
        offered, _ = _offered_formats(self.main.image_view.scene, self.main.image_plot)
        self.assertIn(self.main.image_plot, offered)
        for names in offered.values():
            self.assertNotIn(HDF5_NAME, names)
            self.assertIn(IMAGE_NAME, names)
            self.assertIn(SVG_NAME, names)


if __name__ == "__main__":
    unittest.main()
