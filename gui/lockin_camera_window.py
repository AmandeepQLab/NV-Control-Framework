"""Lock-in Camera window (main window, Hardware card): heliCam C4 test tool.

Configures the camera, takes one test burst on a worker thread, and shows
the frame-mean I and Q, an image (I, Q, amplitude, phase, beat RMS), the
beat frequency (for the LED test module), saturation / bad pixels and the
read-back values. "Run reference on ch4" loops an exact-period square wave
on the Pulse Streamer's lock-in reference channel for an External
reference. With "MW chop" on, the reference also chops the microwave: the
SG386 runs CW (RF on) and the MW switch channel (the ODMR's "MW") is a square
wave with the same period, in phase or 180° shifted, with the laser gate held
on as in CW ODMR (framework/mw_chop.py); stopping the reference switches RF
off and returns every output to its idle level. Its "Modulation" selector
also offers "FM between two slopes" (framework/fm_modulation.py): the MW
switch stays on, the Pulse Streamer's analog A0 (-> SG386 MOD IN) steps
between +V_fm and -V_fm every half period and the SG386 runs external DC
FM, so the camera demodulates S(f + dev) - S(f - dev); every stop sends
MODL 0. "Quarter-period triggering
(DivideBy4, slip-free)" puts 4 x f_ref on the reference channel (the camera
divides it by 4) and a start trigger on "lockInStartTrigger" (-> FI3,
RecordingStart), so the lock-in phase neither slips nor changes between
bursts (framework/lockin_reference.py). The "Lock-in ODMR sweep"
section steps the SG386 frequency under the running MW chop and shows the
spectrum of S = dI cos θ + dQ sin θ (gui/lockin_odmr_sweep.py,
framework/lockin_odmr.py).

"Take background (modulation off)" takes one burst with the MW chop's MW
switch held off (reference still running) if the MW chop runs, and with the
LED test module's modulation off but its DC level kept (the C4's pixel offset
depends on the DC light; LED settings restored afterwards) and keeps its per-pixel time means; bursts taken with the same
lock-in settings then also show I/Q minus the background, R and phase
(framework/lockin_background.py). "Save burst" writes the last burst to
data/ (framework/lockin_burst_saving.py). Nothing is saved otherwise; the
background lives as long as the window.

Pulse Streamer sharing: while an experiment that streams sequences (ODMR,
Zero Field) runs, this window refuses bursts and the reference loop; while
this window holds the Pulse Streamer (loop or burst), it is claimed in
framework/pulse_streamer_use.py and the experiment windows refuse to start.
"""

from __future__ import annotations

import colorsys
import logging
import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import pyqtgraph as pg  # type: ignore
from PyQt6.QtCore import QObject, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QMainWindow, QMessageBox,
    QPushButton, QScrollArea, QSplitter, QVBoxLayout, QWidget,
)

from framework import fm_modulation as fmmod
from framework import lockin_analysis as analysis
from framework import lockin_background as bgmod
from framework import lockin_burst_saving
from framework import lockin_reference as refmod
from framework import mw_chop as chop
from framework import pulse_streamer_use
from gui import style
from gui.close_confirmation import CloseConfirmation, ConfirmCloseMixin
from gui.lockin_odmr_sweep import SWEEP_IMAGE_KIND, LockInOdmrSweep
from gui.lockin_presets import LockInPresets
from gui.widgets import run_button
from gui.widgets.collapsible_section import (
    CollapsibleSection, load_layout_state, save_layout_state,
)
from gui.widgets.image_levels import ImageLevelsSection
from gui.display_settings import (
    colormap_for,
    load_view_colormap,
    populate_colormap_combo,
    save_view_colormap,
    select_colormap,
)
from hardware.lockin_camera.burst import part_layout_text
from hardware.lockin_camera.heliCam_c4 import UPPER_LIMIT
from hardware.lockin_camera.settings import (
    BURST_FRAMES_MAX, BURST_FRAMES_MIN, COUPLINGS, LED_FIELD_TEXT, LED_NODES,
    QUARTER_PERIOD_RECORDING_INPUT, QUARTER_PERIOD_REFERENCE_INPUT,
    REFERENCE_INPUTS, REFERENCE_MAX_HZ, REFERENCE_SOURCES, TIME_SHIFT_MAX_US,
    TIME_SHIFT_MIN_US, LedSettings, LockInSettings, QuarterPeriodSettings, frame_periods,
    led_problem, quarter_period_problem, recording_trigger_text, reference_text,
    triggering_text, validate,
)
from hardware.pulse_streamer.loop_sequence import (
    START_TRIGGER_DIVIDER_DEFAULT, START_TRIGGER_DIVIDER_MAX, START_TRIGGER_DIVIDER_MIN,
    START_TRIGGER_OFFSET_DEFAULT_NS, frequency_hz, loop_reference_hz, quarter_period_ns,
    reference_period_ns, start_trigger_problem,
)

LOGGER = logging.getLogger(__name__)

OWNER = "the Lock-in Camera window"
REFERENCE_CHANNEL_NAME = "lockInReference"
START_TRIGGER_CHANNEL_NAME = refmod.START_TRIGGER_CHANNEL_NAME
RECORDING_OFF = "Off (start at once)"
RECORDING_CHOICES = (RECORDING_OFF, "FI2", "FI3")
QUARTER_PERIOD_LABEL = "Quarter-period triggering (DivideBy4, slip-free)"

BURST_TOOLTIP = {
    run_button.IDLE: "Configure the lock-in camera with the settings below and take one "
                     "burst of frames. The result is shown on the right; it is saved only "
                     "with \"Save burst\".",
    run_button.RUNNING: "A burst is being taken. It can't be interrupted; it ends when the "
                        "data arrive or the fetch timeout expires.",
    run_button.BLOCKED: "Not available now (an experiment is using the Pulse Streamer, or "
                        "the lock-in camera is missing).",
}


# Key of this window's display preferences (colormap, levels) in the UI-state store.
LOCKIN_VIEW_KEY = "lockin"

_DEFAULT_DATA_DIRECTORY = Path(__file__).resolve().parents[1] / "data"
NO_BACKGROUND_TEXT = "Background: none"
# Image kinds shown as a phase (degrees): cyclic colour map, fixed -180..180.
PHASE_KINDS = (analysis.IMAGE_KINDS[3], bgmod.PHASE_DIQ)
PHASE_LEVELS = (-180.0, 180.0)
# The per-frame plot's selector.
FRAME_PLOT_MEANS = "Frame mean I/Q"
FRAME_PLOT_ROI_PHASE = "ROI phase per frame"
FRAME_PLOT_KINDS = (FRAME_PLOT_MEANS, FRAME_PLOT_ROI_PHASE)
# The plots / image splitter's state in the UI-state store (layout/<key>).
DISPLAY_SPLITTER_KEY = "lockin/display_splitter"
PLOT_MIN_HEIGHT = 200          # px: axis labels never overlap
ROI_PLOT_MIN_HEIGHT = 150      # px each, the two "ROI phase per frame" panels
IMAGE_MIN_HEIGHT = 200         # px
SPLITTER_SAVE_DELAY_MS = 400
PLACEHOLDER_LEVEL = 0.2        # the empty frame's grey (levels 0..1)
NO_BURST_TEXT = "No burst yet"
NO_READ_BACK_TEXT = "Nothing read back yet"

# Who started the reference loop that is running (window.loop_owner; None
# while it is off). An action (test burst, background, lock-in ODMR sweep)
# starts the loop itself if it is off and stops it again when it ends; a
# loop started with "Run reference" is the user's and is left running.
LOOP_MANUAL = "manual"
LOOP_BURST = "burst"
LOOP_BACKGROUND = "background"
LOOP_SWEEP = "sweep"
LOOP_ACTIONS = (LOOP_BURST, LOOP_BACKGROUND, LOOP_SWEEP)
LOOP_ACTION_TEXT = {LOOP_BURST: "the test burst", LOOP_BACKGROUND: "the background",
                    LOOP_SWEEP: "the lock-in ODMR sweep"}
# Wait after an action has started the loop, before its first burst: at
# least LOOP_SETTLE_MIN_S and at least LOOP_SETTLE_PASSES passes of the
# looped sequence (a quarter-period pass is N x P), so the camera sees a
# steady reference (and start trigger) before it is configured.
LOOP_SETTLE_MIN_S = 0.05
LOOP_SETTLE_PASSES = 4

# The reference state indicator next to "Run reference": state -> colour.
REFERENCE_OFF = "off"
REFERENCE_MANUAL = "manual"
REFERENCE_ACTION = "action"
REFERENCE_ERROR = "error"
REFERENCE_STATE_COLORS = {REFERENCE_OFF: "#808080", REFERENCE_MANUAL: "#2e7d32",
                          REFERENCE_ACTION: "#1565c0", REFERENCE_ERROR: "#c62828"}
REFERENCE_STATE_TOOLTIP = (
    "State of the Pulse Streamer reference loop.\n"
    "Grey \"Reference: off\": no loop; the outputs are at their idle levels.\n"
    "Green \"Reference: running (manual)\": started with \"Run reference\"; it runs until "
    "you stop it, and bursts, backgrounds and sweeps leave it running as it is.\n"
    "Blue \"Reference: running (sweep / burst / background)\": started by that action "
    "because the reference was off; the action stops it again when it ends, fails or is "
    "stopped.\n"
    "Red \"Reference: error\": starting or stopping the loop failed, or another sequence "
    "replaced it; the line says what happened.\n"
    "While it runs, the line gives f_ref, the mode (normal, or quarter-period with the "
    "start-trigger divider N and offset t_off) and whether the MW chop is on.")


def loop_settle_s(pass_ns):
    """Settle time (s) after starting a loop whose pass is *pass_ns* long."""
    return max(LOOP_SETTLE_MIN_S, LOOP_SETTLE_PASSES * float(pass_ns) * 1e-9)


class LoopStartError(RuntimeError):
    """The reference loop could not be started (the message says why)."""


def cyclic_colormap():
    """(pyqtgraph ColorMap, name) for phase images: matplotlib's cyclic
    "twilight" if available, else an HSV hue circle."""
    try:
        return pg.colormap.get("twilight", source="matplotlib"), "twilight"
    except Exception:  # matplotlib missing or without twilight
        LOGGER.debug("No 'twilight' colour map; using HSV", exc_info=True)
    positions = np.linspace(0.0, 1.0, 13)
    colors = [tuple(int(round(255 * c)) for c in colorsys.hsv_to_rgb(h % 1.0, 1.0, 1.0))
              for h in positions]
    return pg.ColorMap(positions, colors), "hsv"


def _tipped(text, field):
    label = QLabel(text)
    label.setToolTip(field.toolTip())
    return label


class BurstWorker(QObject):
    """configure() + acquire_burst() + analysis, off the GUI thread.

    background=True: the burst is taken with the LED test module's
    modulation off (SignalGeneratorModulationMode Off; the amplitude is not
    written, the camera refuses anything below 1 %) and its DC level
    (offset) and frequency kept, since the C4's pixel offset depends on the
    DC light (Heliotis manual 3.6.1.2). If the camera can't switch the mode
    off, the driver uses the amplitude minimum and the background records
    the residual. The LED's previous settings (and with them ModulationMode
    On) are restored afterwards if it was on, also when the burst fails;
    the mode is read back before, during and after. The result is a
    background (per-pixel time means) instead of a burst to show."""

    finished = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, camera, settings, background=False, mw_chop=None, reference_loop=None,
                 loop_settle_s=0.0, sleep=time.sleep):
        super().__init__()
        self.camera = camera
        # Wait before configuring (the loop was just started for this burst).
        self.loop_settle_s = loop_settle_s
        self._sleep = sleep
        self.settings = settings
        self.background = background
        # The running Pulse Streamer pattern's record (or None), for metadata.
        self.reference_loop = reference_loop
        # The running MW chop (framework/mw_chop.MwChop) or None.
        self.mw_chop = mw_chop

    def _chop_running(self):
        return self.mw_chop is not None and self.mw_chop.active

    def _mw_record(self):
        return self.mw_chop.record() if self._chop_running() else chop.off_record()

    def run(self):
        try:
            if self.loop_settle_s > 0:
                self._sleep(self.loop_settle_s)
            result = self._background() if self.background else self._burst()
        except Exception as error:  # reported in the window, logged there
            LOGGER.debug("Test burst failed", exc_info=True)
            self.failed.emit(str(error) or repr(error))
            return
        self.finished.emit(result)

    def _burst(self):
        mw_record = self._mw_record()
        read_back = self.camera.configure(self.settings, context=chop.record_text(mw_record))
        burst = self.camera.acquire_burst(self.settings.fetch_timeout_s)
        mean_i, mean_q = analysis.frame_means(burst.i, burst.q)
        image_i, image_q = bgmod.time_means(burst.i, burst.q)
        return {
            "kind": "burst",
            "burst": burst, "read_back": read_back,
            "mean_i": mean_i, "mean_q": mean_q,
            "image_i": image_i, "image_q": image_q,
            "stats_i": analysis.channel_statistics(burst.i),
            "stats_q": analysis.channel_statistics(burst.q),
            "beat": analysis.fit_beat(mean_i, mean_q),
            "settings": self.settings,
            "mw_chop": mw_record,
            "reference_loop": self.reference_loop,
        }

    def _modulation_mode(self):
        reader = getattr(self.camera, "led_modulation_mode", None)
        if not callable(reader):
            return None
        try:
            return reader()
        except Exception as error:
            LOGGER.debug("ModulationMode not readable: %r", error)
            return None

    def _background(self):
        restore = self.settings.led
        settings = replace(self.settings, led=bgmod.background_led(restore))
        chop_running = self._chop_running()
        method = bgmod.background_method(chop_running, restore.enabled,
                                         fm=chop_running and self.mw_chop.fm)
        previous_mode = self._modulation_mode() if restore.enabled else None
        error = None
        read_back = {}
        mw_record = chop.off_record()
        gate_off = False
        try:
            if chop_running:
                # MW switch held off, reference (and laser) still running.
                self.mw_chop.gate_off()
                gate_off = True
            mw_record = self._mw_record()
            read_back = self.camera.configure(
                settings, context=f"background ({method}); {chop.record_text(mw_record)}")
            burst = self.camera.acquire_burst(settings.fetch_timeout_s)
        except Exception as exc:
            error = exc
        if gate_off:
            try:
                self.mw_chop.gate_on()
            except Exception as chop_error:
                LOGGER.error("Restoring the MW chop after the background failed: %r",
                             chop_error)
                if error is None:
                    error = RuntimeError(
                        f"Background taken, but the MW chop could not be restored: "
                        f"{chop_error}")
        restored_mode = None
        if restore.enabled:
            try:
                self.camera.set_led(restore)
                restored_mode = self._modulation_mode()
            except Exception as led_error:
                LOGGER.error("Restoring the LED settings after the background failed: %r",
                             led_error)
                if error is None:
                    error = RuntimeError(
                        f"Background taken, but the LED's modulation could not be "
                        f"restored: {led_error}")
        if restore.enabled:
            LOGGER.info("Lock-in background: LED ModulationMode %s before, %s during the "
                        "background burst, %s after restoring", previous_mode,
                        read_back.get("led_modulation_mode"), restored_mode)
        if error is not None:
            raise error
        return {
            "kind": "background",
            "background": bgmod.background_from(burst.i, burst.q, settings,
                                                read_back=read_back, method=method,
                                                mw_chop=mw_record),
            "method": method,
            "led_restored": restore.enabled,
            "previous_mode": previous_mode,
            "restored_mode": restored_mode,
            "settings": settings,
        }


class LockInCameraWindow(ConfirmCloseMixin, QMainWindow):

    # A burst worker thread started / ended (MainWindow registers it for
    # close safety, like an experiment's worker).
    burst_started = pyqtSignal()
    burst_ended = pyqtSignal()

    def __init__(self, hardware, experiment_running=None, parent=None, data_directory=None,
                 mw_power_dbm=None, preset_directory=None):
        super().__init__(parent)
        self.setWindowTitle("Lock-in Camera")
        self.hardware = hardware or {}
        self.camera = self.hardware.get("lockin_camera")
        self.pulse = self.hardware.get("pulse_streamer")
        self.reference_channel = (self.hardware.get("channels") or {}).get(REFERENCE_CHANNEL_NAME)
        self.start_channel = (self.hardware.get("channels") or {}).get(START_TRIGGER_CHANNEL_NAME)
        # The running loop's pattern (framework/lockin_reference.ReferenceLoop), or None.
        self.reference_pattern = None
        # Who started the running loop (LOOP_MANUAL, an action in
        # LOOP_ACTIONS), None while off; the last start/stop failure, or None.
        self.loop_owner = None
        self.loop_error = None
        # The action of the burst running now (LOOP_BURST / LOOP_BACKGROUND).
        self._burst_action = None
        # Waits after an action started the loop (tests replace it).
        self.loop_sleep = time.sleep
        # The reason the background was last reported stale (logged once
        # per change).
        self._stale_reason = None
        # Reference / input / recording trigger chosen before quarter-period
        # triggering forced them (restored when it is switched off).
        self._before_quarter = None
        self.microwave = self.hardware.get("microwave")
        # Analog outputs ("fmModulation": A0 -> SG386 MOD IN, FM mode).
        self.analog_channels = dict(self.hardware.get("analog_channels") or {})
        # The running MW chop (framework/mw_chop.MwChop), or None.
        self.mw_chop = None
        # Default MW power: the ODMR window's current MW power (a callable
        # returning dBm or None, or a number).
        self._mw_power_source = mw_power_dbm
        self._mw_power_edited = False
        self._experiment = experiment_running() if callable(experiment_running) else None
        self._thread = None
        self._worker = None
        self._close_after_burst = False
        self.last_result = None
        self.last_error = None
        # Per-pixel time means of a burst with the LED modulation off (Take background).
        self.background = None
        self.data_directory = Path(data_directory or _DEFAULT_DATA_DIRECTORY)
        self.last_saved_paths = None
        self._phase_colormap, self.phase_colormap_name = cyclic_colormap()
        defaults = getattr(self.camera, "defaults", None) or LockInSettings()
        # Presets (gui/lockin_presets.py): with *preset_directory* (the app)
        # the settings are written to _last.json on close and restored here.
        self.presets = LockInPresets(self, preset_directory)
        self._build(defaults)
        self._apply_led_limits()
        self._loop_timer = QTimer(self)
        self._loop_timer.setInterval(1000)
        self._loop_timer.timeout.connect(self._check_loop)
        self._loop_timer.start()
        self._update_controls()
        self.presets.restore_last()
        self.resize(1250, 820)

    # ------------------------------------------------------------------
    # layout
    # ------------------------------------------------------------------

    def _build(self, d: LockInSettings):
        central = QWidget()
        self.setCentralWidget(central)
        outer = QHBoxLayout(central)
        splitter = QSplitter()
        # Left controls | right display. Only a drag moves it: nothing in the
        # left column asks for more width when its text changes (long status
        # lines wrap, style.WrappingLabel), so a run never widens it.
        self.main_splitter = splitter
        outer.addWidget(splitter)

        # ---- left column: fixed top + scrolling controls ----
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(self.presets.row)
        self.burst_button = QPushButton("Test burst")
        self.burst_button.setMinimumHeight(36)
        self.burst_button.clicked.connect(self.start_burst)
        left_layout.addWidget(self.burst_button)
        self.status_label = style.wrapping_label(
            "Ready.", "What the window is doing, and the outcome of the last burst.")
        left_layout.addWidget(self.status_label)
        background_row = QHBoxLayout()
        self.take_background_button = QPushButton("Take background (modulation off)")
        self.take_background_button.setToolTip(
            "Take one burst with the settings below but the LED test module's modulation "
            "off (SignalGeneratorModulationMode Off): its DC level (Offset) and "
            "frequency stay, because the C4's pixel offset depends on the total DC light "
            "on each pixel (Heliotis manual 3.6.1.2). If the camera can't switch the "
            "mode off, the smallest amplitude it accepts is used and a warning says the "
            "background contains that residual modulation. The LED's previous settings "
            "are restored afterwards (also if the burst fails). The per-pixel time "
            "means of I and Q are kept as the background. Bursts taken with the same "
            "lock-in settings (reference, frequency, periods/frame, sensitivity, "
            "coupling) and the same LED DC level then also show I/Q minus the "
            "background, R and phase. Kept until cleared (also "
            "while the window is closed, until the app exits); not saved by itself.")
        self.take_background_button.clicked.connect(self.take_background)
        background_row.addWidget(self.take_background_button)
        self.clear_background_button = QPushButton("Clear background")
        self.clear_background_button.setToolTip(
            "Forget the background: no subtraction, R or phase until a new one is taken.")
        self.clear_background_button.clicked.connect(self.clear_background)
        background_row.addWidget(self.clear_background_button)
        left_layout.addLayout(background_row)
        self.background_label = style.muted(style.wrapping_label(NO_BACKGROUND_TEXT))
        self.background_label.setToolTip(
            "The background in use: when it was taken and with which lock-in settings "
            "(LED modulation off for it, DC level as shown).")
        left_layout.addWidget(self.background_label)
        self.background_warning = style.warning_style(style.wrapping_label())
        self.background_warning.setToolTip(
            "A background applies only to bursts with the same reference, frequency, "
            "periods per frame, sensitivity and coupling (External: also input and "
            "deviation) and the same LED DC level (on/off, offset; the pixel offset "
            "depends on the DC light). With other settings it is stale and not "
            "subtracted.")
        self.background_warning.hide()
        left_layout.addWidget(self.background_warning)

        content = QWidget()
        self.control_scroll_area, column = style.control_column(content)
        left_layout.addWidget(self.control_scroll_area, 1)

        # Lock-in section (folded at every launch, like every block here)
        self.lockin_section = CollapsibleSection("Lock-in")
        form = self.lockin_section.body_layout()
        self.reference_combo = QComboBox()
        self.reference_combo.addItems(REFERENCE_SOURCES)
        self.reference_combo.setCurrentText(d.reference_source)
        self.reference_combo.setToolTip(
            "Internal: the camera makes its own reference (LED test, checks without "
            "the Pulse Streamer). External: the camera locks to the square wave on "
            "the reference input (Pulse Streamer ch4 -> FI2). Without a signal there "
            "the camera waits and the burst times out.")
        self._reference_tooltip = self.reference_combo.toolTip()
        form.addRow(_tipped("Reference:", self.reference_combo), self.reference_combo)
        self.frequency_spin = style.double_spin(
            1.0, REFERENCE_MAX_HZ, 3, d.reference_frequency_hz, " Hz",
            "Reference (demodulation) frequency. Internal: 305 Hz - 135 kHz. External: "
            "the Pulse Streamer runs the whole-ns period closest to it, and the camera "
            "is set to that exact frequency. Default 1037 Hz: not a harmonic of 50/100 Hz "
            "mains or room light. Locked while the reference runs.")
        form.addRow(_tipped("Frequency:", self.frequency_spin), self.frequency_spin)
        self.reference_loop_button = QPushButton(self._loop_button_text())
        self.reference_loop_button.setCheckable(True)
        self.reference_loop_button.toggled.connect(self._on_loop_toggled)
        self.reference_loop_button.setToolTip(
            "Loop a 50 % square wave at the frequency above on the Pulse Streamer's "
            "lock-in reference channel (into the camera's FI2), until switched off. "
            "With quarter-period triggering it runs at 4 x the frequency, and the start "
            "trigger (\"lockInStartTrigger\" -> FI3) runs too. "
            "Other outputs stay at their levels (magnet relays held, MW switch LOW). "
            "While it runs, ODMR and Zero Field refuse to start.")
        self._loop_tooltip = self.reference_loop_button.toolTip()
        form.addRow(_tipped("Reference output:", self.reference_loop_button),
                    self.reference_loop_button)
        state_row = QWidget()
        state_layout = QHBoxLayout(state_row)
        state_layout.setContentsMargins(0, 0, 0, 0)
        self.reference_state_dot = QLabel("●")
        self.reference_state_dot.setToolTip(REFERENCE_STATE_TOOLTIP)
        state_layout.addWidget(self.reference_state_dot, 0, Qt.AlignmentFlag.AlignTop)
        self.reference_state_label = style.wrapping_label("Reference: off",
                                                          REFERENCE_STATE_TOOLTIP)
        state_layout.addWidget(self.reference_state_label, 1)
        form.addRow(state_row)
        self.reference_state = REFERENCE_OFF
        self.loop_label = style.muted(style.wrapping_label("Pulse Streamer reference: off"))
        self.loop_label.setToolTip("The reference the Pulse Streamer is looping, if any: "
                                   "exact frequency (1 / whole-ns period).")
        form.addRow(self.loop_label)
        self._build_mw_chop(form)
        self._build_quarter_period(form)
        self.n_periods_spin = style.int_spin(
            1, 100, d.n_periods, "",
            "Periods per frame (LockInTargetTimeConstantNPeriods): reference periods "
            "demodulated per frame. More = narrower filter, more signal, fewer frames "
            "per second (about f_ref / periods).")
        form.addRow(_tipped("Periods per frame:", self.n_periods_spin), self.n_periods_spin)
        self.frames_spin = style.int_spin(
            BURST_FRAMES_MIN, BURST_FRAMES_MAX, d.burst_frames, "",
            "Frames per burst (AcquisitionBurstFrameCount): even, 4-900. Each I+Q frame "
            "is about 1.1 MB over GigE (a 60-frame burst took ~0.95 s at the rig).")
        self.frames_spin.setSingleStep(2)
        form.addRow(_tipped("Frames:", self.frames_spin), self.frames_spin)
        self.sensitivity_spin = style.double_spin(
            0.0, 1.0, 3, d.sensitivity, "",
            "Sensitivity (LockInSensitivity, 0-1): fraction of each quarter period "
            "that is exposed. 0.05 is Heliotis's value for the S41U sensor; raise it "
            "only while the saturated fraction stays at 0.", step=0.01)
        form.addRow(_tipped("Sensitivity:", self.sensitivity_spin), self.sensitivity_spin)
        self.coupling_combo = QComboBox()
        self.coupling_combo.addItems(COUPLINGS)
        self.coupling_combo.setCurrentText(d.coupling)
        self.coupling_combo.setToolTip(
            "AC: the first period of each frame measures the background, which is "
            "subtracted (for a small modulation on a large background, as NV "
            "fluorescence; costs one period per frame). DC: no subtraction (the "
            "heliViewer LED starter setting).")
        form.addRow(_tipped("Coupling:", self.coupling_combo), self.coupling_combo)
        self.lockin_section.set_summary_provider(self._lockin_summary)
        column.addWidget(self.lockin_section)

        # Lock-in ODMR sweep (below the Lock-in card with the MW chop)
        self.sweep = LockInOdmrSweep(self)
        column.addWidget(self.sweep.section)

        # External reference section
        self.external_section = CollapsibleSection(
            "External reference")
        ext = self.external_section.body_layout()
        self.deviation_spin = style.int_spin(
            0, 100, d.expected_deviation_percent, " %",
            "Expected frequency deviation of the external reference "
            "(LockInExpectedFrequencyDeviation). Each quarter-period exposure is "
            "shortened by 1 / (1 + deviation), so smaller gives more signal. The Pulse "
            "Streamer clock is stable: 2 % is plenty.")
        ext.addRow(_tipped("Deviation:", self.deviation_spin), self.deviation_spin)
        self.input_combo = QComboBox()
        self.input_combo.addItems(REFERENCE_INPUTS)
        self.input_combo.setCurrentText(d.reference_input)
        self.input_combo.setToolTip(
            "Camera input of the external reference. FI2 is recommended by Heliotis "
            "and wired to Pulse Streamer ch4. RTIO6/7 only below 10 kHz.")
        self._input_tooltip = self.input_combo.toolTip()
        ext.addRow(_tipped("Input:", self.input_combo), self.input_combo)
        self.recording_combo = QComboBox()
        self.recording_combo.addItems(RECORDING_CHOICES)
        if d.recording_trigger and d.recording_trigger not in RECORDING_CHOICES:
            self.recording_combo.addItem(d.recording_trigger)   # from setupInfo.json
        self.recording_combo.setCurrentText(d.recording_trigger or RECORDING_OFF)
        self.recording_combo.setToolTip(
            "RecordingStart trigger (TriggerMode On, TriggerActivation RisingEdge). Off: "
            "recording starts right after the software trigger. FI2 / FI3: it starts at "
            "that input's first rising edge. FI2 carries the reference (Pulse Streamer "
            "\"lockInReference\"); FI3 the start trigger (\"lockInStartTrigger\", "
            f"D{self.start_channel if self.start_channel is not None else '?'}), which "
            "runs only with quarter-period triggering. Quarter-period triggering forces FI3.")
        self._recording_tooltip = self.recording_combo.toolTip()
        ext.addRow(_tipped("Recording trigger:", self.recording_combo), self.recording_combo)
        self.time_shift_spin = style.double_spin(
            TIME_SHIFT_MIN_US, TIME_SHIFT_MAX_US, 3, d.time_shift_us, " µs",
            "Advanced. LockInReferenceTimeShift: delays the camera's demodulation against "
            "the reference by this time, in µs (0-489.6). Shifts the lock-in phase by "
            "360° x shift x f_ref. Written at every configure (0 resets what an earlier "
            "session left). Leave at 0 unless you want to move the phase on purpose; a "
            "background taken with another shift is stale.")
        ext.addRow(_tipped("Reference time shift:", self.time_shift_spin), self.time_shift_spin)
        self.external_section.set_summary_provider(self._external_summary)
        column.addWidget(self.external_section)

        # LED test module section
        self.led_check = QCheckBox("On")
        self.led_check.setToolTip(
            "Drive the Heliotis LED test module from the camera's signal generator "
            "(commissioning). With the LED a little below the reference frequency, "
            "I and Q show a beat at f_ref - f_LED. Switched off when the window closes.")
        self.led_section = CollapsibleSection(
            "LED test module", checkbox=self.led_check)
        led = self.led_section.body_layout()
        self.led_frequency_spin = style.double_spin(
            1.0, REFERENCE_MAX_HZ, 3, d.reference_frequency_hz - 10.0, " Hz",
            "LED modulation frequency. 10 Hz below a 1037 Hz reference gives a 10 Hz "
            "beat (heliViewer starter: 9975 Hz against 10 kHz, 25 Hz).")
        led.addRow(_tipped("Frequency:", self.led_frequency_spin), self.led_frequency_spin)
        self.led_amplitude_spin = style.double_spin(
            0.0, 100.0, 1, 10.0, " %",
            "Peak-to-peak modulation amplitude, % of the LED's full range.")
        led.addRow(_tipped("Amplitude:", self.led_amplitude_spin), self.led_amplitude_spin)
        self.led_offset_spin = style.double_spin(
            0.0, 100.0, 1, 20.0, " %", "DC offset, % of the LED's full range.")
        led.addRow(_tipped("Offset:", self.led_offset_spin), self.led_offset_spin)
        self.expected_beat_label = style.muted(style.wrapping_label())
        self.expected_beat_label.setToolTip("f_ref - f_LED with the frequencies set above.")
        led.addRow(self.expected_beat_label)
        self.led_section.set_summary_provider(self._led_summary)
        column.addWidget(self.led_section)

        # Acquisition section
        self.acquisition_section = CollapsibleSection(
            "Acquisition")
        acq = self.acquisition_section.body_layout()
        self.timeout_spin = style.double_spin(
            0.5, 600.0, 1, d.fetch_timeout_s, " s",
            "Fetch timeout: how long a burst may take before giving up. With an "
            "External reference and no signal the camera waits, so this is how long "
            "until \"no reference on FI2?\" is reported.")
        acq.addRow(_tipped("Fetch timeout:", self.timeout_spin), self.timeout_spin)
        self.settle_spin = style.double_spin(
            0.0, 30.0, 1, d.settle_s, " s",
            "Wait after configuring, before the burst (Heliotis: 2.5 s, mainly for the "
            "LED generator to settle).")
        acq.addRow(_tipped("Settle:", self.settle_spin), self.settle_spin)
        self.blank_spin = style.int_spin(
            0, 100, d.blank_periods, "",
            "Blank periods per frame (LockInTargetBlankDurationNPeriods): periods "
            "without demodulation, to lower the frame rate without changing the "
            "filter.")
        acq.addRow(_tipped("Blank periods:", self.blank_spin), self.blank_spin)
        self.acquisition_section.set_summary_provider(
            lambda: f"Timeout {self.timeout_spin.value():g} s, settle "
                    f"{self.settle_spin.value():g} s, {self.blank_spin.value()} blank")
        column.addWidget(self.acquisition_section)
        column.addStretch(1)
        for section in (self.lockin_section, self.external_section, self.led_section,
                        self.acquisition_section):
            section.refresh_summary()
        for widget in (self.frequency_spin, self.led_frequency_spin):
            widget.valueChanged.connect(self._refresh_expected_beat)
        self.reference_combo.currentTextChanged.connect(self._update_controls)
        for widget in (self.frequency_spin, self.n_periods_spin, self.sensitivity_spin,
                       self.deviation_spin, self.time_shift_spin, self.frames_spin,
                       self.start_divider_spin):
            widget.valueChanged.connect(self._update_background_ui)
        # The MW chop holds the laser on during a burst (DC light).
        self.mw_chop_check.toggled.connect(self._update_background_ui)
        self.quarter_check.toggled.connect(self._update_background_ui)
        self.time_shift_spin.valueChanged.connect(self.external_section.refresh_summary)
        self.frequency_spin.valueChanged.connect(self._refresh_quarter_period)
        for combo in (self.coupling_combo, self.input_combo):
            combo.currentTextChanged.connect(self._update_background_ui)
        # The LED's DC level is compared too (the pixel offset depends on it).
        self.led_check.toggled.connect(self._update_background_ui)
        self.led_offset_spin.valueChanged.connect(self._update_background_ui)
        style.fit_column_width(self.control_scroll_area, content)
        splitter.addWidget(left)

        # ---- right: results, read-back, plot, image ----
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self.result_section = CollapsibleSection(
            "Last burst", summary_inline=True,
            tooltip="Show or hide the details of the last burst. Folded, the header line "
                    "shows frames, time, I/Q saturation and the mean R.")
        result_form = self.result_section.body_layout()
        self.result_labels = {}
        for key, text, tip in (
                ("burst", "Burst:", "Shape [frames, height, width] and the time from the "
                                    "software trigger to the data (burst + transfer)."),
                ("beat", "Beat:", "Beat of the frame means: fit of mean I + i·mean Q "
                                  "to a rotating phasor. In cycles per frame (measured) "
                                  "and in Hz using the frame rate shown, which is a "
                                  "nominal value with an External reference."),
                ("frame_rate", "Frame rate:", "Frames per second used for the beat in Hz. "
                                              "Internal: the camera's FrameRate. External: "
                                              "f_ref / periods per frame (+1 with AC), "
                                              "nominal: the rig showed frames slightly "
                                              "longer; not measured."),
                ("i", "I:", "Range, mean, saturated fraction (values at 0 or 1023) and "
                            "pixels stuck at a limit in every frame (likely defective)."),
                ("q", "Q:", "As for I."),
                ("r", "R:", "With a valid background: mean and percentiles over the image "
                            "of R = sqrt(dI² + dQ²), dI and dQ being the per-pixel time "
                            "means minus the background (counts).")):
            label = QLabel("—")
            label.setWordWrap(True)
            label.setToolTip(tip)
            self.result_labels[key] = label
            result_form.addRow(_tipped(text, label), label)
        save_row = QWidget()
        save_layout = QHBoxLayout(save_row)
        save_layout.setContentsMargins(0, 0, 0, 0)
        self.save_burst_button = QPushButton("Save burst")
        self.save_burst_button.setToolTip(
            "Save the last burst to data/c4_burst_<date_time>.tif: a multi-page float32 "
            "TIFF with I_mean, Q_mean and, with a valid background, I_bg, Q_bg, dI, dQ, R "
            "and phase (degrees); plus a .json with the page names, all lock-in and LED "
            "settings, the read-back, frame count, temperatures and the background's "
            "time and settings.")
        self.save_burst_button.clicked.connect(self.save_burst)
        save_layout.addWidget(self.save_burst_button)
        self.save_frames_check = QCheckBox("also save all frames")
        self.save_frames_check.setToolTip(
            "Also write every frame of I and of Q, as two multi-page 16-bit TIFFs "
            "(..._I_frames.tif, ..._Q_frames.tif; 10-bit values, page n = frame n). "
            "About 1.1 MB per frame.")
        save_layout.addWidget(self.save_frames_check)
        save_layout.addStretch(1)
        result_form.addRow(save_row)
        self.result_section.set_summary(NO_BURST_TEXT)
        right_layout.addWidget(self.result_section)

        self.readback_section = CollapsibleSection(
            "Read back from the camera", summary_inline=True,
            tooltip="Show or hide the values the camera reported at the last configure. "
                    "Folded, the header line shows reference, frame rate and settings.")
        readback_form = self.readback_section.body_layout()
        self.readback_labels = {}
        for key, text, tip in (
                ("reference", "Reference:", "LockInActualReferenceFrequency. Internal: the "
                                            "exact frequency. External: an UPPER LIMIT "
                                            "(target x (1 + deviation)), not a measurement: "
                                            "it can't show whether a reference is present."),
                ("frame_rate", "Frame rate:", "The camera's FrameRate; an upper limit with "
                                              "an External reference, as above."),
                ("settings", "Settings:", "Periods per frame, frames per burst, "
                                          "sensitivity, coupling, reference source and input, "
                                          "and the recording trigger as the camera reports "
                                          "them. Recording trigger on an input: the burst "
                                          "starts on that input's first rising edge "
                                          "(phase-locked when it carries the reference); "
                                          "off: right after the software trigger. "
                                          "\"(requested)\": the camera's value could not be "
                                          "read, the requested one is shown."),
                ("temperature", "Temperature:", "DeviceTemperature per location (the fixed "
                                                "pattern depends on it)."),
                ("camera", "Camera:", "Model, sensor, serial and firmware.")):
            label = QLabel("—")
            label.setWordWrap(True)
            label.setToolTip(tip)
            self.readback_labels[key] = label
            readback_form.addRow(_tipped(text, label), label)
        self.readback_labels["camera"].setText(self._camera_text())
        self.readback_section.set_summary(NO_READ_BACK_TEXT)
        right_layout.addWidget(self.readback_section)

        self.means_plot = pg.PlotWidget()
        self.means_plot.setToolTip("Full-frame mean of I and Q for each frame of the last burst.")
        self.means_plot.addLegend()
        self.means_plot.setLabel("bottom", "frame")
        self.means_plot.setLabel("left", "frame mean (10-bit counts)")
        self.mean_i_curve = self.means_plot.plot([], [], pen="c", symbol="o", symbolSize=4, name="I")
        self.mean_q_curve = self.means_plot.plot([], [], pen="m", symbol="s", symbolSize=4, name="Q")
        self.means_plot.setMinimumHeight(PLOT_MIN_HEIGHT)
        # Per-frame ROI phase, and its magnitude on a separate plot below
        # (one y-axis per plot), sharing the frame axis.
        self.roi_phase_plot = pg.PlotWidget()
        self.roi_phase_plot.setToolTip(
            "Per frame of the last burst: phase atan2(dQ, dI) of the ROI means of "
            "dI = I - I_bg and dQ = Q - Q_bg, in degrees, wrapped to -180..180.")
        self.roi_phase_plot.setLabel("left", "ROI phase (°)")
        self.roi_phase_plot.setYRange(-180, 180, padding=0.05)
        self.roi_phase_curve = self.roi_phase_plot.plot([], [], pen="y", symbol="o",
                                                        symbolSize=4)
        self.roi_phase_plot.setMinimumHeight(ROI_PLOT_MIN_HEIGHT)
        self.roi_magnitude_plot = pg.PlotWidget()
        self.roi_magnitude_plot.setToolTip(
            "Per frame of the last burst: magnitude sqrt(dI^2 + dQ^2) of the ROI-mean "
            "vector (dI, dQ), in counts (not the ROI mean of R).")
        self.roi_magnitude_plot.setLabel("left", "ROI magnitude (counts)")
        self.roi_magnitude_plot.setLabel("bottom", "frame")
        self.roi_magnitude_plot.setXLink(self.roi_phase_plot)
        self.roi_magnitude_curve = self.roi_magnitude_plot.plot([], [], pen="g", symbol="o",
                                                                symbolSize=4)
        self.roi_magnitude_plot.setMinimumHeight(ROI_PLOT_MIN_HEIGHT)
        self.frame_plot_combo = QComboBox()
        self.frame_plot_combo.addItems(FRAME_PLOT_KINDS)
        self.frame_plot_combo.setToolTip(
            f"Per-frame plot of the last burst. \"{FRAME_PLOT_MEANS}\": full-frame mean "
            f"of I and Q. \"{FRAME_PLOT_ROI_PHASE}\": per frame, the ROI means of "
            "dI = I - I_bg and dQ = Q - Q_bg give the phase atan2(dQ, dI) in degrees "
            "(top) and the magnitude sqrt(dI^2 + dQ^2) in counts (below); needs a valid "
            "background and the ROI rectangle of the Lock-in ODMR sweep. Use it to see "
            "whether the lock-in phase drifts or jumps during a burst.")
        self.frame_plot_combo.currentTextChanged.connect(self._show_frame_plot)
        frame_panel = QWidget()
        frame_layout = QVBoxLayout(frame_panel)
        frame_layout.setContentsMargins(0, 0, 0, 0)
        frame_row = QHBoxLayout()
        frame_row.addWidget(_tipped("Frame plot:", self.frame_plot_combo))
        frame_row.addWidget(self.frame_plot_combo, 1)
        frame_layout.addLayout(frame_row)
        frame_layout.addWidget(self.means_plot, 1)
        frame_layout.addWidget(self.roi_phase_plot, 1)
        frame_layout.addWidget(self.roi_magnitude_plot, 1)
        self.roi_phase_plot.hide()
        self.roi_magnitude_plot.hide()
        self.sweep.roi_changed.connect(self._update_roi_frames)
        self.sweep.plot.setMinimumHeight(PLOT_MIN_HEIGHT)
        plots = QSplitter()
        plots.setChildrenCollapsible(False)
        plots.addWidget(frame_panel)
        plots.addWidget(self.sweep.plot_widget)
        plots.setStretchFactor(0, 1)
        plots.setStretchFactor(1, 1)
        plots.setSizes([500, 500])
        self.plots_splitter = plots

        image_panel = QWidget()
        image_layout = QVBoxLayout(image_panel)
        image_layout.setContentsMargins(0, 0, 0, 0)
        image_row = QHBoxLayout()
        self.image_combo = QComboBox()
        self.image_combo.addItems(analysis.IMAGE_KINDS + bgmod.BACKGROUND_KINDS)
        self.image_combo.setToolTip(
            "Image of the last burst. I / Q: time means. Amplitude / Phase: of the time "
            "means about the nominal offset 512 (the fixed pattern shows). Beat RMS: "
            "the AC part with each pixel's time mean removed (the LED beat). "
            "I/Q - background, R and phase atan2(dQ, dI): the time means minus the "
            "background (need a valid background). Phases use a cyclic colour map, "
            "-180..180°.")
        self.image_combo.currentTextChanged.connect(self._show_image)
        image_row.addWidget(_tipped("Image:", self.image_combo))
        image_row.addWidget(self.image_combo, 1)
        self.colormap_combo = QComboBox()
        populate_colormap_combo(
            self.colormap_combo,
            tooltip=("Colour map of the burst image. Display only; applied at "
                     "once and remembered for this window."))
        select_colormap(self.colormap_combo, load_view_colormap(LOCKIN_VIEW_KEY))
        self.colormap_combo.currentTextChanged.connect(self._on_colormap_changed)
        image_row.addWidget(_tipped("Colormap:", self.colormap_combo))
        image_row.addWidget(self.colormap_combo, 1)
        image_layout.addLayout(image_row)
        self.image_view = pg.ImageView(name="LockInImage")
        self.image_view.setMinimumHeight(IMAGE_MIN_HEIGHT)
        self.image_view.setToolTip("The selected image of the last burst (x right, y down).")
        # pyqtgraph's own buttons: tooltips per the GUI rules.
        self.image_view.ui.roiBtn.setToolTip(
            "Show a region of interest on the image and plot its mean (pyqtgraph).")
        self.image_view.ui.menuBtn.setToolTip(
            "pyqtgraph's normalization options for the image (display only).")
        image_layout.addWidget(self.image_view, 1)
        self.image_view.setColorMap(colormap_for(self.colormap_combo.currentText()))
        # An empty sensor-sized frame until data arrive, so the ROI rectangle
        # has a place to sit (before the levels section watches the histogram).
        self._show_placeholder_image()
        self._colormap_tooltip = self.colormap_combo.toolTip()
        # Colour range of the image (display only; gui/widgets/image_levels.py).
        self.levels_section = ImageLevelsSection(
            LOCKIN_VIEW_KEY,
            apply_levels=lambda low, high: self.image_view.setLevels(low, high),
            histogram=self.image_view.getHistogramWidget().item,
            decimals=4, remember_expanded=False)
        image_layout.addWidget(self.levels_section)

        # Plots above, image below; the boundary can be dragged (remembered).
        self.display_splitter = QSplitter(Qt.Orientation.Vertical)
        self.display_splitter.setObjectName("lockinDisplaySplitter")
        self.display_splitter.setChildrenCollapsible(False)
        self.display_splitter.setToolTip(
            "Drag the boundary between the plots and the image to share the height; "
            "the position is remembered.")
        self.display_splitter.addWidget(plots)
        self.display_splitter.addWidget(image_panel)
        self.display_splitter.setStretchFactor(0, 2)
        self.display_splitter.setStretchFactor(1, 3)
        self.display_splitter.setSizes([400, 600])
        stored = load_layout_state(DISPLAY_SPLITTER_KEY)
        if stored is not None:
            try:
                self.display_splitter.restoreState(stored)
            except TypeError:
                LOGGER.debug("Stored splitter state not usable: %r", stored)
        self._splitter_save_timer = QTimer(self)
        self._splitter_save_timer.setSingleShot(True)
        self._splitter_save_timer.setInterval(SPLITTER_SAVE_DELAY_MS)
        self._splitter_save_timer.timeout.connect(self.save_splitter_state)
        self.display_splitter.splitterMoved.connect(
            lambda *_: self._splitter_save_timer.start())
        right_layout.addWidget(self.display_splitter, 1)
        # Opened blocks never make the window taller than the screen: the
        # right column scrolls instead.
        self.right_scroll_area = QScrollArea()
        self.right_scroll_area.setObjectName("lockinRightScrollArea")
        self.right_scroll_area.setWidgetResizable(True)
        self.right_scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.right_scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.right_scroll_area.setWidget(right)
        splitter.addWidget(self.right_scroll_area)
        splitter.setStretchFactor(1, 1)
        self._refresh_expected_beat()
        self._update_background_ui()
        self.sweep.restore_roi()

    def save_splitter_state(self):
        """Remember the plots / image boundary (UI-state store, layout only)."""
        save_layout_state(DISPLAY_SPLITTER_KEY, self.display_splitter.saveState())

    def _show_placeholder_image(self):
        """An empty (zero) frame of the camera's size, shown until the first
        image, so the ROI rectangle is drawn on a sensor-sized area."""
        height, width = self.sweep._image_shape()
        # Dark grey on the black view background, so the sensor's extent shows.
        self.image_view.setImage(np.full((width, height), PLACEHOLDER_LEVEL, dtype=np.float32),
                                 autoLevels=False, levels=(0.0, 1.0), autoRange=True)

    def _lockin_summary(self):
        text = (f"{self.reference_combo.currentText()} {self.frequency_spin.value():g} Hz, "
                f"{self.n_periods_spin.value()} periods, {self.frames_spin.value()} frames, "
                f"sensitivity {self.sensitivity_spin.value():g}, "
                f"{self.coupling_combo.currentText()}")
        if self.quarter_check.isChecked():
            text += ", quarter-period"
        if self.reference_loop_button.isChecked():
            running = self.mw_chop is not None and self.mw_chop.active
            text += "; reference + MW chop running" if running else "; reference running"
            if self.loop_owner in LOOP_ACTIONS:
                text += f" (for {LOOP_ACTION_TEXT[self.loop_owner]})"
        elif self.reference_state == REFERENCE_ERROR:
            text += "; reference error"
        return text

    def _build_mw_chop(self, form):
        """The "MW chop" section under "Reference output" (folded)."""
        self.mw_chop_check = QCheckBox("On")
        self.mw_chop_check.setToolTip(
            "Modulate the microwave with the reference: while \"Run reference\" runs, "
            "the SG386 is at the frequency and power below with RF on, and the MW is "
            "modulated at the reference frequency as chosen under \"Modulation\" (on/off "
            "chop, or FM between two slopes), so the camera demodulates the ODMR signal. "
            "The laser gate is held on for the whole pattern, as during a CW ODMR frame. "
            "Use an External reference. Stopping the reference switches RF off, the "
            "SG386 modulation off (MODL 0) and the MW switch LOW. Can't be changed while "
            "the reference runs.")
        self.mw_chop_section = CollapsibleSection(
            "MW modulation", checkbox=self.mw_chop_check, summary_inline=True)
        body = self.mw_chop_section.body_layout()
        self._mw_body = body
        self.mw_mode_combo = QComboBox()
        self.mw_mode_combo.addItems([chop.MODE_TEXT[chop.MODE_CHOP],
                                     chop.MODE_TEXT[chop.MODE_FM]])
        self._mw_mode_tooltip = (
            "How the microwave is modulated at the reference frequency f_ref.\n"
            "MW on/off chop: the SG386 runs CW and the MW switch (ch \"MW\") is on for "
            "half of each period; the signal is the ODMR contrast S(f) (a dip).\n"
            "FM between two slopes: the MW switch stays on and the Pulse Streamer's analog "
            "output A0 (\"fmModulation\", wired to the SG386's rear-panel MOD IN, "
            "+-1 V = full-scale deviation) steps between +V_fm and -V_fm every half "
            "period; the SG386 runs external DC FM (TYPE FM, MFNC external, COUP DC, "
            "FDEV = deviation x 1 V / V_fm, MODL 1). The carrier alternates between "
            "f + deviation and f - deviation, so the camera demodulates "
            "S(f + deviation) - S(f - deviation): zero at the line centre, opposite signs "
            "on the two sides (a dispersive curve), and the common-mode fluctuation of the "
            "NV signal (laser intensity, pointing) cancels within each period. Afterwards "
            "(stop, end of a test burst / background / sweep that started it, failure, "
            "window closed, an experiment, the chop mode, app exit) the SG386 modulation "
            "is switched off (MODL 0). Locked while the reference runs.")
        self.mw_mode_combo.setToolTip(self._mw_mode_tooltip)
        body.addRow(_tipped("Modulation:", self.mw_mode_combo), self.mw_mode_combo)
        self.fm_deviation_spin = style.double_spin(
            0.001, 64.0, 3, fmmod.DEFAULT_DEVIATION_HZ / 1e6, " MHz",
            "FM lock-in: the peak frequency deviation, in MHz: the carrier is "
            "f + deviation in one half period and f - deviation in the other, so "
            "the signal is S(f + deviation) - S(f - deviation). About half the ODMR line "
            "width puts the two halves on the line's two steepest slopes. Default 8.061 "
            "MHz. The SG386 is set to FDEV = deviation x (1 V / V_fm), its deviation at "
            "+-1 V on MOD IN; that must not exceed the SG386's limit at the carrier "
            "(16 MHz for 1.51875-3.0375 GHz, SG380 manual Table 11), checked before "
            "anything is sent. Locked while the reference runs.", step=0.1)
        body.addRow(_tipped("FM deviation:", self.fm_deviation_spin), self.fm_deviation_spin)
        self.fm_amplitude_spin = style.double_spin(
            0.0, fmmod.AMPLITUDE_MAX_V, 3, fmmod.DEFAULT_AMPLITUDE_V, " V",
            "FM lock-in: the Pulse Streamer A0 level V_fm, in V: A0 is +V_fm in the first "
            "half of each reference period and -V_fm in the second (0 V for a background), "
            "into the SG386's rear-panel MOD IN (BNC, 100 kΩ; +-1 V = full-scale "
            "deviation). Range 0-1 V (0 V is refused: no modulation); default 1.0 V. Check "
            "the A0 amplitude into the SG386's high-impedance input on a scope first: the "
            "deviation scales with the voltage that actually arrives. Locked while the "
            "reference runs.", step=0.05)
        body.addRow(_tipped("V_fm:", self.fm_amplitude_spin), self.fm_amplitude_spin)
        self.mw_frequency_spin = style.double_spin(
            chop.MW_FREQUENCY_MIN_HZ / 1e9, chop.MW_FREQUENCY_MAX_HZ / 1e9, 6,
            chop.DEFAULT_MW_FREQUENCY_HZ / 1e9, " GHz",
            "SG386 CW frequency while the MW chop runs, in GHz (e.g. an ODMR dip). "
            "Default 2.871354 GHz. Set when the reference starts; locked while it runs.",
            step=0.001)
        body.addRow(_tipped("MW frequency:", self.mw_frequency_spin), self.mw_frequency_spin)
        self.mw_power_spin = style.double_spin(
            chop.MW_POWER_MIN_DBM, chop.MW_POWER_MAX_DBM, 1, self._default_mw_power(), " dBm",
            "SG386 output power while the MW chop runs, in dBm. Defaults to the ODMR "
            "window's current MW power (-10 dBm if that window was not opened). The "
            "switch gates the MW; this power stays constant. Locked while the reference "
            "runs.")
        self.mw_power_spin.valueChanged.connect(self._on_mw_power_edited)
        body.addRow(_tipped("MW power:", self.mw_power_spin), self.mw_power_spin)
        self.mw_phase_combo = QComboBox()
        self.mw_phase_combo.addItems(["0° (MW on while reference high)",
                                      "180° (MW on while reference low)"])
        self.mw_phase_combo.setToolTip(
            "Phase of the modulation against the reference square wave. MW chop: 0°: MW "
            "on during the reference's high half period; 180°: during its low half. FM: "
            "0°: f + deviation (A0 +V_fm) during the reference's high half; 180°: "
            "f - deviation. Swapping it flips the sign of the demodulated signal (phase "
            "+180°), a check that a signal comes from the MW. Locked while the reference "
            "runs.")
        body.addRow(_tipped("Phase:", self.mw_phase_combo), self.mw_phase_combo)
        self.mw_chop_section.set_summary_provider(self._mw_chop_summary)
        for widget in (self.mw_frequency_spin, self.mw_power_spin, self.fm_deviation_spin,
                       self.fm_amplitude_spin):
            widget.valueChanged.connect(self.mw_chop_section.refresh_summary)
        self.mw_phase_combo.currentIndexChanged.connect(self.mw_chop_section.refresh_summary)
        self.mw_mode_combo.currentIndexChanged.connect(self._on_mw_mode_changed)
        self._show_fm_rows()
        self.mw_chop_check.toggled.connect(self._update_controls)
        form.addRow(self.mw_chop_section)
        self.mw_chop_section.refresh_summary()

    def _build_quarter_period(self, form):
        """The "Triggering" section under "Reference output" (folded): the
        quarter-period checkbox in its header, the start trigger's divider N
        and offset t_off, and what the Pulse Streamer will run."""
        start = "?" if self.start_channel is None else self.start_channel
        ref = "?" if self.reference_channel is None else self.reference_channel
        self.quarter_check = QCheckBox(QUARTER_PERIOD_LABEL)
        self._quarter_tooltip = (
            "Slip-free, deterministic lock-in phase (verified in heliViewer, 2026-12-22). "
            f"On: the Pulse Streamer's reference output (\"lockInReference\", D{ref} -> "
            "camera FI2) runs at 4 x f_ref, and the camera divides it by 4 "
            "(LockInReferenceFrequencyScaler = DivideBy4), so it makes no frequency of its "
            "own and the demodulation does not slip. A start trigger "
            f"(\"lockInStartTrigger\", D{start} -> camera FI3, RecordingStart, rising "
            "edge) starts every recording at the same point of the pattern, so every burst "
            "starts in the same quadrant. The camera target stays 1 x f_ref; P = 1/f_ref "
            "is rounded to a multiple of 4 ns. Forces an External reference on FI2 and the "
            "recording trigger FI3. Changing it while the reference runs restarts the "
            "reference and makes the background stale. Not while a sweep or burst runs.")
        self.quarter_check.setToolTip(self._quarter_tooltip)
        self.quarter_section = CollapsibleSection(
            "Triggering", checkbox=self.quarter_check, summary_inline=True,
            tooltip="Show or hide the quarter-period triggering settings.")
        body = self.quarter_section.body_layout()
        self.start_divider_spin = style.int_spin(
            START_TRIGGER_DIVIDER_MIN, START_TRIGGER_DIVIDER_MAX,
            START_TRIGGER_DIVIDER_DEFAULT, "",
            f"Start-trigger divider N ({START_TRIGGER_DIVIDER_MIN}-"
            f"{START_TRIGGER_DIVIDER_MAX}, default {START_TRIGGER_DIVIDER_DEFAULT}): the "
            f"start trigger on D{start} (-> camera FI3) is a 50 % square wave with a period "
            "of N reference periods, and one pass of the looped pattern is N x P long. The "
            "reference on FI2 runs at 4 x f_ref meanwhile. Only with quarter-period "
            "triggering; locked while the reference runs.")
        body.addRow(_tipped("Start-trigger divider N:", self.start_divider_spin),
                    self.start_divider_spin)
        self.start_offset_spin = style.double_spin(
            0.0, 1_000_000.0, 3, START_TRIGGER_OFFSET_DEFAULT_NS / 1000.0, " µs",
            f"Start-trigger offset t_off in µs (default "
            f"{START_TRIGGER_OFFSET_DEFAULT_NS / 1000:g} µs): delay of the start "
            f"trigger's rising edge on D{start} (-> camera FI3) after the pattern's start, "
            "so it never coincides with an edge of the 4 x f_ref reference on FI2. Refused "
            "within 5 µs of a reference edge or at P/2 or more. Rounded to whole ns. Only "
            "with quarter-period triggering; locked while the reference runs.", step=1.0)
        body.addRow(_tipped("Start-trigger offset:", self.start_offset_spin),
                    self.start_offset_spin)
        self.quarter_info_label = style.muted(style.wrapping_label())
        self.quarter_info_label.setToolTip(
            "What the Pulse Streamer runs with these settings: P (a multiple of 4 ns) and "
            "the exact f_ref, the 4 x f_ref reference, the start trigger's period and "
            "offset, or why the settings can't be used.")
        body.addRow(self.quarter_info_label)
        self.quarter_section.set_summary_provider(self._quarter_summary)
        for widget in (self.start_divider_spin, self.start_offset_spin):
            widget.valueChanged.connect(self._refresh_quarter_period)
        self.quarter_check.toggled.connect(self._on_quarter_toggled)
        form.addRow(self.quarter_section)

    def quarter_settings(self) -> QuarterPeriodSettings:
        return QuarterPeriodSettings(
            enabled=self.quarter_check.isChecked(),
            divider=self.start_divider_spin.value(),
            offset_ns=int(round(self.start_offset_spin.value() * 1000.0)))

    def quarter_period_unavailable(self):
        """Why quarter-period triggering can't be used here, or None."""
        if self.pulse is None or not hasattr(self.pulse, "start_loop"):
            return "No Pulse Streamer connected."
        return refmod.quarter_period_unavailable(self.hardware.get("channels"))

    def _quarter_summary(self):
        q = self.quarter_settings()
        if not q.enabled:
            return "Off"
        return f"On: N {q.divider}, t_off {q.offset_ns / 1000:g} µs"

    def _quarter_problem(self):
        """Why the quarter-period settings in the form can't be used, or None."""
        q = self.quarter_settings()
        try:
            period = quarter_period_ns(self.frequency_spin.value())
        except ValueError as error:
            return str(error)
        return start_trigger_problem(period, q.divider, q.offset_ns)

    def _refresh_quarter_period(self, *_):
        if not hasattr(self, "quarter_info_label"):
            return
        q = self.quarter_settings()
        reason = self.quarter_period_unavailable()
        problem = self._quarter_problem()
        if reason:
            text = f"Not available: {reason}"
        elif problem:
            text = f"⚠ {problem}"
        else:
            period = quarter_period_ns(self.frequency_spin.value())
            pattern = refmod.build_reference_loop(
                period, self.reference_channel, quarter=replace(q, enabled=True),
                start_channel=self.start_channel)
            text = pattern.text()
        self.quarter_info_label.setText(text)
        self.quarter_section.refresh_summary()

    def _on_quarter_toggled(self, checked):
        """Force (or restore) the reference, input and recording trigger;
        with the reference running, restart it in the new mode."""
        unavailable = self.quarter_period_unavailable() if checked else None
        if self.sweep_running() or self.burst_running() or unavailable:
            # The checkbox is disabled then; refuse a programmatic change
            # before anything is forced.
            self.quarter_check.blockSignals(True)
            self.quarter_check.setChecked(not checked)
            self.quarter_check.blockSignals(False)
            self.status_label.setText(
                f"Quarter-period triggering not available: {unavailable}" if unavailable else
                "Quarter-period triggering can't be changed while a sweep or burst runs.")
            return
        if checked:
            self._before_quarter = (self.reference_combo.currentText(),
                                    self.input_combo.currentText(),
                                    self.recording_combo.currentText())
            self.reference_combo.setCurrentText("External")
            self.input_combo.setCurrentText(QUARTER_PERIOD_REFERENCE_INPUT)
            self.recording_combo.setCurrentText(QUARTER_PERIOD_RECORDING_INPUT)
        elif self._before_quarter is not None:
            reference, reference_input, recording = self._before_quarter
            self._before_quarter = None
            self.reference_combo.setCurrentText(reference)
            self.input_combo.setCurrentText(reference_input)
            self.recording_combo.setCurrentText(recording)
        mode = "on" if checked else "off"
        LOGGER.info("Quarter-period triggering %s", mode)
        if self.reference_loop_button.isChecked():
            self.stop_reference()
            restarted = self.start_reference()
            text = (f"Quarter-period triggering {mode}: reference "
                    + ("restarted" if restarted else "stopped (restart failed)"))
            if self.background is not None:
                text += "; the background is stale, take a new one"
            self.status_label.setText(text + ".")
        elif self.background is not None:
            self.status_label.setText(f"Quarter-period triggering {mode}: the background is "
                                      "stale, take a new one.")
        self._refresh_quarter_period()
        self._update_controls()

    def _default_mw_power(self):
        source = self._mw_power_source
        try:
            value = source() if callable(source) else source
        except Exception as error:
            LOGGER.debug("ODMR MW power not available: %r", error)
            value = None
        if isinstance(value, (int, float)):
            return float(value)
        return chop.DEFAULT_MW_POWER_DBM

    def _on_mw_power_edited(self, *_):
        if not getattr(self, "_setting_mw_power", False):
            self._mw_power_edited = True

    def refresh_mw_power_default(self):
        """Follow the ODMR window's MW power until the user edits it here
        (not while the MW chop runs)."""
        if self._mw_power_edited or self.mw_chop is not None:
            return
        self._setting_mw_power = True
        try:
            self.mw_power_spin.setValue(self._default_mw_power())
        finally:
            self._setting_mw_power = False

    def mw_mode(self):
        """chop.MODE_CHOP or chop.MODE_FM, as selected."""
        return chop.MODES[self.mw_mode_combo.currentIndex()]

    def set_mw_mode(self, mode):
        self.mw_mode_combo.setCurrentIndex(chop.MODES.index(mode))

    def mw_chop_settings(self):
        return chop.MwChopSettings(
            enabled=self.mw_chop_check.isChecked(),
            frequency_hz=round(self.mw_frequency_spin.value() * 1e9, 3),
            power_dbm=self.mw_power_spin.value(),
            phase_deg=chop.PHASES_DEG[self.mw_phase_combo.currentIndex()],
            mode=self.mw_mode(),
            fm_deviation_hz=round(self.fm_deviation_spin.value() * 1e6, 3),
            fm_amplitude_v=self.fm_amplitude_spin.value())

    def fm_unavailable(self):
        """Why the FM mode can't be used with this hardware, or None."""
        return (self._mw_chop_unavailable()
                or chop.fm_unavailable_reason(self.microwave, self.analog_channels))

    def _show_fm_rows(self):
        fm = self.mw_mode() == chop.MODE_FM
        for widget in (self.fm_deviation_spin, self.fm_amplitude_spin):
            self._mw_body.setRowVisible(widget, fm)

    def _on_mw_mode_changed(self, *_):
        self._show_fm_rows()
        self.mw_chop_section.refresh_summary()
        self._update_controls()

    def _update_fm_item(self):
        """The FM entry is disabled (tooltip: why) without the hardware or
        the "fmModulation" analog channel."""
        reason = self.fm_unavailable()
        item = self.mw_mode_combo.model().item(chop.MODES.index(chop.MODE_FM))
        item.setEnabled(reason is None)
        item.setToolTip(f"Not available: {reason}" if reason else
                        "FM between two slopes: see the Modulation tooltip.")
        if reason is not None and self.mw_mode() == chop.MODE_FM:
            self.set_mw_mode(chop.MODE_CHOP)
        self.mw_mode_combo.setToolTip(
            self._mw_mode_tooltip + (f"\n\nFM not available: {reason}" if reason else ""))

    def modulation_expected(self):
        """"chop" / "fm" if a burst with the current settings runs under the
        MW modulation (as laser_expected()), else None."""
        if self.mw_chop is not None and self.mw_chop.active:
            return self.mw_chop.settings.mode
        if not self.laser_expected():
            return None
        return self.mw_mode()

    def _mw_chop_summary(self):
        if not self.mw_chop_check.isChecked():
            return "Off"
        settings = self.mw_chop_settings()
        text = settings.text()
        if self.mw_chop is not None and self.mw_chop.active:
            return f"Running: {text}"
        return f"On: {text}"

    def _mw_chop_unavailable(self):
        return chop.unavailable_reason(self.microwave, self.pulse,
                                       self.hardware.get("channels"))

    def laser_on_now(self):
        """The laser gate is held on by a running MW chop."""
        return bool(self.mw_chop is not None and self.mw_chop.active
                    and self.mw_chop.laser_channel is not None)

    def laser_expected(self):
        """The laser gate is held on during a burst with the current
        settings: MW chop ticked (and possible) and a laser channel. A burst
        starts the loop with the chop itself when it is off, so this does
        not depend on whether the loop runs right now."""
        if self.mw_chop is not None and self.mw_chop.active:
            return self.laser_on_now()
        if not self.mw_chop_check.isChecked() or self._mw_chop_unavailable() is not None:
            return False
        if not self.loop_possible():
            return False
        channels = self.hardware.get("channels") or {}
        return channels.get(refmod.LASER_CHANNEL_NAME) is not None

    def loop_possible(self):
        """A Pulse Streamer and a "lockInReference" channel: the window can
        loop the reference."""
        return (self.pulse is not None and self.reference_channel is not None
                and hasattr(self.pulse, "start_reference_loop"))

    def _apply_led_limits(self):
        """Clamp the LED spin boxes to the camera's node ranges (read at
        connect), so e.g. the amplitude can't go below the camera's 1 %."""
        limits = getattr(self.camera, "led_limits", None) or {}
        for name, spin in (("amplitude_percent", self.led_amplitude_spin),
                           ("offset_percent", self.led_offset_spin),
                           ("frequency_hz", self.led_frequency_spin)):
            limit = limits.get(name)
            if limit is None:
                continue
            spin.setRange(limit.minimum, limit.maximum)
            if limit.increment:
                spin.setSingleStep(limit.increment)
            unit = LED_FIELD_TEXT[name][1]
            spin.setToolTip(f"{spin.toolTip()} Camera range {limit.minimum:g}-"
                            f"{limit.maximum:g} {unit} ({LED_NODES[name]}).")

    def _loop_button_text(self):
        channel = "?" if self.reference_channel is None else self.reference_channel
        return f"Run reference on ch{channel}"

    def _camera_text(self):
        identity = getattr(self.camera, "identity", None) or {}
        if not identity:
            return "not connected"
        parts = [str(identity.get(k)) for k in ("model", "sensor") if identity.get(k)]
        if identity.get("serial"):
            parts.append(f"SN {identity['serial']}")
        if identity.get("firmware"):
            parts.append(f"fw {identity['firmware']}")
        return ", ".join(parts)

    def _external_summary(self):
        recording = self.recording_combo.currentText()
        return (f"{self.input_combo.currentText()}, deviation {self.deviation_spin.value()} %, "
                f"recording trigger {'off' if recording == RECORDING_OFF else recording}")

    def _led_summary(self):
        if not self.led_check.isChecked():
            return "Off"
        return (f"{self.led_frequency_spin.value():g} Hz, amplitude "
                f"{self.led_amplitude_spin.value():g} %, offset {self.led_offset_spin.value():g} %")

    def _effective_reference_hz(self):
        loop = getattr(self.pulse, "loop", None)
        if self.reference_combo.currentText() == "External" and loop:
            return loop_reference_hz(loop)
        return self.frequency_spin.value()

    def _refresh_expected_beat(self, *_):
        beat = self._effective_reference_hz() - self.led_frequency_spin.value()
        self.expected_beat_label.setText(f"Expected beat f_ref − f_LED: {beat:+.3f} Hz")

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------

    def get_settings(self) -> LockInSettings:
        recording = self.recording_combo.currentText()
        settings = LockInSettings(
            reference_source=self.reference_combo.currentText(),
            reference_frequency_hz=self.frequency_spin.value(),
            n_periods=self.n_periods_spin.value(),
            blank_periods=self.blank_spin.value(),
            burst_frames=self.frames_spin.value(),
            sensitivity=self.sensitivity_spin.value(),
            coupling=self.coupling_combo.currentText(),
            expected_deviation_percent=self.deviation_spin.value(),
            reference_input=self.input_combo.currentText(),
            recording_trigger=None if recording == RECORDING_OFF else recording,
            fetch_timeout_s=self.timeout_spin.value(),
            settle_s=self.settle_spin.value(),
            led=LedSettings(enabled=self.led_check.isChecked(),
                            frequency_hz=self.led_frequency_spin.value(),
                            amplitude_percent=self.led_amplitude_spin.value(),
                            offset_percent=self.led_offset_spin.value()),
            time_shift_us=self.time_shift_spin.value(),
        )
        quarter = self.quarter_settings()
        if quarter.enabled:
            # External on FI2, recording trigger FI3; target f_ref (1 x).
            settings = settings.with_quarter_period(
                True, divider=quarter.divider, offset_ns=quarter.offset_ns)
            settings = replace(settings, reference_frequency_hz=frequency_hz(
                quarter_period_ns(settings.reference_frequency_hz)))
        else:
            settings = replace(settings, quarter_period=quarter)
        loop = getattr(self.pulse, "loop", None)
        if settings.external and loop and self.reference_channel in loop.get("channels", ()):
            # The camera's target is the exact f_ref being looped (1 / P,
            # also with quarter-period triggering, whose reference output
            # runs at 4 x f_ref).
            settings = replace(settings, reference_frequency_hz=loop_reference_hz(loop))
        elif settings.external and self.loop_possible():
            # The f_ref the loop runs at once started (by "Run reference" or
            # by the burst itself): the same whether or not it runs now, so
            # stopping or starting the loop never makes a background stale.
            settings = replace(settings, reference_frequency_hz=frequency_hz(
                refmod.period_for(self.frequency_spin.value(), quarter.enabled)))
        return settings

    def reference_loop_record(self):
        """The running loop's pattern for metadata, or None without one."""
        if not getattr(self.pulse, "loop", None):
            return None
        pattern = (self.mw_chop.pattern(not self.mw_chop.held_off)
                   if self.mw_chop is not None and self.mw_chop.active
                   else self.reference_pattern)
        return None if pattern is None else pattern.record()

    # ------------------------------------------------------------------
    # experiment lock (MainWindow's experiment_started / _finished)
    # ------------------------------------------------------------------

    def on_experiment_started(self, name, _magnet_is_swept=False):
        self._experiment = name or "an experiment"
        if self.reference_loop_button.isChecked():
            # An experiment cannot start while the loop holds the Pulse
            # Streamer; if one did, its sequences have replaced the loop.
            # The experiment owns the SG386 and the switch now: forget the
            # chop without sending anything.
            self.mw_chop = None
            self.reference_pattern = None
            self.loop_owner = None
            self._set_loop_button(False)
            pulse_streamer_use.release(self.pulse, OWNER)
        if self.sweep_running():
            self.sweep.stop()
        self._update_controls()

    def on_experiment_finished(self):
        self._experiment = None
        self._update_controls()

    def burst_running(self):
        return self._thread is not None

    def sweep_running(self):
        return self.sweep.running()

    def busy(self):
        """True while a burst or a sweep runs (MainWindow's close: not
        'finishing')."""
        return self.burst_running() or self.sweep_running()

    def _blocked_reason(self):
        if self.camera is None:
            return "No lock-in camera connected."
        if self._experiment:
            return (f"{self._experiment} is running and streams Pulse Streamer "
                    "sequences: test bursts and the reference are unavailable until it ends.")
        return None

    def _update_controls(self, *_):
        if hasattr(self, "sweep"):
            self.presets.update_controls()
        blocked = self._blocked_reason()
        running = self.burst_running()
        if running:
            run_button.style_run_button(self.burst_button, run_button.BLOCKED,
                                        "Taking burst…", BURST_TOOLTIP[run_button.RUNNING])
        elif blocked:
            run_button.style_run_button(self.burst_button, run_button.BLOCKED,
                                        "Test burst", BURST_TOOLTIP[run_button.BLOCKED])
        else:
            run_button.style_run_button(self.burst_button, run_button.IDLE,
                                        "Test burst", BURST_TOOLTIP[run_button.IDLE])
        loop_possible = self.loop_possible()
        loop_on = self.reference_loop_button.isChecked()
        action_owned = self.loop_owner in LOOP_ACTIONS
        self.reference_loop_button.setEnabled(
            loop_possible and not action_owned
            and (loop_on or (blocked is None and not running)))
        if not loop_possible:
            self.reference_loop_button.setToolTip(
                "Not available: needs a Pulse Streamer and a \"lockInReference\" entry in "
                "pulseGenerator.channelNames/channelValues (setupInfo.json).")
        elif action_owned:
            self.reference_loop_button.setToolTip(
                f"In use by {LOOP_ACTION_TEXT[self.loop_owner]}: it started the reference "
                "because it was off, and stops it when it ends (also if it fails or is "
                "stopped). " + self._loop_tooltip)
        else:
            self.reference_loop_button.setToolTip(self._loop_tooltip)
        sweeping = self.sweep_running()
        if sweeping:
            run_button.style_run_button(self.burst_button, run_button.BLOCKED,
                                        "Test burst", "Not available while the lock-in "
                                        "ODMR sweep runs.")
        if loop_possible and not action_owned and loop_on and (running or sweeping):
            # A burst or sweep runs on the user's reference (a background
            # switches the chop's MW switch off and on): not stopped under
            # it; it stays running afterwards.
            self.reference_loop_button.setEnabled(False)
            what = (LOOP_ACTION_TEXT[LOOP_SWEEP] if sweeping
                    else LOOP_ACTION_TEXT.get(self._burst_action, "the burst"))
            self.reference_loop_button.setToolTip(
                f"In use by {what}, which runs on your reference; it stays running "
                "afterwards. " + self._loop_tooltip)
        running = running or sweeping
        self.frequency_spin.setEnabled(not loop_on and not running)
        chop_reason = self._mw_chop_unavailable()
        chop_editable = not loop_on and not running
        self.mw_chop_check.setEnabled(chop_reason is None and chop_editable)
        if chop_reason is not None:
            self.mw_chop_check.setToolTip(f"Not available: {chop_reason}")
            if self.mw_chop_check.isChecked():
                self.mw_chop_check.setChecked(False)
        for widget in (self.mw_frequency_spin, self.mw_power_spin, self.mw_phase_combo,
                       self.mw_mode_combo, self.fm_deviation_spin, self.fm_amplitude_spin):
            widget.setEnabled(chop_editable)
        self._update_fm_item()
        self._update_quarter_controls(loop_on, running, sweeping)
        self._update_reference_state()
        self.mw_chop_section.refresh_summary()
        self.lockin_section.refresh_summary()
        self.take_background_button.setEnabled(blocked is None and not running)
        if blocked and not running:
            self.status_label.setText(blocked)
        self._refresh_expected_beat()
        self._update_background_ui()
        self.sweep.update_controls(blocked)

    def _update_quarter_controls(self, loop_on, running, sweeping):
        """Quarter-period checkbox (not during a sweep or burst), its spin
        boxes (not while the reference runs) and the controls it forces."""
        reason = self.quarter_period_unavailable()
        if reason is not None:
            if self.quarter_check.isChecked():
                self.quarter_check.setChecked(False)
            self.quarter_check.setEnabled(False)
            self.quarter_check.setToolTip(f"Not available: {reason}")
        else:
            self.quarter_check.setEnabled(not running)
            self.quarter_check.setToolTip(
                ("Not while the lock-in ODMR sweep runs. " if sweeping else
                 "Not while a burst runs. " if running else "") + self._quarter_tooltip)
        on = self.quarter_check.isChecked()
        for widget in (self.start_divider_spin, self.start_offset_spin):
            widget.setEnabled(on and not loop_on and not running)
        forced = (f"Set by quarter-period triggering: External reference on "
                  f"{QUARTER_PERIOD_REFERENCE_INPUT} (4 x f_ref from the Pulse Streamer, "
                  "divided by 4 in the camera) and the recording started by the start "
                  f"trigger on {QUARTER_PERIOD_RECORDING_INPUT}. Switch quarter-period "
                  "triggering off to change it.")
        for widget, tooltip in ((self.reference_combo, self._reference_tooltip),
                                (self.input_combo, self._input_tooltip),
                                (self.recording_combo, self._recording_tooltip)):
            widget.setEnabled(not on)
            widget.setToolTip(forced if on else tooltip)
        self._refresh_quarter_period()

    # ------------------------------------------------------------------
    # reference loop
    # ------------------------------------------------------------------

    def _set_loop_button(self, checked):
        self.reference_loop_button.blockSignals(True)
        self.reference_loop_button.setChecked(checked)
        self.reference_loop_button.blockSignals(False)
        self.loop_label.setText(self._loop_text())
        self._update_controls()

    def loop_running(self):
        """This window's reference loop runs (started manually or by an action)."""
        return self.loop_owner is not None and bool(getattr(self.pulse, "loop", None))

    def _reference_detail(self):
        """f_ref, the mode and the MW chop of the running loop."""
        pattern = self.reference_pattern
        loop = getattr(self.pulse, "loop", None)
        f_ref = (pattern.reference_hz if pattern is not None
                 else loop_reference_hz(loop) if loop else None)
        parts = ["?" if f_ref is None else f"f_ref {f_ref:.4f} Hz"]
        if pattern is not None and pattern.quarter_period:
            parts.append(f"quarter-period N {pattern.divider}, "
                         f"t_off {pattern.offset_ns / 1000:g} µs")
        else:
            parts.append("normal")
        parts.append(self._modulation_detail())
        return ", ".join(parts)

    def _modulation_detail(self):
        """"MW chop on" / "MW FM ±8.061 MHz (A0 ±1 V) on" / "MW modulation off"."""
        if self.mw_chop is None or not self.mw_chop.active:
            return "MW modulation off"
        settings = self.mw_chop.settings
        if settings.fm:
            held = ", A0 0 V for a background" if self.mw_chop.held_off else ""
            return (f"MW FM ±{settings.fm_deviation_hz / 1e6:.4g} MHz "
                    f"(A0 ±{settings.fm_amplitude_v:g} V) on{held}")
        return "MW chop on"

    def _update_reference_state(self):
        """The indicator next to "Run reference" (dot colour and line)."""
        if self.loop_running():
            if self.loop_owner in LOOP_ACTIONS:
                state = REFERENCE_ACTION
                text = f"Reference: running ({self.loop_owner})"
            else:
                state = REFERENCE_MANUAL
                text = "Reference: running (manual)"
            text += f" — {self._reference_detail()}"
        elif self.loop_error:
            state = REFERENCE_ERROR
            text = f"Reference: error — {self.loop_error}"
        else:
            state = REFERENCE_OFF
            text = "Reference: off"
        self.reference_state = state
        self.reference_state_dot.setStyleSheet(
            f"color: {REFERENCE_STATE_COLORS[state]}; font-size: 14px;")
        self.reference_state_label.setText(text)

    def _loop_text(self):
        loop = getattr(self.pulse, "loop", None)
        if not loop:
            return "Pulse Streamer reference: off"
        info = loop.get("info") or {}
        if info.get("text"):
            text = f"Pulse Streamer {info['text']}"
        else:
            text = (f"Pulse Streamer reference: {loop_reference_hz(loop):.4f} Hz "
                    f"(period {loop['period_ns']} ns) on ch{self.reference_channel}")
        if self.mw_chop is not None and self.mw_chop.active:
            c = self.mw_chop
            laser = (f", laser ch{c.laser_channel} on" if c.laser_channel is not None
                     else ", no laser channel")
            if c.fm:
                gate = (f"MW switch ch{c.mw_channel} on, "
                        + (f"FM A{c.fm_channel} at 0 V" if c.held_off
                           else f"FM A{c.fm_channel} ±{c.settings.fm_amplitude_v:g} V, "
                                f"{c.settings.phase_deg}°"))
            else:
                gate = ("MW switch held off" if c.gate == chop.HELD_OFF
                        else f"MW chop {c.settings.phase_deg}° on ch{c.mw_channel}")
            text += f"; {gate}{laser}; SG386 {c.settings.text()}, RF on"
        return text

    def _on_loop_toggled(self, checked):
        if checked:
            self.start_reference()
        else:
            self.stop_reference()

    def _start_loop(self, owner):
        """Start the reference loop (MW chop as ticked, quarter-period
        triggering as set) for *owner* (LOOP_MANUAL or an action). Returns
        the status text; LoopStartError (nothing left running) if it can't."""
        chop_settings = self.mw_chop_settings()
        if chop_settings.enabled:
            problem = ((self.fm_unavailable() if chop_settings.fm
                        else self._mw_chop_unavailable())
                       or chop.settings_problem(chop_settings))
            if problem:
                raise LoopStartError(
                    f"MW {'FM' if chop_settings.fm else 'chop'}: {problem}")
        quarter = self.quarter_settings()
        if quarter.enabled:
            problem = self.quarter_period_unavailable() or self._quarter_problem()
            if problem:
                raise LoopStartError(f"Quarter-period triggering: {problem}")
        try:
            period = refmod.period_for(self.frequency_spin.value(), quarter.enabled)
            pulse_streamer_use.claim(self.pulse, OWNER)
            if chop_settings.enabled:
                mw = chop.MwChop(self.microwave, self.pulse, self.hardware.get("channels"),
                                 chop_settings, quarter=quarter,
                                 analog_channel_map=self.analog_channels)
                actual = mw.start(frequency_hz(period))
                self.mw_chop = mw
                self.reference_pattern = mw.pattern()
            elif quarter.enabled:
                pattern = refmod.build_reference_loop(
                    period, self.reference_channel, quarter=quarter,
                    start_channel=self.start_channel)
                pattern.start(self.pulse)
                self.reference_pattern = pattern
                actual = pattern.reference_hz
            else:
                actual = self.pulse.start_reference_loop(frequency_hz(period),
                                                         self.reference_channel)
                self.reference_pattern = refmod.build_reference_loop(
                    reference_period_ns(actual), self.reference_channel)
        except Exception as error:
            LOGGER.error("Starting the lock-in reference (%s) failed: %r", owner, error)
            self.mw_chop = None
            self.reference_pattern = None
            self.loop_owner = None
            self.loop_error = f"start failed: {error}"
            if not self.busy():
                pulse_streamer_use.release(self.pulse, OWNER)
            self._set_loop_button(False)
            raise LoopStartError(str(error)) from error
        self.loop_owner = owner
        self.loop_error = None
        text = f"Reference running: {actual:.4f} Hz on ch{self.reference_channel}"
        if quarter.enabled:
            text = f"Reference running: {self.reference_pattern.text()}"
        if self.mw_chop is not None:
            text += (f", MW {chop_settings.text()}, RF on" if chop_settings.fm
                     else f", MW chop {chop_settings.text()}, RF on")
        LOGGER.info("Lock-in reference started (%s): %s", owner if owner == LOOP_MANUAL
                    else f"for {LOOP_ACTION_TEXT[owner]}", self._reference_detail())
        self._set_loop_button(True)
        return text

    def _stop_loop(self):
        """Stop the loop (outputs back to their idle levels; with MW chop
        RF off). Returns the problems (empty if none)."""
        owner = self.loop_owner
        problems = []
        if self.mw_chop is not None:
            mw, self.mw_chop = self.mw_chop, None
            problems = list(mw.stop() or [])
        else:
            try:
                if getattr(self.pulse, "loop", None):
                    self.pulse.stop_loop()
            except Exception as error:
                LOGGER.error("Stopping the lock-in reference failed: %r", error)
                problems = [str(error)]
        self.reference_pattern = None
        self.loop_owner = None
        self.loop_error = f"stop failed: {'; '.join(problems)}" if problems else None
        if owner is not None:
            LOGGER.info("Lock-in reference stopped (%s)%s",
                        owner if owner == LOOP_MANUAL else f"started for "
                        f"{LOOP_ACTION_TEXT.get(owner, owner)}",
                        f": problems {problems}" if problems else "")
        if not self.busy():
            pulse_streamer_use.release(self.pulse, OWNER)
        self._set_loop_button(False)
        return problems

    def start_reference(self):
        """"Run reference": loop the reference square wave (with the MW chop
        if ticked) until the user stops it."""
        blocked = self._blocked_reason()
        if blocked and self.camera is not None:
            QMessageBox.warning(self, "Reference not started", blocked)
            self._set_loop_button(False)
            return False
        if self.loop_running():
            self._set_loop_button(True)
            return True
        try:
            text = self._start_loop(LOOP_MANUAL)
        except LoopStartError as error:
            QMessageBox.critical(self, "Reference not started", str(error))
            self._set_loop_button(False)
            return False
        self.status_label.setText(text + ".")
        return True

    def stop_reference(self):
        """Stop the loop: outputs back to their persistent levels (MW switch
        and laser gate LOW); with MW chop also the SG386 RF off."""
        chop_was_on = self.mw_chop is not None
        problems = self._stop_loop()
        if problems:
            QMessageBox.critical(self, "Reference not stopped cleanly", "\n".join(problems))
        self.status_label.setText(
            "Reference and MW modulation stopped: RF off, modulation off (MODL 0), MW "
            "switch off." if chop_was_on else "Reference stopped.")

    def acquire_loop(self, action, settings, force=False):
        """Before *action* (LOOP_BURST, LOOP_BACKGROUND, LOOP_SWEEP): start
        the loop if it is off and needed (External reference or MW chop
        ticked; *force*: always). Returns the settle time to wait before the
        first burst (s; 0 if the loop was already running or is not used).
        A loop that runs already (the user's) is left as it is.
        LoopStartError if it can't be started."""
        if self.loop_running() or not self.loop_possible():
            return 0.0
        if not (force or settings.external or self.mw_chop_check.isChecked()):
            return 0.0
        self._start_loop(action)
        loop = getattr(self.pulse, "loop", None) or {}
        return loop_settle_s(loop.get("period_ns", 0))

    def release_loop(self, action):
        """After *action* (finished, failed or stopped): stop the loop if
        the action started it. Returns a short status text ("" if nothing
        was done)."""
        if self.loop_owner != action:
            return ""
        chop_was_on = self.mw_chop is not None
        problems = self._stop_loop()
        if problems:
            return f"reference NOT stopped cleanly ({'; '.join(problems)})"
        return ("reference stopped, RF off, MODL 0" if chop_was_on
                else "reference stopped")

    def _check_loop(self):
        """The loop can end without this window (a sequence streamed by
        someone else replaces it): follow it."""
        if self.reference_loop_button.isChecked() and not getattr(self.pulse, "loop", None):
            LOGGER.warning("The lock-in reference loop is no longer running")
            if self.sweep_running():
                LOGGER.warning("Stopping the lock-in ODMR sweep: its reference is gone")
                self.sweep.stop()
            if self.mw_chop is not None:
                LOGGER.warning("MW chop ended with it: switching the SG386 RF off")
                self.mw_chop.abandon_rf_off()
                self.mw_chop = None
            self.reference_pattern = None
            self.loop_owner = None
            self.loop_error = "the loop ended (replaced by another sequence)"
            if not self.busy():
                pulse_streamer_use.release(self.pulse, OWNER)
            self.status_label.setText("Reference loop ended (replaced by another sequence).")
            self._set_loop_button(False)

    # ------------------------------------------------------------------
    # burst
    # ------------------------------------------------------------------

    def start_burst(self):
        """Take a test burst (shown on the right)."""
        return self._start(background=False)

    def take_background(self):
        """Take a background: one burst with the LED modulation off (DC level
        kept), kept as time means."""
        return self._start(background=True)

    def _start(self, background):
        what = "Background" if background else "Test burst"
        if self.burst_running() or self.sweep_running():
            return False
        blocked = self._blocked_reason()
        if blocked:
            QMessageBox.warning(self, f"{what} not started", blocked)
            return False
        settings = self.get_settings()
        try:
            validate(settings)
        except ValueError as error:
            QMessageBox.critical(self, "Invalid lock-in settings", str(error))
            return False
        problem = led_problem(settings.led, getattr(self.camera, "led_limits", None))
        if problem:
            QMessageBox.critical(self, "Invalid LED settings", problem)
            return False
        try:
            pulse_streamer_use.claim(self.pulse, OWNER)
        except pulse_streamer_use.PulseStreamerBusy as error:
            QMessageBox.warning(self, f"{what} not started", str(error))
            return False
        action = LOOP_BACKGROUND if background else LOOP_BURST
        try:
            # Starts the reference (MW chop as ticked) if it is off; a
            # running one (the user's) is left as it is.
            settle_s = self.acquire_loop(action, settings)
        except LoopStartError as error:
            if not self.loop_running():
                pulse_streamer_use.release(self.pulse, OWNER)
            QMessageBox.critical(self, f"{what} not started",
                                 f"The reference could not be started: {error}")
            return False
        if settle_s:
            settings = self.get_settings()      # the exact looped frequency
        self._burst_action = action
        note = ""
        if settings.external and not getattr(self.pulse, "loop", None):
            note = (f" No reference is running from this window (no Pulse Streamer "
                    f"reference channel): the camera waits for a "
                    f"signal on {settings.reference_input} (timeout "
                    f"{settings.fetch_timeout_s:g} s).")
        if self.mw_chop is not None and not settings.external:
            note += (" Internal reference: the camera does not lock to the MW chop "
                     "(use External).")
        if background:
            method = bgmod.background_method(
                self.mw_chop is not None, settings.led.enabled,
                fm=self.mw_chop is not None and self.mw_chop.fm)
            self.status_label.setText(
                f"Configuring and taking a background of {settings.burst_frames} frames "
                f"({method})…{note}")
        else:
            self.status_label.setText(
                f"Configuring and taking {settings.burst_frames} frames…{note}")
        self._thread = QThread()
        if settle_s:
            note = (f" Reference started for it (settling {settle_s * 1000:.0f} ms); "
                    f"stopped again afterwards.{note}")
            if background:
                self.status_label.setText(self.status_label.text() + note)
            else:
                self.status_label.setText(
                    f"Configuring and taking {settings.burst_frames} frames…{note}")
        self._worker = BurstWorker(self.camera, settings, background=background,
                                   mw_chop=self.mw_chop,
                                   reference_loop=self.reference_loop_record(),
                                   loop_settle_s=settle_s, sleep=self.loop_sleep)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.finished.connect(self._on_burst_finished)
        self._worker.failed.connect(self._on_burst_failed)
        self._worker.finished.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._on_thread_finished)
        self._update_controls()
        self._thread.start()
        self.burst_started.emit()
        return True

    def worker_thread(self):
        return self._thread if self._thread is not None else self.sweep.thread

    def request_stop(self):
        """A burst can't be interrupted; it ends at the latest when the
        fetch timeout expires (MainWindow's "Stop and Close" waits). A sweep
        stops after its current burst."""
        if self.sweep_running():
            self.sweep.stop()
        if self.burst_running():
            self.status_label.setText("Finishing the burst (it can't be interrupted)…")

    def _on_burst_failed(self, message):
        self.last_error = message
        self.status_label.setText(f"Burst failed: {message}")
        LOGGER.warning("Lock-in test burst failed: %s", message)

    def _on_burst_finished(self, result):
        self.last_error = None
        if result.get("kind") == "background":
            self.background = result["background"]
            bg = self.background
            if bg.mw_chop.get("enabled"):
                led = (f", MW switch held off for it, MW chop restored"
                       f"{'' if result.get('led_restored') else ' (LED off).'}")
                if result.get("led_restored"):
                    led += (f", LED ModulationMode {bg.led_modulation_mode} (DC kept), LED "
                            f"settings restored (ModulationMode {result.get('restored_mode')}).")
            elif not result.get("led_restored"):
                led = ", LED off."
            elif bg.residual_modulation_percent is not None:
                led = (f", LED modulation NOT off (residual {bg.residual_modulation_percent:g} %),"
                       f" LED settings restored (ModulationMode {result.get('restored_mode')}).")
            else:
                led = (f", LED ModulationMode {bg.led_modulation_mode} (DC kept), LED settings "
                       f"restored (ModulationMode {result.get('restored_mode')}).")
            self.status_label.setText(f"Background taken: {bg.frames} frames{led}")
            LOGGER.info("Lock-in background taken (%s; %s)", bg.method,
                        bgmod.settings_text(bg.settings))
            self._update_background_ui()
            self._show_image()
            return
        self.last_result = result
        self.last_saved_paths = None
        self._show_result(result)

    def _on_sweep_thread_finished(self):
        if not self.reference_loop_button.isChecked():
            pulse_streamer_use.release(self.pulse, OWNER)
        self._update_controls()
        self.burst_ended.emit()
        if self._close_after_burst:
            from gui.close_confirmation import close_without_confirmation

            self._close_after_burst = False
            close_without_confirmation(self)

    def _on_thread_finished(self):
        thread = self._thread
        self._thread = None
        self._worker = None
        action, self._burst_action = self._burst_action, None
        if thread is not None:
            thread.deleteLater()
        if action is not None:
            stopped = self.release_loop(action)
            if stopped:
                self.status_label.setText(
                    f"{self.status_label.text().rstrip()} ({stopped[0].upper()}{stopped[1:]}: "
                    f"it was started for {LOOP_ACTION_TEXT[action]}.)")
        if not self.reference_loop_button.isChecked():
            pulse_streamer_use.release(self.pulse, OWNER)
        self._update_controls()
        self.burst_ended.emit()
        if self._close_after_burst:
            from gui.close_confirmation import close_without_confirmation

            self._close_after_burst = False
            close_without_confirmation(self)

    # ------------------------------------------------------------------
    # display
    # ------------------------------------------------------------------

    def frame_rate_for(self, settings, read_back):
        """(frames per second, description) for the beat in Hz."""
        if not settings.external:
            rate = read_back.get("frame_rate_hz")
            if isinstance(rate, (int, float)) and rate > 0:
                return float(rate), "camera FrameRate"
            f_ref = read_back.get("reference_frequency_hz") or settings.reference_frequency_hz
            return f_ref / frame_periods(settings), "f_ref / periods per frame"
        loop = getattr(self.pulse, "loop", None)
        f_ref = loop_reference_hz(loop) if loop else settings.reference_frequency_hz
        return (f_ref / frame_periods(settings),
                "nominal: f_ref / periods per frame (frames may be slightly longer; not measured)")

    def _show_result(self, result):
        burst = result["burst"]
        settings = result["settings"]
        rb = result["read_back"]
        frames = np.arange(len(result["mean_i"]))
        self.mean_i_curve.setData(frames, result["mean_i"])
        self.mean_q_curve.setData(frames, result["mean_q"])
        self.result_labels["burst"].setText(
            f"{burst.i.shape[0]} × {burst.i.shape[1]} × {burst.i.shape[2]} (I and Q), "
            f"{burst.acquire_s:.2f} s trigger to data"
            + (f"\nParts: {part_layout_text(burst.part_layout)}" if burst.part_layout else ""))
        rate, rate_source = self.frame_rate_for(settings, rb)
        self.result_labels["frame_rate"].setText(f"{rate:.2f} /s ({rate_source})")
        beat = result["beat"]
        if beat is None:
            self.result_labels["beat"].setText("— (too few frames)")
        else:
            text = (f"{beat.cycles_per_frame:+.5f} cycles/frame ≈ {beat.hz(rate):+.3f} Hz, "
                    f"amplitude {beat.amplitude:.1f} counts")
            if settings.led.enabled:
                f_ref = self._effective_reference_hz() if settings.external else (
                    rb.get("reference_frequency_hz") or settings.reference_frequency_hz)
                text += f"; expected |f_ref − f_LED| = {abs(f_ref - settings.led.frequency_hz):.3f} Hz"
            self.result_labels["beat"].setText(text)
        self.result_labels["i"].setText(analysis.statistics_text("I", result["stats_i"]))
        self.result_labels["q"].setText(analysis.statistics_text("Q", result["stats_q"]))
        self._show_read_back(rb)
        self.sweep.update_roi_bounds()
        self._update_background_ui()
        self._show_image()
        saturated = (result["stats_i"].saturated_fraction_excluding_stuck
                     + result["stats_q"].saturated_fraction_excluding_stuck)
        self.status_label.setText(
            f"Burst done in {burst.acquire_s:.2f} s"
            + (" — saturated values present: lower the sensitivity." if saturated > 0.001 else "."))

    def _show_read_back(self, rb):
        limit = rb.get("reference_frequency_kind") == UPPER_LIMIT
        suffix = " (upper limit, not measured)" if limit else " (exact)"

        def num(value, fmt):
            return "?" if value is None else fmt.format(value)

        self.readback_labels["reference"].setText(
            f"{num(rb.get('reference_frequency_hz'), '{:.3f}')} Hz{suffix}")
        self.readback_labels["frame_rate"].setText(
            f"{num(rb.get('frame_rate_hz'), '{:.2f}')} /s{suffix}")
        self.readback_labels["settings"].setText(
            f"{num(rb.get('n_periods'), '{}')} periods/frame, "
            f"{num(rb.get('burst_frames'), '{}')} frames, sensitivity "
            f"{num(rb.get('sensitivity'), '{:g}')}, {rb.get('coupling') or '?'}, "
            f"{reference_text(rb)}, {recording_trigger_text(rb)}; {triggering_text(rb)}")
        temps = rb.get("temperatures_c") or {}
        self.readback_labels["temperature"].setText(
            ", ".join(f"{k} {v:.1f} °C" for k, v in temps.items()) or "not readable")
        kind = "upper limit" if limit else "exact"
        self.readback_section.set_summary(
            f"Reference {num(rb.get('reference_frequency_hz'), '{:.3f}')} Hz ({kind}), "
            f"{num(rb.get('frame_rate_hz'), '{:.2f}')} /s, "
            f"{num(rb.get('n_periods'), '{}')} periods, {num(rb.get('burst_frames'), '{}')} "
            f"frames, sensitivity {num(rb.get('sensitivity'), '{:g}')}, "
            f"{rb.get('coupling') or '?'}")

    def _result_summary(self):
        """One line for the folded "Last burst": frames, time, I/Q
        saturation, mean R."""
        result = self.last_result
        if not result:
            return NO_BURST_TEXT
        burst = result["burst"]
        stats_i, stats_q = result["stats_i"], result["stats_q"]
        r = getattr(self, "last_r_statistics", None)
        r_mean = r.get("mean") if isinstance(r, dict) else getattr(r, "mean", None)
        r_text = "R —" if r_mean is None else f"R mean {r_mean:.1f}"
        return (f"{burst.i.shape[0]} frames, {burst.acquire_s:.2f} s, saturated "
                f"I {100 * stats_i.saturated_fraction:.2f} % / "
                f"Q {100 * stats_q.saturated_fraction:.2f} %, {r_text}")

    def _show_image(self, *_):
        kind = self.image_combo.currentText()
        phase = kind in PHASE_KINDS
        self.levels_section.set_controls_enabled(not phase)
        self.colormap_combo.setEnabled(not phase)
        self.colormap_combo.setToolTip(
            f"Phase images use the cyclic colour map \"{self.phase_colormap_name}\" "
            f"(-180..180°); this selector applies to the other images."
            if phase else self._colormap_tooltip)
        if kind == SWEEP_IMAGE_KIND:
            image = self.sweep.selected_image()
            if image is None:
                return
            self.image_view.setColorMap(colormap_for(self.colormap_combo.currentText()))
            self.image_view.setImage(image.T, autoLevels=False,
                                     levels=self.levels_section.levels_for(image))
            return
        if not self.last_result:
            return
        result = self.last_result
        burst = result["burst"]
        if kind in bgmod.BACKGROUND_KINDS:
            background = self.background_for_burst()
            if background is None:  # greyed out; shown only if selected before
                return
            image_i, image_q = self._burst_means(result)
            image = bgmod.background_image(kind, image_i, image_q, background)
        else:
            image = analysis.display_image(kind, burst.i, burst.q)
        if phase:
            self.image_view.setColorMap(self._phase_colormap)
            levels = PHASE_LEVELS
            self.levels_section.set_fixed_levels(levels)
        else:
            self.image_view.setColorMap(colormap_for(self.colormap_combo.currentText()))
            levels = self.levels_section.levels_for(image)
        self.image_view.setImage(image.T, autoLevels=False, levels=levels)

    # ---- per-frame ROI phase ----------------------------------------------

    def roi_frames_problem(self):
        """Why the per-frame ROI phase can't be computed for the last burst,
        or None."""
        if not self.last_result:
            return "No burst yet."
        problem = self.burst_background_problem()
        if problem:
            return problem
        if self.sweep.roi_rect() is None:
            return ("No ROI: tick \"ROI rectangle\" (Lock-in ODMR sweep plot) and place it "
                    "on the image.")
        return None

    def _frame_period(self, settings, read_back):
        """(nominal frame period in s, how it was obtained)."""
        if settings.external:
            loop = getattr(self.pulse, "loop", None)
            f_ref = loop_reference_hz(loop) if loop else settings.reference_frequency_hz
        else:
            f_ref = read_back.get("reference_frequency_hz") or settings.reference_frequency_hz
        return (frame_periods(settings) / float(f_ref),
                f"nominal: (periods per frame) / f_ref, f_ref = {f_ref:.3f} Hz "
                "(frames may be slightly longer; not measured)")

    def _update_roi_frames(self, *_):
        """Recompute the last burst's per-frame ROI series (stored in the
        result as "roi_frames", None when not available) and the selector."""
        if not hasattr(self, "frame_plot_combo"):  # during _build
            return
        problem = self.roi_frames_problem()
        result = self.last_result
        if result:
            if problem is None:
                roi = self.sweep.roi_rect()
                key = (id(self.background), tuple(roi))
                if result.get("_roi_frames_key") != key:
                    period, source = self._frame_period(result["settings"], result["read_back"])
                    burst = result["burst"]
                    try:
                        series = bgmod.roi_frame_series(burst.i, burst.q, self.background,
                                                        roi, frame_period_s=period)
                    except ValueError as error:
                        problem = str(error)
                    else:
                        result["roi_frames"] = series
                        result["roi_frames_time_source"] = source
                        result["roi_frames_background"] = self.background
                        result["_roi_frames_key"] = key
            if problem is not None:
                result["roi_frames"] = None
                result["roi_frames_problem"] = problem
                result.pop("_roi_frames_key", None)
        index = self.frame_plot_combo.findText(FRAME_PLOT_ROI_PHASE)
        self.frame_plot_combo.model().item(index).setEnabled(problem is None)
        self.frame_plot_combo.setItemData(
            index,
            f"Not available: {problem}" if problem else
            "Per-frame phase atan2(dQ, dI) and magnitude of the ROI means of dI, dQ.",
            Qt.ItemDataRole.ToolTipRole)
        if problem and self.frame_plot_combo.currentText() == FRAME_PLOT_ROI_PHASE:
            self.frame_plot_combo.setCurrentText(FRAME_PLOT_MEANS)
        self._show_frame_plot()

    def _show_frame_plot(self, *_):
        roi_view = self.frame_plot_combo.currentText() == FRAME_PLOT_ROI_PHASE
        self.means_plot.setVisible(not roi_view)
        self.roi_phase_plot.setVisible(roi_view)
        self.roi_magnitude_plot.setVisible(roi_view)
        series = (self.last_result or {}).get("roi_frames")
        if series is None:
            self.roi_phase_curve.setData([], [])
            self.roi_magnitude_curve.setData([], [])
            return
        self.roi_phase_curve.setData(series["frame_index"], series["phase_deg"])
        self.roi_magnitude_curve.setData(series["frame_index"], series["magnitude"])

    def _on_colormap_changed(self, name):
        if self.image_combo.currentText() not in PHASE_KINDS:
            self.image_view.setColorMap(colormap_for(name))
        save_view_colormap(LOCKIN_VIEW_KEY, name)

    # ------------------------------------------------------------------
    # background
    # ------------------------------------------------------------------

    @staticmethod
    def _burst_means(result):
        if "image_i" not in result:
            result["image_i"], result["image_q"] = bgmod.time_means(
                result["burst"].i, result["burst"].q)
        return result["image_i"], result["image_q"]

    def background_problem(self, settings=None, shape=None, what="current settings",
                           laser=None, modulation=False):
        """Why the background can't be subtracted from a burst with
        *settings* (and image *shape*, and the laser gate *laser*; default:
        the current state), or None if it can."""
        if self.background is None:
            return "No background: take one with \"Take background\"."
        if laser is None:
            laser = self.laser_expected()
        if modulation is False:
            modulation = self.modulation_expected()
        differ = bgmod.mismatch(self.background.settings,
                                self.get_settings() if settings is None else settings,
                                background_laser=self.background.laser_on, laser=laser,
                                background_modulation=chop.modulation_of(
                                    self.background.mw_chop),
                                modulation=modulation)
        if differ:
            verb = "differs" if len(differ) == 1 else "differ"
            return (f"Background stale: {', '.join(differ)} {verb} from the {what}; "
                    "not subtracted. Take a new background.")
        if shape is not None and tuple(shape) != tuple(self.background.shape):
            return (f"Background stale: its image is {self.background.shape}, the burst's "
                    f"{tuple(shape)}; not subtracted.")
        return None

    def burst_background_problem(self):
        """background_problem() for the last burst (None: subtractable)."""
        if not self.last_result:
            return self.background_problem() or "No burst yet."
        result = self.last_result
        return self.background_problem(result["settings"], result["burst"].i.shape[1:],
                                       what="last burst's settings",
                                       laser=chop.laser_on(result.get("mw_chop")),
                                       modulation=chop.modulation_of(result.get("mw_chop")))

    def background_for_burst(self):
        """The background if it can be subtracted from the last burst."""
        if self.last_result and self.burst_background_problem() is None:
            return self.background
        return None

    def clear_background(self):
        self.background = None
        self.status_label.setText("Background cleared.")
        self._update_background_ui()
        self._show_image()

    def _update_background_ui(self, *_):
        """Background label, stale warning, the image kinds that need a
        background, the R line and the save / clear buttons."""
        if not hasattr(self, "save_burst_button"):  # during _build
            return
        bg = self.background
        self.background_label.setText(bg.label_text() if bg else NO_BACKGROUND_TEXT)
        warnings = []
        if bg is not None and bg.residual_modulation_percent is not None:
            warnings.append(
                f"⚠ The background contains a residual LED modulation of "
                f"{bg.residual_modulation_percent:g} % (ModulationMode could not be "
                "switched off; the camera's minimum amplitude was used).")
        current = self.background_problem() if bg is not None else None
        if current != self._stale_reason:
            if current:
                LOGGER.info("Lock-in background marked stale: %s", current)
            elif self._stale_reason and bg is not None:
                LOGGER.info("Lock-in background valid again for the current settings")
            self._stale_reason = current
        if bg is not None:
            if current:
                warnings.append(f"⚠ {current}")
            if self.last_result:
                for_burst = self.burst_background_problem()
                if for_burst and for_burst != current:
                    warnings.append(f"⚠ Last burst: {for_burst}")
        self.background_warning.setText("\n".join(warnings))
        self.background_warning.setVisible(bool(warnings))
        problem = self.burst_background_problem()
        model = self.image_combo.model()
        for kind in bgmod.BACKGROUND_KINDS:
            index = self.image_combo.findText(kind)
            item = model.item(index)
            item.setEnabled(problem is None)
            self.image_combo.setItemData(
                index,
                "Needs a valid background: " + problem if problem else
                f"Time mean minus the background of {bg.timestamp_text()}.",
                Qt.ItemDataRole.ToolTipRole)
        if problem and self.image_combo.currentText() in bgmod.BACKGROUND_KINDS:
            self.image_combo.setCurrentText(analysis.IMAGE_KINDS[0])
        background = self.background_for_burst()
        if background is not None:
            image_i, image_q = self._burst_means(self.last_result)
            d_i, d_q = bgmod.subtract(image_i, image_q, background)
            self.last_r_statistics = bgmod.r_statistics(bgmod.amplitude(d_i, d_q))
            self.result_labels["r"].setText(bgmod.r_statistics_text(self.last_r_statistics))
        else:
            self.last_r_statistics = None
            self.result_labels["r"].setText(
                "—" if not self.last_result else f"— ({problem})")
        self.result_section.set_summary(self._result_summary())
        self._update_roi_frames()
        running = self.burst_running()
        self.clear_background_button.setEnabled(bg is not None and not running)
        self.save_burst_button.setEnabled(bool(self.last_result) and not running)

    # ------------------------------------------------------------------
    # saving
    # ------------------------------------------------------------------

    def save_burst(self):
        """Write the last burst (and, with a valid background, I_bg, Q_bg,
        dI, dQ, R, phase) to the data directory; the paths, or None."""
        if not self.last_result:
            self.status_label.setText("No burst to save yet.")
            return None
        result = self.last_result
        background = self.background_for_burst()
        note = "subtracted" if background is not None else self.burst_background_problem()
        rate, rate_source = self.frame_rate_for(result["settings"], result["read_back"])
        beat = result.get("beat")
        extra = {
            "frame_rate_used_hz": rate,
            "frame_rate_source": rate_source,
            "beat": None if beat is None else {
                "cycles_per_frame": beat.cycles_per_frame,
                "hz": beat.hz(rate),
                "amplitude_counts": beat.amplitude,
                "residual_rms": beat.residual_rms,
            },
            "phase_colormap": self.phase_colormap_name,
            "mw_chop": result.get("mw_chop") or chop.off_record(),
            "modulation": chop.modulation_record(result.get("mw_chop")),
            "reference_loop": result.get("reference_loop"),
            "roi_frames": self._roi_frames_record(result),
        }
        try:
            paths = lockin_burst_saving.save_burst(
                self.data_directory, result["burst"], result["settings"],
                background=background, background_note=note,
                save_frames=self.save_frames_check.isChecked(),
                camera_identity=getattr(self.camera, "identity", None), extra=extra)
        except Exception as error:
            LOGGER.error("Saving the lock-in burst failed: %r", error)
            self.status_label.setText(f"Burst not saved: {error}")
            return None
        self.last_saved_paths = paths
        LOGGER.info("Lock-in burst saved to %s", paths[0])
        self.status_label.setText(f"Burst saved: {paths[0]}"
                                  + (f" (+ {len(paths) - 2} frame files)" if len(paths) > 2 else ""))
        return paths

    # ------------------------------------------------------------------
    # closing
    # ------------------------------------------------------------------

    @staticmethod
    def _roi_frames_record(result):
        series = result.get("roi_frames")
        if series is None:
            return {"available": False,
                    "reason": result.get("roi_frames_problem") or "not computed"}
        return bgmod.roi_frames_record(series, result.get("roi_frames_time_source"),
                                       result.get("roi_frames_background"))

    def close_confirmation(self):
        facts = []
        if self.sweep_running():
            data = self.sweep.data
            facts.append(
                f"A lock-in ODMR sweep is running ({int(data.measured().sum())} of "
                f"{data.n_points * data.sweeps} points): it stops after the current burst, "
                "then the window closes"
                + (" and the measured points are saved." if self.sweep.save_check.isChecked()
                   else "; \"Save data\" is off, so nothing is saved."))
        if self.burst_running():
            facts.append("A test burst is running; the window closes when it ends "
                         f"(at most the fetch timeout, {self.timeout_spin.value():g} s).")
        if self.reference_loop_button.isChecked():
            facts.append(f"The reference on ch{self.reference_channel} stops (outputs back "
                         "to their levels; magnet relays kept)"
                         + (f", and the start trigger on ch{self.start_channel}."
                            if self.reference_pattern is not None
                            and self.reference_pattern.quarter_period else "."))
            if self.mw_chop is not None:
                if self.mw_chop.fm:
                    facts.append("The MW FM stops: SG386 RF off and modulation off "
                                 "(MODL 0), A0 at 0 V, MW switch and laser gate LOW.")
                else:
                    facts.append("The MW chop stops: SG386 RF off, MW switch and laser "
                                 "gate LOW.")
        if self.led_check.isChecked():
            facts.append("The LED test generator is switched off.")
        if self.last_result and not self.last_saved_paths:
            facts.append("The last burst is not saved (\"Save burst\" writes it to data/).")
        elif self.last_saved_paths:
            facts.append(f"The last burst was saved to {self.last_saved_paths[0]}.")

        if self.sweep_running():
            return CloseConfirmation("Lock-in ODMR sweep running",
                                     "Stop the sweep and close the Lock-in Camera window?",
                                     facts, confirm_text="Stop and Close")
        return CloseConfirmation("Close Lock-in Camera", "Close the Lock-in Camera window?",
                                 facts)

    def confirmed_close_event(self, event):
        if self.sweep_running():
            self.sweep.stop()
            self._close_after_burst = True
            event.ignore()
            return
        if self.burst_running():
            self._close_after_burst = True
            event.ignore()
            return
        # The settings for the next opening (_last.json, the app only).
        self.presets.save_last()
        if self.reference_loop_button.isChecked():
            self.stop_reference()
        pulse_streamer_use.release(self.pulse, OWNER)
        if self.led_check.isChecked() and self.camera is not None:
            try:
                self.camera.led_off()
            except Exception as error:
                LOGGER.error("LED off on close failed: %r", error)
        self._loop_timer.stop()
        super().confirmed_close_event(event)

    def showEvent(self, event):
        self._loop_timer.start()
        self.refresh_mw_power_default()
        super().showEvent(event)
