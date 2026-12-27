import sys
import argparse
import logging
from datetime import datetime
from pathlib import Path
import pyqtgraph as pg # type: ignore

from PyQt6.QtWidgets import ( # type: ignore
    QApplication, QMainWindow, QWidget,
    QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel,
    QDoubleSpinBox, QSpinBox, QGridLayout,
    QGroupBox, QMessageBox, QComboBox
)
from PyQt6.QtCore import QSignalBlocker, QTimer, pyqtSignal # type: ignore
from gui.magnet_window import MagnetControlWindow
from gui.lockin_camera_window import LockInCameraWindow
from experiments.odmr_experiment import ODMRExperiment
from experiments.zero_field_experiment import ZeroFieldExperiment
from config.config_manager import ConfigManager
from hardware.hardware_manager import HardwareManager, call_with_timeout
from gui.odmr_window import ODMRWindow
from gui.odmr_analysis_window import ODMRAnalysisWindow
from gui.zero_field_window import ZeroFieldWindow
from gui.pyqtgraph_teardown import clear_view_registry
from gui import style
from gui.wheel_guard import install_wheel_guard
from gui.widgets.collapsible_section import enable_state_persistence
from framework.camera_ownership import (
    apply_live_acquisition_state,
    experiment_owns_camera,
    register_camera_state_restorer,
    register_live_view_controller,
    start_live_stream_if_available,
)
from framework.acquisition_state import (
    AcquisitionState,
    binned_roi_to_sensor,
    sensor_roi_to_binned,
)
from framework.roi import validate_roi
from framework import lockin_preset
from gui.live_view_controller import LiveViewTimerController
from gui.widgets.count_statistics_panel import CountStatisticsPanel
from gui.widgets.collapsible_section import CollapsibleSection
from gui.widgets.image_normalization_section import ImageNormalizationSection
from gui.post_experiment_action import PostExperimentMagnetAction
from gui.magnet_state import MagnetStateNotifier
from gui.close_confirmation import (
    CloseConfirmation,
    ConfirmCloseMixin,
    close_without_confirmation,
    confirm_close,
    describe_magnet,
)
from gui.stability_gate import StabilityMonitor
from gui.display_settings import (
    LIVE_VIEW_COLORMAP_KEY,
    LIVE_VIEW_KEY,
    colormap_for,
    load_view_colormap,
    populate_colormap_combo,
    save_view_colormap,
    select_colormap,
)
from gui.widgets.image_levels import ImageLevelsSection
from utils.camera_diagnostics import log_event
from framework.logging_setup import log_qt_message, setup_logging
from framework.frame_saving import (
    FrameAverager,
    camera_label,
    frame_metadata,
    save_frame,
)


LOGGER = logging.getLogger(__name__)

# "Save frame" writes here (the repository's data folder, like the count log).
_DEFAULT_FRAME_DIRECTORY = Path(__file__).resolve().parents[1] / "data"
# Most frames "Average N frames" accepts; how often a running average checks
# that the live view is still delivering its frames.
MAX_AVERAGED_FRAMES = 1000
_FRAME_CAPTURE_CHECK_MS = 250

# How long a "Stop and Close" waits for worker threads before closing anyway.
_CLOSE_WAIT_TIMEOUT_MS = 10_000

# A close right after a run ends: how long to wait for a worker thread whose
# window has already reported the run finished, before treating it as a
# running scan (the Zero Field worker still writes its timing file then).
_FINISHING_WORKER_GRACE_MS = 2_000

# Hardware release when the app dies from an unhandled exception: bounded,
# so an unreachable device can't keep a crashed process alive.
_FATAL_ERROR_SHUTDOWN_TIMEOUT_S = 20.0


def _tipped(text, field):
    """A form label carrying its field's tooltip."""
    label = QLabel(text)
    label.setToolTip(field.toolTip())
    return label


def _refresh_roi_summary(window):
    """Refresh the ROI section's summary. getattr: tests call
    _sync_roi_controls() on lightweight stand-ins without the section."""
    section = getattr(window, "roi_section", None)
    if section is not None:
        section.refresh_summary()


class MainWindow(ConfirmCloseMixin, QMainWindow):

    # Experiment lifetime, relayed to MagnetControlWindow's command lock.
    # experiment_started carries (experiment_name, magnet_is_swept), where
    # magnet_is_swept is the experiment class's MAGNET_IS_SWEPT constant.
    # With several experiments running at once it is re-emitted with the
    # combined state, and experiment_finished fires only when none remain.
    experiment_started = pyqtSignal(str, bool)
    experiment_finished = pyqtSignal()

    def __init__(self, sim=False, frame_directory=None):
        super().__init__()

        # Where "Save frame" writes (tests pass a temporary directory).
        self.frame_directory = Path(frame_directory or _DEFAULT_FRAME_DIRECTORY)

        # Running experiments, keyed by the window that started them:
        # window -> (experiment_name, magnet_is_swept).
        self._running_experiments = {}
        self.magnet_window = None
        self.lockin_camera_window = None
        self._init_close_state()

        self.setWindowTitle("NV Control")
        self.resize(1600, 800)

        # =====================================================
        # LOAD CONFIG
        # =====================================================

        self.cfg = ConfigManager("config/setupInfo.json")
        self.cfg.load()

        # =====================================================
        # INITIALIZE HARDWARE
        # =====================================================

        self.hw_manager = HardwareManager(self.cfg, force_sim=sim)
        self.hw_manager.initialize()
        try:
            self._build(sim)
        except Exception:
            # Construction failed after the hardware was connected: release
            # it (magnet off, Pulse Streamer closed, ...) before re-raising.
            LOGGER.exception("MainWindow construction failed; releasing hardware")
            try:
                self.hw_manager.shutdown()
            except Exception:
                LOGGER.exception("Hardware shutdown after a failed start failed")
            raise

    def _build(self, sim):
        self.hardware = self.hw_manager.get_hardware()
        self.camera = self.hardware["camera"]

        # What the magnet does when an experiment or queue ends. Applied
        # here on every experiment_finished, whether or not the magnet
        # window was ever opened; that window only shows/changes it.
        self.post_experiment_action = PostExperimentMagnetAction(
            self.hardware.get("magnet"), parent=self
        )
        self.experiment_finished.connect(self._apply_post_experiment_action)

        # The coil state as a Qt signal, one per app: the magnet notifies it
        # after every change, whoever made it (Magnet window, ODMR, Zero
        # Field, post-experiment action, shutdown). The Magnet window only
        # listens to this; no experiment talks to that window.
        self.magnet_state = MagnetStateNotifier(
            self.hardware.get("magnet"), parent=self
        )

        # =====================================================
        # STATE VARIABLES
        # =====================================================

        self.state = "IDLE"
        self.odmr_window = None
        self.zero_field_window = None
        self.odmr_analysis_window = None
        # self.acquisition_state is constructed below, once the exposure/
        # binning/baseline spinboxes exist -- built from their displayed
        # values so the GUI display is the single source of truth for the
        # startup default, not an independent dataclass default. See the
        # explicit push to the camera at the end of __init__.
        self._sensor_dimensions = self._read_sensor_dimensions()
        self._syncing_roi_controls = False

        # =====================================================
        # MAIN LAYOUT
        # =====================================================

        central = QWidget()
        self.setCentralWidget(central)

        main_layout = QHBoxLayout()
        central.setLayout(main_layout)

        # =====================================================
        # LEFT CONTROL PANEL (cards and sections, gui/style.py)
        # =====================================================

        left_panel = QVBoxLayout()
        left_panel.setSpacing(style.COLUMN_SPACING)
        main_layout.addLayout(left_panel, 2)

        # =====================================================
        # CAMERA
        # =====================================================

        camera_group, camera_form = style.card("Camera")
        self.camera_group = camera_group
        left_panel.addWidget(camera_group)

        self.start_button = QPushButton("Start Stream")
        self.start_button.setToolTip(
            "Start the live view: the camera streams and the image and count "
            "statistics update continuously. Experiments pause it while they "
            "own the camera.")
        self.start_button.clicked.connect(self.start_stream)
        self.stop_button = QPushButton("Stop Stream")
        self.stop_button.setToolTip("Stop the live view (the camera stops streaming).")
        self.stop_button.clicked.connect(self.stop_stream)
        camera_form.addRow(style.button_row(self.start_button, self.stop_button))

        try:
            exposure_min_s, exposure_max_s = self.camera.get_exposure_limits()
        except Exception as error:
            # get_exposure_limits() is an SDK call made during __init__ --
            # it must never prevent the app from starting. Fall back to
            # the previous hardcoded range and say so loudly.
            exposure_min_s, exposure_max_s = 0.001, 10.0
            LOGGER.warning(
                "camera.get_exposure_limits() failed (%r); falling back to the "
                "default %.3f-%.0f ms exposure range.",
                error, exposure_min_s * 1000, exposure_max_s * 1000)

        self.exposure_spin = QDoubleSpinBox()
        self.exposure_spin.setRange(exposure_min_s * 1000.0, exposure_max_s * 1000.0)
        self.exposure_spin.setDecimals(3)
        self.exposure_spin.setSuffix(" ms")
        self.exposure_spin.setValue(10.0)
        self.exposure_spin.setToolTip(
            "Camera exposure time, in milliseconds. Pushed to the camera "
            "immediately, and read back afterward -- the value shown may "
            "differ slightly from what you typed: the sensor quantises to "
            "the nearest row period, measured at ±3 µs (see CLAUDE.md). "
            f"Range ({exposure_min_s * 1000:.3f}-{exposure_max_s * 1000:.0f} "
            "ms) is queried live from the camera at startup."
        )
        self.exposure_spin.valueChanged.connect(self.set_exposure)
        camera_form.addRow(_tipped("Exposure:", self.exposure_spin), self.exposure_spin)

        self.binning_spin = QSpinBox()
        self.binning_spin.setRange(1, 8)
        self.binning_spin.setValue(1)
        self.binning_spin.setToolTip(
            "Camera pixel binning (NxN). Applied immediately to the "
            "camera; changes the acquired frame's pixel dimensions."
        )
        self.binning_spin.valueChanged.connect(self.set_binning)
        camera_form.addRow(_tipped("Binning:", self.binning_spin), self.binning_spin)

        self.baseline_spin = QDoubleSpinBox()
        self.baseline_spin.setRange(0.0, 65535.0)
        self.baseline_spin.setDecimals(1)
        self.baseline_spin.setSuffix(" counts")
        self.baseline_spin.setValue(0.0)
        self.baseline_spin.setToolTip(
            "Camera dark-count offset, subtracted from ROI means before ODMR "
            "contrast is computed.\n"
            "~120 counts measured on this rig (laser blocked, against "
            "~20,000 counts with laser on) -- re-measure if sample, ROI, "
            "or laser power changes.\n"
            "Measure by blocking the laser at your working exposure and "
            "entering the resulting ROI mean.\n"
            "0 disables the correction.\n"
            "The raw I_on/I_off traces are not baseline-corrected; only the "
            "contrast is."
        )
        self.baseline_spin.valueChanged.connect(self.set_baseline_counts)
        camera_form.addRow(_tipped("Camera baseline:", self.baseline_spin),
                           self.baseline_spin)

        # Full-sensor coordinates for camera acquisition.  Experiments
        # receive this value but never define a separate acquisition ROI
        # of their own. Built from the spinboxes just created above, not
        # AcquisitionState's own dataclass defaults, so what's displayed
        # is what this object holds from the moment it exists -- pushed
        # to the camera itself at the end of __init__.
        self.acquisition_state = AcquisitionState(
            exposure_s=self.exposure_spin.value() / 1000.0,
            binning=self.binning_spin.value(),
            baseline_counts=self.baseline_spin.value(),
        )

        # =====================================================
        # ROI (collapsible; the summary is the current ROI)
        # =====================================================

        self.roi_section = CollapsibleSection(
            "Acquisition ROI", settings_key="main/roi",
            tooltip="Show or hide the ROI coordinates. The line below the "
                    "title always shows the ROI in use.")
        left_panel.addWidget(self.roi_section)
        roi_form = self.roi_section.body_layout()

        self.roi_label = QLabel("Acquisition ROI: None")
        self.roi_label.setWordWrap(True)
        self.roi_label.setToolTip(
            "The acquisition ROI every experiment uses (the camera AOI), in "
            "effective binned pixels. Drag the red box on the image or edit "
            "the coordinates below.")
        roi_form.addRow(self.roi_label)

        coordinates_tooltip = (
            "Effective binned-pixel coordinates, 0-based. X/Y is the top-left "
            "corner; Width/Height extend from there. Applied on "
            "Enter/focus-out."
        )
        self.roi_coordinate_spins = {}
        for coordinate in ("X", "Y", "Width", "Height"):
            spin = QSpinBox()
            spin.setRange(
                -1_000_000 if coordinate in ("X", "Y") else 0,
                1_000_000,
            )
            spin.setSuffix(" px")
            spin.setKeyboardTracking(False)
            spin.setToolTip(f"ROI {coordinate.lower()}. {coordinates_tooltip}")
            spin.editingFinished.connect(self.apply_roi_coordinates)
            roi_form.addRow(_tipped(f"{coordinate}:", spin), spin)
            self.roi_coordinate_spins[coordinate.lower()] = spin

        self.reset_roi_button = QPushButton("Reset ROI")
        self.reset_roi_button.setToolTip(
            "Clear the acquisition ROI back to the full sensor."
        )
        self.reset_roi_button.clicked.connect(self.reset_acquisition_roi)
        roi_form.addRow(self.reset_roi_button)
        self.roi_section.set_summary_provider(lambda: self.roi_label.text())

        # =====================================================
        # EXPERIMENTS
        # =====================================================

        experiment_group, experiment_layout = style.card("Experiments", form=False)
        self.experiment_group = experiment_group
        left_panel.addWidget(experiment_group)

        self.open_odmr_button = QPushButton("ODMR")
        self.open_odmr_button.setToolTip(
            "Open the ODMR window: microwave frequency sweeps with the camera "
            "(ESR spectra, statistics, fits).")
        self.open_odmr_button.clicked.connect(self.open_odmr_window)
        self.open_odmr_button.setMinimumHeight(36)

        self.open_zero_field_button = QPushButton("Zero-Field Imaging")
        self.open_zero_field_button.setToolTip(
            "Open the Zero Field window: fluorescence images while sweeping "
            "the magnetic field, with multi-scan averaging and a run queue.")
        self.open_zero_field_button.clicked.connect(self.open_zero_field_window)
        self.open_zero_field_button.setMinimumHeight(36)
        experiment_layout.addLayout(style.button_row(
            self.open_odmr_button, self.open_zero_field_button))

        # =====================================================
        # HARDWARE
        # =====================================================

        hardware_group, hardware_layout = style.card("Hardware", form=False)
        self.hardware_group = hardware_group
        left_panel.addWidget(hardware_group)

        self.open_magnet_button = QPushButton("Magnet")
        self.open_magnet_button.setToolTip(
            "Open the magnet window: switch the coils on/off, set a field per "
            "axis, see the commanded/model field. Locked while an experiment "
            "runs.")
        self.open_magnet_button.setMinimumHeight(36)
        self.open_magnet_button.clicked.connect(
            self.open_magnet_window
        )
        hardware_layout.addWidget(self.open_magnet_button)

        self.open_lockin_camera_button = QPushButton("Lock-in Camera")
        self.open_lockin_camera_button.setMinimumHeight(36)
        self.open_lockin_camera_button.clicked.connect(self.open_lockin_camera_window)
        if self.hardware.get("lockin_camera") is not None:
            self.open_lockin_camera_button.setToolTip(
                "Open the lock-in camera (heliCam C4) window: test bursts with the "
                "LED test module, internal or external reference, the Pulse Streamer "
                "reference on ch4, read-back values. Refused while an experiment runs.")
        else:
            self.open_lockin_camera_button.setEnabled(False)
            self.open_lockin_camera_button.setToolTip(
                "No lock-in camera: setupInfo.json has no \"lockInCamera\" section, or "
                "the camera failed to connect at startup (see the startup summary / log).")
        hardware_layout.addWidget(self.open_lockin_camera_button)

        left_panel.addStretch()

        # =====================================================
        # STATUS (in the window's status bar)
        # =====================================================

        self.state_label = QLabel("State: IDLE")
        self.state_label.setToolTip("Live-view state of the main window.")
        self.statusBar().addPermanentWidget(self.state_label)

        # =====================================================
        # RIGHT IMAGE PANEL
        # =====================================================

        right_panel = QVBoxLayout()
        right_panel.setSpacing(style.COLUMN_SPACING)
        main_layout.addLayout(right_panel, 4)

        # The live image and its colormap in one card.
        self.live_view_group, live_view_layout = style.card("Live view", form=False)
        right_panel.addWidget(self.live_view_group, 3)

        # Same selector as the Zero Field window's (gui/display_settings.py).
        colormap_row = QHBoxLayout()
        self.colormap_combo = QComboBox()
        populate_colormap_combo(
            self.colormap_combo,
            tooltip=("Colour map of the live view. Display only; applied at "
                     "once and remembered for this view."))
        colormap_row.addWidget(_tipped("Colormap:", self.colormap_combo))
        colormap_row.addWidget(self.colormap_combo)
        colormap_row.addStretch()

        # Save the raw frame (framework/frame_saving.py). pyqtgraph's own
        # Export > HDF5 can't (see gui/pyqtgraph_export.py).
        self.average_frames_spin = style.int_spin(
            1, MAX_AVERAGED_FRAMES, 1, suffix="frames",
            tooltip=(
                "Average N frames: how many consecutive live-view frames "
                "\"Save frame\" averages (mean per pixel) before saving. "
                "1 = save one raw frame unchanged (16-bit TIFF). More than 1 "
                "needs the stream running; the mean is saved as a 32-bit "
                "float TIFF. Use it to reduce shot noise in a saved image."))
        colormap_row.addWidget(_tipped("Average:", self.average_frames_spin))
        colormap_row.addWidget(self.average_frames_spin)
        self.save_frame_button = QPushButton("Save frame")
        self.save_frame_button.setToolTip(
            "Save the raw camera frame (counts as the camera delivered them: "
            "no baseline subtraction, display scaling or colormap) to the "
            "data folder as <camera>_frame_<YYYYMMDD_HHMMSS>.tif (16-bit, or "
            "32-bit float for float data or a mean of several frames) plus a "
            ".json sidecar (camera, exposure, binning, ROI, readout settings, "
            "time, min/max). With the stream running it uses the next frame(s) "
            "the camera delivers after the click; with the stream stopped, the "
            "frame on screen. The saved path is shown in the status bar. Not "
            "available while an experiment uses the camera.")
        self.save_frame_button.clicked.connect(self.save_live_frame)
        colormap_row.addWidget(self.save_frame_button)
        live_view_layout.addLayout(colormap_row)

        # The newest live-view frame, unchanged, with the acquisition
        # settings it was received under (for "Save frame" while stopped),
        # and a running "Save frame" average (None when idle).
        self._last_live_frame = None
        self._last_live_frame_state = None
        self._frame_capture = None
        self._frame_capture_state = None
        self._frame_capture_check = QTimer(self)
        self._frame_capture_check.setInterval(_FRAME_CAPTURE_CHECK_MS)
        self._frame_capture_check.timeout.connect(self._check_frame_capture)

        self.image_plot = pg.PlotItem()
        self.image_plot.showAxis("bottom", True)
        self.image_plot.showAxis("left", True)
        self._pixel_axes_binning = None
        # Own name, not pyqtgraph's shared default "ImageView" (see
        # gui/pyqtgraph_teardown.py).
        self.image_view = pg.ImageView(view=self.image_plot, name="LiveView")
        live_view_layout.addWidget(self.image_view, 1)
        self._init_live_view_colormap()

        # Colour range of the live view (display only; gui/widgets/
        # image_levels.py): Auto percentiles by default, Manual, Hold.
        self.levels_section = ImageLevelsSection(
            LIVE_VIEW_KEY,
            apply_levels=lambda low, high: self.image_view.setLevels(low, high),
            histogram=self.image_view.getHistogramWidget().item,
            decimals=3, unit="counts")
        live_view_layout.addWidget(self.levels_section)

        # pyqtgraph's own "Normalization" box (Menu > Normalization), as a
        # folded section under the image; same widgets, same behaviour.
        self.normalization_section = ImageNormalizationSection(
            self.image_view, settings_key="main/normalization")
        live_view_layout.addWidget(self.normalization_section)

        # Statistics of the live-view mean counts. It only consumes frames
        # update_image() already received; it never touches the camera.
        self.count_statistics_panel = CountStatisticsPanel(
            settings_getter=self.get_acquisition_state,
            camera_owned=lambda: experiment_owns_camera(self.camera),
        )
        right_panel.addWidget(self.count_statistics_panel, 1)

        # Shared pre-experiment count stability check (gui/stability_gate.py):
        # it uses the panel's samples, and starts/stops the live view only
        # through start_stream()/stop_stream() below. Handed to every
        # experiment window.
        self.stability_monitor = StabilityMonitor(
            self.count_statistics_panel,
            live_view_running=lambda: self.timer.isActive(),
            start_live_view=self.start_stream,
            stop_live_view=self.stop_stream,
        )

        # ROI overlay
        self.roi = pg.RectROI(
            [50, 50],
            [80, 80],
            pen="r"
        )

        self.image_view.addItem(self.roi)
        self.roi.sigRegionChanged.connect(self.update_roi_info)
        self._sync_roi_controls()

        # =====================================================
        # LIVE VIEW TIMER
        # =====================================================

        self.timer = QTimer()
        self.timer.timeout.connect(self.update_image)
        self.live_view_timer = LiveViewTimerController(self.timer, 30)
        register_live_view_controller(self.camera, self.live_view_timer)
        register_camera_state_restorer(
            self.camera, self.apply_acquisition_state_to_camera
        )

        # Push the just-built acquisition_state (from the spinboxes'
        # displayed values) to the real camera now, once, deterministically
        # -- before any user interaction or experiment can run. Without
        # this, the camera keeps running at whatever the driver's own
        # __init__ hardcoded until the user happens to touch a spinbox,
        # start a stream, or run a scan, while the GUI already displays
        # different numbers. Called directly (not via apply_acquisition_state())
        # since no live view is running yet and no experiment can own the
        # camera this early in construction.
        self.apply_acquisition_state_to_camera()

    # =====================================================
    # OPEN MAGNET WINDOW
    # =====================================================

    def open_magnet_window(self):

        # Closing the magnet window only hides it, so reuse that instance
        # (hidden, minimised or behind): never a second one.
        if self._present_existing_window(self.magnet_window):
            return

        self.magnet_window = MagnetControlWindow(
            self.hardware,
            post_experiment_action=getattr(self, "post_experiment_action", None),
            magnet_state=getattr(self, "magnet_state", None),
        )

        self.experiment_started.connect(self.magnet_window.on_experiment_started)
        self.experiment_finished.connect(self.magnet_window.on_experiment_finished)
        # Opened mid-experiment: start locked rather than waiting for the
        # next start/finish transition.
        if self._running_experiments:
            self.magnet_window.on_experiment_started(
                *self._combined_experiment_state()
            )

        self.magnet_window.show()

        self.magnet_window.destroyed.connect(
            lambda: setattr(
                self,
                "magnet_window",
                None
            )
        )

    # =====================================================
    # OPEN LOCK-IN CAMERA WINDOW
    # =====================================================

    def _odmr_mw_power_dbm(self):
        """The ODMR window's current MW power (dBm), or None if it was not
        opened (the Lock-in Camera window's MW chop default)."""
        window = self.odmr_window
        try:
            return window.panel.mw_power_spin.value() if window is not None else None
        except RuntimeError:  # C++ object gone
            return None

    def open_lockin_camera_window(self):
        """The heliCam C4 tool window: one instance, shown again if hidden.
        It refuses bursts and the Pulse Streamer reference while an
        experiment runs (experiment_started/_finished), and its burst
        threads join the worker registry, so exit waits for them."""
        if self._present_existing_window(self.lockin_camera_window):
            return
        window = LockInCameraWindow(
            self.hardware,
            experiment_running=lambda: (self._combined_experiment_state()[0]
                                        if self._running_experiments else None),
            data_directory=self.frame_directory,
            mw_power_dbm=self._odmr_mw_power_dbm,
            # Presets and _last.json: config/lockin_presets/ (tests: a temporary
            # folder through NV_CONTROL_LOCKIN_PRESET_DIR).
            preset_directory=lockin_preset.default_directory(),
        )
        self.lockin_camera_window = window
        self.experiment_started.connect(window.on_experiment_started)
        self.experiment_finished.connect(window.on_experiment_finished)
        window.burst_started.connect(lambda: self._register_worker_thread(window))
        window.destroyed.connect(lambda: setattr(self, "lockin_camera_window", None))
        window.show()

    # =========================================================
    # EXPERIMENT LIFETIME (magnet control lock)
    # =========================================================

    def _combined_experiment_state(self):
        """(name, magnet_is_swept) summarizing every running experiment."""
        entries = list(self._running_experiments.values())
        name = " + ".join(entry_name for entry_name, _ in entries)
        return name, any(swept for _, swept in entries)

    def _experiment_window_started(self, window, name, magnet_is_swept):
        self._running_experiments[window] = (name, bool(magnet_is_swept))
        self._register_worker_thread(window)
        self.experiment_started.emit(*self._combined_experiment_state())

    def _experiment_window_finished(self, window):
        if self._running_experiments.pop(window, None) is None:
            return
        if self._running_experiments:
            # Another experiment is still running: stay locked, but update
            # the name/swept flag to what is still running.
            self.experiment_started.emit(*self._combined_experiment_state())
        else:
            self.experiment_finished.emit()

    def _apply_post_experiment_action(self):
        """The post-experiment magnet action, after every experiment and
        every queue (experiment_finished fires once, when none remain).
        Never after hardware shutdown: a worker that outlives a forced close
        must not command a magnet that is being shut down."""
        if self._shut_down:
            return
        action = getattr(self, "post_experiment_action", None)
        if action is not None:
            action.apply()

    @staticmethod
    def _present_existing_window(window):
        """Show and raise an existing window (hidden, minimised or behind).
        False if there is none (or it was deleted), so the caller builds one."""
        if window is None:
            return False
        try:
            if window.isMinimized():
                window.showNormal()
            else:
                window.show()
            window.raise_()
            window.activateWindow()
        except RuntimeError:  # the C++ window is gone
            return False
        return True

    # =========================================================
    # WORKER REGISTRY + CLOSE SAFETY
    # =========================================================
    # closeEvent() must not shut hardware down while an experiment worker
    # thread may still be commanding it. Every experiment window exposes
    # worker_thread() and request_stop(); a thread is registered when its
    # window announces run_started and removed on QThread.finished -- the
    # thread really exiting, which is later than run_finished (the worker
    # can still be running after emitting its finished signal).

    def _init_close_state(self):
        # Live worker threads: QThread -> the experiment window that owns it.
        self._worker_threads = {}
        self._closing_after_stop = False  # user chose "Stop and Close"
        self._force_close = False         # wait timed out; close regardless
        self._shut_down = False           # hardware shutdown already done
        self._close_timeout_timer = None
        # A close waiting for finished runs' threads to exit (see
        # _finishing_worker_threads()). When the grace runs out the close is
        # retried, and live threads then count as running scans again.
        self._finish_grace_timer = None
        self._finish_grace_expired = False

    def _register_worker_thread(self, window):
        thread = window.worker_thread()
        if thread is None or thread in self._worker_threads:
            return
        self._worker_threads[thread] = window
        # Bound method (not a lambda), so this runs on the GUI thread even
        # though QThread.finished is emitted from the worker thread.
        thread.finished.connect(self._on_worker_thread_finished)

    def _on_worker_thread_finished(self):
        self._worker_threads.pop(self.sender(), None)

    def _prune_exited_worker_threads(self):
        """Drop threads that have exited but whose finished signal has not
        been delivered yet (or whose QThread was already deleted)."""
        for thread in list(self._worker_threads):
            try:
                exited = thread.isFinished()
            except RuntimeError:  # deleteLater'd: it had finished
                exited = True
            if exited:
                self._worker_threads.pop(thread, None)

    def _finishing_worker_threads(self):
        """Live worker threads whose run has already ended.

        A window emits run_finished (dropping out of _running_experiments)
        as soon as its worker reports finished, stopped or error, but the
        thread exits a little later (the Zero Field worker still writes its
        timing file). Such a thread is not a running scan. Returns those
        threads, or None if any live thread belongs to a running experiment.
        """
        finishing = []
        for thread, window in self._worker_threads.items():
            if window in self._running_experiments:
                return None
            busy = getattr(window, "busy", None)
            if callable(busy) and busy():
                return None  # e.g. a lock-in test burst still running
            finishing.append(thread)
        return finishing

    def _wait_for_finishing_workers(self, threads):
        """Retry the close once *threads* have exited, or when the grace
        period ends, without blocking the GUI thread."""
        self.statusBar().showMessage("Finishing the last scan — closing shortly…")
        for thread in threads:
            try:
                # After the registry slot, so it sees the registry updated.
                thread.finished.connect(self._on_finishing_worker_exited)
            except RuntimeError:
                pass
        self._finish_grace_timer = QTimer(self)
        self._finish_grace_timer.setSingleShot(True)
        self._finish_grace_timer.timeout.connect(self._on_finish_grace_timeout)
        self._finish_grace_timer.start(_FINISHING_WORKER_GRACE_MS)

    def _end_finish_grace(self):
        if self._finish_grace_timer is not None:
            self._finish_grace_timer.stop()
            self._finish_grace_timer = None
        self.statusBar().clearMessage()

    def _on_finishing_worker_exited(self):
        if self._finish_grace_timer is None or self._shut_down:
            return
        if self._worker_threads:
            return
        self._end_finish_grace()
        self.close()

    def _on_finish_grace_timeout(self):
        if self._finish_grace_timer is None or self._shut_down:
            return
        self._end_finish_grace()
        self._finish_grace_expired = True
        try:
            self.close()
        finally:
            self._finish_grace_expired = False

    def _active_queue_windows(self):
        """Experiment windows whose run queue is active, including between
        runs (no worker thread then). Windows without a queue are skipped."""
        return [
            window for window in self._running_experiments
            if getattr(window, "queue_active", lambda: False)()
        ]

    def _ask_stop_and_close(self):
        """True for "Stop and Close", False for "Cancel"."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Scan in progress")
        box.setText(
            "A scan is running. Stop it and close the application, "
            "or cancel and return to the scan?"
        )
        stop_button = box.addButton(
            "Stop and Close", QMessageBox.ButtonRole.AcceptRole
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(stop_button)
        box.exec()
        return box.clickedButton() is stop_button

    def _begin_stop_and_close(self):
        """Stop every running scan and close once all workers have exited.

        Never blocks the GUI thread: the close is re-attempted from
        _on_worker_finished_for_close() or, at worst, _on_close_timeout().
        """
        for window in set(self._worker_threads.values()):
            try:
                window.request_stop()
            except Exception:
                LOGGER.exception("Failed to request stop for %r", window)
        self.statusBar().showMessage("Stopping scan — please wait…")
        for thread in list(self._worker_threads):
            # Connected after the registry slot, so it sees the registry
            # already updated for this thread.
            thread.finished.connect(self._on_worker_finished_for_close)
        self._close_timeout_timer = QTimer(self)
        self._close_timeout_timer.setSingleShot(True)
        self._close_timeout_timer.timeout.connect(self._on_close_timeout)
        self._close_timeout_timer.start(_CLOSE_WAIT_TIMEOUT_MS)

    def _on_worker_finished_for_close(self):
        if not self._closing_after_stop or self._shut_down:
            return
        if self._worker_threads:
            return
        if self._close_timeout_timer is not None:
            self._close_timeout_timer.stop()
        self.close()

    def _on_close_timeout(self):
        if self._shut_down:
            return
        if self._worker_threads:
            LOGGER.warning(
                "Closing after %.0f s with %d experiment worker thread(s) "
                "still running; hardware shutdown may race with them.",
                _CLOSE_WAIT_TIMEOUT_MS / 1000.0, len(self._worker_threads),
            )
        self._force_close = True
        self.close()

    # =========================================================
    # STATE
    # =========================================================

    def set_state(self, state):

        self.state = state
        self.state_label.setText(f"State: {state}")

    # =========================================================
    # STREAMING
    # =========================================================

    def start_stream(self):

        if self.state == "ODMR_RUNNING":
            return

        if not self.apply_acquisition_state():
            return

        if not start_live_stream_if_available(self.camera):
            return

        self.timer.start(30)

        self.set_state("LIVE_VIEW")

    def stop_stream(self):

        try:
            self.timer.stop()
        except Exception:
            pass

        try:
            self.camera.stop_stream()
        except Exception:
            pass

        self.set_state("IDLE")

    # =========================================================
    # IMAGE UPDATE
    # =========================================================

    def update_image(self):

        frame = self.camera.get_latest_frame()

        if frame is not None:
            self._last_live_frame = frame
            self._last_live_frame_state = self.acquisition_state
            if getattr(self, "_frame_capture", None) is not None:
                self._add_captured_frame(frame)
            self.count_statistics_panel.add_frame(frame)
            self._update_sensor_dimensions_from_full_frame(frame)
            log_event("gui_image_update", source="live stream", image_target="main live-view image")
            effective_roi = self.acquisition_state.effective_roi
            x0, y0 = (0, 0) if effective_roi is None else effective_roi[:2]
            height, width = frame.shape[:2]
            levels_section = getattr(self, "levels_section", None)
            levels = None if levels_section is None else levels_section.levels_for(frame)
            self.image_view.setImage(
                frame.T,
                autoRange=False,
                autoLevels=False,
                levels=levels,
                pos=(x0, y0),
            )
            binning = self.acquisition_state.binning
            self._update_pixel_axes(binning)
            self.image_view.getView().setRange(
                xRange=(x0, x0 + width),
                yRange=(y0, y0 + height),
                padding=0,
            )

    def _init_live_view_colormap(self):
        """Show and apply the remembered live-view colormap (UI-state store;
        the old setupInfo.json value is read once if none is stored yet),
        then track changes."""
        select_colormap(
            self.colormap_combo,
            load_view_colormap(LIVE_VIEW_KEY, cfg=getattr(self, "cfg", None),
                               legacy_key=LIVE_VIEW_COLORMAP_KEY),
        )
        self._apply_live_view_colormap(self.colormap_combo.currentText())
        self.colormap_combo.currentTextChanged.connect(
            self._on_live_view_colormap_changed
        )

    def _apply_live_view_colormap(self, name):
        # Set on the ImageView's own LUT, so it recolours the frame already
        # shown (stream running or not) and persists across setImage() calls.
        self.image_view.setColorMap(colormap_for(name))

    def _on_live_view_colormap_changed(self, name):
        self._apply_live_view_colormap(name)
        save_view_colormap(LIVE_VIEW_KEY, name)

    def _update_pixel_axes(self, binning):
        """Label plot axes with effective-pixel units when binning changes."""
        if getattr(self, "_pixel_axes_binning", None) == binning:
            return
        self.image_plot.setLabel(
            "bottom", f"X ({binning}x{binning} effective binned pixels)"
        )
        self.image_plot.setLabel(
            "left", f"Y ({binning}x{binning} effective binned pixels)"
        )
        self._pixel_axes_binning = binning

    # =========================================================
    # SAVE FRAME (raw live-view frame -> TIFF + JSON sidecar)
    # =========================================================

    @staticmethod
    def _frame_settings_key(state):
        """The settings that change what the camera delivers (not baseline)."""
        return (state.acquisition_roi, state.exposure_s, state.binning)

    def _frame_status(self, text):
        self.statusBar().showMessage(text)

    def save_live_frame(self):
        """"Save frame": stream running -> the next N distinct frames after
        the click (averaged if N > 1); stream stopped -> the frame on
        screen (N must be 1). Never calls the camera itself."""
        if self._frame_capture is not None:
            return
        if experiment_owns_camera(self.camera):
            self._frame_status(
                "Save frame: not available while an experiment uses the camera.")
            return
        count = self.average_frames_spin.value()
        if self.timer.isActive():
            # Frames from after the click only: the one on screen may still
            # be from before a settings change.
            self._frame_capture = FrameAverager(count, ignore=self._last_live_frame)
            self._frame_capture_state = self.acquisition_state
            self.save_frame_button.setEnabled(False)
            self.average_frames_spin.setEnabled(False)
            self._frame_capture_check.start()
            self._frame_status(
                "Save frame: waiting for the next frame…" if count == 1
                else f"Save frame: averaging 0 / {count} frames…")
            return
        if count > 1:
            self._frame_status(
                f"Save frame: averaging {count} frames needs the stream running. "
                "Start the stream, or set Average to 1 to save the frame on screen.")
            return
        if self._last_live_frame is None:
            self._frame_status("Save frame: no frame yet. Start the stream first.")
            return
        self._write_frame(self._last_live_frame, self._last_live_frame_state, 1)

    def _add_captured_frame(self, frame):
        capture = self._frame_capture
        if (self._frame_settings_key(self.acquisition_state)
                != self._frame_settings_key(self._frame_capture_state)):
            self._cancel_frame_capture("ROI, exposure or binning changed")
            return
        try:
            counted = capture.add(frame)
        except ValueError as error:
            self._cancel_frame_capture(str(error))
            return
        if not counted:
            return
        if capture.complete:
            state = self._frame_capture_state
            self._end_frame_capture()
            self._write_frame(capture.result(), state, capture.count,
                              raw_dtype=capture.raw_dtype)
        else:
            self._frame_status(
                f"Save frame: averaging {capture.collected} / {capture.count} frames…")

    def _check_frame_capture(self):
        """Cancel a running average when its frames stop coming."""
        if self._frame_capture is None:
            self._frame_capture_check.stop()
        elif experiment_owns_camera(self.camera):
            self._cancel_frame_capture("an experiment took the camera")
        elif not self.timer.isActive():
            self._cancel_frame_capture("the stream stopped")

    def _cancel_frame_capture(self, reason):
        capture = self._frame_capture
        self._end_frame_capture()
        if capture is not None:
            self._frame_status(
                f"Save frame cancelled after {capture.collected} / "
                f"{capture.count} frames: {reason}. Nothing saved.")

    def _end_frame_capture(self):
        self._frame_capture = None
        self._frame_capture_state = None
        self._frame_capture_check.stop()
        self.save_frame_button.setEnabled(True)
        self.average_frames_spin.setEnabled(True)

    def _write_frame(self, frame, state, count, raw_dtype=None):
        """Write the TIFF + sidecar; return the TIFF path (None on failure)."""
        metadata = frame_metadata(self.camera, state, count)
        try:
            tif_path, json_path = save_frame(
                frame, self.frame_directory, camera_label(self.camera),
                metadata, when=datetime.now(), raw_dtype=raw_dtype)
        except Exception as error:
            LOGGER.exception("Could not save the live-view frame")
            self._frame_status(f"Save frame failed: {error}")
            return None
        LOGGER.info("Saved live-view frame (%d averaged): %s (+ %s)",
                    count, tif_path, json_path.name)
        self._frame_status(f"Frame saved: {tif_path}")
        return tif_path

    # =========================================================
    # CAMERA SETTINGS
    # =========================================================

    def set_exposure(self, value_ms):
        self.acquisition_state = AcquisitionState(
            acquisition_roi=self.acquisition_state.acquisition_roi,
            exposure_s=value_ms / 1000.0,
            binning=self.acquisition_state.binning,
            baseline_counts=self.acquisition_state.baseline_counts,
        )
        self.apply_acquisition_state()

    def set_binning(self, value):
        previous_state = self.acquisition_state
        candidate_state = AcquisitionState(
            acquisition_roi=self.acquisition_state.acquisition_roi,
            exposure_s=self.acquisition_state.exposure_s,
            binning=value,
            baseline_counts=self.acquisition_state.baseline_counts,
        )
        self.acquisition_state = candidate_state
        applied = self.apply_acquisition_state()
        if applied is False:
            self.acquisition_state = previous_state
            blocker = QSignalBlocker(self.binning_spin)
            self.binning_spin.setValue(previous_state.binning)
            del blocker
            return

        # The Andor driver may align an ROI to the active binning and
        # SDK-reported AOI limits. Keep the authoritative GUI state in
        # sync with the ROI that was actually programmed.
        actual_roi = getattr(
            getattr(self, "camera", None), "roi", candidate_state.acquisition_roi
        )
        if actual_roi != candidate_state.acquisition_roi:
            self.acquisition_state = AcquisitionState(
                acquisition_roi=actual_roi,
                exposure_s=candidate_state.exposure_s,
                binning=candidate_state.binning,
                baseline_counts=candidate_state.baseline_counts,
            )
        sync_roi_controls = getattr(self, "_sync_roi_controls", None)
        if sync_roi_controls is not None:
            sync_roi_controls()

    def set_baseline_counts(self, value):
        """Update the camera dark-count offset. Never touches the camera --
        this is a pure software correction applied later in ODMR's
        process_frame(), not a hardware setting, so unlike set_exposure()/
        set_binning() this does not call apply_acquisition_state()."""
        self.acquisition_state = AcquisitionState(
            acquisition_roi=self.acquisition_state.acquisition_roi,
            exposure_s=self.acquisition_state.exposure_s,
            binning=self.acquisition_state.binning,
            baseline_counts=value,
        )

    # =========================================================
    # ROI
    # =========================================================

    def update_roi_info(self):
        """Apply a graphical ROI edit through the Main Window acquisition state."""
        if self._syncing_roi_controls:
            return
        self._set_acquisition_roi(
            self._roi_overlay_coordinates(), show_validation_error=False
        )

    def _roi_overlay_coordinates(self):

        pos = self.roi.pos()
        size = self.roi.size()

        return (
            int(pos.x()),
            int(pos.y()),
            int(pos.x() + size.x()),
            int(pos.y() + size.y())
        )

    def apply_roi_coordinates(self):
        """Apply effective binned-pixel coordinates as a sensor AOI."""
        x = self.roi_coordinate_spins["x"].value()
        y = self.roi_coordinate_spins["y"].value()
        width = self.roi_coordinate_spins["width"].value()
        height = self.roi_coordinate_spins["height"].value()
        if width <= 0 or height <= 0:
            self._sync_roi_controls()
            QMessageBox.warning(
                self,
                "Invalid ROI Coordinates",
                "ROI Width and Height must both be greater than zero.",
            )
            return
        self._set_acquisition_roi((x, y, x + width, y + height))

    def _set_acquisition_roi(self, roi, show_validation_error=True):
        """Apply one effective-pixel ROI as the authoritative sensor ROI."""
        try:
            sensor_roi = binned_roi_to_sensor(roi, self.acquisition_state.binning)
            sensor_roi = self._validate_acquisition_roi(sensor_roi)
        except ValueError as error:
            self._sync_roi_controls()
            if show_validation_error:
                QMessageBox.warning(self, "Invalid ROI Coordinates", str(error))
            return False

        candidate_state = AcquisitionState(
            acquisition_roi=sensor_roi,
            exposure_s=self.acquisition_state.exposure_s,
            binning=self.acquisition_state.binning,
            baseline_counts=self.acquisition_state.baseline_counts,
        )
        try:
            applied = apply_live_acquisition_state(
                self.camera, lambda: candidate_state.apply_to(self.camera)
            )
        except Exception as error:
            # Restore the current settings if the camera rejects an AOI rule.
            try:
                apply_live_acquisition_state(
                    self.camera,
                    lambda: self.acquisition_state.apply_to(self.camera),
                )
            except Exception:
                pass
            self._sync_roi_controls()
            if show_validation_error:
                QMessageBox.warning(
                    self, "Invalid ROI Coordinates", f"Camera rejected ROI: {error}"
                )
            return False

        if not applied:
            self._sync_roi_controls()
            if show_validation_error:
                QMessageBox.warning(
                    self,
                    "ROI Not Applied",
                    "The camera is currently owned by an experiment."
                )
            return False

        actual_roi = getattr(self.camera, "roi", sensor_roi)
        self.acquisition_state = AcquisitionState(
            acquisition_roi=actual_roi,
            exposure_s=candidate_state.exposure_s,
            binning=candidate_state.binning,
            baseline_counts=candidate_state.baseline_counts,
        )
        self._sync_roi_controls()
        return True

    def _validate_acquisition_roi(self, roi):
        """Validate AOI coordinates against the sensor without clipping them."""
        normalized_roi = validate_roi(roi)
        if normalized_roi is None:
            return None

        x0, y0, x1, y1 = normalized_roi
        sensor_dimensions = self._sensor_dimensions or self._read_sensor_dimensions()
        if sensor_dimensions is None:
            raise ValueError("Unable to determine sensor dimensions for ROI validation.")

        sensor_width, sensor_height = sensor_dimensions
        if x0 < 0 or y0 < 0:
            raise ValueError("ROI X and Y must be greater than or equal to zero.")
        if x1 > sensor_width or y1 > sensor_height:
            raise ValueError(
                "ROI must lie completely inside the sensor "
                f"({sensor_width} x {sensor_height} pixels)."
            )
        return normalized_roi

    def _read_sensor_dimensions(self):
        """Read dimensions only from already exposed camera properties."""
        image_shape = getattr(self.camera, "image_shape", None)
        if image_shape is not None and len(image_shape) >= 2:
            return int(image_shape[1]), int(image_shape[0])

        sdk_camera = getattr(self.camera, "cam", None)
        if sdk_camera is not None:
            try:
                return (
                    int(sdk_camera.getInt("SensorWidth")),
                    int(sdk_camera.getInt("SensorHeight")),
                )
            except Exception:
                pass
        return None

    def _update_sensor_dimensions_from_full_frame(self, frame):
        """Infer sensor size from a full-frame output if hardware size is unavailable."""
        if self._sensor_dimensions is not None or self.acquisition_state.acquisition_roi is not None:
            return
        if getattr(frame, "ndim", 0) >= 2:
            binning = self.acquisition_state.binning
            self._sensor_dimensions = (
                int(frame.shape[1]) * binning,
                int(frame.shape[0]) * binning,
            )
            self._sync_roi_controls()

    def _sync_roi_controls(self):
        """Show the sensor ROI in effective binned-pixel coordinates."""
        roi = self.acquisition_state.acquisition_roi
        binning = self.acquisition_state.binning
        if roi is None:
            sensor_dimensions = self._sensor_dimensions or self._read_sensor_dimensions()
            if sensor_dimensions is None:
                self.roi_label.setText("Acquisition ROI: Full sensor")
                _refresh_roi_summary(self)
                return
            width, height = sensor_dimensions
            width //= binning
            height //= binning
            coordinates = (0, 0, width, height)
            overlay_roi = (0, 0, width, height)
            self.roi_label.setText(
                f"Full sensor ({binning}x{binning} effective pixels): "
                f"x=0, y=0, w={width}, h={height}"
            )
        else:
            effective_roi = sensor_roi_to_binned(roi, binning)
            x0, y0, x1, y1 = effective_roi
            coordinates = (x0, y0, x1 - x0, y1 - y0)
            overlay_roi = effective_roi
            self.roi_label.setText(
                f"Acquisition ROI ({binning}x{binning} effective pixels): "
                f"x={x0}, y={y0}, "
                f"w={x1 - x0}, h={y1 - y0}"
            )

        for spin, value in zip(self.roi_coordinate_spins.values(), coordinates):
            blocker = QSignalBlocker(spin)
            spin.setValue(value)
            del blocker
        _refresh_roi_summary(self)

        x0, y0, x1, y1 = overlay_roi
        self._syncing_roi_controls = True
        try:
            self.roi.setPos((x0, y0), finish=False)
            self.roi.setSize((x1 - x0, y1 - y0), finish=False)
        finally:
            self._syncing_roi_controls = False

    def get_acquisition_roi(self):
        """Return the Main Window acquisition ROI in full-sensor coordinates."""
        return self.acquisition_state.acquisition_roi

    def get_acquisition_state(self):
        """Return the immutable Main-Window acquisition settings snapshot."""
        return self.acquisition_state

    def apply_acquisition_state_to_camera(self):
        """Apply state to an idle camera; ownership is managed by the caller."""
        self.acquisition_state.apply_to(self.camera)

    def apply_acquisition_state(self):
        """Safely update camera settings while preserving live-view state."""
        return apply_live_acquisition_state(
            self.camera, self.apply_acquisition_state_to_camera
        )

    def reset_acquisition_roi(self):
        """Return the user's acquisition configuration to full-sensor AOI."""
        self._set_acquisition_roi(None)

    def get_current_roi(self):
        """Deprecated compatibility alias for :meth:`get_acquisition_roi`."""
        return self.get_acquisition_roi()

    def get_current_exposure(self):
        """Deprecated compatibility accessor for Main-Window exposure."""
        return self.acquisition_state.exposure_s

    # =========================================================
    # ODMR WINDOW
    # =========================================================

    def open_odmr_window(self):

        # Reuse the existing window, even hidden (closing an idle window
        # only hides it) or minimised: a second instance would compete for
        # the same hardware, and must never exist while a scan runs.
        if self._present_existing_window(self.odmr_window):
            return

        self.odmr_window = ODMRWindow(
            hardware=self.hardware,
            camera=self.camera,
            acquisition_state_getter=self.get_acquisition_state,
            stability_monitor=getattr(self, "stability_monitor", None),
        )
        self.odmr_window.analysis_requested.connect(
            self.open_odmr_analysis_window
        )
        window = self.odmr_window
        window.run_started.connect(
            lambda: self._experiment_window_started(
                window, "ODMR", ODMRExperiment.MAGNET_IS_SWEPT
            )
        )
        window.run_finished.connect(
            lambda: self._experiment_window_finished(window)
        )

        self.odmr_window.show()

    def open_odmr_analysis_window(self):
        """Show the reusable offline ODMR analysis window."""
        if self.odmr_analysis_window is None:
            self.odmr_analysis_window = ODMRAnalysisWindow(parent=self)
            self.odmr_analysis_window.destroyed.connect(
                self._odmr_analysis_window_destroyed
            )

        self.odmr_analysis_window.show()
        self.odmr_analysis_window.raise_()
        self.odmr_analysis_window.activateWindow()

    def _odmr_analysis_window_destroyed(self, _object=None):
        self.odmr_analysis_window = None
    # =====================================================
    # ZERO-FIELD IMAGING WINDOW
    # =====================================================

    def open_zero_field_window(self):

        # Same rule as open_odmr_window(): one instance, shown again.
        if self._present_existing_window(getattr(self, "zero_field_window", None)):
            return

        self.zero_field_window = ZeroFieldWindow(

            hardware_manager=self.hw_manager,

            hardware=self.hardware,

            camera=self.camera,

            acquisition_state_getter=self.get_acquisition_state,

            stability_monitor=getattr(self, "stability_monitor", None),

        )
        window = self.zero_field_window
        window.run_started.connect(
            lambda: self._experiment_window_started(
                window, "Zero Field", ZeroFieldExperiment.MAGNET_IS_SWEPT
            )
        )
        window.run_finished.connect(
            lambda: self._experiment_window_finished(window)
        )

        self.zero_field_window.show()
    # =========================================================
    # MAIN GUI CLOSE WARNING + CLEAN EXIT
    # =========================================================

    def closeEvent(self, event):

        if self._shut_down:
            event.accept()
            return

        if self._finish_grace_timer is not None:
            # Already waiting for a finished run's thread to exit.
            event.ignore()
            return

        self._prune_exited_worker_threads()
        if (
            self._worker_threads
            and not self._active_queue_windows()
            and not (self._closing_after_stop or self._force_close
                     or self._finish_grace_expired)
        ):
            finishing = self._finishing_worker_threads()
            if finishing:
                # Every run has already ended; only its thread is still
                # exiting. Wait briefly for it instead of asking about a
                # "running" scan; the close is retried by itself.
                event.ignore()
                self._wait_for_finishing_workers(finishing)
                return

        # Gatekeeper: never shut hardware down under a live worker thread.
        # A Zero Field run queue between runs has no thread but is still a
        # running sequence, so it gets the same dialog.
        if (self._worker_threads or self._active_queue_windows()) and not self._force_close:
            if self._closing_after_stop:
                # Already stopping; the worker-finished slot or the
                # timeout will close again.
                event.ignore()
                return
            if not self._ask_stop_and_close():
                event.ignore()
                return
            self._closing_after_stop = True
            # A queue between runs ends synchronously here; one with a run
            # in progress is stopped by _begin_stop_and_close() below.
            for window in self._active_queue_windows():
                if window not in self._worker_threads.values():
                    window.request_stop()
            if self._worker_threads:
                # Defer: close is re-attempted once every worker exits.
                event.ignore()
                self._begin_stop_and_close()
                return
            # Every worker exited while the dialog was open: close now.

        # "Stop and Close" already confirmed the exit; don't ask twice.
        if not (self._closing_after_stop or self._force_close):
            # The shared close confirmation (gui/close_confirmation.py),
            # describing what exit does with the hardware right now.
            if not confirm_close(self, self.close_confirmation()):
                event.ignore()
                return

        self._shutdown_hardware()
        event.accept()

    def close_confirmation(self):
        """The exit question: what shutdown does with each device now, and
        which open windows hold unsaved results. Only asked when nothing is
        running (a running scan/queue gets the "Scan in progress" dialog)."""
        facts = []
        hardware = getattr(self, "hardware", None) or {}
        state = describe_magnet(hardware.get("magnet"))
        if state is not None:
            if state.startswith("coils on"):
                facts.append(f"Magnet: {state}; they are switched off "
                             "(0 A, outputs off) and the supplies disconnected.")
            else:
                facts.append(f"Magnet: {state}; the supplies are disconnected.")
        if hardware.get("pulse_streamer") is not None:
            facts.append("Pulse Streamer: all outputs set LOW (including the "
                         "polarity relays), any sequence stopped, connection closed.")
        if hardware.get("microwave") is not None:
            facts.append("SG386: RF output switched off, connection closed.")
        if hardware.get("camera") is not None:
            facts.append("Camera: live view and acquisition stopped, camera closed.")
        if hardware.get("lockin_camera") is not None:
            facts.append("Lock-in camera: acquisition stopped, LED test generator off, "
                         "device released.")
        window = getattr(self, "lockin_camera_window", None)
        if window is not None and getattr(window, "reference_loop_button", None) is not None                 and window.reference_loop_button.isChecked():
            facts.append("Lock-in reference on the Pulse Streamer stops.")
        panel = getattr(self, "count_statistics_panel", None)
        log = getattr(panel, "log", None)
        if log is not None:
            facts.append(f"Count log {getattr(log.path, 'name', log.path)} is closed.")
        for name, window in (
            ("ODMR window", getattr(self, "odmr_window", None)),
            ("Zero-Field Imaging window", getattr(self, "zero_field_window", None)),
            ("ODMR Analysis window", getattr(self, "odmr_analysis_window", None)),
        ):
            try:
                notes = list(window.unsaved_results()) if window is not None else []
                notes = [str(note) for note in notes]
            except Exception:  # a window without the method, or a stand-in
                notes = []
            if notes:
                facts.append(f"{name}: {', '.join(notes)} — lost on exit.")
        return CloseConfirmation("Exit NV Control", "Exit NV Control?", facts,
                                 confirm_text="Exit")

    def _close_tool_windows(self):
        """Close the non-experiment windows on exit.

        Qt quits when the last *visible* top-level window closes, so a
        visible magnet window used to keep the process running after Exit
        (hardware was already shut down by then). The magnet window has no
        closeEvent, so close() only hides it; it is also deleted, which
        disconnects its experiment_started/finished slots -- a worker that
        finishes after a forced close then can't trigger its post-experiment
        magnet command. The analysis window touches no hardware; while a
        pixel fit runs its closeEvent defers the close until the fit ends,
        and the process quits then.
        """
        magnet_window = getattr(self, "magnet_window", None)
        if magnet_window is not None:
            try:
                close_without_confirmation(magnet_window)
                magnet_window.deleteLater()
            except Exception:
                LOGGER.exception("Failed to close the magnet window")
            self.magnet_window = None
        lockin_window = getattr(self, "lockin_camera_window", None)
        if lockin_window is not None:
            try:
                if lockin_window.burst_running():
                    # Only after a forced close: never delete a live QThread;
                    # hide the window, the burst ends by its fetch timeout.
                    lockin_window.hide()
                else:
                    close_without_confirmation(lockin_window)
                    lockin_window.deleteLater()
            except Exception:
                LOGGER.exception("Failed to close the lock-in camera window")
            self.lockin_camera_window = None
        analysis_window = getattr(self, "odmr_analysis_window", None)
        if analysis_window is not None:
            try:
                close_without_confirmation(analysis_window)
            except Exception:
                LOGGER.exception("Failed to close the ODMR analysis window")

    def _shutdown_hardware(self):
        """Stop live view, close experiment and tool windows, shut hardware down."""

        self._shut_down = True
        if self._close_timeout_timer is not None:
            self._close_timeout_timer.stop()

        # Stop live view safely
        self.stop_stream()

        # A "Save frame" average still collecting: drop it (nothing saved).
        if getattr(self, "_frame_capture_check", None) is not None:
            self._cancel_frame_capture("the application is closing")

        # Close the count-statistics CSV log, if one is open.
        panel = getattr(self, "count_statistics_panel", None)
        if panel is not None:
            panel.close_log()

        # Close experiment windows; no scan is running by now, so each
        # window accepts its close.
        try:
            if self.odmr_window is not None:
                close_without_confirmation(self.odmr_window)
        except Exception:
            pass

        try:
            if getattr(self, "zero_field_window", None) is not None:
                close_without_confirmation(self.zero_field_window)
        except Exception:
            pass

        # Tool windows next: a visible one would keep the process alive
        # after the main window closes. Before hardware shutdown, so the
        # magnet window can't command a magnet that is being shut down.
        self._close_tool_windows()

        # Shut down hardware if HardwareManager supports it
        try:
            self.hw_manager.shutdown()
        except Exception:
            pass

        # Nothing shows the coil state any more: stop listening, so a later
        # hardware release (main()'s finally) has no listener left.
        magnet_state = getattr(self, "magnet_state", None)
        if magnet_state is not None:
            magnet_state.detach()

        # Worker threads have stopped (or the close was forced) and the
        # experiment windows are closed: no display will update again, so
        # empty pyqtgraph's view registry before Qt destroys the widgets.
        clear_view_registry()


def main():

    parser = argparse.ArgumentParser(description="NV Control Framework")
    parser.add_argument(
        "--sim",
        action="store_true",
        default=False,
        help="Launch with simulated hardware instead of connecting to real instruments.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Show DEBUG messages on the console too (they always go to the session log).",
    )
    args, _ = parser.parse_known_args()

    # Console: short INFO lines; session log file: everything (see
    # framework/logging_setup.py). Before anything connects.
    setup_logging(verbose=args.verbose)

    app = QApplication(sys.argv)
    # Normal launch only: the shared look, and remembered open/closed
    # sections (tests and scripts that build windows directly get neither,
    # so they always see the documented defaults).
    style.apply_app_style(app)
    # The mouse wheel only changes a combo/spin box that has focus; over an
    # unfocused one it scrolls the panel (gui/wheel_guard.py).
    install_wheel_guard(app)
    enable_state_persistence()

    windows = []
    install_fatal_error_hook(lambda: windows[0] if windows else None)
    try:
        win = MainWindow(sim=args.sim)
        windows.append(win)
        win.show()
        exit_code = app.exec()
    finally:
        # The normal Exit path has already shut the hardware down. Any other
        # way out of the event loop (app.quit(), an exception) releases it
        # here; MainWindow's own constructor releases it if it fails.
        if windows:
            release_hardware(windows[0])

    sys.exit(exit_code)


def release_hardware(window, timeout_s=_FATAL_ERROR_SHUTDOWN_TIMEOUT_S):
    """Shut the hardware down unless the window already did. Bounded:
    returns after *timeout_s* even if a device does not answer."""
    if window is None or getattr(window, "_shut_down", True):
        return
    window._shut_down = True
    finished = call_with_timeout(
        window.hw_manager.shutdown, timeout_s, "hardware shutdown")
    if not finished:
        LOGGER.error("Hardware shutdown did not finish within %.0f s", timeout_s)


def install_fatal_error_hook(window_getter):
    """Release the hardware when a fatal error is about to end the app.

    With Python's default sys.excepthook, PyQt6 ends the process with
    qFatal() -> abort() when an exception escapes some slots (plain
    signal/timer slots; others only print the traceback and carry on). An
    abort runs no finally/atexit code, so the magnet, supplies and Pulse
    Streamer used to be left as they were. sys.excepthook is deliberately
    not replaced (that would change which errors end the app); instead a Qt
    message handler sees the fatal message, shuts the hardware down
    (bounded), and returns, and Qt aborts exactly as before. Every Qt
    message, fatal included, goes into the logging setup first
    (framework/logging_setup.py::log_qt_message(): debug/info -> DEBUG,
    warning -> WARNING, critical/fatal -> ERROR).
    """
    from PyQt6.QtCore import QtMsgType, qInstallMessageHandler

    state = {"handling": False}

    def handler(mode, context, message):
        try:
            log_qt_message(mode, context, message)
        except Exception:  # never lose a Qt message, never raise into Qt
            sys.stderr.write(f"{message}\n")
            sys.stderr.flush()
        if mode != QtMsgType.QtFatalMsg or state["handling"]:
            return
        state["handling"] = True
        LOGGER.critical("Fatal error; releasing hardware before the app ends")
        try:
            release_hardware(window_getter())
        except Exception:
            LOGGER.exception("Hardware release after a fatal error failed")
        sys.stdout.flush()
        sys.stderr.flush()

    qInstallMessageHandler(handler)
    return handler


if __name__ == "__main__":
    main()
