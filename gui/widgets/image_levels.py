"""ImageLevelsSection: the "Levels" control of an image view (display only).

    > Levels      Levels: 312 – 829 (auto 0.5–99.5 %)        (folded)

    Mode:          [Auto] [Manual] [Hold]
    Percentiles:   [0.5 – 99.5 % v]
    Low / high:    [0.5 %] [99.5 %]
                   [ ] Symmetric around 0
    Manual min:    [min]
    Manual max:    [max]
    [From current]
    Levels: 312 – 829 (auto 0.5–99.5 %)

- Auto (default): every new image gets robust percentiles of its finite
  pixels (framework/display_levels.py; NaN/inf ignored, large frames
  subsampled).
- Manual: the typed min/max, fixed while new images arrive. Typing in
  them switches to Manual. "From current" copies the current auto range
  into them and switches to Manual.
- Hold: freezes the range in use (one click).
- Symmetric around 0 (Auto only): +-max(|low|, |high|).
- Dragging the histogram's level handles (pyqtgraph's HistogramLUT) switches
  to Manual with the dragged values; the section notices a drag by the
  histogram reporting levels other than the ones it applied.

The host calls levels_for(image) for every new image and passes the result
to setImage(..., autoLevels=False, levels=...). A change of mode or limits
without a new image is applied through the *apply_levels(low, high)*
callable. Nothing here touches the image data.

Mode, percentiles, symmetric, manual range and a held range are
remembered per view (*view_key*) in the app's UI-state store
(collapsible_section.load_display_state()), like the open/closed state;
tests and scripts without persistence get the defaults.
"""

from __future__ import annotations

import logging
import math

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QToolButton, QWidget,
)

from framework import display_levels as dl
from gui import style
from gui.widgets.collapsible_section import (
    CollapsibleSection, load_display_state, save_display_state,
)

LOGGER = logging.getLogger(__name__)

CUSTOM_PRESET = "Custom"
LABEL_REFRESH_MS = 250       # the range text is redrawn at most 4 times a second
SPIN_LIMIT = 1.0e12
BODY_MAX_WIDTH_PX = 480

MODE_TOOLTIPS = {
    dl.AUTO: ("Auto: each new image sets the colour range to the chosen "
              "percentiles of its pixels (NaN/inf ignored), so the scale "
              "follows a changed signal level without clipping. Default."),
    dl.MANUAL: ("Manual: the colour range is the min/max typed below and "
                "stays fixed while new images arrive. Use it to compare "
                "images on one scale."),
    dl.HOLD: ("Hold: freeze the colour range in use now (one click); new "
              "images keep it. Useful for comparing frames."),
}


def _float(value, default):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    return bool(value)


class ImageLevelsSection(CollapsibleSection):
    """Levels control of one image view; folded by default, the header
    summary shows the active range."""

    # (low, high) whenever the applied range changes
    levels_changed = pyqtSignal(object)

    def __init__(self, view_key, apply_levels, *, histogram=None, decimals=3,
                 unit="", title="Levels", remember_expanded=True, parent=None):
        """*remember_expanded*=False: always folded at construction (the
        open/closed state is not stored; the levels preferences still are)."""
        super().__init__(
            title, settings_key=f"{view_key}/levels" if remember_expanded else None,
            parent=parent,
            tooltip=("Show or hide the colour-range (levels) controls of this "
                     "image. Display only: the data are never changed."))
        self._view_key = view_key
        self._apply_levels_to_view = apply_levels
        self._image = None
        self._auto_levels = None
        self._applied = None
        self._held = None
        self._label_dirty = False
        self._controls_enabled = True
        suffix = f" {unit}" if unit else ""

        form = self.body_layout()

        # ---- mode: three exclusive buttons, one click each ----------------
        self.mode_buttons = {}
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        for mode, text in ((dl.AUTO, "Auto"), (dl.MANUAL, "Manual"), (dl.HOLD, "Hold")):
            # Tool buttons: as wide as their text (a push button is at least
            # 81 px in the Windows style), stretched to fill the row.
            button = QToolButton()
            button.setText(text)
            button.setCheckable(True)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.setToolTip(MODE_TOOLTIPS[mode])
            self.mode_group.addButton(button)
            self.mode_buttons[mode] = button
            mode_row.addWidget(button, 1)
        self.auto_button = self.mode_buttons[dl.AUTO]
        self.manual_button = self.mode_buttons[dl.MANUAL]
        self.hold_button = self.mode_buttons[dl.HOLD]
        mode_label = QLabel("Mode:")
        mode_label.setToolTip("How the colour range of the image is chosen.")
        form.addRow(mode_label, mode_row)

        # ---- percentiles ---------------------------------------------------
        self.preset_combo = QComboBox()
        for text, _, _ in dl.PERCENTILE_PRESETS:
            self.preset_combo.addItem(text)
        self.preset_combo.addItem(CUSTOM_PRESET)
        self.preset_combo.setToolTip(
            "Percentile presets for Auto: the colour range runs from the low "
            "to the high percentile of the image's pixels. Min / max uses the "
            "extremes (one hot pixel then sets the top); 0.5 – 99.5 % is the "
            "default. Custom: the values typed next to it.")
        self.low_spin = style.double_spin(
            0.0, 100.0, 2, dl.DEFAULT_PERCENTILES[0], suffix="%",
            tooltip="Low percentile for Auto (%): pixels below it show the "
                    "bottom colour. Must be below the high percentile.")
        self.high_spin = style.double_spin(
            0.0, 100.0, 2, dl.DEFAULT_PERCENTILES[1], suffix="%",
            tooltip="High percentile for Auto (%): pixels above it show the "
                    "top colour. Must be above the low percentile.")
        percentile_label = QLabel("Percentiles:")
        percentile_label.setToolTip(self.preset_combo.toolTip())
        form.addRow(percentile_label, self.preset_combo)
        percentile_row = QHBoxLayout()
        percentile_row.setContentsMargins(0, 0, 0, 0)
        percentile_row.addWidget(self.low_spin, 1)
        percentile_row.addWidget(self.high_spin, 1)
        low_high_label = QLabel("Low / high:")
        low_high_label.setToolTip("Low and high percentile for Auto (%).")
        form.addRow(low_high_label, percentile_row)

        self.symmetric_check = QCheckBox("Symmetric around 0")
        self.symmetric_check.setToolTip(
            "Auto only: make the range -m … +m with m = max(|low|, |high|) of "
            "the percentiles, so 0 sits in the middle of the colour map. For "
            "signed data (lock-in I/Q, phase, differences, ratio - 1), best "
            "with a diverging colour map (Cool-warm, RdBu, Seismic).")
        form.addRow(self.symmetric_check)

        # ---- manual range --------------------------------------------------
        self.min_spin = style.double_spin(
            -SPIN_LIMIT, SPIN_LIMIT, decimals, 0.0, suffix=suffix,
            tooltip="Manual: bottom of the colour range (the image's own "
                    "unit). Typing here switches to Manual.")
        self.max_spin = style.double_spin(
            -SPIN_LIMIT, SPIN_LIMIT, decimals, 1.0, suffix=suffix,
            tooltip="Manual: top of the colour range (the image's own unit). "
                    "Must be above the minimum. Typing here switches to Manual.")
        self.from_current_button = QPushButton("From current")
        self.from_current_button.setToolTip(
            "Copy the current Auto range (the chosen percentiles of the image "
            "on screen) into the manual min/max and switch to Manual, so the "
            "range stays put from now on.")
        min_label = QLabel("Manual min:")
        min_label.setToolTip(self.min_spin.toolTip())
        form.addRow(min_label, self.min_spin)
        max_label = QLabel("Manual max:")
        max_label.setToolTip(self.max_spin.toolTip())
        form.addRow(max_label, self.max_spin)
        form.addRow(self.from_current_button)

        self.range_label = QLabel(self.text())
        self.range_label.setToolTip(
            "The colour range in use and how it was chosen. Display only.")
        style.muted(self.range_label)
        form.addRow(self.range_label)

        # Compact in a wide card (the live view): fields don't stretch
        # across the whole image width.
        self.body.setMaximumWidth(BODY_MAX_WIDTH_PX)

        self._load_state()
        self.set_summary_provider(self.text)

        self.mode_group.buttonClicked.connect(self._on_mode_clicked)
        self.preset_combo.currentTextChanged.connect(self._on_preset)
        self.low_spin.valueChanged.connect(self._on_percentiles)
        self.high_spin.valueChanged.connect(self._on_percentiles)
        self.symmetric_check.toggled.connect(self._on_symmetric)
        self.min_spin.valueChanged.connect(self._on_manual_edited)
        self.max_spin.valueChanged.connect(self._on_manual_edited)
        self.from_current_button.clicked.connect(self.copy_from_current)

        self._label_timer = QTimer(self)
        self._label_timer.setInterval(LABEL_REFRESH_MS)
        self._label_timer.timeout.connect(self._refresh_label)
        self._label_timer.start()

        if histogram is not None:
            self.watch_histogram(histogram)

    # ---- public API ------------------------------------------------------

    def mode(self):
        for mode, button in self.mode_buttons.items():
            if button.isChecked():
                return mode
        return dl.AUTO

    def set_mode(self, mode):
        """Switch mode as a click on its button would."""
        if mode not in dl.MODES:
            raise ValueError(f"unknown levels mode {mode!r}")
        self.mode_buttons[mode].setChecked(True)
        self._mode_changed(mode)

    def percentiles(self):
        return self.low_spin.value(), self.high_spin.value()

    def symmetric(self):
        return self.symmetric_check.isChecked()

    def manual_levels(self):
        return self.min_spin.value(), self.max_spin.value()

    def applied_levels(self):
        """The range last handed to the view (None before the first image)."""
        return self._applied

    def auto_levels(self):
        """The Auto range of the image on screen (whatever the mode)."""
        return self._auto_levels

    def text(self):
        low, high = self.percentiles()
        return dl.levels_text(self.mode(), self._applied, low, high, self.symmetric())

    def levels_for(self, image):
        """Remember *image* (the one about to be shown) and return the range
        to show it with, or None (keep the view's levels: no finite pixel
        and nothing applied yet). Called by the host for every new image."""
        self._image = image
        self._auto_levels = self._compute_auto(image)
        levels = self._target_levels()
        if levels is not None:
            self._set_applied(levels)
        return levels

    def apply_current(self):
        """Recompute for the image on screen and apply it to the view."""
        if self._image is not None:
            self._auto_levels = self._compute_auto(self._image)
        levels = self._target_levels()
        if levels is None:
            return
        self._set_applied(levels)
        self._apply_to_view(levels)

    def copy_from_current(self):
        """"From current": the Auto range into the manual fields, then Manual."""
        source = self._auto_levels
        if source is None and self._image is not None:
            source = self._compute_auto(self._image)
        if source is None:
            source = self._applied
        if source is None:
            return
        self._set_manual_fields(source)
        self.set_mode(dl.MANUAL)

    def set_fixed_levels(self, levels):
        """Show *levels* regardless of the mode (e.g. a categorical map,
        with the controls disabled); levels_for() takes over again later."""
        self._set_applied(tuple(levels))

    def set_controls_enabled(self, enabled):
        self._controls_enabled = bool(enabled)
        self.body.setEnabled(self._controls_enabled)

    def clear(self):
        """Forget the image on screen (e.g. when a view is cleared)."""
        self._image = None
        self._auto_levels = None

    def watch_histogram(self, histogram):
        """Switch to Manual when the user drags *histogram*'s level handles
        (a pyqtgraph HistogramLUTItem)."""
        histogram.sigLevelChangeFinished.connect(
            lambda item: self._on_histogram_levels(item.getLevels()))

    # ---- internals -------------------------------------------------------

    def _compute_auto(self, image):
        low, high = self.percentiles()
        if not low < high:
            return None
        try:
            return dl.percentile_levels(image, low, high, self.symmetric())
        except (TypeError, ValueError):
            LOGGER.debug("No auto levels for this image", exc_info=True)
            return None

    def _target_levels(self):
        mode = self.mode()
        if mode == dl.MANUAL:
            low, high = self.manual_levels()
            return (low, high) if low < high else self._applied
        if mode == dl.HOLD:
            if self._held is None:
                self._held = self._applied or self._auto_levels
            return self._held
        return self._auto_levels or self._applied

    def _set_applied(self, levels):
        levels = (float(levels[0]), float(levels[1]))
        if levels != self._applied:
            self._applied = levels
            self._label_dirty = True
            self.levels_changed.emit(levels)

    def _apply_to_view(self, levels):
        self._applying = True
        try:
            self._apply_levels_to_view(*levels)
        finally:
            self._applying = False

    def _refresh_label(self):
        if not self._label_dirty:
            return
        self._label_dirty = False
        text = self.text()
        if self.range_label.text() != text:
            self.range_label.setText(text)
            self.refresh_summary()

    def _refresh_now(self):
        self._label_dirty = True
        self._refresh_label()

    def _on_mode_clicked(self, button):
        for mode, candidate in self.mode_buttons.items():
            if candidate is button:
                self._mode_changed(mode)
                return

    def _mode_changed(self, mode):
        if mode == dl.HOLD:
            self._held = self._applied or self._auto_levels
        self._save_state()
        self.apply_current()
        self._refresh_now()

    def _on_preset(self, text):
        for name, low, high in dl.PERCENTILE_PRESETS:
            if name == text:
                with _Blocked(self.low_spin, self.high_spin):
                    self.low_spin.setValue(low)
                    self.high_spin.setValue(high)
                self._percentiles_changed()
                return

    def _on_percentiles(self, *_):
        self._sync_preset()
        self._percentiles_changed()

    def _percentiles_changed(self):
        self._save_state()
        if self.mode() == dl.AUTO:
            self.apply_current()
        else:
            if self._image is not None:
                self._auto_levels = self._compute_auto(self._image)
        self._refresh_now()

    def _on_symmetric(self, _checked):
        self._percentiles_changed()

    def _on_manual_edited(self, *_):
        if self.mode() != dl.MANUAL:
            self.mode_buttons[dl.MANUAL].setChecked(True)
        self._save_state()
        self.apply_current()
        self._refresh_now()

    def _on_histogram_levels(self, levels):
        if getattr(self, "_applying", False) or not self._controls_enabled:
            return
        low, high = float(levels[0]), float(levels[1])
        if self._applied is not None and all(
                math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)
                for a, b in zip((low, high), self._applied)):
            return   # the view reporting the range we applied
        if not low < high:
            return
        self._set_manual_fields((low, high))
        self.mode_buttons[dl.MANUAL].setChecked(True)
        self._set_applied((low, high))
        self._save_state()
        self._refresh_now()

    def _set_manual_fields(self, levels):
        with _Blocked(self.min_spin, self.max_spin):
            self.min_spin.setValue(float(levels[0]))
            self.max_spin.setValue(float(levels[1]))

    def _sync_preset(self):
        name = dl.preset_name(*self.percentiles()) or CUSTOM_PRESET
        with _Blocked(self.preset_combo):
            self.preset_combo.setCurrentText(name)

    # ---- remembered per view ----------------------------------------------

    def _key(self, name):
        return f"{self._view_key}/levels/{name}"

    def _load_state(self):
        mode = load_display_state(self._key("mode"), dl.AUTO)
        if mode not in dl.MODES:
            mode = dl.AUTO
        low = _float(load_display_state(self._key("low_percentile")), dl.DEFAULT_PERCENTILES[0])
        high = _float(load_display_state(self._key("high_percentile")), dl.DEFAULT_PERCENTILES[1])
        if not 0.0 <= low < high <= 100.0:
            low, high = dl.DEFAULT_PERCENTILES
        self.low_spin.setValue(low)
        self.high_spin.setValue(high)
        self._sync_preset()
        self.symmetric_check.setChecked(_bool(load_display_state(self._key("symmetric"))))
        manual_min = _float(load_display_state(self._key("manual_min")), 0.0)
        manual_max = _float(load_display_state(self._key("manual_max")), 1.0)
        self._set_manual_fields((manual_min, manual_max))
        held_min = _float(load_display_state(self._key("held_min")), None)
        held_max = _float(load_display_state(self._key("held_max")), None)
        if mode == dl.HOLD and held_min is not None and held_max is not None \
                and held_min < held_max:
            self._held = (held_min, held_max)
            self._applied = self._held
        elif mode == dl.HOLD:
            mode = dl.AUTO
        self.mode_buttons[mode].setChecked(True)
        self.range_label.setText(self.text())

    def _save_state(self):
        low, high = self.percentiles()
        manual_min, manual_max = self.manual_levels()
        save_display_state(self._key("mode"), self.mode())
        save_display_state(self._key("low_percentile"), low)
        save_display_state(self._key("high_percentile"), high)
        save_display_state(self._key("symmetric"), self.symmetric())
        save_display_state(self._key("manual_min"), manual_min)
        save_display_state(self._key("manual_max"), manual_max)
        if self._held is not None:
            save_display_state(self._key("held_min"), self._held[0])
            save_display_state(self._key("held_max"), self._held[1])


class _Blocked:
    """Block the signals of some widgets for a with-block."""

    def __init__(self, *widgets: QWidget):
        self._widgets = widgets

    def __enter__(self):
        self._previous = [w.blockSignals(True) for w in self._widgets]
        return self

    def __exit__(self, *exc):
        for widget, previous in zip(self._widgets, self._previous):
            widget.blockSignals(previous)
        return False
