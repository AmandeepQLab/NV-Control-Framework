"""Hardware-free tests for the colormap selectors and where the choice is kept.

Every image view keeps its colormap in the app's UI-state store (QSettings;
here a temporary INI file), key display/<view>/colormap. setupInfo.json is
never written: the live view's and Zero Field's old display.* entries are
read once, as the starting value, when the UI-state key is missing, and a
missing entry is fine. Every test compares the config file's hash before
and after.

Colours are checked on the rendered QImage, not just the selected LUT, so
"the displayed image changed" is what is actually asserted. Every test
builds and destroys its own window (see gui/pyqtgraph_teardown.py for the
teardown fix that made that safe).
"""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PyQt6.QtCore import QCoreApplication, QEvent, QSettings
from PyQt6.QtWidgets import QApplication, QComboBox, QMainWindow

_APP = QApplication.instance() or QApplication(sys.argv)

import pyqtgraph as pg

from config.config_manager import ConfigManager
from gui import display_settings
from gui.display_settings import (
    COLORMAP_NAMES,
    LIVE_VIEW_COLORMAP_KEY,
    ZFE_COLORMAP_KEY,
    legacy_colormap,
    load_view_colormap,
    save_view_colormap,
)
from gui.widgets import collapsible_section as cs
from gui.main_window import MainWindow
from gui.zero_field_window import ZeroFieldWindow

# A config resembling setupInfo.json's irregular hand formatting, so the
# "nothing else changes" check is meaningful.
_CONFIG_TEXT = (
    '{\n'
    '"dataOutput": {\n'
    '   "zeroFieldDirectory":   "data"\n'
    '                },\n'
    '   "frequencyGenerators":[ {"type": "srs", "port": 5025} ]\n'
    '\n'
    '}'
)

# A horizontal ramp from 0 to 1: the middle pixel sits at level 0.5.
_RAMP = np.tile(np.linspace(0.0, 1.0, 64), (16, 1))


def _make_cfg(directory, display=None):
    path = Path(directory) / "setupInfo.json"
    text = _CONFIG_TEXT
    if display is not None:
        data = json.loads(text)
        data["display"] = display
        text = json.dumps(data, indent=4)
    path.write_text(text, encoding="utf-8")
    cfg = ConfigManager(str(path))
    cfg.load()
    return cfg, path


def _mid_pixel_rgb(image_item):
    """RGB of the middle of the ramp, as currently rendered."""
    image_item.render()
    qimage = image_item.qimage
    color = qimage.pixelColor(qimage.width() // 2, qimage.height() // 2)
    return color.red(), color.green(), color.blue()


def _expected_rgb(name):
    color = pg.colormap.get(name, source="matplotlib").map(0.5, mode="qcolor")
    return color.red(), color.green(), color.blue()


def _assert_rgb_close(test, actual, expected, tolerance=6):
    for a, e in zip(actual, expected):
        test.assertLessEqual(abs(a - e), tolerance, f"{actual} != {expected}")


def _dispose(widget):
    """Close and really destroy a widget now (deferred delete processed)."""
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _make_live_view(cfg):
    """MainWindow without hardware: only the live-view image and selector."""
    main = MainWindow.__new__(MainWindow)
    QMainWindow.__init__(main)
    main.cfg = cfg
    main.colormap_combo = QComboBox()
    main.colormap_combo.addItems(COLORMAP_NAMES)
    main.image_view = pg.ImageView()
    main._init_live_view_colormap()
    return main


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class _StoreTest(unittest.TestCase):
    """A temporary config file and UI-state INI file per test; the config
    file's hash must not change."""

    display = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg, self.path = _make_cfg(self._tmp.name, display=self.display)
        self.config_hash = _sha256(self.path)
        self.ini = str(Path(self._tmp.name) / "ui_state.ini")
        self.restart()
        self.addCleanup(cs.disable_state_persistence)

    def tearDown(self):
        self.assertEqual(_sha256(self.path), self.config_hash,
                         "setupInfo.json must never be written")

    def restart(self):
        """What the app's main() does at start: persistence on, same store."""
        cs.enable_state_persistence(QSettings(self.ini, QSettings.Format.IniFormat))

    def stored(self, view):
        return QSettings(self.ini, QSettings.Format.IniFormat).value(f"display/{view}/colormap")

    def reload_cfg(self):
        from config.config_manager import ConfigManager as _CM
        cfg = _CM(str(self.path))
        cfg.load()
        return cfg


class LiveViewColormapTests(_StoreTest):
    def _show_frame(self, main):
        # What update_image() does with a frame, minus the camera.
        main.image_view.setImage(_RAMP.T, autoRange=False, autoLevels=False, levels=(0, 1))

    def _live_view(self, cfg=None):
        main = _make_live_view(self.cfg if cfg is None else cfg)
        self.addCleanup(_dispose, main)
        return main

    def test_changing_selector_recolours_frame_and_persists_in_ui_store(self):
        main = self._live_view()
        self._show_frame(main)
        image_item = main.image_view.getImageItem()

        self.assertEqual(main.colormap_combo.currentText(), "Gray")
        _assert_rgb_close(self, _mid_pixel_rgb(image_item), _expected_rgb("gray"))

        main.colormap_combo.setCurrentText("Viridis")
        _assert_rgb_close(self, _mid_pixel_rgb(image_item), _expected_rgb("viridis"))
        # The next live frame keeps the selection.
        self._show_frame(main)
        _assert_rgb_close(self, _mid_pixel_rgb(image_item), _expected_rgb("viridis"))

        self.assertEqual(self.stored("live_view"), "viridis")
        self.assertNotIn("display", json.loads(self.path.read_text(encoding="utf-8")))
        self.restart()
        self.assertEqual(self._live_view(self.reload_cfg()).colormap_combo.currentText(),
                         "Viridis")

    def test_no_display_section_and_no_config_are_fine(self):
        self.assertEqual(self._live_view().colormap_combo.currentText(), "Gray")
        self.assertEqual(self._live_view(cfg=SimpleNamespace(config={})).colormap_combo
                         .currentText(), "Gray")
        self.assertIsNone(self.stored("live_view"))


class LiveViewMigrationTests(_StoreTest):
    display = {LIVE_VIEW_COLORMAP_KEY: "magma", ZFE_COLORMAP_KEY: "plasma"}

    def test_old_value_is_read_once_then_the_ui_store_rules(self):
        main = _make_live_view(self.cfg)
        self.addCleanup(_dispose, main)
        self.assertEqual(main.colormap_combo.currentText(), "Magma")
        main.image_view.setImage(_RAMP.T, autoRange=False, autoLevels=False, levels=(0, 1))
        _assert_rgb_close(
            self, _mid_pixel_rgb(main.image_view.getImageItem()), _expected_rgb("magma"))
        self.assertEqual(self.stored("live_view"), "magma")   # migrated

        main.colormap_combo.setCurrentText("Turbo")
        self.restart()
        again = _make_live_view(self.reload_cfg())
        self.addCleanup(_dispose, again)
        # The UI store wins over the (unchanged) setupInfo.json entry.
        self.assertEqual(again.colormap_combo.currentText(), "Turbo")
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8"))["display"], self.display)


class ZeroFieldColormapTests(_StoreTest):
    display = {ZFE_COLORMAP_KEY: "plasma"}

    def _window(self, cfg=None):
        window = ZeroFieldWindow(
            hardware_manager=SimpleNamespace(cfg=self.cfg if cfg is None else cfg),
            hardware={"magnet": None},
            camera=None,
            acquisition_state_getter=lambda: None,
        )
        self.addCleanup(_dispose, window)
        return window

    def test_shared_list(self):
        combo = self._window().widget.colormap_combo
        self.assertEqual([combo.itemText(i) for i in range(combo.count())], COLORMAP_NAMES)

    def test_migrates_old_value_saves_change_in_ui_store_and_recolours(self):
        window = self._window()
        combo = window.widget.colormap_combo
        self.assertEqual(combo.currentText(), "Plasma")          # from setupInfo, once
        self.assertEqual(self.stored("zfe"), "plasma")

        # An image already on screen, no scan running.
        window._current_display_image = _RAMP
        window._render_displayed_image()
        image_item = window.widget.image_view.getImageItem()
        _assert_rgb_close(self, _mid_pixel_rgb(image_item), _expected_rgb("plasma"))

        combo.setCurrentText("Inferno")
        _assert_rgb_close(self, _mid_pixel_rgb(image_item), _expected_rgb("inferno"))
        self.assertEqual(self.stored("zfe"), "inferno")
        self.restart()
        self.assertEqual(self._window(self.reload_cfg()).widget.colormap_combo.currentText(),
                         "Inferno")

    def test_without_display_section(self):
        other = Path(self._tmp.name) / "no_display"
        other.mkdir()
        cfg, path = _make_cfg(other)                  # no "display" section
        before = _sha256(path)
        window = self._window(cfg=cfg)
        self.addCleanup(lambda: self.assertEqual(_sha256(path), before))
        self.assertEqual(window.widget.colormap_combo.currentText(), "Gray")
        window.widget.colormap_combo.setCurrentText("Bone")
        self.assertEqual(self.stored("zfe"), "bone")


class LoadViewColormapTests(_StoreTest):
    display = {ZFE_COLORMAP_KEY: "gray_r", LIVE_VIEW_COLORMAP_KEY: "jet"}

    def test_legacy_value_read_only_and_unknown_values_ignored(self):
        self.assertEqual(legacy_colormap(self.cfg, ZFE_COLORMAP_KEY), "Gray (inverted)")
        self.assertIsNone(legacy_colormap(self.cfg, LIVE_VIEW_COLORMAP_KEY))   # "jet"
        self.assertIsNone(legacy_colormap(None, ZFE_COLORMAP_KEY))
        self.assertIsNone(legacy_colormap(SimpleNamespace(config={}), ZFE_COLORMAP_KEY))
        self.assertEqual(load_view_colormap("live_view", cfg=self.cfg,
                                            legacy_key=LIVE_VIEW_COLORMAP_KEY), "Gray")
        self.assertIsNone(self.stored("live_view"))

    def test_migration_happens_once(self):
        self.assertEqual(load_view_colormap("zfe", cfg=self.cfg, legacy_key=ZFE_COLORMAP_KEY),
                         "Gray (inverted)")
        save_view_colormap("zfe", "Hot")
        # setupInfo still says gray_r; the store now decides.
        self.assertEqual(load_view_colormap("zfe", cfg=self.cfg, legacy_key=ZFE_COLORMAP_KEY),
                         "Hot")

    def test_unknown_stored_value_gives_default(self):
        QSettings(self.ini, QSettings.Format.IniFormat).setValue("display/zfe/colormap", "jet")
        self.restart()
        self.assertEqual(load_view_colormap("zfe", cfg=self.cfg, legacy_key=ZFE_COLORMAP_KEY),
                         "Gray")

    def test_without_persistence_nothing_is_stored_and_old_value_still_used(self):
        cs.disable_state_persistence()
        self.assertEqual(load_view_colormap("zfe", cfg=self.cfg, legacy_key=ZFE_COLORMAP_KEY),
                         "Gray (inverted)")
        save_view_colormap("zfe", "Hot")
        self.assertIsNone(self.stored("zfe"))

    def test_module_has_no_setupinfo_writer(self):
        for name in ("save_colormap", "update_display_text", "_write_atomically"):
            self.assertFalse(hasattr(display_settings, name), name)


if __name__ == "__main__":
    unittest.main()
