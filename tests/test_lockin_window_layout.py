"""Lock-in Camera window layout: ROI rectangle (fields <-> rectangle, clipping,
persistence, reset, visible before the first burst), every block folded at
launch with its summary line, and the plots / image splitter (minimum
heights, remembered position). Simulated camera and Pulse Streamer.
"""

import sys
import tempfile
import time
import unittest
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, QEvent, QSettings
from PyQt6.QtWidgets import QApplication

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.lockin_camera_window import (  # noqa: E402
    DISPLAY_SPLITTER_KEY, NO_BURST_TEXT, NO_READ_BACK_TEXT, PLOT_MIN_HEIGHT,
    LockInCameraWindow,
)
from gui.lockin_odmr_sweep import ROI_HANDLE_SIZE, ROI_STATE_KEY, default_roi  # noqa: E402
from gui.widgets import collapsible_section as cs  # noqa: E402
from gui.widgets.collapsible_section import CollapsibleSection  # noqa: E402
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

CHANNELS = {"greenLaser": 1, "MW": 2, "flipMF_X": 6, "lockInReference": 4}
SHAPE = (24, 20)   # rows, columns


def _wait(predicate, timeout_s=10.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.005)
    _APP.processEvents()
    return predicate()


class _Base(unittest.TestCase):
    shape = SHAPE

    def setUp(self):
        pulse_streamer_use.reset()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=CHANNELS,
                                      shape=self.shape)
        self.camera.connect()
        self.window = self._new_window()

    def _new_window(self):
        window = LockInCameraWindow(
            {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
             "channels": CHANNELS}, data_directory=Path(self._dir.name))
        window.settle_spin.setValue(0)
        window.show()
        _APP.processEvents()
        return window

    def _close(self, window):
        _wait(lambda: not window.busy())
        close_confirmation.close_without_confirmation(window)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def tearDown(self):
        if self.window is not None:
            self._close(self.window)
        pulse_streamer_use.reset()

    def _restart(self):
        """Close the window and build a new one (one lock-in window at a time)."""
        self._close(self.window)
        self.window = None
        self.window = self._new_window()
        return self.window

    def _burst(self):
        self.assertTrue(self.window.start_burst())
        self.assertTrue(_wait(lambda: not self.window.burst_running()))


class RoiTests(_Base):
    def test_fields_move_the_rectangle_and_dragging_updates_the_fields(self):
        s = self.window.sweep
        s.roi_check.setChecked(True)
        self.assertEqual(s.roi_fields(), default_roi(SHAPE))
        s.roi_spins["x0"].setValue(3)
        s.roi_spins["y1"].setValue(20)
        x, y = s.roi_item.pos()
        w, h = s.roi_item.size()
        x0, y0, x1, y1 = s.roi_fields()
        self.assertEqual((x0, y1), (3, 20))
        self.assertEqual((round(x), round(y), round(x + w), round(y + h)), (x0, y0, x1, y1))
        self.assertEqual(s.roi_rect(), (x0, y0, x1, y1))
        # Dragging (here: moved by code, as a mouse drag ends) updates the fields.
        s.roi_item.setPos([2, 4], finish=False)
        s.roi_item.setSize([6, 8], finish=True)
        self.assertEqual(s.roi_fields(), (2, 4, 8, 12))
        self.assertEqual(s.roi_rect(), (2, 4, 8, 12))

    def test_rectangle_is_clipped_to_the_sensor(self):
        s = self.window.sweep
        s.set_roi((-10, -5, 1000, 1000))
        self.assertEqual(s.roi_rect(), (0, 0, SHAPE[1], SHAPE[0]))
        self.assertEqual(s.roi_fields(), (0, 0, SHAPE[1], SHAPE[0]))
        # Dragged past the right / bottom edge: snapped back inside.
        s.set_roi((2, 2, 8, 8))
        s.roi_item.setPos([17, 21], finish=True)
        x0, y0, x1, y1 = s.roi_rect()
        self.assertLessEqual(x1, SHAPE[1])
        self.assertLessEqual(y1, SHAPE[0])
        self.assertEqual(s.roi_fields(), (x0, y0, x1, y1))
        x, y = s.roi_item.pos()
        w, h = s.roi_item.size()
        self.assertLessEqual(x + w, SHAPE[1] + 1e-9)
        self.assertLessEqual(y + h, SHAPE[0] + 1e-9)
        # Field ranges follow the image.
        self.assertEqual(s.roi_spins["x1"].maximum(), SHAPE[1])
        self.assertEqual(s.roi_spins["y1"].maximum(), SHAPE[0])
        # A field typed past its partner keeps the ROI at least one pixel wide.
        s.roi_spins["x1"].setValue(1)
        x0, _, x1, _ = s.roi_rect()
        self.assertGreater(x1, x0)

    def test_reset_restores_the_default(self):
        s = self.window.sweep
        s.set_roi((1, 1, 5, 5))
        s.reset_roi()
        self.assertEqual(s.roi_rect(), default_roi(SHAPE))
        self.assertEqual(s.roi_fields(), default_roi(SHAPE))
        self.assertTrue(s.reset_roi_button.toolTip())
        for spin in s.roi_spins.values():
            self.assertTrue(spin.toolTip())

    def test_rectangle_visible_before_the_first_burst(self):
        w = self.window
        self.assertIsNone(w.last_result)
        image = w.image_view.getImageItem().image
        self.assertEqual(image.shape, (SHAPE[1], SHAPE[0]))   # transposed: x, y
        self.assertGreater(float(image.max()), 0.0)   # grey, visible on black
        w.sweep.roi_check.setChecked(True)
        _APP.processEvents()
        item = w.sweep.roi_item
        self.assertIn(item, w.image_view.getView().addedItems)
        self.assertTrue(item.isVisible())
        self.assertGreater(item.zValue(), w.image_view.getImageItem().zValue())
        self.assertEqual(item.pen.width(), 2)
        self.assertEqual(item.handleSize, ROI_HANDLE_SIZE)
        view = w.image_view.getView().viewRect()
        self.assertTrue(view.contains(item.mapRectToParent(item.boundingRect())))

    def test_rectangle_kept_after_a_burst(self):
        w = self.window
        w.sweep.set_roi((2, 3, 10, 12))
        self._burst()
        self.assertIn(w.sweep.roi_item, w.image_view.getView().addedItems)
        self.assertEqual(w.sweep.roi_rect(), (2, 3, 10, 12))

    def test_unticked_fields_are_disabled_and_roi_is_whole_frame(self):
        s = self.window.sweep
        self.assertFalse(s.roi_check.isChecked())
        self.assertIsNone(s.roi_rect())
        self.assertFalse(any(spin.isEnabled() for spin in s.roi_spins.values()))
        s.roi_check.setChecked(True)
        self.assertTrue(all(spin.isEnabled() for spin in s.roi_spins.values()))


class PersistenceTests(_Base):
    def setUp(self):
        self._state = tempfile.TemporaryDirectory()
        self.path = str(Path(self._state.name) / "ui_state.ini")
        cs.enable_state_persistence(QSettings(self.path, QSettings.Format.IniFormat))
        super().setUp()

    def tearDown(self):
        super().tearDown()
        cs.disable_state_persistence()
        self._state.cleanup()

    def test_roi_survives_a_restart_and_reset_is_remembered(self):
        self.window.sweep.set_roi((4, 5, 12, 17))
        s = self._restart().sweep
        self.assertTrue(s.roi_check.isChecked())
        self.assertEqual(s.roi_rect(), (4, 5, 12, 17))
        self.assertEqual(s.roi_fields(), (4, 5, 12, 17))
        self.assertIn(s.roi_item, self.window.image_view.getView().addedItems)
        s.reset_roi()
        s = self._restart().sweep
        self.assertEqual(s.roi_rect(), default_roi(SHAPE))
        s.roi_check.setChecked(False)
        s = self._restart().sweep
        self.assertIsNone(s.roi_rect())
        self.assertEqual(s.roi_fields(), default_roi(SHAPE))
        stored = QSettings(self.path, QSettings.Format.IniFormat)
        self.assertIsNotNone(stored.value(f"display/{ROI_STATE_KEY}/rect"))

    def test_blocks_start_folded_although_opened_before(self):
        for section in self.window.findChildren(CollapsibleSection):
            section.set_expanded(True)
        w = self._restart()
        sections = w.findChildren(CollapsibleSection)
        self.assertTrue(sections)
        for section in sections:
            self.assertFalse(section.is_expanded(), section.title())

    def test_splitter_position_survives_a_restart(self):
        splitter = self.window.display_splitter
        total = sum(splitter.sizes())
        splitter.setSizes([total - 300, 300])
        _APP.processEvents()
        wanted = splitter.sizes()
        self.window.save_splitter_state()
        stored = QSettings(self.path, QSettings.Format.IniFormat)
        self.assertIsNotNone(stored.value(f"layout/{DISPLAY_SPLITTER_KEY}"))
        w = self._restart()
        _APP.processEvents()
        got = w.display_splitter.sizes()
        self.assertLessEqual(abs(got[1] - wanted[1]), 2, (got, wanted))

    def test_splitter_move_is_saved_after_a_delay(self):
        w = self.window
        splitter = w.display_splitter
        splitter.splitterMoved.emit(splitter.sizes()[0], 1)
        self.assertTrue(w._splitter_save_timer.isActive())
        self.assertTrue(_wait(lambda: not w._splitter_save_timer.isActive(), 3.0))
        stored = QSettings(self.path, QSettings.Format.IniFormat)
        self.assertIsNotNone(stored.value(f"layout/{DISPLAY_SPLITTER_KEY}"))


class FoldedBlockTests(_Base):
    TITLES = ("Lock-in", "MW modulation", "Triggering", "Lock-in ODMR sweep", "External reference",
              "LED test module", "Acquisition", "Levels", "Last burst",
              "Read back from the camera")

    def test_every_block_starts_folded_with_a_summary(self):
        w = self.window
        sections = {s.title(): s for s in w.findChildren(CollapsibleSection)}
        self.assertEqual(sorted(sections), sorted(self.TITLES))
        for title, section in sections.items():
            self.assertFalse(section.is_expanded(), title)
            self.assertTrue(section.summary(), title)
            self.assertTrue(section.summary_label.isVisibleTo(section), title)
        self.assertEqual(sections["Last burst"].summary(), NO_BURST_TEXT)
        self.assertEqual(sections["Read back from the camera"].summary(), NO_READ_BACK_TEXT)
        lockin = sections["Lock-in"].summary()
        for word in ("Internal", "1037 Hz", "periods", "frames", "sensitivity 0.05"):
            self.assertIn(word, lockin)

    def test_unfolding_is_a_click(self):
        section = self.window.result_section
        section.toggle_button.click()
        self.assertTrue(section.is_expanded())
        self.assertTrue(section.body.isVisibleTo(self.window))

    def test_summaries_after_a_burst(self):
        w = self.window
        w.frames_spin.setValue(8)
        self._burst()
        result = w.result_section.summary()
        for word in ("8 frames", " s,", "saturated I", "% / Q", "R —"):
            self.assertIn(word, result)
        readback = w.readback_section.summary()
        for word in ("Reference", "Hz (exact)", "/s", "8 frames", "sensitivity"):
            self.assertIn(word, readback)
        # With a background the mean R is shown.
        w.led_check.setChecked(True)
        self.assertTrue(w.take_background())
        self.assertTrue(_wait(lambda: not w.burst_running()))
        self._burst()
        self.assertIn("R mean", w.result_section.summary())

    def test_lockin_summary_follows_the_reference(self):
        w = self.window
        w.reference_loop_button.setChecked(True)
        self.assertIn("reference running", w.lockin_section.summary())
        w.reference_loop_button.setChecked(False)
        self.assertNotIn("running", w.lockin_section.summary())


class SplitterTests(_Base):
    def test_plots_and_image_in_a_vertical_splitter(self):
        w = self.window
        splitter = w.display_splitter
        self.assertEqual(splitter.count(), 2)
        self.assertTrue(splitter.widget(0).isAncestorOf(w.means_plot))
        self.assertTrue(splitter.widget(0).isAncestorOf(w.sweep.plot))
        self.assertTrue(splitter.widget(1).isAncestorOf(w.image_view))
        self.assertFalse(splitter.childrenCollapsible())
        self.assertTrue(splitter.toolTip())

    def test_plot_minimum_heights(self):
        w = self.window
        for plot in (w.means_plot, w.sweep.plot):
            self.assertGreaterEqual(plot.minimumHeight(), PLOT_MIN_HEIGHT)
        self.assertGreaterEqual(w.roi_phase_plot.minimumHeight()
                                + w.roi_magnitude_plot.minimumHeight(), PLOT_MIN_HEIGHT)
        w.showMaximized()
        _APP.processEvents()
        self.assertGreaterEqual(w.means_plot.height(), PLOT_MIN_HEIGHT)
        # Dragging the boundary up as far as possible keeps the plot minimum.
        splitter = w.display_splitter
        splitter.setSizes([0, sum(splitter.sizes())])
        _APP.processEvents()
        self.assertGreaterEqual(w.means_plot.height(), PLOT_MIN_HEIGHT)

    def test_opened_blocks_do_not_grow_the_window(self):
        w = self.window
        w.resize(1250, 820)
        _APP.processEvents()
        for section in (w.result_section, w.readback_section, w.levels_section):
            section.set_expanded(True)
        _APP.processEvents()
        self.assertLessEqual(w.height(), 820)
        self.assertTrue(w.right_scroll_area.widget().isAncestorOf(w.display_splitter))


class SensorSizedPlaceholderTests(_Base):
    shape = (542, 512)

    def test_empty_sensor_sized_frame_and_default_roi(self):
        w = self.window
        self.assertEqual(w.image_view.getImageItem().image.shape, (512, 542))
        w.sweep.roi_check.setChecked(True)
        self.assertEqual(w.sweep.roi_rect(), (128, 135, 384, 407))


if __name__ == "__main__":
    unittest.main()
