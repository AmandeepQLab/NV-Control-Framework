"""Image display levels, colour maps and folded sections (display only).

- framework/display_levels.py: percentiles (NaN/inf ignored), symmetric,
  subsampling of large frames.
- gui/widgets/image_levels.py::ImageLevelsSection on a real pyqtgraph
  ImageView: Auto follows the percentiles, Manual stays fixed, Hold
  freezes, "From current" copies, symmetric, a histogram drag switches to
  Manual, everything remembered across a restart (UI-state INI file).
- Every image view of the app has the section and the shared colour-map
  list; every map is selectable and remembered.
- CollapsibleSection: folded, a section is exactly its header tall, also
  with a maximum height and a layout stretch factor (the main window's
  Count statistics); every section of every window checked.

The real MainWindow(sim=True) is used with persistence off and no colour
map change, so config/setupInfo.json is never written.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PyQt6.QtCore import QCoreApplication, QEvent, QSettings
from PyQt6.QtWidgets import (
    QAbstractButton, QAbstractSpinBox, QApplication, QComboBox, QLabel,
    QMessageBox, QVBoxLayout, QWidget,
)

_APP = QApplication.instance() or QApplication(sys.argv[:1])

import pyqtgraph as pg  # noqa: E402

from config.config_manager import ConfigManager  # noqa: E402
from framework import display_levels as dl  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.display_settings import (  # noqa: E402
    COLORMAP_NAMES,
    COLORMAPS,
    DIVERGING_COLORMAPS,
    ZFE_COLORMAP_KEY,
    colormap_for,
    colormap_key,
    legacy_colormap,
    load_view_colormap,
    save_view_colormap,
)
from gui.widgets import collapsible_section as cs  # noqa: E402
from gui.widgets.collapsible_section import CollapsibleSection  # noqa: E402
from gui.widgets.image_levels import CUSTOM_PRESET, ImageLevelsSection  # noqa: E402

EXPECTED_COLORMAPS = [
    "Gray", "Gray (inverted)", "Viridis", "Plasma", "Inferno", "Magma",
    "Cividis", "Turbo", "Hot", "Bone", "Cool-warm (diverging)",
    "RdBu (diverging)", "Seismic (diverging)",
]


def _destroy(widget):
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _pump(seconds=0.05):
    import time
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.005)


def _ramp(offset=0.0, scale=1.0, shape=(40, 50)):
    return offset + scale * np.arange(np.prod(shape), dtype=float).reshape(shape)


# ---------------------------------------------------------------------------
# GUI-free maths
# ---------------------------------------------------------------------------

class PercentileTests(unittest.TestCase):
    def test_follows_percentiles(self):
        image = _ramp()
        for low, high in ((0.5, 99.5), (2.0, 98.0), (0.1, 99.9)):
            np.testing.assert_allclose(
                dl.percentile_levels(image, low, high),
                np.percentile(image, [low, high]))
        self.assertEqual(dl.percentile_levels(image, 0.0, 100.0), (0.0, 1999.0))

    def test_nan_and_inf_are_ignored(self):
        image = _ramp()
        finite = image.copy()
        image[0, :10] = np.nan
        image[1, :5] = np.inf
        image[2, :5] = -np.inf
        valid = image[np.isfinite(image)]
        np.testing.assert_allclose(
            dl.percentile_levels(image, 0.5, 99.5), np.percentile(valid, [0.5, 99.5]))
        self.assertTrue(all(np.isfinite(dl.percentile_levels(image))))
        self.assertIsNotNone(dl.percentile_levels(finite))

    def test_no_finite_pixel_gives_none_and_flat_image_is_widened(self):
        self.assertIsNone(dl.percentile_levels(np.full((4, 4), np.nan)))
        low, high = dl.percentile_levels(np.full((4, 4), 5.0))
        self.assertLess(low, 5.0)
        self.assertGreater(high, 5.0)

    def test_symmetric(self):
        image = _ramp(offset=-300.0, scale=0.2)          # about -300 … +100
        low, high = np.percentile(image, [0.5, 99.5])
        m = max(abs(low), abs(high))
        np.testing.assert_allclose(
            dl.percentile_levels(image, 0.5, 99.5, symmetric_around_zero=True), (-m, m))

    def test_large_frames_use_every_4th_pixel(self):
        self.assertEqual(dl.subsample_stride((2160, 2560)), 4)
        self.assertEqual(dl.subsample_stride((512, 512)), 1)
        frame = np.random.default_rng(0).integers(0, 4000, (2160, 2560), dtype=np.uint16)
        expected = np.percentile(frame[::4, ::4], [0.5, 99.5])
        np.testing.assert_allclose(dl.percentile_levels(frame), expected)

    def test_bad_percentiles_are_refused(self):
        with self.assertRaises(ValueError):
            dl.percentile_levels(_ramp(), 50, 50)
        with self.assertRaises(ValueError):
            dl.percentile_levels(_ramp(), -1, 99)

    def test_text(self):
        self.assertEqual(dl.levels_text(dl.AUTO, (312.0, 829.0), 0.5, 99.5),
                         "Levels: 312 – 829 (auto 0.5–99.5 %)")
        self.assertEqual(dl.levels_text(dl.MANUAL, (1.0, 2.0), 0.5, 99.5),
                         "Levels: 1 – 2 (manual)")


# ---------------------------------------------------------------------------
# The section on a real ImageView
# ---------------------------------------------------------------------------

class _View:
    """An ImageView fed like the live view: levels_for() then setImage()."""

    def __init__(self, key="test_view"):
        self.view = pg.ImageView(name=f"LevelsTest_{id(self)}")
        self.section = ImageLevelsSection(
            key, apply_levels=lambda lo, hi: self.view.setLevels(lo, hi),
            histogram=self.view.getHistogramWidget().item, decimals=3)

    def show(self, image):
        levels = self.section.levels_for(image)
        self.view.setImage(np.asarray(image).T, autoLevels=False, levels=levels)
        return levels

    def view_levels(self):
        return tuple(float(v) for v in self.view.getHistogramWidget().item.getLevels())

    def dispose(self):
        _destroy(self.section)
        _destroy(self.view)


class LevelsSectionTests(unittest.TestCase):
    def setUp(self):
        cs.disable_state_persistence()
        self.v = _View()
        self.addCleanup(self.v.dispose)
        self.s = self.v.section

    def test_defaults_folded_auto_and_tooltips(self):
        self.assertFalse(self.s.is_expanded())
        self.assertEqual(self.s.mode(), dl.AUTO)
        self.assertEqual(self.s.percentiles(), (0.5, 99.5))
        self.assertEqual(self.s.preset_combo.currentText(), "0.5 – 99.5 %")
        self.assertFalse(self.s.symmetric())
        controls = (self.s.findChildren(QAbstractButton)
                    + self.s.findChildren(QAbstractSpinBox)
                    + self.s.findChildren(QComboBox))
        self.assertGreater(len(controls), 8)
        for control in controls:
            self.assertTrue(control.toolTip(), control)

    def test_auto_follows_percentiles_on_every_frame(self):
        first = _ramp()
        levels = self.v.show(first)
        np.testing.assert_allclose(levels, np.percentile(first, [0.5, 99.5]))
        np.testing.assert_allclose(self.v.view_levels(), levels)
        brighter = _ramp(offset=5000.0)                  # signal level changes
        levels = self.v.show(brighter)
        np.testing.assert_allclose(levels, np.percentile(brighter, [0.5, 99.5]))
        np.testing.assert_allclose(self.v.view_levels(), levels)
        self.assertEqual(self.s.mode(), dl.AUTO)        # not taken for a drag
        self.assertIn("auto 0.5–99.5 %", self.s.text())

    def test_auto_ignores_nan(self):
        image = _ramp()
        image[:3] = np.nan
        levels = self.v.show(image)
        valid = image[np.isfinite(image)]
        np.testing.assert_allclose(levels, np.percentile(valid, [0.5, 99.5]))
        # No finite pixel: no new range, the last one stays. (levels_for()
        # directly: pyqtgraph's own histogram can't show an all-NaN image.)
        self.assertEqual(self.s.levels_for(np.full((5, 5), np.nan)), tuple(levels))
        np.testing.assert_allclose(self.s.applied_levels(), levels)

    def test_preset_and_custom_percentiles(self):
        image = _ramp()
        self.v.show(image)
        self.s.preset_combo.setCurrentText("2 – 98 %")
        self.assertEqual(self.s.percentiles(), (2.0, 98.0))
        np.testing.assert_allclose(self.v.view_levels(), np.percentile(image, [2, 98]))
        self.s.preset_combo.setCurrentText("Min / max")
        np.testing.assert_allclose(self.v.view_levels(), (image.min(), image.max()))
        self.s.low_spin.setValue(5.0)
        self.assertEqual(self.s.preset_combo.currentText(), CUSTOM_PRESET)
        np.testing.assert_allclose(self.v.view_levels(), np.percentile(image, [5, 100]))

    def test_manual_stays_fixed_across_new_frames(self):
        self.v.show(_ramp())
        self.s.min_spin.setValue(100.0)                  # typing switches to Manual
        self.s.max_spin.setValue(900.0)
        self.assertEqual(self.s.mode(), dl.MANUAL)
        self.assertEqual(self.v.view_levels(), (100.0, 900.0))
        for offset in (0.0, 7000.0, -3000.0):
            self.assertEqual(self.v.show(_ramp(offset=offset)), (100.0, 900.0))
            self.assertEqual(self.v.view_levels(), (100.0, 900.0))
        self.assertEqual(self.s.text(), "Levels: 100 – 900 (manual)")

    def test_hold_freezes_the_current_range(self):
        held = self.v.show(_ramp())
        self.s.hold_button.click()
        self.assertEqual(self.s.mode(), dl.HOLD)
        for offset in (1000.0, 2000.0):
            self.assertEqual(self.v.show(_ramp(offset=offset)), held)
            self.assertEqual(self.v.view_levels(), held)
        self.s.auto_button.click()
        np.testing.assert_allclose(self.v.view_levels(),
                                   np.percentile(_ramp(offset=2000.0), [0.5, 99.5]))

    def test_from_current_copies_the_auto_range(self):
        image = _ramp(offset=40.0)
        auto = self.v.show(image)
        self.s.from_current_button.click()
        self.assertEqual(self.s.mode(), dl.MANUAL)
        np.testing.assert_allclose(self.s.manual_levels(), auto, atol=1e-3)
        self.v.show(_ramp(offset=9000.0))
        np.testing.assert_allclose(self.v.view_levels(), auto, atol=1e-3)

    def test_from_current_in_hold_copies_the_auto_range_of_the_frame(self):
        self.v.show(_ramp())
        self.s.hold_button.click()
        newer = _ramp(offset=500.0)
        self.v.show(newer)
        self.s.from_current_button.click()
        np.testing.assert_allclose(self.s.manual_levels(),
                                   np.percentile(newer, [0.5, 99.5]), atol=1e-3)

    def test_symmetric_around_zero(self):
        image = _ramp(offset=-300.0, scale=0.2)
        self.v.show(image)
        self.s.symmetric_check.setChecked(True)
        low, high = np.percentile(image, [0.5, 99.5])
        m = max(abs(low), abs(high))
        np.testing.assert_allclose(self.v.view_levels(), (-m, m))
        self.assertIn("symmetric", self.s.text())
        np.testing.assert_allclose(self.v.show(_ramp(offset=-10.0, scale=0.001)),
                                   (-10.0, 10.0), atol=0.05)

    def test_histogram_drag_switches_to_manual(self):
        self.v.show(_ramp())
        histogram = self.v.view.getHistogramWidget().item
        # What a drag of the level handles ends with (a region change from
        # pyqtgraph itself, not from the section).
        histogram.region.setRegion((123.0, 456.0))
        self.assertEqual(self.s.mode(), dl.MANUAL)
        self.assertEqual(self.s.manual_levels(), (123.0, 456.0))
        self.assertEqual(self.s.applied_levels(), (123.0, 456.0))
        self.assertEqual(self.v.show(_ramp(offset=5000.0)), (123.0, 456.0))
        self.assertEqual(self.v.view_levels(), (123.0, 456.0))


class LevelsPersistenceTests(unittest.TestCase):
    """A second section with the same key on the same store = a restart."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "ui_state.ini")
        cs.enable_state_persistence(QSettings(self.path, QSettings.Format.IniFormat))
        self.addCleanup(cs.disable_state_persistence)

    def _restart(self):
        cs.enable_state_persistence(QSettings(self.path, QSettings.Format.IniFormat))
        view = _View("persist_view")
        self.addCleanup(view.dispose)
        return view

    def test_manual_percentiles_symmetric_and_open_state_survive_a_restart(self):
        first = _View("persist_view")
        self.addCleanup(first.dispose)
        first.show(_ramp())
        first.section.set_expanded(True)
        first.section.preset_combo.setCurrentText("1 – 99 %")
        first.section.symmetric_check.setChecked(True)
        first.section.min_spin.setValue(-12.5)
        first.section.max_spin.setValue(250.0)
        again = self._restart().section
        self.assertTrue(again.is_expanded())
        self.assertEqual(again.mode(), dl.MANUAL)
        self.assertEqual(again.percentiles(), (1.0, 99.0))
        self.assertEqual(again.preset_combo.currentText(), "1 – 99 %")
        self.assertTrue(again.symmetric())
        self.assertEqual(again.manual_levels(), (-12.5, 250.0))

    def test_auto_and_hold_survive_a_restart(self):
        first = _View("persist_view")
        self.addCleanup(first.dispose)
        held = first.show(_ramp())
        first.section.hold_button.click()
        again = self._restart()
        self.assertEqual(again.section.mode(), dl.HOLD)
        np.testing.assert_allclose(again.show(_ramp(offset=777.0)), held)
        again.section.auto_button.click()
        self.assertEqual(self._restart().section.mode(), dl.AUTO)

    def test_off_without_persistence(self):
        cs.disable_state_persistence()
        first = _View("persist_view")
        self.addCleanup(first.dispose)
        first.section.min_spin.setValue(3.0)
        self.assertEqual(_View("persist_view").section.mode(), dl.AUTO)


# ---------------------------------------------------------------------------
# Colour maps
# ---------------------------------------------------------------------------

def _lut(colormap):
    return colormap.getLookupTable(nPts=64, alpha=True)


class ColormapListTests(unittest.TestCase):
    def test_list_names_and_keys(self):
        self.assertEqual(COLORMAP_NAMES, EXPECTED_COLORMAPS)
        for text, key in COLORMAPS:
            self.assertEqual(colormap_key(text), key)
            self.assertEqual(colormap_key(key.upper()), key)
            colormap_for(text)                         # installed, loadable
        self.assertEqual(DIVERGING_COLORMAPS, {"coolwarm", "RdBu", "seismic"})

    def test_old_stored_values_still_load(self):
        for stored, text in (("gray", "Gray"), ("viridis", "Viridis"),
                             ("MAGMA", "Magma"), ("gray_r", "Gray (inverted)"),
                             ("rdbu", "RdBu (diverging)")):
            cfg = SimpleNamespace(config={"display": {"k": stored}})
            self.assertEqual(legacy_colormap(cfg, "k"), text)

    def test_ui_store_keeps_matplotlib_name_for_every_map(self):
        store = _UiStateFile(self)
        settings = QSettings(store.path, QSettings.Format.IniFormat)
        for text, key in COLORMAPS:
            save_view_colormap("some_view", text)
            settings.sync()
            self.assertEqual(settings.value("display/some_view/colormap"), key)
            store.enable()                                   # a restart
            self.assertEqual(load_view_colormap("some_view"), text)


def _combo_items(combo):
    return [combo.itemText(i) for i in range(combo.count())]


def _diverging_tooltips_ok(test, combo):
    from PyQt6.QtCore import Qt
    for index in range(combo.count()):
        tip = combo.itemData(index, Qt.ItemDataRole.ToolTipRole)
        if "(diverging)" in combo.itemText(index):
            test.assertIn("Symmetric around 0", tip)
        else:
            test.assertFalse(tip)


class _UiStateFile:
    """UI-state persistence on a temporary INI file for one test."""

    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "ui_state.ini")
        self.enable()
        test.addCleanup(cs.disable_state_persistence)

    def enable(self):
        cs.enable_state_persistence(QSettings(self.path, QSettings.Format.IniFormat))


class LockInWindowTests(unittest.TestCase):
    def _window(self):
        from framework import pulse_streamer_use
        from gui.lockin_camera_window import LockInCameraWindow
        from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera
        from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer
        channels = {"greenLaser": 1, "MW": 2, "flipMF_X": 6, "lockInReference": 4}
        pulse_streamer_use.reset()
        pulse = SimPulseStreamer(channel_map=channels)
        pulse.connect()
        camera = SimLockInCamera(pulse_streamer=pulse, channel_map=channels, shape=(24, 20))
        camera.connect()
        window = LockInCameraWindow({"lockin_camera": camera, "pulse_streamer": pulse,
                                     "channels": channels})
        window.settle_spin.setValue(0)

        def dispose():
            close_confirmation.close_without_confirmation(window)
            _destroy(window)
            pulse_streamer_use.reset()
        self.addCleanup(dispose)
        return window

    def test_levels_follow_a_burst_and_colormaps_persist(self):
        store = _UiStateFile(self)
        window = self._window()
        self.assertEqual(_combo_items(window.colormap_combo), EXPECTED_COLORMAPS)
        _diverging_tooltips_ok(self, window.colormap_combo)
        self.assertIsInstance(window.levels_section, ImageLevelsSection)
        self.assertTrue(window.start_burst())
        import time
        end = time.monotonic() + 10
        while window.burst_running() and time.monotonic() < end:
            _APP.processEvents()
            time.sleep(0.01)
        _pump(0.05)
        image = window.image_view.getImageItem().image.T
        np.testing.assert_allclose(
            window.levels_section.applied_levels(), dl.percentile_levels(image))
        for text in EXPECTED_COLORMAPS:
            window.colormap_combo.setCurrentText(text)
            self.assertEqual(window.colormap_combo.currentText(), text)
            np.testing.assert_array_equal(
                _lut(window.image_view.getHistogramWidget().item.gradient.colorMap()),
                _lut(colormap_for(text)))
        window.colormap_combo.setCurrentText("Seismic (diverging)")
        store.enable()
        self.assertEqual(self._window().colormap_combo.currentText(), "Seismic (diverging)")


class AnalysisMapTests(unittest.TestCase):
    def test_shared_list_default_viridis_and_persistence(self):
        from gui.odmr_analysis_window import ODMRAnalysisWindow
        store = _UiStateFile(self)
        window = ODMRAnalysisWindow()
        self.addCleanup(lambda: (close_confirmation.close_without_confirmation(window),
                                 _destroy(window)))
        panel = window.panel
        self.assertEqual(_combo_items(panel.colormap_combo), EXPECTED_COLORMAPS)
        _diverging_tooltips_ok(self, panel.colormap_combo)
        self.assertEqual(panel.colormap_combo.currentText(), "Viridis")
        self.assertIsInstance(panel.levels_section, ImageLevelsSection)
        values = _ramp(offset=2.87, scale=1e-4, shape=(6, 7))
        panel.show_result_map(values, "f_minus", "GHz")
        np.testing.assert_allclose(panel.color_bar.values, dl.percentile_levels(values))
        for text in EXPECTED_COLORMAPS:
            panel.colormap_combo.setCurrentText(text)
            np.testing.assert_array_equal(
                _lut(panel.image_item.getColorMap()), _lut(colormap_for(text)))
        panel.colormap_combo.setCurrentText("Turbo")
        store.enable()
        again = ODMRAnalysisWindow()
        self.addCleanup(lambda: (close_confirmation.close_without_confirmation(again),
                                 _destroy(again)))
        self.assertEqual(again.panel.colormap_combo.currentText(), "Turbo")


class ZeroFieldWindowTests(unittest.TestCase):
    def setUp(self):
        self.store = _UiStateFile(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "setupInfo.json"
        self.path.write_text(json.dumps({"display": {ZFE_COLORMAP_KEY: "gray"}}),
                             encoding="utf-8")

    def _window(self):
        from gui.zero_field_window import ZeroFieldWindow
        cfg = ConfigManager(str(self.path))
        cfg.load()
        window = ZeroFieldWindow(
            hardware_manager=SimpleNamespace(cfg=cfg), hardware={"magnet": None},
            camera=None, acquisition_state_getter=lambda: None)
        self.addCleanup(_destroy, window)
        return window

    def test_levels_and_colormaps(self):
        window = self._window()
        widget = window.widget
        self.assertEqual(_combo_items(widget.colormap_combo), EXPECTED_COLORMAPS)
        _diverging_tooltips_ok(self, widget.colormap_combo)
        self.assertFalse(hasattr(widget, "display_scaling_combo"))
        image = _ramp(offset=1000.0)
        image[0, 0] = 1e9                                     # one hot pixel
        window._current_display_image = image
        window._render_displayed_image()
        levels = widget.levels_section.applied_levels()
        np.testing.assert_allclose(levels, np.percentile(image, [0.5, 99.5]))
        self.assertLess(levels[1], 1e6)                       # not squeezed by it
        widget.levels_section.min_spin.setValue(0.0)
        widget.levels_section.max_spin.setValue(10.0)
        window._current_display_image = _ramp(offset=50.0)
        window._render_displayed_image()
        self.assertEqual(widget.levels_section.applied_levels(), (0.0, 10.0))
        for text in EXPECTED_COLORMAPS:
            widget.colormap_combo.setCurrentText(text)
            np.testing.assert_array_equal(
                _lut(widget.image_view.getHistogramWidget().item.gradient.colorMap()),
                _lut(colormap_for(text)))
        widget.colormap_combo.setCurrentText("Hot")
        # Kept in the UI-state store; setupInfo.json keeps its old entry.
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["display"],
                         {ZFE_COLORMAP_KEY: "gray"})
        self.store.enable()
        self.assertEqual(self._window().widget.colormap_combo.currentText(), "Hot")


# ---------------------------------------------------------------------------
# Folded sections
# ---------------------------------------------------------------------------

def _header_height(section):
    margins = section.layout().contentsMargins()
    header = max(section.toggle_button.sizeHint().height(),
                 section.header_checkbox.sizeHint().height()
                 if section.header_checkbox is not None else 0)
    return header + margins.top() + margins.bottom()


class RealAppColormapTests(unittest.TestCase):
    """The real MainWindow(sim=True), started twice on one temporary UI-state
    file: the live-view and Zero Field choices survive the restart, and the
    real config/setupInfo.json (read at start) is never written."""

    CONFIG = Path(__file__).resolve().parents[1] / "config" / "setupInfo.json"

    def _hash(self):
        import hashlib
        return hashlib.sha256(self.CONFIG.read_bytes()).hexdigest()

    def _start(self):
        from gui.main_window import MainWindow
        self.store.enable()
        main = MainWindow(sim=True, frame_directory=self.frames)

        def close():
            with patch.object(QMessageBox, "question",
                              return_value=QMessageBox.StandardButton.Yes):
                main.close()
            _destroy(main)
        return main, close

    def test_choices_survive_a_restart_and_config_is_not_written(self):
        before = self._hash()
        self.store = _UiStateFile(self)
        self.frames = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.frames, True)
        first, close = self._start()
        try:
            live = "Cividis" if first.colormap_combo.currentText() != "Cividis" else "Bone"
            first.colormap_combo.setCurrentText(live)
            first.open_zero_field_window()
            zfe = first.zero_field_window.widget.colormap_combo
            zfe_choice = "Seismic (diverging)" if zfe.currentText() != "Seismic (diverging)" \
                else "Hot"
            zfe.setCurrentText(zfe_choice)
        finally:
            close()
        second, close = self._start()
        try:
            self.assertEqual(second.colormap_combo.currentText(), live)
            second.open_zero_field_window()
            self.assertEqual(
                second.zero_field_window.widget.colormap_combo.currentText(), zfe_choice)
        finally:
            close()
        self.assertEqual(self._hash(), before)


class FoldedSectionTests(unittest.TestCase):
    def setUp(self):
        cs.disable_state_persistence()

    def test_folded_section_with_maximum_height_and_stretch_is_one_header_line(self):
        host = QWidget()
        self.addCleanup(_destroy, host)
        layout = QVBoxLayout(host)
        big = QLabel("image")
        layout.addWidget(big, 3)
        section = CollapsibleSection("Count statistics", expanded=True,
                                     summary_inline=True)
        section.body_layout().addRow(QLabel("values"))
        section.setMaximumHeight(280)
        section.set_summary("Stopped; mean --, 0 samples")
        layout.addWidget(section, 1)
        host.resize(800, 900)
        host.show()
        _pump()
        self.assertGreater(section.height(), 100)
        section.set_expanded(False)
        _pump()
        self.assertLessEqual(section.height(), _header_height(section))
        self.assertGreater(big.height(), 750)
        self.assertTrue(section.summary_label.isVisible())
        self.assertEqual(section.summary_label.y() // 10,
                         section.toggle_button.y() // 10)   # same line
        section.set_expanded(True)
        _pump()
        self.assertEqual(section.maximumHeight(), 280)
        self.assertGreater(section.height(), 200)


class MainWindowTests(unittest.TestCase):
    """The real MainWindow on --sim hardware. Persistence stays off and the
    colour map is never changed here, so setupInfo.json is not written."""

    @classmethod
    def setUpClass(cls):
        cs.disable_state_persistence()
        from gui.main_window import MainWindow
        cls.frames = tempfile.mkdtemp()
        cls.main = MainWindow(sim=True, frame_directory=cls.frames)
        cls.main.resize(1600, 900)
        cls.main.show()

    @classmethod
    def tearDownClass(cls):
        main = cls.main
        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.Yes):
            main.close()
        _destroy(main)
        shutil.rmtree(cls.frames, ignore_errors=True)

    def test_live_view_levels_follow_frames(self):
        main = self.main
        self.assertTrue(main.live_view_group.isAncestorOf(main.levels_section))
        self.assertEqual(_combo_items(main.colormap_combo), EXPECTED_COLORMAPS)
        _diverging_tooltips_ok(self, main.colormap_combo)
        seen = []
        original = main.camera.get_latest_frame

        def record():
            frame = original()
            if frame is not None:
                seen.append(frame)
            return frame
        with patch.object(main.camera, "get_latest_frame", side_effect=record):
            main.start_stream()
            self.addCleanup(main.stop_stream)
            _pump(0.4)
            main.stop_stream()
        self.assertTrue(seen)
        levels = main.levels_section.applied_levels()
        np.testing.assert_allclose(levels, dl.percentile_levels(seen[-1]))
        np.testing.assert_allclose(
            main.image_view.getHistogramWidget().item.getLevels(), levels)
        self.assertEqual(main.levels_section.mode(), dl.AUTO)
        _pump(0.3)
        self.assertIn("auto 0.5–99.5 %", main.levels_section.summary())

    def test_count_statistics_folded_is_one_header_line(self):
        main, panel = self.main, self.main.count_statistics_panel
        panel.set_expanded(True)
        _pump(0.1)
        card_open = main.live_view_group.height()
        panel.set_expanded(False)
        self.addCleanup(panel.set_expanded, True)
        _pump(0.1)
        self.assertLessEqual(panel.height(), _header_height(panel))
        self.assertGreater(main.live_view_group.height(), card_open + 150)
        self.assertIn("samples", panel.summary_label.text())

    def test_every_folded_section_is_only_its_header(self):
        main = self.main
        main.open_odmr_window()
        main.open_zero_field_window()
        windows = [main, main.odmr_window, main.zero_field_window]
        checked = 0
        for window in windows:
            window.show()
            for section in window.findChildren(CollapsibleSection):
                if section.body.layout() is None:
                    continue
                was = section.is_expanded()
                section.set_expanded(False)
                _pump(0.02)
                self.assertLessEqual(
                    section.height(), section.sizeHint().height(),
                    f"{type(window).__name__}: {section.title()}")
                section.set_expanded(was)
                checked += 1
        self.assertGreater(checked, 15)


if __name__ == "__main__":
    unittest.main()
