"""Lock-in ODMR sweep in the Lock-in Camera window.

The "Lock-in ODMR sweep" section (left column, below the Lock-in card with
the MW chop), the spectrum plot, ROI / phase / fit controls, and the worker
that runs the sweep. Maths and files: framework/lockin_odmr.py.

Run: the MW chop is started if it isn't running ("Run reference" with MW
chop), the camera is configured once, then for every frequency: SG386
frequency set (RF stays on), settle, one burst, subtract the latest
background. The Pulse Streamer loop is left alone between points; only the
background bursts hold the MW switch off (MwChop.gate_off()/gate_on()),
before the first point and every N points. Stop ends after the current
burst. Afterwards the MW chop frequency is restored, or, if the sweep
started the reference, the reference is stopped and RF switched off.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime

import numpy as np
import pyqtgraph as pg  # type: ignore
from PyQt6.QtCore import QObject, QRectF, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QMessageBox, QProgressBar,
    QPushButton, QVBoxLayout, QWidget,
)

from framework import lockin_background as bgmod
from framework import lockin_odmr as lo
from framework import lockin_reference as refmod
from framework import fm_modulation as fmmod
from framework import mw_chop as chop
from gui import style
from gui.widgets import run_button
from gui.widgets.collapsible_section import (
    CollapsibleSection, load_display_state, save_display_state,
)

LOGGER = logging.getLogger(__name__)

# Image selector entry for S at the point selected on the spectrum.
SWEEP_IMAGE_KIND = "Sweep: S at selected point"
THETA_TEXTS = ("Auto", "Manual")
# The ROI rectangle in the UI-state store (display/<key>/...; never setupInfo.json).
ROI_STATE_KEY = "lockin/roi"
SENSOR_SHAPE = (542, 512)       # heliCam C4 S41U: rows, columns
# The ROI rectangle on the image: bright, 2 px, large handles, above the image.
ROI_PEN = pg.mkPen((255, 0, 255), width=2)
ROI_HOVER_PEN = pg.mkPen((255, 255, 0), width=2)
ROI_HANDLE_SIZE = 12
ROI_Z_VALUE = 100
ROI_FIELDS = ("x0", "y0", "x1", "y1")
ROI_FIELD_WIDTH = 70           # px: room for four digits and the arrows


def default_roi(shape):
    """The default ROI (x0, y0, x1, y1): the central half of an image of
    *shape* (rows, cols)."""
    height, width = shape
    return normalise_roi((width // 4, height // 4, width - width // 4,
                          height - height // 4), shape)


def normalise_roi(rect, shape):
    """*rect* (x0, y0, x1, y1) as whole pixels inside an image of *shape*
    (rows, cols), at least one pixel wide and high: x0 in 0..W-1, x1 in
    x0+1..W (y likewise)."""
    height, width = (max(1, int(v)) for v in shape)
    x0, y0, x1, y1 = (int(round(float(v))) for v in rect)
    x0 = min(max(x0, 0), width - 1)
    y0 = min(max(y0, 0), height - 1)
    x1 = min(max(x1, x0 + 1), width)
    y1 = min(max(y1, y0 + 1), height)
    return (x0, y0, x1, y1)


def _stored_roi(value):
    """A stored ROI (list of four numbers or strings) or None."""
    try:
        values = [int(round(float(v))) for v in value]
    except (TypeError, ValueError):
        return None
    return tuple(values) if len(values) == 4 else None


def _to_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    return bool(value)


def _tipped(text, field):
    label = QLabel(text)
    label.setToolTip(field.toolTip())
    return label


def background_gate_text(background):
    """How the modulation was held off for an in-sweep background."""
    if getattr(background, "method", None) in (bgmod.METHOD_FM_OFF, bgmod.METHOD_FM_BOTH):
        return "FM: A0 0 V, MW on"
    return "MW switch held off"


class SweepWorker(QObject):
    """The sweep, off the GUI thread. Emits each background and point; the
    window stores them (lockin_odmr.SweepData) on the GUI thread."""

    background_done = pyqtSignal(object)    # LockInBackground
    point_done = pyqtSignal(object)         # dict
    sweep_done = pyqtSignal(int)
    finished = pyqtSignal(object)           # summary dict

    def __init__(self, camera, microwave, mw_chop, settings, sweep, frequencies,
                 sleep=time.sleep, clock=time.perf_counter, loop_settle_s=0.0,
                 loop_sleep=time.sleep):
        super().__init__()
        # Wait before configuring: the reference loop was just started for
        # the sweep (separate from *sleep*, the per-point settle).
        self.loop_settle_s = loop_settle_s
        self._loop_sleep = loop_sleep
        self.camera = camera
        self.microwave = microwave
        self.mw_chop = mw_chop
        self.settings = settings
        self.sweep = sweep
        self.frequencies = np.asarray(frequencies, dtype=np.float64)
        self._sleep = sleep
        self._clock = clock
        self._stop = False

    def request_stop(self):
        self._stop = True

    def _settle(self):
        if self.sweep.settle_ms > 0:
            self._sleep(self.sweep.settle_ms / 1000.0)

    def _after_loop_change(self, what):
        """Wait after a gate change re-streamed the loop, as after a loop
        start (refmod.loop_settle_s(): at least 50 ms and 4 passes), and at
        least the sweep's settle, so the camera sees a steady reference and
        start trigger again before its next burst."""
        wait = max(refmod.loop_settle_s(self.mw_chop.pass_ns), self.sweep.settle_ms / 1000.0)
        LOGGER.debug("Lock-in ODMR sweep: %s; waiting %.0f ms before the next burst",
                     what, wait * 1000)
        self._loop_sleep(wait)

    def _background(self):
        """One burst with the modulation held off (chop: MW switch LOW; FM:
        A0 at 0 V, MW on), reference and laser still running. Order: gate
        off, settle, burst (acquire_burst() returns after the camera has
        stopped), then the modulation restored (also if the burst failed)
        and settle again before the next burst. The Pulse Streamer can't
        change one level of a running sequence, so each gate change
        re-streams the loop (a restart of the pattern)."""
        self.mw_chop.gate_off()
        try:
            self._after_loop_change("modulation held off for the background")
            record = self.mw_chop.record()
            burst = self.camera.acquire_burst(self.settings.fetch_timeout_s)
        finally:
            self.mw_chop.gate_on()
            self._after_loop_change("modulation restored after the background")
        method = bgmod.METHOD_FM_OFF if self.mw_chop.fm else bgmod.METHOD_MW_CHOP_OFF
        return bgmod.background_from(burst.i, burst.q, self.settings,
                                     read_back=dict(getattr(self.camera, "read_back", None) or {}),
                                     method=method, mw_chop=record)

    def _read_frequency(self):
        reader = getattr(self.microwave, "get_frequency", None)
        try:
            return float(reader()) if callable(reader) else math.nan
        except Exception as error:
            LOGGER.debug("SG386 frequency read-back failed: %r", error)
            return math.nan

    def run(self):
        summary = {"stopped": False, "error": None, "read_back": {}, "mw_chop": None,
                   "started": datetime.now()}
        t0 = self._clock()
        try:
            if self.loop_settle_s > 0:
                self._loop_sleep(self.loop_settle_s)
            record = self.mw_chop.record()
            summary["mw_chop"] = record
            summary["read_back"] = self.camera.configure(
                self.settings, context="lock-in ODMR sweep; " + chop.record_text(record))
            background = None
            counter = 0
            for sweep in range(self.sweep.sweeps):
                for point, frequency in enumerate(self.frequencies):
                    if self._stop:
                        summary["stopped"] = True
                        return
                    if background is None or lo.background_due(counter,
                                                               self.sweep.background_every):
                        background = self._background()
                        self.background_done.emit(background)
                        if self._stop:
                            summary["stopped"] = True
                            return
                    self.microwave.set_frequency(float(frequency))
                    self._settle()
                    burst = self.camera.acquire_burst(self.settings.fetch_timeout_s)
                    mean_i, mean_q = bgmod.time_means(burst.i, burst.q)
                    d_i, d_q = bgmod.subtract(mean_i, mean_q, background)
                    self.point_done.emit({
                        "sweep": sweep, "point": point, "frequency_hz": float(frequency),
                        "frequency_read_back_hz": self._read_frequency(),
                        "d_i": d_i, "d_q": d_q, "time_s": self._clock() - t0,
                    })
                    counter += 1
                self.sweep_done.emit(sweep)
        except Exception as error:
            LOGGER.error("Lock-in ODMR sweep failed: %r", error)
            LOGGER.debug("Lock-in ODMR sweep failure", exc_info=True)
            summary["error"] = str(error) or repr(error)
        finally:
            summary["duration_s"] = self._clock() - t0
            summary["ended"] = datetime.now()
            self.finished.emit(summary)


class LockInOdmrSweep(QObject):
    """The sweep's controls, plot and run, owned by the Lock-in Camera
    window (*window*)."""

    # The ROI rectangle was placed, moved, resized or removed (the window's
    # per-frame ROI phase follows it).
    roi_changed = pyqtSignal()

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.data = None
        self.thread = None
        self.worker = None
        self.started_reference = False
        # Stop requested, the worker not finished yet ("Stopping…").
        self.stopping = False
        self.summary = None
        self.saved_paths = None
        self.selected_point = None
        self.fit = None
        self.roi_item = None
        self._dense_centre_edited = False
        self._setting_centre = False
        self._t_start = None
        self._bursts_total = 0
        self._bursts_done = 0
        self._current_sweep = 0
        self.sleep = time.sleep          # tests replace it
        self._build_section()
        self._build_plot()

    # ------------------------------------------------------------------
    # layout
    # ------------------------------------------------------------------

    def _build_section(self):
        w = self.window
        self.section = CollapsibleSection(
            "Lock-in ODMR sweep")
        form = self.section.body_layout()
        defaults = lo.SweepSettings()
        self.start_spin = style.double_spin(
            0.001, chop.MW_FREQUENCY_MAX_HZ / 1e9, 6, defaults.start_hz / 1e9, " GHz",
            "First frequency of the sweep (SG386, GHz).", step=0.001)
        form.addRow(_tipped("Start:", self.start_spin), self.start_spin)
        self.stop_spin = style.double_spin(
            0.001, chop.MW_FREQUENCY_MAX_HZ / 1e9, 6, defaults.stop_hz / 1e9, " GHz",
            "Last frequency of the sweep (SG386, GHz). Swept from start to stop.", step=0.001)
        form.addRow(_tipped("Stop:", self.stop_spin), self.stop_spin)
        self.points_spin = style.int_spin(
            2, 100000, defaults.points, "",
            "Evenly spaced frequencies from start to stop (both included), before any "
            "dense points.")
        form.addRow(_tipped("Points:", self.points_spin), self.points_spin)
        self.dense_check = QCheckBox("Dense points near dip")
        self.dense_check.setToolTip(
            "Add extra frequencies evenly over centre ± width/2 (as the ODMR window's "
            "dense points), merged with the even ones; only those between start and "
            "stop are used.")
        form.addRow(self.dense_check)
        self.dense_centre_spin = style.double_spin(
            0.001, chop.MW_FREQUENCY_MAX_HZ / 1e9, 6, w.mw_frequency_spin.value(), " GHz",
            "Centre of the dense points, GHz. Follows the MW chop frequency until "
            "edited here.", step=0.001)
        self.dense_centre_spin.valueChanged.connect(self._on_centre_edited)
        w.mw_frequency_spin.valueChanged.connect(self._follow_mw_frequency)
        form.addRow(_tipped("Dense centre:", self.dense_centre_spin), self.dense_centre_spin)
        self.dense_width_spin = style.double_spin(
            0.01, 1000.0, 2, defaults.dense_width_hz / 1e6, " MHz",
            "Full width of the dense region around its centre, MHz.")
        form.addRow(_tipped("Dense width:", self.dense_width_spin), self.dense_width_spin)
        self.dense_points_spin = style.int_spin(
            2, 100000, defaults.dense_points, "",
            "Number of extra frequencies across the dense region.")
        form.addRow(_tipped("Extra points:", self.dense_points_spin), self.dense_points_spin)
        self.sweeps_spin = style.int_spin(
            1, 10000, defaults.sweeps, "",
            "Number of sweeps (repeats). The spectrum shows the mean of the completed "
            "sweeps and the sweep in progress.")
        form.addRow(_tipped("Sweeps:", self.sweeps_spin), self.sweeps_spin)
        self.settle_spin = style.int_spin(
            0, 60000, int(defaults.settle_ms), " ms",
            "Wait after each SG386 frequency step (and after the MW switch changes for a "
            "background) before the burst, ms.")
        form.addRow(_tipped("Settle:", self.settle_spin), self.settle_spin)
        self.background_every_spin = style.int_spin(
            0, 100000, defaults.background_every, "",
            "Take a background (one burst with the modulation held off: MW switch LOW in "
            "chop mode, A0 at 0 V with the MW on in FM mode; reference still running) before every N-th point, counted over the whole run. 0: only one, "
            "before the first point. Each point is subtracted with the latest background.")
        form.addRow(_tipped("Background every:", self.background_every_spin),
                    self.background_every_spin)
        self.theta_combo = QComboBox()
        self.theta_combo.addItems(THETA_TEXTS)
        self.theta_combo.setToolTip(
            "Phase θ of the signed signal S = dI cos θ + dQ sin θ. Auto: the angle of "
            "the ROI sum of dI + i·dQ at the point where its modulus is largest, fixed "
            "once the first sweep is complete. Manual: the value at the right. Can be "
            "changed during and after a sweep (only the display and the saved S change).")
        self.theta_spin = style.double_spin(
            -180.0, 180.0, 1, 0.0, " °", "Manual phase θ in degrees (-180 to 180).")
        theta_row = QWidget()
        theta_layout = QHBoxLayout(theta_row)
        theta_layout.setContentsMargins(0, 0, 0, 0)
        theta_layout.addWidget(self.theta_combo)
        theta_layout.addWidget(self.theta_spin)
        form.addRow(_tipped("Phase θ:", self.theta_combo), theta_row)
        self.save_check = QCheckBox("Save data")
        self.save_check.setChecked(True)
        self.save_check.setToolTip(
            "When the sweep ends (also when stopped), save data/lockin_odmr_<date_time>.h5 "
            "(frequencies, per-point dI/dQ images, backgrounds, θ, ROI, all settings) "
            "and a .json sidecar.")
        form.addRow(self.save_check)
        # One toggle: "Start sweep" (green) / "Stop sweep" (red) / "Stopping…".
        self.start_button = QPushButton("Start sweep")
        self.start_button.setMinimumHeight(32)
        self.start_button.clicked.connect(self.toggle)
        form.addRow(self.start_button)
        self.progress = QProgressBar()
        self.progress.setToolTip("Points measured of all points of all sweeps.")
        form.addRow(self.progress)
        self.eta_label = style.muted(style.wrapping_label("ETA —"))
        self.eta_label.setToolTip("Estimated time left, from the mean time per burst so far "
                                  "(points and backgrounds).")
        form.addRow(self.eta_label)
        for widget in (self.start_spin, self.stop_spin, self.dense_centre_spin,
                       self.dense_width_spin):
            widget.valueChanged.connect(self._refresh_summary)
        for widget in (self.points_spin, self.dense_points_spin, self.sweeps_spin,
                       self.settle_spin, self.background_every_spin):
            widget.valueChanged.connect(self._refresh_summary)
        self.dense_check.toggled.connect(self._refresh_summary)
        self.dense_check.toggled.connect(self._update_dense_enabled)
        self.theta_combo.currentIndexChanged.connect(self._on_theta_changed)
        self.theta_spin.valueChanged.connect(self._on_theta_changed)
        self.section.set_summary_provider(self._summary)
        self._update_dense_enabled()
        self._style_start(self.BUTTON_IDLE)

    def _build_plot(self):
        self.plot_widget = QWidget()
        layout = QVBoxLayout(self.plot_widget)
        layout.setContentsMargins(0, 0, 0, 0)
        self.plot = pg.PlotWidget()
        self.plot.setToolTip(
            "Lock-in ODMR spectrum: ROI mean of S = dI cos θ + dQ sin θ (counts) against "
            "the SG386 frequency. Thick: mean of the completed sweeps; thin: the sweep "
            "in progress. Click a point to show its S image.")
        self.plot.addLegend()
        self.plot.setLabel("bottom", "frequency (GHz)")
        self.plot.setLabel("left", "ROI mean S (counts)")
        self.mean_curve = self.plot.plot([], [], pen=pg.mkPen("c", width=2), symbol="o",
                                         symbolSize=5, name="mean of sweeps")
        self.current_curve = self.plot.plot([], [], pen=pg.mkPen("y", width=1),
                                            symbol="x", symbolSize=5, name="current sweep")
        self.fit_curve = self.plot.plot([], [], pen=pg.mkPen("r", width=1), name="fit")
        self.selected_line = pg.InfiniteLine(angle=90, movable=False,
                                             pen=pg.mkPen("w", style=pg.QtCore.Qt.PenStyle.DashLine))
        self.selected_line.hide()
        self.plot.addItem(self.selected_line)
        self.plot.scene().sigMouseClicked.connect(self._on_plot_clicked)
        layout.addWidget(self.plot, 1)
        layout.addLayout(self._build_roi_row())
        row = QHBoxLayout()
        self.fit_button = QPushButton("Fit Lorentzian")
        self.fit_button.setToolTip(
            "Fit one Lorentzian (the ODMR window's fitter) to the spectrum shown: the "
            "mean of completed sweeps, else the sweep in progress. Reports f0, FWHM and "
            "the amplitude in counts (negative = dip).")
        self.fit_button.clicked.connect(self.fit_spectrum)
        row.addWidget(self.fit_button)
        row.addStretch(1)
        layout.addLayout(row)
        self.theta_label = style.muted(QLabel("θ: —"))
        self.theta_label.setToolTip("The phase θ in use for S, and where it came from.")
        layout.addWidget(self.theta_label)
        self.roi_label = style.muted(QLabel("ROI: whole frame"))
        self.roi_label.setToolTip("The ROI in image pixels [x0, y0, x1, y1) and the ROI "
                                  "mean of R = sqrt(dI² + dQ²) at the selected point.")
        layout.addWidget(self.roi_label)
        self.fit_label = QLabel("Fit: —")
        self.fit_label.setWordWrap(True)
        self.fit_label.setToolTip("Result of \"Fit Lorentzian\".")
        layout.addWidget(self.fit_label)

    def _build_roi_row(self):
        """"ROI rectangle", the x0 / y0 / x1 / y1 fields and "Reset ROI"."""
        row = QHBoxLayout()
        self.roi_check = QCheckBox("ROI rectangle")
        self.roi_check.setToolTip(
            "Off: the ROI is the whole frame. On: a rectangle on the image (drag to move, "
            "drag a corner handle to resize, or type x0, y0, x1, y1); the spectrum, R, "
            "auto θ and the per-frame ROI phase use the pixels inside it. Kept inside the "
            "sensor. The rectangle and this setting are remembered across restarts.")
        self.roi_check.toggled.connect(self._on_roi_toggled)
        row.addWidget(self.roi_check)
        tips = {
            "x0": "Left edge of the ROI, image pixels (column of the first pixel inside). "
                  "Enter or leave the field to move the rectangle.",
            "y0": "Top edge of the ROI, image pixels (row of the first pixel inside). "
                  "Enter or leave the field to move the rectangle.",
            "x1": "Right edge of the ROI, image pixels (one past the last column inside, "
                  "so the width is x1 − x0). Enter or leave the field to move it.",
            "y1": "Bottom edge of the ROI, image pixels (one past the last row inside, "
                  "so the height is y1 − y0). Enter or leave the field to move it.",
        }
        self.roi_spins = {}
        for key in ROI_FIELDS:
            spin = style.int_spin(0, 100000, 0, "", tips[key])
            spin.setKeyboardTracking(False)   # apply on Enter / focus out / arrows
            spin.setMaximumWidth(ROI_FIELD_WIDTH)
            spin.valueChanged.connect(self._on_roi_fields_edited)
            self.roi_spins[key] = spin
            row.addWidget(_tipped(key, spin))
            row.addWidget(spin)
        self.reset_roi_button = QPushButton("Reset ROI")
        self.reset_roi_button.setToolTip(
            "Put the ROI rectangle back to its default: the central half of the image "
            "(width and height halved, centred).")
        self.reset_roi_button.clicked.connect(self.reset_roi)
        row.addWidget(self.reset_roi_button)
        row.addStretch(1)
        self._syncing_roi = False
        self._roi = default_roi(self._image_shape())
        stored = _stored_roi(load_display_state(f"{ROI_STATE_KEY}/rect"))
        if stored is not None:
            self._roi = normalise_roi(stored, self._image_shape())
        self._roi_enabled_at_start = _to_bool(
            load_display_state(f"{ROI_STATE_KEY}/enabled", False))
        self._update_roi_ranges()
        self._show_roi_fields()
        self._update_roi_fields_enabled()
        return row

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------

    def _on_centre_edited(self, *_):
        if not self._setting_centre:
            self._dense_centre_edited = True

    def _follow_mw_frequency(self, value):
        if self._dense_centre_edited:
            return
        self._setting_centre = True
        try:
            self.dense_centre_spin.setValue(value)
        finally:
            self._setting_centre = False

    def _update_dense_enabled(self, *_):
        running = self.running()
        on = self.dense_check.isChecked() and not running
        for widget in (self.dense_centre_spin, self.dense_width_spin, self.dense_points_spin):
            widget.setEnabled(on)

    def settings(self):
        return lo.SweepSettings(
            start_hz=round(self.start_spin.value() * 1e9, 3),
            stop_hz=round(self.stop_spin.value() * 1e9, 3),
            points=self.points_spin.value(),
            dense=self.dense_check.isChecked(),
            dense_centre_hz=round(self.dense_centre_spin.value() * 1e9, 3),
            dense_width_hz=self.dense_width_spin.value() * 1e6,
            dense_points=self.dense_points_spin.value(),
            sweeps=self.sweeps_spin.value(),
            settle_ms=float(self.settle_spin.value()),
            background_every=self.background_every_spin.value(),
            theta_mode=lo.THETA_AUTO if self.theta_combo.currentIndex() == 0 else lo.THETA_MANUAL,
            theta_deg=self.theta_spin.value())

    def frequencies(self):
        return lo.frequency_list(self.settings())

    def _summary(self):
        if self.running():
            done = self._bursts_done
            return (f"Running: sweep {self._current_sweep + 1}/{self.data.sweeps}, "
                    f"{int(self.data.measured().sum())}/{self.data.n_points * self.data.sweeps} "
                    f"points, {self.eta_label.text()}")
        s = self.settings()
        problem = lo.settings_problem(s)
        if problem:
            return problem
        n = len(lo.frequency_list(s))
        return (f"{n} points {s.start_hz / 1e9:.4f}–{s.stop_hz / 1e9:.4f} GHz"
                f"{' (dense)' if s.dense else ''} × {s.sweeps} sweep"
                f"{'s' if s.sweeps != 1 else ''}")

    def _refresh_summary(self, *_):
        self.section.refresh_summary()

    # ------------------------------------------------------------------
    # run
    # ------------------------------------------------------------------

    def running(self):
        return self.thread is not None

    # Button states: (run_button state, text, tooltip).
    BUTTON_IDLE = (run_button.IDLE, "Start sweep",
                   "Start the lock-in ODMR sweep: starts the reference with the MW chop if "
                   "it is off (External reference; stopped again when the sweep ends), "
                   "takes a background with the modulation held off (chop: MW switch LOW; FM: "
                   "A0 0 V), then one burst per "
                   "frequency. A reference you started yourself is used and left running.")
    BUTTON_RUNNING = (run_button.RUNNING, "Stop sweep",
                      "Stop the sweep after the current burst. The points measured so far "
                      "are kept (and saved with \"Save data\"); a reference the sweep "
                      "started is stopped.")
    BUTTON_STOPPING = (run_button.BLOCKED, "Stopping…",
                       "Stopping: the current burst finishes, then the sweep ends and saves "
                       "what it measured.")
    BUTTON_BLOCKED = (run_button.BLOCKED, "Start sweep",
                      "Not available now (a burst runs, or see the window status).")

    def _style_start(self, button_state):
        state, text, tooltip = button_state
        run_button.style_run_button(self.start_button, state, text, tooltip)

    def button_state(self, blocked=None):
        if self.running():
            return self.BUTTON_STOPPING if self.stopping else self.BUTTON_RUNNING
        if blocked or self.window.burst_running():
            return self.BUTTON_BLOCKED
        return self.BUTTON_IDLE

    def toggle(self):
        """The Start / Stop toggle."""
        if self.running():
            self.stop()
            return True
        return self.start()

    def update_controls(self, blocked):
        running = self.running()
        self._style_start(self.button_state(blocked))
        for widget in (self.start_spin, self.stop_spin, self.points_spin, self.dense_check,
                       self.sweeps_spin, self.settle_spin, self.background_every_spin):
            widget.setEnabled(not running)
        self._update_dense_enabled()
        self.theta_spin.setEnabled(self.theta_combo.currentIndex() == 1)
        self.fit_button.setEnabled(self.data is not None and self.data.shape is not None)
        self._refresh_summary()

    def start_problem(self, settings, sweep):
        """Why the sweep can't start with these settings (before anything is
        sent), or None."""
        w = self.window
        problem = lo.settings_problem(sweep)
        if problem:
            return problem
        if not settings.external:
            return ("The lock-in ODMR sweep needs an External reference (the camera locks "
                    "to the MW chop's reference on ch4). Set Reference to External.")
        if settings.led.enabled:
            return ("Switch the LED test module off for a lock-in ODMR sweep (its "
                    "modulation would add to the signal).")
        reason = chop.unavailable_reason(w.microwave, w.pulse, w.hardware.get("channels"))
        if reason:
            return f"MW chop: {reason}"
        # The modulation the sweep will run under: the running one, else the
        # one selected (the sweep starts it).
        running = w.mw_chop is not None and w.mw_chop.active
        mw_settings = w.mw_chop.settings if running else w.mw_chop_settings()
        if mw_settings.fm:
            if not running:
                reason = w.fm_unavailable()
                if reason:
                    return f"MW FM: {reason}"
            # The carrier is stepped: FDEV must be within the SG386's limit
            # at every sweep frequency (its band can change along the way).
            problem = fmmod.fm_problem(mw_settings.fm_deviation_hz, mw_settings.fm_amplitude_v,
                                       lo.frequency_list(sweep))
            if problem:
                return f"MW FM: {problem}"
        if w.reference_loop_button.isChecked() and w.mw_chop is None:
            return ("The reference runs without MW chop. Stop it (the sweep starts the "
                    "reference with MW chop itself) or switch MW chop on.")
        if settings.quarter_period.enabled:
            reason = w.quarter_period_unavailable() or w._quarter_problem()
            if reason:
                return f"Quarter-period triggering: {reason}"
        return None

    def start(self):
        w = self.window
        if self.running() or w.burst_running():
            return False
        blocked = w._blocked_reason()
        if blocked:
            QMessageBox.warning(w, "Sweep not started", blocked)
            return False
        sweep = self.settings()
        problem = self.start_problem(w.get_settings(), sweep)
        if problem:
            QMessageBox.critical(w, "Sweep not started", problem)
            return False
        self.started_reference = False
        self.stopping = False
        loop_settle_s = 0.0
        if w.mw_chop is None or not w.mw_chop.active:
            # The reference with MW chop, started for the sweep and stopped
            # when it ends.
            w.mw_chop_check.setChecked(True)
            from gui.lockin_camera_window import LOOP_SWEEP, LoopStartError

            try:
                loop_settle_s = w.acquire_loop(LOOP_SWEEP, w.get_settings(), force=True)
            except LoopStartError as error:
                QMessageBox.critical(w, "Sweep not started",
                                     f"The reference could not be started: {error}")
                return False
            self.started_reference = True
        settings = w.get_settings()   # the exact looped frequency
        # The Pulse Streamer pattern (normal or quarter-period), for the file.
        self.reference_loop = w.reference_loop_record()
        frequencies = lo.frequency_list(sweep)
        self.data = lo.SweepData(frequencies, sweep.sweeps, theta_mode=sweep.theta_mode,
                                 theta_deg=sweep.theta_deg, roi=self._roi_rect())
        self.sweep_settings = sweep
        self.lockin_settings = settings
        self.saved_paths = None
        self.fit = None
        self.fit_curve.setData([], [])
        self.fit_label.setText("Fit: —")
        self.selected_point = None
        self.selected_line.hide()
        self._bursts_total = (len(frequencies) * sweep.sweeps
                              + lo.background_count(len(frequencies), sweep.sweeps,
                                                    sweep.background_every))
        self._bursts_done = 0
        self._current_sweep = 0
        self._t_start = time.perf_counter()
        self.progress.setRange(0, len(frequencies) * sweep.sweeps)
        self.progress.setValue(0)
        self.eta_label.setText("ETA —")
        self.thread = QThread()
        self.worker = SweepWorker(w.camera, w.microwave, w.mw_chop, settings, sweep,
                                  frequencies, sleep=self.sleep,
                                  loop_settle_s=loop_settle_s, loop_sleep=w.loop_sleep)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.background_done.connect(self._on_background)
        self.worker.point_done.connect(self._on_point)
        self.worker.sweep_done.connect(self._on_sweep_done)
        self.worker.finished.connect(self._on_finished)
        self.worker.finished.connect(self.thread.quit)
        self.thread.finished.connect(self._on_thread_finished)
        LOGGER.info("Lock-in ODMR sweep started: %d points %.6f-%.6f GHz%s, %d sweep(s), "
                    "settle %g ms, background %s; %s", len(frequencies),
                    sweep.start_hz / 1e9, sweep.stop_hz / 1e9,
                    " (with dense points)" if sweep.dense else "", sweep.sweeps,
                    sweep.settle_ms, "only at the start" if sweep.background_every == 0
                    else f"every {sweep.background_every} points",
                    chop.record_text(w.mw_chop.record()))
        w.status_label.setText(f"Lock-in ODMR sweep: {len(frequencies)} points × "
                               f"{sweep.sweeps} sweep(s); configuring…")
        if SWEEP_IMAGE_KIND not in [w.image_combo.itemText(i) for i in range(w.image_combo.count())]:
            w.image_combo.addItem(SWEEP_IMAGE_KIND)
        w._update_controls()
        self.thread.start()
        w.burst_started.emit()
        return True

    def stop(self):
        if self.worker is not None:
            self.worker.request_stop()
            self.stopping = True
            self.window.status_label.setText("Stopping the sweep after the current burst…")
            self.update_controls(self.window._blocked_reason())

    def _count_burst(self):
        self._bursts_done += 1
        elapsed = time.perf_counter() - self._t_start
        remaining = self._bursts_total - self._bursts_done
        eta = elapsed / self._bursts_done * remaining if self._bursts_done else math.nan
        self.eta_label.setText(f"ETA {lo.duration_text(eta)} (elapsed "
                               f"{lo.duration_text(elapsed)})")

    def _on_background(self, background):
        index = self.data.add_background(background)
        self._count_burst()
        LOGGER.info("Lock-in ODMR sweep: background %d taken (%s)", index + 1,
                    background_gate_text(background))
        self.window.status_label.setText(f"Sweep: background {index + 1} taken.")

    def _on_point(self, result):
        data = self.data
        data.add_point(result["sweep"], result["point"], result["d_i"], result["d_q"],
                       background_index=len(data.backgrounds) - 1,
                       time_s=result["time_s"],
                       frequency_read_back_hz=result["frequency_read_back_hz"])
        self._current_sweep = result["sweep"]
        self._count_burst()
        self.progress.setValue(int(data.measured().sum()))
        self.window.status_label.setText(
            f"Sweep {result['sweep'] + 1}/{data.sweeps}: point {result['point'] + 1}/"
            f"{data.n_points} at {result['frequency_hz'] / 1e9:.6f} GHz.")
        if self.selected_point is None:
            self.selected_point = result["point"]
        self.refresh()

    def _on_sweep_done(self, sweep):
        self.data.sweep_completed(sweep)
        LOGGER.info("Lock-in ODMR sweep %d/%d complete; %s", sweep + 1, self.data.sweeps,
                    self.data.theta_text())
        self.refresh()

    def _restore(self):
        """MW chop frequency back, or the reference stopped if the sweep
        started it."""
        w = self.window
        if self.started_reference:
            from gui.lockin_camera_window import LOOP_SWEEP

            return w.release_loop(LOOP_SWEEP) or "reference already stopped"
        if w.mw_chop is not None and w.mw_chop.active:
            frequency = w.mw_chop.settings.frequency_hz
            try:
                w.microwave.set_frequency(float(frequency))
            except Exception as error:
                LOGGER.error("Restoring the MW chop frequency failed: %r", error)
                return f"MW chop frequency NOT restored ({error})"
            LOGGER.info("Lock-in ODMR sweep: SG386 back at the MW chop frequency %.6f GHz",
                        frequency / 1e9)
            return f"MW chop back at {frequency / 1e9:.6f} GHz"
        return "MW chop no longer running"

    def _on_finished(self, summary):
        self.summary = summary
        restored = self._restore()
        data = self.data
        measured = int(data.measured().sum())
        if summary.get("error"):
            outcome = f"failed ({summary['error']})"
        elif summary.get("stopped"):
            outcome = f"stopped after {measured} of {data.n_points * data.sweeps} points"
        else:
            outcome = "finished"
        saved = ""
        if self.save_check.isChecked() and measured:
            paths = self.save()
            saved = f" Saved: {paths[0]}." if paths else " NOT saved (see the log)."
        text = (f"Lock-in ODMR sweep {outcome} in {lo.duration_text(summary.get('duration_s'))};"
                f" {restored}.{saved}")
        if getattr(self.window.camera, "needs_reconnect", None):
            text += (" The lock-in camera's connection was lost; it is released and "
                     "reconnected automatically at the next burst, background or sweep.")
        LOGGER.info("%s", text)
        self.window.status_label.setText(text)
        self.refresh()

    def _on_thread_finished(self):
        thread = self.thread
        self.thread = None
        self.worker = None
        self.stopping = False
        if thread is not None:
            thread.deleteLater()
        self.window._on_sweep_thread_finished()

    # ------------------------------------------------------------------
    # display
    # ------------------------------------------------------------------

    def refresh(self):
        data = self.data
        self.theta_label.setText(data.theta_text() if data else "θ: —")
        if data is None or data.shape is None:
            self.update_controls(self.window._blocked_reason())
            return
        x = data.frequencies / 1e9
        mean = data.averaged_spectrum()
        finite = np.isfinite(mean)
        self.mean_curve.setData(x[finite], mean[finite])
        sweep = min(self._current_sweep, len(data.d_i) - 1)
        current = data.sweep_spectrum(sweep)
        finite = np.isfinite(current)
        self.current_curve.setData(x[finite], current[finite])
        self._show_roi_text()
        if self.selected_point is not None:
            self.selected_line.setValue(x[self.selected_point])
            self.selected_line.show()
        if self.window.image_combo.currentText() == SWEEP_IMAGE_KIND:
            self.window._show_image()
        self.update_controls(self.window._blocked_reason())

    def _show_roi_text(self):
        data = self.data
        roi = data.roi if data is not None else self._roi_rect()
        text = "ROI: whole frame" if roi is None else f"ROI: x {roi[0]}-{roi[2]}, y {roi[1]}-{roi[3]}"
        if data is not None and self.selected_point is not None:
            r = data.roi_mean_r[:, self.selected_point]
            r = r[np.isfinite(r)]
            if r.size:
                text += (f"; mean R at {data.frequencies[self.selected_point] / 1e9:.6f} GHz: "
                         f"{r.mean():.2f} counts")
        self.roi_label.setText(text)

    def selected_image(self):
        if self.data is None or self.selected_point is None or self.data.shape is None:
            return None
        return self.data.s_image(self.selected_point)

    def select_point(self, point):
        if self.data is None:
            return
        self.selected_point = int(point)
        combo = self.window.image_combo
        if combo.findText(SWEEP_IMAGE_KIND) < 0:
            combo.addItem(SWEEP_IMAGE_KIND)
        if combo.currentText() != SWEEP_IMAGE_KIND:
            combo.setCurrentText(SWEEP_IMAGE_KIND)   # shows it
        self.refresh()

    def _on_plot_clicked(self, event):
        if self.data is None:
            return
        view = self.plot.getPlotItem().vb
        if not view.sceneBoundingRect().contains(event.scenePos()):
            return
        frequency_ghz = view.mapSceneToView(event.scenePos()).x()
        self.select_point(self.data.nearest_point(frequency_ghz * 1e9))

    def _on_theta_changed(self, *_):
        manual = self.theta_combo.currentIndex() == 1
        self.theta_spin.setEnabled(manual)
        if self.data is not None:
            self.data.set_theta(lo.THETA_MANUAL if manual else lo.THETA_AUTO,
                                self.theta_spin.value())
            self.fit = None
            self.fit_curve.setData([], [])
            self.refresh()

    # ---- ROI ---------------------------------------------------------------

    def _image_shape(self):
        """(rows, cols) of the lock-in image: the sweep's data, the last burst,
        the camera's Width / Height, else the C4 sensor (542 × 512)."""
        if self.data is not None and self.data.shape is not None:
            return tuple(self.data.shape)
        result = self.window.last_result
        if result:
            return tuple(result["burst"].i.shape[1:])
        identity = getattr(self.window.camera, "identity", None) or {}
        if identity.get("height") and identity.get("width"):
            return (int(identity["height"]), int(identity["width"]))
        return SENSOR_SHAPE

    def roi_rect(self):
        """The ROI (x0, y0, x1, y1) in image pixels, or None (whole frame)."""
        return self._roi_rect()

    def _roi_rect(self):
        if not self.roi_check.isChecked():
            return None
        return lo.clip_roi(self._roi, self._image_shape())

    def roi_fields(self):
        """The rectangle in the x0, y0, x1, y1 fields (kept also while the
        ROI is off)."""
        return tuple(self.roi_spins[k].value() for k in ROI_FIELDS)

    def restore_roi(self):
        """Tick "ROI rectangle" if it was on at the last exit (the window
        calls this once its image view exists)."""
        if self._roi_enabled_at_start and not self.roi_check.isChecked():
            self.roi_check.setChecked(True)

    def _make_roi_item(self):
        height, width = self._image_shape()
        x0, y0, x1, y1 = self._roi
        item = pg.ROI([x0, y0], [x1 - x0, y1 - y0], pen=ROI_PEN, hoverPen=ROI_HOVER_PEN,
                      handlePen=ROI_PEN, handleHoverPen=ROI_HOVER_PEN,
                      maxBounds=QRectF(0, 0, width, height), snapSize=1.0,
                      translateSnap=True, scaleSnap=True, removable=False)
        item.handleSize = ROI_HANDLE_SIZE
        item.addScaleHandle([1, 1], [0, 0])
        item.addScaleHandle([0, 0], [1, 1])
        item.addScaleHandle([1, 0], [0, 1])
        item.addScaleHandle([0, 1], [1, 0])
        item.setZValue(ROI_Z_VALUE)
        item.setToolTip("Lock-in ODMR ROI: drag to move, drag a corner handle to resize. "
                        "Kept inside the sensor.")
        item.sigRegionChanged.connect(self._on_roi_dragging)
        item.sigRegionChangeFinished.connect(self._on_roi_drag_finished)
        return item

    def _on_roi_toggled(self, on):
        view = self.window.image_view
        if on and self.roi_item is None:
            self._roi = normalise_roi(self._roi, self._image_shape())
            self.roi_item = self._make_roi_item()
            view.addItem(self.roi_item)
            self._show_roi_fields()
        elif not on and self.roi_item is not None:
            view.removeItem(self.roi_item)
            self.roi_item = None
        save_display_state(f"{ROI_STATE_KEY}/enabled", bool(on))
        self._update_roi_fields_enabled()
        self._on_roi_changed()

    def set_roi(self, rect):
        """Programmatic ROI (x0, y0, x1, y1) or None (tests)."""
        if rect is None:
            self.roi_check.setChecked(False)
            return
        if not self.roi_check.isChecked():
            self.roi_check.setChecked(True)
        self._apply_roi(rect)

    def reset_roi(self):
        """"Reset ROI": the default rectangle (central half of the image)."""
        self._apply_roi(default_roi(self._image_shape()))

    def _apply_roi(self, rect):
        """Move the rectangle (and the fields) to *rect*, clipped to the image."""
        self._roi = normalise_roi(rect, self._image_shape())
        self._show_roi_fields()
        self._place_roi_item()
        self._on_roi_changed()

    def _place_roi_item(self):
        if self.roi_item is None:
            return
        x0, y0, x1, y1 = self._roi
        self._syncing_roi = True
        try:
            self.roi_item.setPos([x0, y0], update=False, finish=False)
            self.roi_item.setSize([x1 - x0, y1 - y0], finish=False)
        finally:
            self._syncing_roi = False

    def _item_rect(self):
        x, y = self.roi_item.pos()
        w, h = self.roi_item.size()
        return normalise_roi((x, y, x + w, y + h), self._image_shape())

    def _on_roi_dragging(self, *_):
        """While the rectangle is dragged: the fields follow."""
        if self._syncing_roi or self.roi_item is None:
            return
        self._roi = self._item_rect()
        self._show_roi_fields()

    def _on_roi_drag_finished(self, *_):
        """Drag ended: snap to whole pixels inside the image, then update."""
        if self._syncing_roi or self.roi_item is None:
            return
        self._roi = self._item_rect()
        self._place_roi_item()
        self._show_roi_fields()
        self._on_roi_changed()

    def _on_roi_fields_edited(self, *_):
        if self._syncing_roi:
            return
        self._apply_roi(self.roi_fields())

    def _show_roi_fields(self):
        self._syncing_roi = True
        try:
            for key, value in zip(ROI_FIELDS, self._roi):
                self.roi_spins[key].setValue(int(value))
        finally:
            self._syncing_roi = False

    def _update_roi_ranges(self):
        height, width = self._image_shape()
        self._syncing_roi = True
        try:
            for key, top in (("x0", width - 1), ("y0", height - 1), ("x1", width),
                             ("y1", height)):
                self.roi_spins[key].setRange(0 if key.endswith("0") else 1, top)
        finally:
            self._syncing_roi = False

    def _update_roi_fields_enabled(self):
        on = self.roi_check.isChecked()
        for spin in self.roi_spins.values():
            spin.setEnabled(on)

    def update_roi_bounds(self):
        """The image shape may have changed (a burst, the sweep's data):
        field ranges, the drag bounds and the rectangle follow."""
        shape = self._image_shape()
        self._update_roi_ranges()
        if self.roi_item is not None:
            self.roi_item.maxBounds = QRectF(0, 0, shape[1], shape[0])
        rect = normalise_roi(self._roi, shape)
        if rect != tuple(self._roi):
            self._apply_roi(rect)
        else:
            self._show_roi_fields()

    def _on_roi_changed(self, *_):
        if self.roi_check.isChecked():
            save_display_state(f"{ROI_STATE_KEY}/rect", [int(v) for v in self._roi])
        if self.data is not None and self.data.shape is not None:
            self.data.set_roi(self._roi_rect())
            self.fit = None
            self.fit_curve.setData([], [])
            self.refresh()
        else:
            self._show_roi_text()
        self.roi_changed.emit()

    # ---- fit ---------------------------------------------------------------

    def spectrum_for_fit(self):
        data = self.data
        if data.completed_sweeps:
            return data.averaged_spectrum()
        return data.sweep_spectrum(min(self._current_sweep, len(data.d_i) - 1))

    def fit_spectrum(self):
        if self.data is None or self.data.shape is None:
            return None
        try:
            fit = lo.fit_lorentzian(self.data.frequencies, self.spectrum_for_fit())
        except (ValueError, RuntimeError) as error:
            self.fit = None
            self.fit_curve.setData([], [])
            self.fit_label.setText(f"Fit failed: {error}")
            LOGGER.warning("Lock-in ODMR fit failed: %s", error)
            return None
        self.fit = fit
        dense_x = np.linspace(fit["fit_x_hz"][0], fit["fit_x_hz"][-1], 400)
        self.fit_curve.setData(dense_x / 1e9, lo.lorentzian(dense_x, fit))
        self.fit_label.setText("Fit: " + lo.fit_text(fit))
        LOGGER.info("Lock-in ODMR fit: %s", lo.fit_text(fit))
        return fit

    # ---- saving --------------------------------------------------------------

    def metadata(self):
        w = self.window
        summary = self.summary or {}
        return {
            "lockin_settings": self.lockin_settings.to_dict(),
            "sweep_settings": self.sweep_settings.to_dict(),
            "mw_chop": summary.get("mw_chop"),
            "modulation": chop.modulation_record(summary.get("mw_chop")),
            "reference_loop": getattr(self, "reference_loop", None),
            "read_back": summary.get("read_back"),
            "camera": getattr(w.camera, "identity", None),
            "started": summary.get("started"),
            "ended": summary.get("ended"),
            "duration_s": summary.get("duration_s"),
            "stopped": summary.get("stopped"),
            "error": summary.get("error"),
            "reference_started_by_sweep": self.started_reference,
            "fit": None if self.fit is None else {
                k: v for k, v in self.fit.items() if k not in ("fit_x_hz", "fit_y")},
        }

    def save(self):
        try:
            paths = lo.save_sweep(self.window.data_directory, self.data, self.metadata())
        except Exception as error:
            LOGGER.error("Saving the lock-in ODMR sweep failed: %r", error)
            return None
        self.saved_paths = paths
        LOGGER.info("Lock-in ODMR sweep saved to %s", paths[0])
        return paths
