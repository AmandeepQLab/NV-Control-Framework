import config
from experiments.odmr_experiment import (
    FIELD_MODE_CUSTOM,
    FIELD_MODE_LEAVE,
    FIELD_MODE_ZERO,
    VECTOR_ENTRY_DIRECTION,
    ODMRExperiment,
    commanded_vector_gauss,
    direction_entry,
    format_direction,
    magnet_field_problem,
    vector_entry,
)
import logging
import numpy as np # type: ignore
import time

from framework.logging_setup import format_duration
from framework.pulse_streamer_use import busy_reason as pulse_streamer_busy_reason

from PyQt6.QtWidgets import QMainWindow, QMessageBox, QDialog # type: ignore
from PyQt6.QtCore import QThread, pyqtSignal # type: ignore

from gui.panels.odmr_panel import ODMRPanel
from gui.widgets import run_button
from gui.stability_gate import StabilityWaitController
from gui.widgets.initial_fit_parameters_dialog import (
    InitialFitParametersDialog,
    check_manual_locations_in_range,
    manual_initial_guess,
)
from gui.odmr_worker import ODMRWorker
from data.data_manager import DataManager
from gui.pulse_sequence_window import PulseSequenceWindow
from gui.close_confirmation import (
    CloseConfirmation,
    ConfirmCloseMixin,
    close_without_confirmation,
    describe_magnet,
)
from framework.analysis.odmr_statistics import (
    calculate_odmr_statistics,
    load_odmr_statistics,
)

from analysis.odmr_fit import fit_single_lorentzian, fit_double_lorentzian

LOGGER = logging.getLogger(__name__)


# =====================================================
# ESTIMATE-ONLY CAMERA/VISA CONSTANTS
# =====================================================
# Measured facts about this rig's camera/VISA hardware, not user-tunable
# ODMR parameters -- no spinbox, no config key. Derived as medians pooled
# across all 23 data/odmr_timing_*.csv timing-diagnostics recordings
# (2026-08-06 through 2026-08-09; see estimate_odmr_time() below for how
# each is used).
#
# Calibration caveat: all 23 source recordings predate the MW
# switch-gating change (2026-08-10) and so include a per-frame VISA
# set_power() write (~1.5-1.6ms) that acquire_triggered_frame() no longer
# performs. CAMERA_PER_FRAME_OVERHEAD_S below is therefore ~1.5ms/frame
# higher than current-code reality -- estimates will run slightly high
# (roughly 2 * repeats * n_points * averages * 1.5ms per scan, well under
# 1% of a typical scan's total) until constants are re-derived from a
# post-switch-gating recording.

# camera.{trigger_mode_set,flush_pre,queue_buffer,acquisition_start} (arm)
# + camera.{acquisition_stop,flush_post} (disarm), once per scan.
CAMERA_ARM_DISARM_S = 0.160

# visa_set_frequency + visa_rf_on + visa_set_power_initial (SG386 VISA
# calls in ODMRExperiment.set_scan_point()), once per (point, average).
VISA_POINT_OVERHEAD_S = 0.0102

# load_sequence + reset_outputs (Pulse Streamer RPCs) + pulse.run() RPC +
# sensor readout (wait_buffer minus exposure/trigger_delay/fire_delay) +
# ~1.2ms unaccounted host/thread scheduling overhead (thread creation,
# Python call overhead), once per triggered frame (2 * repeats per point).
CAMERA_PER_FRAME_OVERHEAD_S = 0.0132

# 1200 x 900 fits a 1920 x 1080 screen with the taskbar visible (1032 px
# available; 991 px with the title bar) and shows the collapsed controls
# without scrolling. Clamped to a smaller screen; below that, and with the
# Dense/Delays sections expanded, the controls scroll.
_DEFAULT_WINDOW_SIZE = (1200, 900)
_TITLE_BAR_ALLOWANCE_PX = 40


def _format_vector(values):
    return "(" + ", ".join("?" if v is None else f"{v:g}" for v in values) + ")"


def target_field_gauss(config):
    """(x, y, z) G a scan with *config* commands, or None (leave as is).

    The experiment's own computation, so the window checks and shows
    exactly what the scan will command. ValueError for an invalid
    direction entry (zero direction, non-finite magnitude).
    """
    return commanded_vector_gauss(
        config, config.get("magnet_field_mode", FIELD_MODE_LEAVE)
    )


def field_status_text(config, magnet):
    """The "Field:" status line for a scan about to start with *config*."""
    if magnet is None:
        return "Field: no magnet available (not controlled)"
    mode = config.get("magnet_field_mode", FIELD_MODE_LEAVE)
    target = target_field_gauss(config)
    if mode == FIELD_MODE_ZERO:
        return f"Field: calibrated zero {_format_vector(target)} G"
    if mode == FIELD_MODE_CUSTOM:
        if vector_entry(config) == VECTOR_ENTRY_DIRECTION:
            direction, magnitude = direction_entry(config)
            return (
                f"Field: custom {magnitude:g} G along {format_direction(direction)}"
                f" = {_format_vector(round(v, 4) + 0.0 for v in target)} G"
            )
        return f"Field: custom {_format_vector(target)} G"
    if not magnet.is_enabled():
        return "Field: coils off (background)"
    vector = magnet.get_vector()
    model = [None if vector.get(a) is None else vector[a] * 10.0 for a in ("x", "y", "z")]
    return f"Field: left as is, coils on, model {_format_vector(model)} G"


def axis_limit_note(magnet, name):
    """Approximate reachable range of one axis, in Gauss, from its config."""
    note = f"Check your calibration limits in setupInfo.json (Helmholtz.{name.upper()})."
    try:
        axis = getattr(magnet, name)
        positive = axis.calibration["positive"]
        negative = axis.calibration["negative"]
        max_current = axis.max_current
        upper_gauss = 10.0 * (
            positive["magnetic_field_offset"]
            + positive["magnetic_field_ratio"] * max_current
        )
        lower_gauss = 10.0 * (
            negative["magnetic_field_offset"]
            - negative["magnetic_field_ratio"] * max_current
        )
    except (AttributeError, KeyError, TypeError):
        return note
    return (
        f"{name.upper()}-axis reachable range is about {lower_gauss:.1f} G to "
        f"{upper_gauss:.1f} G (max_current {max_current:g} A). {note}"
    )


class ODMRWindow(ConfirmCloseMixin, QMainWindow):

    stop_requested = pyqtSignal()
    analysis_requested = pyqtSignal()
    # Announce a run's lifetime to MainWindow, which relays it to the magnet
    # control lock. run_finished fires once per run_started, from
    # odmr_finished() -- ODMRWorker._finish() emits finished_signal exactly
    # once on every exit path (completion, stop, error).
    run_started = pyqtSignal()
    run_finished = pyqtSignal()

    def __init__(self, hardware, camera, acquisition_state_getter,
                 stability_monitor=None):
        super().__init__()

        self.setWindowTitle("ODMR Experiment")
        available = self.screen().availableGeometry() if self.screen() else None
        width, height = _DEFAULT_WINDOW_SIZE
        if available is not None:
            width = min(width, available.width())
            height = min(height, available.height() - _TITLE_BAR_ALLOWANCE_PX)
        self.resize(width, height)

        self.hardware = hardware
        self.camera = camera
        self.acquisition_state_getter = acquisition_state_getter

        self.data_manager = DataManager()

        self.latest_x = None
        self.latest_y = None
        # What the plot shows (displayed_data()): set after each completed
        # sweep; never a sweep in progress.
        self.display = None
        self.current_config = None
        self.scan_start_time = None

        self.odmr_worker = None
        self.odmr_thread = None
        self.odmr_running = False
        self.initial_fit_guesses = {"Single Lorentzian": None, "Double Lorentzian": None}
        # For the close confirmation: what the last scan was and where (if
        # anywhere) it was saved; whether a fit result is shown.
        self.scans_run = 0
        self.last_scan = None
        self.fit_shown = False
        self._close_after_stop = False

        self.panel = ODMRPanel()
        self.setCentralWidget(self.panel)

        self.panel.analysis_requested.connect(self.analysis_requested)
        self.panel.run_stop_button.clicked.connect(self.toggle_odmr)
        self.panel.sequence_button.clicked.connect(self.show_pulse_sequence)
        self.panel.plot_mode_combo.currentTextChanged.connect(self.refresh_plot)
        self.panel.fit_button.clicked.connect(self.fit_esr)
        self.panel.initial_fit_parameters_button.clicked.connect(self.supply_initial_fit_parameters)

        # The run/stop button follows the real run state: run_started and
        # run_finished, which every exit path (completion, stop, error)
        # reaches -- not the click. Same as the Zero Field window.
        self.run_started.connect(
            lambda: self.panel.set_run_button_state(run_button.RUNNING)
        )
        self.run_finished.connect(
            lambda: self.panel.set_run_button_state(run_button.IDLE)
        )

        # Optional count stability check before a run (gui/stability_gate.py).
        # Unavailable without the main window's live view (monitor None).
        self.stability_monitor = stability_monitor
        self.stability = None
        if stability_monitor is not None:
            self.stability = StabilityWaitController(
                stability_monitor, self.panel.stability_wait_bar, self
            )
        self.panel.stability_group.set_available(stability_monitor is not None)

        # Without a magnet the field group is disabled and scans leave the
        # field untouched (as "Leave magnet as is").
        self.panel.magnet_field_group.set_magnet(self._magnet())

    def _magnet(self):
        get = getattr(self.hardware, "get", None)
        return get("magnet") if callable(get) else None

    def _preflight_magnet_field(self, config):
        """Return False (after telling the user) if the field can't be set.

        Same rule as the Zero Field pre-scan check: plan_field() on every
        axis, pure calculation; only an out-of-range/non-finite target
        refuses. Runs before any state change, thread or stability wait.
        """
        magnet = self._magnet()
        if magnet is None:
            return True
        try:
            target = target_field_gauss(config)
        except ValueError as error:
            QMessageBox.critical(
                self,
                "Invalid field direction",
                f"{error}\n\nChoose a nonzero direction (nx, ny, nz) under "
                "\"Magnetic field during scan\".",
            )
            return False
        if target is None:
            return True
        problem = magnet_field_problem(magnet, target)
        if problem is None:
            return True
        axis, message = problem
        QMessageBox.critical(
            self,
            "Magnetic field out of range",
            f"{message}\n\nRequested field during scan: "
            f"{_format_vector(target)} G.\n{axis_limit_note(magnet, axis)}",
        )
        return False

    def _preflight_pulse_streamer(self):
        """False (after telling the user) while another tool -- the Lock-in
        Camera window's reference loop or test burst -- holds the Pulse
        Streamer (framework/pulse_streamer_use.py)."""
        get = getattr(self.hardware, "get", None)
        reason = pulse_streamer_busy_reason(get("pulse_streamer") if callable(get) else None)
        if reason is None:
            return True
        QMessageBox.critical(self, "Pulse Streamer in use", reason)
        return False

    # =====================================================
    # RUN / STOP TOGGLE
    # =====================================================

    def toggle_odmr(self):

        if self.odmr_running:
            self.stop_odmr()
        elif not self.stability_waiting():
            self.request_start()

    # =====================================================
    # STABILITY CHECK BEFORE START
    # =====================================================

    def stability_waiting(self):
        return self.stability is not None and self.stability.active

    def request_start(self):
        """Start a run; with the stability check on, wait for stable counts
        first. With it off this is exactly run_odmr()."""
        # Refuse an unreachable field before waiting, not after.
        if not self._preflight_pulse_streamer():
            return
        if not self._preflight_magnet_field(self.panel.get_config()):
            return
        settings = self.panel.stability_group.get_settings()
        if not settings.enabled or self.stability is None:
            self.run_odmr()
            return
        self.panel.set_run_button_state(run_button.BLOCKED)
        self.stability.begin(settings, self._stability_passed, self._stability_cancelled)

    def _stability_passed(self, record):
        self.panel.set_run_button_state(run_button.IDLE)
        self.run_odmr(stability_record=record)

    def _stability_cancelled(self, record):
        self.panel.set_run_button_state(run_button.IDLE)
        self.panel.time_label.setText(
            f"Not started: stability check {record['stability_outcome']}"
        )

    def cancel_stability_wait(self):
        if self.stability_waiting():
            self.stability.cancel()

    # =====================================================
    # DISPLAY PULSE SEQUENCE
    # =====================================================
    def show_pulse_sequence(self):

        config = self.panel.get_config()
        acquisition_state = self.acquisition_state_getter()
        config["exposure_s"] = acquisition_state.exposure_s

        from experiments.odmr_experiment import ODMRExperiment

        experiment = ODMRExperiment(
            self.hardware,
            config,
            acquisition_roi=acquisition_state.acquisition_roi,
        )

        repeats = config.get(
            "repeats",
            1
        )

        sequence = experiment.build_repeated_off_on_sequence(
            repeats
        )

        self.sequence_window = PulseSequenceWindow(
            sequence=sequence,
            channel_map=self.hardware["channels"],
            parent=self
        )

        self.sequence_window.show()

    # =====================================================
    # RUN ODMR
    # =====================================================

    def run_odmr(self, stability_record=None):

        acquisition_state = self.acquisition_state_getter()
        acquisition_roi = acquisition_state.acquisition_roi

        config = self.panel.get_config()
        # Checked again just before starting (the form or the magnet may
        # have changed during a stability wait); nothing has started yet.
        if not self._preflight_pulse_streamer():
            return
        if not self._preflight_magnet_field(config):
            return
        config["exposure_s"] = acquisition_state.exposure_s
        config["baseline_counts"] = acquisition_state.baseline_counts
        # Recorded in config.json and the statistics cube's metadata. With
        # the check off this is the only addition: stability_check_enabled.
        config.update(stability_record or {"stability_check_enabled": False})

        self.current_config = config.copy()
        self.fit_shown = False

        self.latest_x = None
        self.latest_y = None
        self.display = None
        self.panel.set_plot_title("")
        self.panel.set_statistics_status("Statistics: No completed acquisition")

        self.scan_start_time = time.time()

        estimated_s = self.estimate_odmr_time(config)
        self.panel.update_time_label(
            estimated_s=estimated_s,
            actual_s=None
        )

        self.odmr_running = True

        self.panel.reset_plot()
        self.panel.fit_button.setEnabled(False)
        self.panel.update_progress(0, config["steps"])
        self.panel.update_frequency(config["f_start"] / 1e9)
        self.panel.set_field_status(field_status_text(config, self._magnet()))

        self.panel.plot.enableAutoRange(False)
        self.panel.plot.setXRange(
            config["f_start"] / 1e9,
            config["f_stop"] / 1e9,
            padding=0
        )
        self.panel.plot.enableAutoRange(axis="y", enable=True)

        self.odmr_thread = QThread()

        self.odmr_worker = ODMRWorker(
            self.hardware,
            config,
            acquisition_roi=acquisition_roi,
            estimated_s=estimated_s,
        )

        self.odmr_worker.moveToThread(self.odmr_thread)

        self.stop_requested.connect(self.odmr_worker.stop)

        self.odmr_thread.started.connect(self.odmr_worker.start)

        self.odmr_worker.point_signal.connect(self.store_latest_data)
        self.odmr_worker.sweep_completed_signal.connect(self.show_completed_sweeps)
        self.odmr_worker.finished_signal.connect(self.odmr_finished)
        self.odmr_worker.finished_signal.connect(self.odmr_thread.quit)

        self.odmr_worker.error_signal.connect(self.show_error)
        self.odmr_worker.progress_signal.connect(self.panel.update_progress)
        self.odmr_worker.frequency_signal.connect(self.panel.update_frequency)

        self.run_started.emit()
        self.odmr_thread.start()

    # =====================================================
    # STOP ODMR
    # =====================================================

    def stop_odmr(self):

        if self.odmr_worker is not None:
            self.stop_requested.emit()

    # Experiment-window interface used by MainWindow's worker registry and
    # close-safety path (see CLAUDE.md). ZeroFieldWindow implements the same.
    def worker_thread(self):
        """The QThread running the current scan's worker, or None."""
        return self.odmr_thread

    def request_stop(self):
        """Ask the running scan to stop; it finishes asynchronously. A
        stability wait (no scan yet) is cancelled."""
        self.cancel_stability_wait()
        self.stop_odmr()

    # =====================================================
    # STORE DATA DURING SCAN
    # =====================================================

    def store_latest_data(self, x, y):
        """Every point: kept for saving at the end, never drawn (a sweep in
        progress is not mixed into the displayed mean)."""

        self.latest_x = x
        self.latest_y = y

    def show_completed_sweeps(self, completed, total, x, y, i_on, i_off):
        """After each completed sweep: draw the mean of the sweeps completed
        so far (sweep 1, then mean of 1-2, ...). No automatic fit; "Fit"
        fits what is shown. Display only -- saving uses latest_x/latest_y."""
        self.display = {
            "x": x, "y": y, "i_on": i_on, "i_off": i_off,
            "label": f"Average {completed} / {total}" if total > 1 else "",
        }
        self.refresh_plot()
        self.panel.fit_button.setEnabled(True)

    # =====================================================
    # ESTIMATE ODMR TIME
    # =====================================================

    def estimate_odmr_time(self, config):

        coarse = np.linspace(
            config["f_start"],
            config["f_stop"],
            config["steps"]
        )

        freq_list = [coarse]

        if config.get("use_dense_region", False):

            dense1 = np.linspace(
                config["dense1_center"] - config["dense1_width"] / 2,
                config["dense1_center"] + config["dense1_width"] / 2,
                config["dense1_steps"]
            )

            dense1 = dense1[
                (dense1 >= config["f_start"])
                & (dense1 <= config["f_stop"])
            ]

            freq_list.append(dense1)

            if config.get("num_dense_dips", 1) == 2:

                dense2 = np.linspace(
                    config["dense2_center"] - config["dense2_width"] / 2,
                    config["dense2_center"] + config["dense2_width"] / 2,
                    config["dense2_steps"]
                )

                dense2 = dense2[
                    (dense2 >= config["f_start"])
                    & (dense2 <= config["f_stop"])
                ]

                freq_list.append(dense2)

        n_points = len(
            np.unique(
                np.concatenate(freq_list)
            )
        )

        averages = config.get("averages", 1)
        repeats = config.get("repeats", 1)

        exposure_s = config.get("exposure_s", 0.02)
        trigger_delay_s = config.get("trigger_delay_s", 0.05)
        fire_delay_s = config.get("fire_delay_s", 0.010)
        reset_delay_s = config.get("reset_delay_s", 0.010)
        mw_settle_s = config.get("mw_settle_s", 0.0)
        pulse_lead_s = config.get("pulse_lead_s", 0.002)
        # pulse_tail_s deliberately not read here -- nothing in the
        # acquisition path waits for it (see build_sequence()/
        # acquire_triggered_frame() in ODMRExperiment).

        # Each triggered frame (acquire_triggered_frame()) pays
        # reset_delay_s + fire_delay_s once, then blocks on
        # grab_external_frame(), which itself waits out the sequence's own
        # baked-in trigger_delay_s + pulse_lead_s wait (build_sequence()'s
        # camera_t = trigger_delay_ns + pulse_lead_ns), then exposure_s,
        # then sensor readout -- all once per frame, and there are
        # 2 * repeats frames (OFF + ON) per point-average, not one.
        #
        # NOTE: at trigger_delay_s < 0.02s, roughly 1 frame in 9 hits a
        # reproducible ~400ms stall not modeled here at all -- see
        # "Known hardware quirks (ODMR timing)" in CLAUDE.md. This
        # formula is a best-estimate for the typical (non-stalled) case;
        # it will run 15-30% low for scans configured that way.
        frame_wall_s = (
            reset_delay_s + fire_delay_s + trigger_delay_s + pulse_lead_s
            + exposure_s + CAMERA_PER_FRAME_OVERHEAD_S
        )

        # set_scan_point() pays its VISA overhead + mw_settle_s once per
        # (point, average) -- not once per frame.
        time_per_point_avg = (
            VISA_POINT_OVERHEAD_S + mw_settle_s + 2 * repeats * frame_wall_s
        )

        return CAMERA_ARM_DISARM_S + n_points * averages * time_per_point_avg

    # =====================================================
    # REFRESH PLOT
    # =====================================================

    def displayed_data(self):
        """What the plot shows: the mean of the completed sweeps (set per
        completed sweep). Before any sweep completes nothing is shown while
        the scan runs; after it ends, the last acquired data (the run was
        stopped during its first sweep)."""
        display = getattr(self, "display", None)
        if display is not None:
            return display
        if getattr(self, "odmr_running", False):
            return None
        if self.latest_x is None or self.latest_y is None:
            return None
        worker = getattr(self, "odmr_worker", None)
        total = getattr(worker, "n_avg", 1)
        return {
            "x": self.latest_x, "y": self.latest_y,
            "i_on": getattr(worker, "i_on_data", None),
            "i_off": getattr(worker, "i_off_data", None),
            "label": (f"Incomplete sweep 1 / {total} (stopped)"
                      if isinstance(total, int) and total > 1 else ""),
        }

    def refresh_plot(self):

        data = self.displayed_data()
        if data is None:
            return

        mode = self.panel.get_plot_mode()

        if mode == "Mean I_on / I_off":

            if data["i_on"] is None or data["i_off"] is None:
                return

            self.panel.update_plot_raw(
                data["x"],
                data["i_on"],
                data["i_off"]
            )

        else:

            self.panel.update_plot_normalized(
                data["x"],
                data["y"]
            )
        self.panel.set_plot_title(data["label"])

    # =====================================================
    # FIT ESR
    # =====================================================

    def fit_esr(self):

        # Fits what the plot shows: the mean of the completed sweeps.
        display = getattr(self, "display", None)
        if display is not None:
            x, y = display["x"], display["y"]
        else:
            x, y = self.latest_x, self.latest_y

        if x is None or y is None:
            QMessageBox.warning(
                self,
                "Fit Error",
                "No ODMR data available."
            )
            return

        try:

            fit_type = self.panel.get_fit_type()
            manual = self.initial_fit_guesses[fit_type]
            if manual is not None:
                low, high = float(np.min(x)), float(np.max(x))
                check_manual_locations_in_range(fit_type, manual, low, high)

            initial_guess = manual_initial_guess(fit_type, manual)
            if fit_type == "Single Lorentzian":
                fit = fit_single_lorentzian(
                    x,
                    y,
                    **({} if initial_guess is None else {"initial_guess": initial_guess})
                )
            else:
                fit = fit_double_lorentzian(
                    x,
                    y,
                    **({} if initial_guess is None else {"initial_guess": initial_guess})
                )

            self.panel.update_fit_results(fit)
            self.fit_shown = True

            self.refresh_plot()

            self.panel.plot.plot(
                x,
                fit["fit_y"],
                pen="c",
                width=3
            )

        except Exception as e:

            QMessageBox.critical(
                self,
                "Fit Error",
                str(e)
            )

    def supply_initial_fit_parameters(self):
        fit_type = self.panel.get_fit_type()
        dialog = InitialFitParametersDialog(
            fit_type, self.initial_fit_guesses[fit_type], self
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.initial_fit_guesses[fit_type] = dialog.parsed_values()

    # =====================================================
    # FINISHED
    # =====================================================

    def odmr_finished(self):

        self.odmr_running = False
        self.scans_run = getattr(self, "scans_run", 0) + 1
        # First, so a failure in statistics/saving below can't leave the
        # magnet control window locked.
        self.run_finished.emit()  # also returns the run button to "Start"

        statistics_cube = getattr(self.odmr_worker, "statistics_cube", None)
        set_statistics_status = getattr(self.panel, "set_statistics_status", None)
        update_statistics = getattr(self.panel, "update_statistics", None)
        if statistics_cube is None:
            if callable(set_statistics_status):
                set_statistics_status("Statistics: Not available")
        elif callable(update_statistics):
            try:
                validated_cube = load_odmr_statistics(statistics_cube)
                statistics_result = calculate_odmr_statistics(validated_cube)
                update_statistics(statistics_result)
            except Exception as error:
                if callable(set_statistics_status):
                    detail = str(error).splitlines()[0][:120]
                    set_statistics_status(
                        f"Statistics: Processing failed ({detail or type(error).__name__})"
                    )

        # Stopped (or failed) before the last sweep: keep showing the mean of
        # the completed sweeps, and say so.
        display = getattr(self, "display", None)
        worker = getattr(self, "odmr_worker", None)
        total = getattr(worker, "n_avg", None)
        completed = getattr(worker, "completed_averages", None)
        if display is not None and total is not None and completed is not None \
                and completed < total and display["label"]:
            display["label"] += " (stopped)"
        self.refresh_plot()
        self.panel.fit_button.setEnabled(True)

        if self.scan_start_time is not None:
            actual_s = time.time() - self.scan_start_time
        else:
            actual_s = None

        if self.current_config is not None:
            estimated_s = self.estimate_odmr_time(self.current_config)
        else:
            estimated_s = None

        self.panel.update_time_label(
            estimated_s=estimated_s,
            actual_s=actual_s
        )

        # What the scan did with the magnet (ODMRExperiment.
        # setup_magnet_field()), recorded in config.json; the statistics
        # cube gets the same keys from the worker.
        magnet_record = getattr(
            getattr(self.odmr_worker, "experiment", None), "magnet_field_record", None
        )
        if magnet_record and self.current_config is not None:
            self.current_config.update(magnet_record)
        # getattr: tests drive odmr_finished() on lightweight stand-ins.
        record_last_scan = getattr(self, "_record_last_scan", None)
        if record_last_scan is not None:
            record_last_scan(completed, total)

        if (
            self.current_config is not None
            and self.current_config.get("save_data", True)
            and self.latest_x is not None
            and self.latest_y is not None
        ):

            freqs_hz = np.array(self.latest_x) * 1e9
            signal = np.array(self.latest_y)

            i_off = np.array(self.odmr_worker.i_off_data)
            i_on = np.array(self.odmr_worker.i_on_data)

            # Camera's genuinely read-back exposure at scan start (see
            # ODMRExperiment.configure_acquisition()), alongside the
            # requested exposure_s already in current_config -- lets the
            # real quantisation/drift magnitude be seen from saved data
            # rather than assumed.
            actual_exposure_s = getattr(
                self.odmr_worker.experiment, "actual_exposure_s", None
            )
            if actual_exposure_s is not None:
                self.current_config["camera_exposure_actual_s"] = actual_exposure_s

            output_folder = self.data_manager.save_odmr(
                freqs_hz,
                signal,
                self.current_config,
                i_off=i_off,
                i_on=i_on,
            )
            if statistics_cube is not None:
                statistics_cube.save(output_folder / "odmr_statistics.h5")
            if getattr(self, "last_scan", None) is not None:
                self.last_scan["saved_to"] = str(output_folder)

        # getattr: tests drive odmr_finished() on lightweight stand-ins.
        log_scan_end = getattr(self, "_log_scan_end", None)
        if log_scan_end is not None:
            log_scan_end()

        if getattr(self, "_close_after_stop", False):
            # The user confirmed "Stop and Close" while the scan ran.
            self._close_after_stop = False
            close_without_confirmation(self)

    def _log_scan_end(self):
        """One console line when a scan ends (details are in the log)."""
        worker = getattr(self, "odmr_worker", None)
        if worker is None:
            return
        freqs = getattr(worker, "freqs_sorted", None)
        points = 0 if freqs is None else len(freqs)
        total = getattr(worker, "n_avg", None)
        completed = getattr(worker, "completed_averages", None)
        try:
            sequences = worker.sequences_streamed()
        except Exception:
            sequences = None
        start = getattr(self, "scan_start_time", None)
        duration = format_duration(time.time() - start) if start else "?"
        scan = getattr(self, "last_scan", None) or {}
        error = getattr(self, "_last_error", None)
        if error:
            outcome, level = f"failed ({error})", logging.ERROR
        elif completed is not None and total and completed < total:
            outcome, level = f"stopped after {completed} of {total} averages", logging.INFO
        else:
            outcome, level = "finished", logging.INFO
        saved = (f"saved to {scan['saved_to']}" if scan.get("saved_to")
                 else "not saved")
        parts = [f"{points} points × {total} average{'s' if total != 1 else ''}"
                 if total else f"{points} points"]
        if sequences is not None:
            parts.append(f"{sequences} sequences streamed")
        parts += [duration, saved]
        LOGGER.log(level, "ODMR scan %s: %s", outcome, ", ".join(parts))
        self._last_error = None

    def _record_last_scan(self, completed, total):
        config = self.current_config or {}
        self.last_scan = {
            "f_start_hz": config.get("f_start"),
            "f_stop_hz": config.get("f_stop"),
            "points": None if self.latest_x is None else len(self.latest_x),
            "averages": total if total is not None else config.get("averages"),
            "completed": completed,
            "save_data": bool(config.get("save_data", True)),
            "has_data": self.latest_x is not None,
            "saved_to": None,
        }

    # =====================================================
    # ERROR MESSAGE
    # =====================================================

    def show_error(self, message):

        # For the scan's end line (logged when the worker finishes).
        self._last_error = " ".join(str(message).split())

        QMessageBox.critical(
            self,
            "ODMR Error",
            message
        )

    # =====================================================
    # CLOSE (confirmed: gui/close_confirmation.py)
    # =====================================================

    def last_scan_text(self):
        """One line on the last scan and whether it is saved, or None."""
        scan = self.last_scan
        if scan is None:
            return None
        parts = []
        if scan["f_start_hz"] is not None and scan["f_stop_hz"] is not None:
            parts.append(f"{scan['f_start_hz'] / 1e9:.6g}–{scan['f_stop_hz'] / 1e9:.6g} GHz")
        if scan["points"]:
            parts.append(f"{scan['points']} points")
        if scan["averages"]:
            averages = scan["averages"]
            completed = scan["completed"]
            if completed is not None and completed < averages:
                parts.append(f"stopped after {completed} of {averages} averages")
            else:
                parts.append(f"{averages} average{'s' if averages != 1 else ''}")
        what = f"The last scan ({', '.join(parts)})" if parts else "The last scan"
        if not scan["has_data"]:
            return f"{what} produced no data."
        if scan["saved_to"]:
            return f"{what} is saved in {scan['saved_to']}."
        return (f"{what} is not saved (\"Save data\" was off); its spectrum "
                "exists only in this window.")

    def unsaved_results(self):
        """Short notes on results that exist only in memory (for MainWindow's
        exit question)."""
        notes = []
        if self.last_scan and self.last_scan["has_data"] and not self.last_scan["saved_to"]:
            notes.append("last scan not saved")
        if self.fit_shown:
            notes.append("fit result not saved")
        return notes

    def close_confirmation(self):
        title = "Close ODMR Experiment"
        magnet = describe_magnet(self.hardware.get("magnet")) if self.hardware else None
        if self.odmr_running:
            save_on = bool((self.current_config or {}).get("save_data", True))
            return CloseConfirmation(
                title, "An ODMR scan is running. Stop it and close the ODMR window?",
                [
                    "The scan stops after the current frequency point; the "
                    "window closes once it has stopped.",
                    "Data acquired so far is saved (\"Save data\" is on)." if save_on
                    else "Data acquired so far is not saved (\"Save data\" is off); "
                         "it stays in this window.",
                    "The post-experiment magnet action then runs as after any scan.",
                ],
                confirm_text="Stop and Close",
            )
        facts = []
        if self.stability_waiting():
            facts.append("Waiting for stable counts: closing cancels this start "
                         "(nothing has been measured).")
        facts.append(self.last_scan_text() or "No scan has been run in this window.")
        if self.fit_shown:
            facts.append("The fit result shown is not saved anywhere.")
        if magnet:
            facts.append(f"Magnet: {magnet}. Closing this window leaves it as it is"
                         + (" (the post-experiment action already ran after the "
                            "last scan)." if self.scans_run else "."))
        facts.append("Settings, plot and result are kept while the app runs: "
                     "closing only hides this window (reopen it with ODMR).")
        return CloseConfirmation(title, "Close the ODMR window?", facts)

    def confirmed_close_event(self, event):

        # MainWindow is the close gatekeeper (it waits for worker threads
        # before shutting hardware down). Here, a running scan is asked to
        # stop; the window stays open until it has finished, then closes
        # by itself (the user already confirmed "Stop and Close").
        if self.odmr_running:
            self._close_after_stop = not getattr(
                self, "_closing_without_confirmation", False)
            self.request_stop()
            event.ignore()
            return

        # Waiting for stable counts: nothing has started, so cancel the
        # wait (restoring the live view) and close.
        if getattr(self, "stability", None) is not None:
            self.cancel_stability_wait()
        event.accept()
