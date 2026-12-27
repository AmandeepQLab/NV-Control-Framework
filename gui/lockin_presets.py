"""Lock-in Camera window presets: save / load the window's settings as JSON
(framework/lockin_preset.py holds the file format, GUI-free).

LockInPresets (one per window) owns the "Save settings…", "Load
settings…" and "Recent" buttons at the top of the left column, the field
table that maps each preset key to its control, the validation (the same
limits the controls enforce, plus the checks a start would make: quarter-
period N / t_off, the FM deviation limit at the sweep frequencies, V_fm,
the hardware a setting needs) and _last.json (written when the window
closes, restored when it is built).

Applying sets the controls only, as manual edits would: nothing is sent to
the hardware; the settings take effect at the next configure / start.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QToolButton,
    QWidget,
)

from framework import fm_modulation as fmmod
from framework import lockin_odmr as lo
from framework import lockin_preset as lp
from framework import mw_chop as chop
from gui.widgets.collapsible_section import load_layout_state, save_layout_state
from hardware.lockin_camera import settings as settings_mod
from hardware.lockin_camera.settings import LedSettings, LockInSettings, QuarterPeriodSettings
from hardware.pulse_streamer.loop_sequence import quarter_period_ns, start_trigger_problem

LOGGER = logging.getLogger(__name__)

RECENT_STATE_KEY = "lockin/recent_presets"
# Set by quarter-period triggering (External on FI2, recording trigger FI3).
FORCED_BY_QUARTER = frozenset({"reference.source", "reference.input",
                               "triggering.recording_trigger"})
SAVE_TOOLTIP = (
    "Save every setting of this window (reference, triggering, camera, LED, MW "
    "modulation, sweep, θ and ROI) as a JSON preset, by default in "
    "config/lockin_presets/ as lockin_<mode>_<date_time>.json, with an optional name "
    "and notes. Nothing from setupInfo.json (channel numbers, addresses), no background "
    "and no data. Asks before overwriting a file.")
LOAD_TOOLTIP = (
    "Load settings from a preset (.json), or from a past run: a lock-in ODMR sweep "
    "(.h5 or its .json sidecar) or a saved burst's .json sidecar, to repeat it exactly. "
    "Every value is checked against the limits of its control and the checks a start "
    "makes (quarter-period N / t_off, FM deviation at the sweep frequencies, V_fm, the "
    "hardware a setting needs); one bad value refuses the whole load and nothing is "
    "changed. Keys the file lacks keep their current value. Only the controls change: "
    "nothing is sent to the hardware until the next burst, background, sweep or "
    "reference start. If your own reference runs, it is stopped first (after a "
    "question) and left stopped.")
RECENT_TOOLTIP = "The last 5 preset files saved or loaded here: click one to load it."


class PresetDetailsDialog(QDialog):
    """Asks for a preset's optional name and notes (a modal prompt: closing
    it is its Cancel)."""

    def __init__(self, parent=None, name=""):
        super().__init__(parent)
        self.setWindowTitle("Save lock-in settings")
        form = QFormLayout(self)
        self.name_edit = QLineEdit(name)
        self.name_edit.setToolTip("Optional short name, stored in the preset (\"name\").")
        form.addRow("Name:", self.name_edit)
        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setToolTip("Optional free text, stored in the preset (\"notes\"): "
                                   "what the settings are for, the sample, the date.")
        self.notes_edit.setMinimumHeight(80)
        form.addRow("Notes:", self.notes_edit)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def values(self):
        return self.name_edit.text().strip(), self.notes_edit.toPlainText().strip()


# ---------------------------------------------------------------------------
# fields
# ---------------------------------------------------------------------------


@dataclass
class Field:
    path: str                          # "camera.led.enabled"
    get: Callable[[], object]          # current value, preset form
    set: Callable[[object], None]      # apply a checked value
    check: Callable[[object], object]  # problem text, or None


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _spin_check(spin, integer=False):
    def check(value):
        if not _is_number(value):
            return f"must be a number, not {value!r}"
        if integer and float(value) != int(value):
            return "must be a whole number"
        low, high = spin.minimum(), spin.maximum()
        if not low <= value <= high:
            unit = spin.suffix().strip()
            return f"must be {low:g}-{high:g}{(' ' + unit) if unit else ''}"
        return None
    return check


def _spin_field(path, spin, integer=False):
    if integer:
        return Field(path, lambda: int(spin.value()), lambda v: spin.setValue(int(v)),
                     _spin_check(spin, True))
    return Field(path, lambda: float(spin.value()), lambda v: spin.setValue(float(v)),
                 _spin_check(spin))


def _bool_field(path, check_box):
    def check(value):
        return None if isinstance(value, bool) else f"must be true or false, not {value!r}"
    return Field(path, check_box.isChecked, check_box.setChecked, check)


def _choice_field(path, combo, to_text: dict):
    """A combo box whose preset values map to its item texts (*to_text*)."""
    from_text = {text: value for value, text in to_text.items()}

    def check(value):
        if value not in to_text:
            return f"must be one of {sorted(to_text, key=str)}"
        if combo.findText(to_text[value]) < 0:
            return f"is not offered here (choices: {[combo.itemText(i) for i in range(combo.count())]})"
        return None
    return Field(path, lambda: from_text.get(combo.currentText(), combo.currentText()),
                 lambda v: combo.setCurrentText(to_text[v]), check)


def _text_field(path, combo, values):
    return _choice_field(path, combo, {v: v for v in values})


class LockInPresets:
    """The preset buttons, fields and files of a LockInCameraWindow."""

    def __init__(self, window, directory=None):
        self.window = window
        # _last.json only with a folder given (the app); tests and scripts
        # building a window get no automatic restore / save.
        self.autosave = directory is not None
        self.directory = Path(directory) if directory is not None else lp.default_directory()
        stored = load_layout_state(RECENT_STATE_KEY, [])
        if isinstance(stored, str):
            stored = [stored]
        self.recent = [str(p) for p in (stored or [])][:lp.RECENT_COUNT]
        self._fields = None
        self.row = self._build_row()

    # ---- buttons -----------------------------------------------------------

    def _build_row(self):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        self.save_button = QPushButton("Save settings…")
        self.save_button.setToolTip(SAVE_TOOLTIP)
        self.save_button.clicked.connect(self.save_dialog)
        layout.addWidget(self.save_button)
        self.load_button = QPushButton("Load settings…")
        self.load_button.setToolTip(LOAD_TOOLTIP)
        self.load_button.clicked.connect(self.load_dialog)
        layout.addWidget(self.load_button)
        self.recent_button = QToolButton()
        self.recent_button.setText("Recent")
        self.recent_button.setToolTip(RECENT_TOOLTIP)
        self.recent_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.recent_menu = QMenu(self.recent_button)
        self.recent_menu.setToolTipsVisible(True)
        self.recent_menu.aboutToShow.connect(self._fill_recent_menu)
        self.recent_button.setMenu(self.recent_menu)
        layout.addWidget(self.recent_button)
        layout.addStretch(1)
        return row

    def _fill_recent_menu(self):
        self.recent_menu.clear()
        if not self.recent:
            action = self.recent_menu.addAction("(none yet)")
            action.setEnabled(False)
            return
        for path in self.recent:
            action = self.recent_menu.addAction(Path(path).name)
            action.setToolTip(f"Load {path}")
            action.triggered.connect(lambda _=False, p=path: self.load_from(p))

    def add_recent(self, path):
        path = str(Path(path).resolve())
        self.recent = [path] + [p for p in self.recent if p != path]
        self.recent = self.recent[:lp.RECENT_COUNT]
        save_layout_state(RECENT_STATE_KEY, self.recent)

    def blocked_reason(self):
        """Why settings can't be loaded now, or None."""
        w = self.window
        if w.sweep_running():
            return "the lock-in ODMR sweep is running"
        if w.burst_running():
            return "a burst is running"
        from gui.lockin_camera_window import LOOP_ACTION_TEXT, LOOP_ACTIONS

        if w.loop_owner in LOOP_ACTIONS:
            return f"the reference is running for {LOOP_ACTION_TEXT[w.loop_owner]}"
        return None

    def update_controls(self):
        reason = self.blocked_reason()
        self.load_button.setEnabled(reason is None)
        self.recent_button.setEnabled(reason is None)
        if reason:
            text = f"Not while {reason}."
            self.load_button.setToolTip(f"{text}\n\n{LOAD_TOOLTIP}")
            self.recent_button.setToolTip(f"{text}\n\n{RECENT_TOOLTIP}")
        else:
            self.load_button.setToolTip(LOAD_TOOLTIP)
            self.recent_button.setToolTip(RECENT_TOOLTIP)

    # ---- the field table ------------------------------------------------------

    def fields(self):
        if self._fields is not None:
            return self._fields
        from gui.lockin_camera_window import RECORDING_OFF

        w, s = self.window, self.window.sweep
        recording = {None: RECORDING_OFF}
        recording.update({w.recording_combo.itemText(i): w.recording_combo.itemText(i)
                          for i in range(w.recording_combo.count())
                          if w.recording_combo.itemText(i) != RECORDING_OFF})
        fields = [
            _bool_field("triggering.quarter_period", w.quarter_check),
            _text_field("reference.source", w.reference_combo, settings_mod.REFERENCE_SOURCES),
            _text_field("reference.input", w.input_combo,
                        [w.input_combo.itemText(i) for i in range(w.input_combo.count())]),
            Field("reference.f_ref_hz", lambda: float(w.get_settings().reference_frequency_hz),
                  lambda v: w.frequency_spin.setValue(float(v)), _spin_check(w.frequency_spin)),
            _spin_field("reference.expected_deviation_percent", w.deviation_spin, True),
            _spin_field("reference.time_shift_us", w.time_shift_spin),
            _spin_field("triggering.start_trigger_divider", w.start_divider_spin, True),
            _spin_field("triggering.start_trigger_offset_us", w.start_offset_spin),
            _choice_field("triggering.recording_trigger", w.recording_combo, recording),
            _spin_field("camera.n_periods", w.n_periods_spin, True),
            _spin_field("camera.blank_periods", w.blank_spin, True),
            _spin_field("camera.burst_frames", w.frames_spin, True),
            _spin_field("camera.sensitivity", w.sensitivity_spin),
            _text_field("camera.coupling", w.coupling_combo, settings_mod.COUPLINGS),
            _spin_field("camera.fetch_timeout_s", w.timeout_spin),
            _spin_field("camera.settle_s", w.settle_spin),
            _bool_field("camera.led.enabled", w.led_check),
            _spin_field("camera.led.frequency_hz", w.led_frequency_spin),
            _spin_field("camera.led.amplitude_percent", w.led_amplitude_spin),
            _spin_field("camera.led.offset_percent", w.led_offset_spin),
            _choice_field("mw_modulation.mode", w.mw_mode_combo,
                          {mode: chop.MODE_TEXT[mode] for mode in chop.MODES}),
            _bool_field("mw_modulation.enabled", w.mw_chop_check),
            Field("mw_modulation.phase_deg",
                  lambda: chop.PHASES_DEG[w.mw_phase_combo.currentIndex()],
                  lambda v: w.mw_phase_combo.setCurrentIndex(chop.PHASES_DEG.index(v)),
                  lambda v: None if v in chop.PHASES_DEG and not isinstance(v, bool)
                  else f"must be one of {list(chop.PHASES_DEG)}"),
            _spin_field("mw_modulation.mw_frequency_ghz", w.mw_frequency_spin),
            _spin_field("mw_modulation.mw_power_dbm", w.mw_power_spin),
            _spin_field("mw_modulation.fm_deviation_mhz", w.fm_deviation_spin),
            _spin_field("mw_modulation.fm_amplitude_v", w.fm_amplitude_spin),
            _spin_field("sweep.start_ghz", s.start_spin),
            _spin_field("sweep.stop_ghz", s.stop_spin),
            _spin_field("sweep.points", s.points_spin, True),
            _bool_field("sweep.dense", s.dense_check),
            _spin_field("sweep.dense_centre_ghz", s.dense_centre_spin),
            _spin_field("sweep.dense_width_mhz", s.dense_width_spin),
            _spin_field("sweep.dense_points", s.dense_points_spin, True),
            _spin_field("sweep.sweeps", s.sweeps_spin, True),
            _spin_field("sweep.settle_ms", s.settle_spin, True),
            _spin_field("sweep.background_every", s.background_every_spin, True),
            _bool_field("sweep.save_data", s.save_check),
            Field("analysis.theta_mode",
                  lambda: lo.THETA_AUTO if s.theta_combo.currentIndex() == 0 else lo.THETA_MANUAL,
                  lambda v: s.theta_combo.setCurrentIndex(0 if v == lo.THETA_AUTO else 1),
                  lambda v: None if v in (lo.THETA_AUTO, lo.THETA_MANUAL)
                  else f"must be {lo.THETA_AUTO!r} or {lo.THETA_MANUAL!r}"),
            _spin_field("analysis.theta_deg", s.theta_spin),
            Field("analysis.roi_px", lambda: [int(v) for v in s._roi],
                  lambda v: s._apply_roi(tuple(int(x) for x in v)), self._roi_problem),
            _bool_field("analysis.roi_enabled", s.roi_check),
        ]
        self._fields = {f.path: f for f in fields}
        return self._fields

    def _roi_problem(self, value):
        from gui.lockin_odmr_sweep import normalise_roi

        if (not isinstance(value, (list, tuple)) or len(value) != 4
                or not all(_is_number(v) and float(v) == int(v) for v in value)):
            return "must be [x0, y0, x1, y1], whole image pixels"
        height, width = self.window.sweep._image_shape()
        rect = tuple(int(v) for v in value)
        if normalise_roi(rect, (height, width)) != rect:
            return (f"is outside the {width} × {height} image (x0 0..{width - 1}, "
                    f"x1 x0+1..{width}, y0 0..{height - 1}, y1 y0+1..{height})")
        return None

    # ---- collect / check / apply ---------------------------------------------

    def collect(self):
        """The window's settings as preset groups."""
        groups = {}
        for path, field in self.fields().items():
            node = groups
            *parents, key = path.split(".")
            for parent in parents:
                node = node.setdefault(parent, {})
            node[key] = field.get()
        return {g: groups[g] for g in lp.GROUPS if g in groups}

    def problem(self, flat):
        """Why the flattened values *flat* (merged over the current ones)
        can't be applied, or None. Checks every value, then the
        combinations a start would check."""
        fields = self.fields()
        for path, value in flat.items():
            field = fields.get(path)
            if field is None:
                continue
            why = field.check(value)
            if why:
                return f"{path} = {value!r}: {why}."
        values = lp.flatten(self.collect())
        values.update({k: v for k, v in flat.items() if k in fields})
        return self._combination_problem(values)

    def _combination_problem(self, v):
        w = self.window
        quarter = v["triggering.quarter_period"]
        if quarter:
            reason = w.quarter_period_unavailable()
            if reason:
                return f"triggering.quarter_period = true: Quarter-period triggering: {reason}"
            try:
                period = quarter_period_ns(v["reference.f_ref_hz"])
            except ValueError as error:
                return f"reference.f_ref_hz = {v['reference.f_ref_hz']!r}: {error}"
            trigger = start_trigger_problem(period, v["triggering.start_trigger_divider"],
                                            int(round(v["triggering.start_trigger_offset_us"]
                                                      * 1000)))
            if trigger:
                return (f"triggering.start_trigger_divider / start_trigger_offset_us = "
                        f"{v['triggering.start_trigger_divider']} / "
                        f"{v['triggering.start_trigger_offset_us']!r}: Quarter-period "
                        f"triggering: {trigger}")
        try:
            settings_mod.validate(self._candidate_settings(v))
        except ValueError as error:
            return f"Camera settings: {error}"
        sweep = self._candidate_sweep(v)
        problem = lo.settings_problem(sweep)
        if problem:
            return f"sweep: {problem}"
        mode = v["mw_modulation.mode"]
        if mode == chop.MODE_FM:
            reason = w.fm_unavailable()
            if reason:
                return f"mw_modulation.mode = 'fm': MW FM: {reason}"
            carriers = [v["mw_modulation.mw_frequency_ghz"] * 1e9] + list(lo.frequency_list(sweep))
            problem = fmmod.fm_problem(v["mw_modulation.fm_deviation_mhz"] * 1e6,
                                       v["mw_modulation.fm_amplitude_v"], carriers)
            if problem:
                return (f"mw_modulation.fm_deviation_mhz / fm_amplitude_v = "
                        f"{v['mw_modulation.fm_deviation_mhz']!r} / "
                        f"{v['mw_modulation.fm_amplitude_v']!r}: MW FM: {problem}")
        elif v["mw_modulation.enabled"]:
            reason = w._mw_chop_unavailable()
            if reason:
                return f"mw_modulation.enabled = true: MW chop: {reason}"
        return None

    @staticmethod
    def _candidate_settings(v):
        settings = LockInSettings(
            reference_source=v["reference.source"],
            reference_frequency_hz=float(v["reference.f_ref_hz"]),
            n_periods=int(v["camera.n_periods"]),
            blank_periods=int(v["camera.blank_periods"]),
            burst_frames=int(v["camera.burst_frames"]),
            sensitivity=float(v["camera.sensitivity"]),
            coupling=v["camera.coupling"],
            expected_deviation_percent=int(v["reference.expected_deviation_percent"]),
            reference_input=v["reference.input"],
            recording_trigger=v["triggering.recording_trigger"],
            fetch_timeout_s=float(v["camera.fetch_timeout_s"]),
            settle_s=float(v["camera.settle_s"]),
            led=LedSettings(enabled=v["camera.led.enabled"],
                            frequency_hz=float(v["camera.led.frequency_hz"]),
                            amplitude_percent=float(v["camera.led.amplitude_percent"]),
                            offset_percent=float(v["camera.led.offset_percent"])),
            time_shift_us=float(v["reference.time_shift_us"]))
        if v["triggering.quarter_period"]:
            # As get_settings(): the mode forces External on FI2 and FI3.
            return settings.with_quarter_period(
                True, divider=int(v["triggering.start_trigger_divider"]),
                offset_ns=int(round(v["triggering.start_trigger_offset_us"] * 1000)))
        return replace(settings, quarter_period=QuarterPeriodSettings(
            enabled=False, divider=int(v["triggering.start_trigger_divider"]),
            offset_ns=int(round(v["triggering.start_trigger_offset_us"] * 1000))))

    @staticmethod
    def _candidate_sweep(v):
        return lo.SweepSettings(
            start_hz=v["sweep.start_ghz"] * 1e9, stop_hz=v["sweep.stop_ghz"] * 1e9,
            points=int(v["sweep.points"]), dense=v["sweep.dense"],
            dense_centre_hz=v["sweep.dense_centre_ghz"] * 1e9,
            dense_width_hz=v["sweep.dense_width_mhz"] * 1e6,
            dense_points=int(v["sweep.dense_points"]), sweeps=int(v["sweep.sweeps"]),
            settle_ms=float(v["sweep.settle_ms"]),
            background_every=int(v["sweep.background_every"]),
            theta_mode=v["analysis.theta_mode"], theta_deg=float(v["analysis.theta_deg"]))

    def apply(self, flat):
        """Set the controls to the (checked) values; nothing is sent to the
        hardware. Order: quarter-period first (it forces the reference,
        input and recording trigger), the MW frequency before the sweep's
        dense centre, the ROI rectangle before its checkbox."""
        fields = self.fields()
        quarter = flat.get("triggering.quarter_period", self.window.quarter_check.isChecked())
        for path, field in fields.items():
            if path not in flat:
                continue
            if quarter and path in FORCED_BY_QUARTER:
                continue                 # set by quarter-period triggering
            field.set(flat[path])

    # ---- load --------------------------------------------------------------

    def _split(self, groups):
        """(flat values of known keys, missing keys, unknown keys)."""
        flat = lp.flatten({g: groups[g] for g in groups if g not in lp.HEADER_KEYS})
        known = self.fields()
        unknown = [k for k in flat if k not in known]
        missing = [k for k in known if k not in flat]
        return {k: v for k, v in flat.items() if k in known}, missing, unknown

    def load_from(self, path, interactive=True, restoring=False):
        """Load settings from *path* (preset, sweep .h5/.json, burst .json).
        Returns True if applied. Refusals are shown (interactive) and logged;
        nothing is changed then."""
        w = self.window
        path = Path(path)

        def refuse(text):
            LOGGER.warning("Lock-in settings not loaded from %s: %s", path, text)
            if interactive:
                QMessageBox.critical(w, "Settings not loaded", f"{path.name}:\n\n{text}")
            w.status_label.setText(f"Settings not loaded: {text}")
            return False

        blocked = self.blocked_reason()
        if blocked:
            return refuse(f"Not while {blocked}.")
        try:
            data, source = lp.read_settings_file(path)
        except lp.PresetError as error:
            return refuse(str(error))
        if source == lp.SOURCE_PRESET:
            header = lp.check_header(data)
            if header:
                return refuse(header)
        groups = {k: v for k, v in data.items() if k not in lp.HEADER_KEYS}
        bad_groups = [g for g in lp.GROUPS if g in groups and not isinstance(groups[g], dict)]
        if bad_groups:
            return refuse(f"{bad_groups[0]} must be a JSON object.")
        flat, missing, unknown = self._split(groups)
        problem = self.problem(flat)
        if problem:
            return refuse(problem)
        if w.loop_running():
            # Only the user's own reference can run here (an action's blocks).
            if interactive:
                answer = QMessageBox.question(
                    w, "Stop the reference?",
                    "Your reference is running. Loading settings stops it (MW modulation "
                    "and RF off) and leaves it stopped; start it again afterwards. Stop it "
                    "and load?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel)
                if answer != QMessageBox.StandardButton.Yes:
                    LOGGER.info("Loading lock-in settings from %s cancelled (reference "
                                "running)", path)
                    return False
            w.stop_reference()
            LOGGER.info("Lock-in reference stopped to load settings; left stopped")
        before = self.collect()
        self.apply(flat)
        after = self.collect()
        what = "restored" if restoring else "loaded"
        LOGGER.info("Lock-in settings %s from %s (%s)", what, path, source)
        if source == lp.SOURCE_PRESET and (data.get("name") or data.get("notes")):
            LOGGER.info("Preset %r: %s", data.get("name", ""), data.get("notes", ""))
        LOGGER.info("Lock-in settings changed: %s", lp.changes_text(lp.changes(before, after)))
        if missing:
            LOGGER.info("Not in %s, kept as they were: %s", path.name, ", ".join(missing))
        if unknown:
            LOGGER.warning("Unknown keys in %s, ignored: %s", path.name, ", ".join(unknown))
        after_flat = lp.flatten(after)
        skip = FORCED_BY_QUARTER if after_flat.get("triggering.quarter_period") else ()

        def differs(old, new):
            if _is_number(old) and _is_number(new):
                return abs(old - new) > 1e-6       # f_ref: the exact looped value
            return old != new
        rounded = [(k, v, after_flat.get(k)) for k, v in flat.items()
                   if k not in skip and differs(v, after_flat.get(k))]
        if rounded:
            LOGGER.warning("Rounded to the controls' precision: %s", lp.changes_text(rounded))
        stale = w.background_problem() if w.background is not None else None
        if w.background is not None:
            LOGGER.info("Background after loading settings: %s",
                        stale or "still valid for these settings")
        w._update_controls()
        w.status_label.setText(f"Settings {what} from {path.name}"
                               + (f" ({source})" if source != lp.SOURCE_PRESET else "")
                               + (f"; {stale}" if stale else "") + ".")
        if not restoring:
            self.add_recent(path)
        return True

    def load_dialog(self):
        directory = self.directory
        directory.mkdir(parents=True, exist_ok=True)
        path, _ = QFileDialog.getOpenFileName(
            self.window, "Load lock-in settings", str(directory),
            "Lock-in settings (*.json *.h5);;Presets (*.json);;Lock-in ODMR sweeps (*.h5);;"
            "All files (*)")
        if path:
            return self.load_from(path)
        return False

    # ---- save --------------------------------------------------------------

    def mode_name(self):
        w = self.window
        if not w.mw_chop_check.isChecked():
            return "off"
        return w.mw_mode()

    def save_to(self, path, name="", notes=""):
        """Write the window's settings to *path* (the save code path)."""
        preset = lp.make_preset(self.collect(), name=name, notes=notes,
                                commit=lp.git_short_hash())
        lp.write_preset(path, preset)
        LOGGER.info("Lock-in settings saved to %s", path)
        return preset

    def save_dialog(self):
        w = self.window
        directory = self.directory
        directory.mkdir(parents=True, exist_ok=True)
        default = directory / lp.default_file_name(self.mode_name())
        path, _ = QFileDialog.getSaveFileName(
            w, "Save lock-in settings", str(default), "Presets (*.json)",
            options=QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return None
        path = Path(path)
        if path.suffix.lower() != ".json":
            path = path.with_suffix(".json")
        if path.exists():
            answer = QMessageBox.question(
                w, "Overwrite preset?", f"{path.name} exists. Overwrite it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Yes:
                return None
        dialog = PresetDetailsDialog(w, name=path.stem)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        name, notes = dialog.values()
        try:
            self.save_to(path, name, notes)
        except OSError as error:
            LOGGER.error("Saving lock-in settings to %s failed: %r", path, error)
            QMessageBox.critical(w, "Settings not saved", f"{path}:\n\n{error}")
            return None
        self.add_recent(path)
        w.status_label.setText(f"Settings saved to {path}.")
        return path

    # ---- _last.json ----------------------------------------------------------

    @property
    def last_path(self):
        return self.directory / lp.LAST_FILE_NAME

    def save_last(self):
        if not self.autosave:
            return
        try:
            self.save_to(self.last_path, name="last session",
                         notes="Written when the Lock-in Camera window closed.")
        except Exception as error:
            LOGGER.error("Writing %s failed: %r", self.last_path, error)

    def restore_last(self):
        """Restore _last.json (window construction); the defaults stay if it
        is missing or invalid."""
        if not self.autosave:
            return False
        path = self.last_path
        if not path.exists():
            LOGGER.info("No %s: Lock-in Camera window starts with the defaults", path)
            return False
        if self.load_from(path, interactive=False, restoring=True):
            return True
        LOGGER.warning("%s could not be used: Lock-in Camera window starts with the "
                       "defaults", path)
        return False
