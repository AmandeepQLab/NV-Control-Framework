import contextlib
import io
import logging
import re

from pulsestreamer import PulseStreamer, OutputState

from hardware.pulse_streamer.loop_sequence import (
    compile_analog_loop,
    compile_loop,
    loop_state,
    reference_period_ns,
    square_wave,
)

LOGGER = logging.getLogger(__name__)


PROBLEM_WORDS = ("error", "fail", "warning", "not compatible", "cannot",
                 "can't", "unable", "exception")


def problem_lines(text):
    """Lines of captured client output that read like a warning or error."""
    return [line for line in (text or "").splitlines()
            if any(word in line.lower() for word in PROBLEM_WORDS)]


def parse_client_notice(text):
    """(firmware, client, note) from the client's connect output.

    The pulsestreamer client prints its firmware/client versions and an
    update recommendation when it connects; nothing is changed here, the
    text is only summarised (full text goes to the session log)."""
    firmware = re.search(r"firmware:\s*v([\w.]+)", text)
    client = re.search(r"Client software:\s*v([\w.]+)", text)
    note = None
    if "recommend updating your client software" in text:
        note = "newer client software available, see log"
    elif "recommend updating the firmware" in text:
        note = "firmware update available, see log"
    return (firmware.group(1) if firmware else None,
            client.group(1) if client else None, note)


class SwabianPulseStreamer:

    def __init__(self, ip_address, channel_map=None):
        self.ip_address = ip_address
        self.channel_map = channel_map or {}
        self.ps = None
        self.sequence = None
        # Manual controls: set_digital_output -> cache -> sync_outputs -> hardware.
        # Experiments: load_sequence -> compile_sequence -> run -> hardware.
        # Keeping these paths separate prevents manual controls from replacing
        # experiment pulse sequences.
        self.persistent_outputs = {
            channel: False
            for channel in self.channel_map.values()
        }
        # From the client's connect output (parse_client_notice()).
        self.firmware_version = None
        self.client_version = None
        self.version_note = None
        # close(): problems in its steps (for the shutdown summary).
        self.close_problems = []
        # The exact-period loop now streaming (start_loop()), or None.
        self.loop = None

    def connect(self):
        # The client prints a banner and a firmware/client version notice
        # to stdout while connecting; capture it, keep the full text in the
        # session log, and summarise it in the startup summary.
        captured = io.StringIO()
        try:
            with contextlib.redirect_stdout(captured):
                self.ps = PulseStreamer(self.ip_address)
        except Exception:
            if captured.getvalue().strip():
                LOGGER.warning("Pulse Streamer client output before the failure:\n%s",
                               captured.getvalue().strip())
            raise
        text = captured.getvalue().strip()
        if text:
            LOGGER.debug("Pulse Streamer client output at connect:\n%s", text)
        # Captured is not hidden: any line that reads like a warning or an
        # error also goes to the console (the version notice does not).
        problems = problem_lines(text)
        if problems:
            LOGGER.warning("Pulse Streamer client reported at connect:\n%s",
                           "\n".join(problems))
        self.firmware_version, self.client_version, self.version_note = (
            parse_client_notice(text))
        LOGGER.debug("Connected to %s", self.ip_address)

    def load_sequence(self, sequence):
        sequence.validate()
        self.sequence = sequence

    def compile_sequence(self):
        if self.sequence is None:
            raise RuntimeError("No sequence loaded")

        # Build experiment timing, then merge pulse overrides onto the
        # persistent output state for every affected digital channel.
        events = set([0])

        for p in self.sequence.digital_pulses:
            events.add(p.start_ns)
            events.add(p.start_ns + p.duration_ns)

        # Add a short tail so pulse channels return to their persistent state.
        end_time = max(events)
        events.add(end_time + 1000)

        times = sorted(events)

        channels = set(self.persistent_outputs)
        channels.update(
            p.channel for p in self.sequence.digital_pulses
        )

        compiled = {}

        for ch in sorted(channels):
            pattern = []

            for i in range(len(times) - 1):
                t0 = times[i]
                t1 = times[i + 1]
                duration = t1 - t0

                state = int(self.get_digital_output(ch))

                for p in self.sequence.digital_pulses:
                    if p.channel == ch:
                        if p.start_ns <= t0 < p.start_ns + p.duration_ns:
                            state = p.state

                pattern.append((duration, state))

            compiled[ch] = pattern

        return compiled

    def _end_loop_for(self, caller):
        if self.loop is not None:
            LOGGER.warning("%s replaces the running %.3f Hz loop on channel(s) %s; "
                           "the loop has stopped", caller, self.loop["frequency_hz"],
                           sorted(self.loop["channels"]))
            self.loop = None

    def run(self, n_runs=None, final=None):
        """Stream the loaded sequence to hardware.

        n_runs is passed through to PulseStreamer.stream() only when given
        explicitly; omitting it preserves today's behavior exactly (the
        vendor SDK's own default, REPEAT_INFINITELY -- the sequence loops
        until replaced by the next stream() call). ODMR's single
        triggered-frame call site passes n_runs=1 so exactly one gate
        fires per frame. reset_outputs()/sync_outputs() and any other
        caller are deliberately left on the unchanged default -- they are
        not part of this change.

        final defaults to the *current* persistent_outputs state (not the
        SDK's own OutputState.ZERO() default) regardless of n_runs. Under
        looping this is never reached (the sequence never "finishes" in
        the firmware's sense), so it costs nothing there. It matters once
        a finite n_runs is requested: without it, every digital channel --
        including all three magnet polarity relay channels, which share
        this same persistent_outputs dict and this same PulseStreamer
        instance -- would be zeroed the instant the sequence completes,
        regardless of what it was actually last commanded to. Mirrors
        exactly what compile_sequence()'s own trailing tail segment
        already holds each channel at while the sequence is playing.
        """
        compiled = self.compile_sequence()
        self._end_loop_for("run()")

        seq = self.ps.createSequence()

        for ch, pattern in compiled.items():
            seq.setDigital(ch, pattern)

        if final is None:
            final = OutputState(
                digi=[ch for ch, state in self.persistent_outputs.items() if state]
            )

        if n_runs is None:
            self.ps.stream(seq, final=final)
        else:
            self.ps.stream(seq, n_runs=n_runs, final=final)

        # Once per triggered frame: session log only.
        LOGGER.debug("Sequence streamed to hardware")

    def reset_outputs(self, duration_ns=1000, preserve_persistent=True):
        """
        Force a clean baseline on every known digital output.

        preserve_persistent=True (default, used by every per-frame caller)
        holds each channel at its persistent_outputs value rather than
        hardcoding LOW -- channels nothing has ever called
        set_digital_output() for (greenLaser/MW/detector) are
        always False there, so this is behaviorally identical to the old
        unconditional-LOW behavior for them. It matters for a channel that
        IS commanded, like each magnet polarity relay (X=6/Y=7/Z=3): this
        method is called once per triggered ODMR frame, and forcing that
        channel LOW here every time -- ignoring what it was actually
        commanded to -- was the bug (mirrors the same fix already applied
        to run()'s final state; see that method's docstring). Mirrors
        compile_sequence()'s own baseline-state logic, which already reads
        get_digital_output(ch) for any channel not touched by the loaded
        sequence's own pulses.

        preserve_persistent=False forces every channel to LOW regardless
        of persistent_outputs -- used only by close(), where de-energizing
        everything (including the relay) at shutdown is the correct
        behavior, unlike the per-frame case.
        """
        channels = set(self.persistent_outputs)

        if self.channel_map:
            channels.update(self.channel_map.values())

        if self.sequence is not None:
            for p in self.sequence.digital_pulses:
                channels.add(p.channel)

        self._end_loop_for("reset_outputs()")
        seq = self.ps.createSequence()

        for ch in channels:
            state = int(self.get_digital_output(ch)) if preserve_persistent else 0
            seq.setDigital(ch, [(duration_ns, state)])

        self.ps.stream(seq)

    def set_digital_output(self, channel, state):
        """
        Store one persistent digital output state.
        """
        self.persistent_outputs[channel] = bool(state)

    def sync_outputs(self):
        """
        Synchronize cached persistent digital outputs with hardware.

        While a loop runs (start_loop()), the loop is streamed again with
        the new persistent levels instead, so a relay change neither stops
        the lock-in reference nor leaves the relay at its old level.
        """
        if self.loop is not None:
            self._stream_loop(self.loop["period_ns"], self.loop["windows"],
                              self.loop.get("info"), self.loop.get("analog"))
            LOGGER.debug("sync_outputs: loop re-streamed with persistent levels %s",
                         self.persistent_outputs)
            return
        seq = self.ps.createSequence()

        for channel, state in self.persistent_outputs.items():
            seq.setDigital(
                channel,
                [(100_000_000, int(state))]
            )

        self.ps.stream(seq)

    def get_digital_output(self, channel):
        """
        Return the persistent state stored for one digital output.
        """
        return self.persistent_outputs.get(channel, False)

    # =====================================================
    # EXACT-PERIOD LOOPS (lock-in camera reference)
    # =====================================================

    def _persistent_state(self):
        # Analog outputs idle at 0 V (OutputState's default A0 = A1 = 0).
        return OutputState(
            digi=[ch for ch, state in self.persistent_outputs.items() if state])

    def _stream_loop(self, period_ns, high_windows, info=None, analog=None):
        compiled = compile_loop(period_ns, high_windows, self.persistent_outputs)
        analog_compiled = compile_analog_loop(period_ns, analog)
        seq = self.ps.createSequence()
        for ch, pattern in compiled.items():
            seq.setDigital(ch, pattern)
        for ch, pattern in analog_compiled.items():
            seq.setAnalog(ch, pattern)
        self.ps.stream(seq, n_runs=PulseStreamer.REPEAT_INFINITELY,
                       final=self._persistent_state())
        self.loop = loop_state(period_ns, high_windows, info, analog)
        return compiled

    def start_loop(self, period_ns, high_windows, info=None, analog=None):
        """Loop one exact *period_ns* pass forever (no tail): channels in
        *high_windows* ({ch: [(start_ns, duration_ns)]}) are HIGH inside
        their windows, every other channel holds its persistent level.
        *analog* ({analog ch: [(start_ns, duration_ns, volts)]}) drives the
        analog outputs (0 V outside the windows; channels not named stay at
        0 V). Replaces whatever was streaming. Returns the compiled
        digital patterns."""
        compiled = self._stream_loop(period_ns, high_windows, info, analog)
        LOGGER.info("Loop started: %.3f Hz (period %d ns) on channel(s) %s%s",
                    self.loop["frequency_hz"], int(period_ns), sorted(high_windows),
                    f"; {info['text']}" if info and info.get("text") else "")
        return compiled

    def start_reference_loop(self, frequency_hz, channel):
        """A 50 % square wave on *channel* at the whole-ns period closest to
        *frequency_hz*. Returns the actual frequency, 1e9 / period."""
        period = reference_period_ns(frequency_hz)
        self.start_loop(period, {channel: square_wave(period)})
        return self.loop["frequency_hz"]

    def stop_loop(self):
        """End a running loop: every channel to its persistent level
        (relays kept, the reference and MW channels LOW, analog outputs
        0 V). Safe without a loop."""
        if self.loop is None:
            return
        self.loop = None
        self.ps.constant(self._persistent_state())
        LOGGER.info("Loop stopped; outputs at their persistent levels")

    def loop_active(self):
        return self.loop is not None

    def close(self):
        """Release the Pulse Streamer at shutdown. Safe to call twice.

        1. Every output LOW (reset_outputs(preserve_persistent=False)).
        2. Stop streaming: constant(OutputState.ZERO()) ends any sequence,
           including the looping one step 1 leaves, and holds all outputs
           LOW.
        3. Drop the connection object (the SDK talks JSON-RPC over HTTP,
           so there is no socket to close; nothing is sent afterwards).

        A failing step is reported and the next one still runs. The SDK's
        own calls time out after 10 s each; HardwareManager.shutdown()
        bounds the whole close so an unreachable device can't hang exit.
        Coil current must already be zero (the relays go LOW here).
        """
        if self.ps is None:
            return
        self.close_problems = []
        self.loop = None  # ended by the steps below (no "replaced" warning)
        try:
            # Shutdown wants everything de-energized -- including the
            # relay -- unlike the per-frame reset_outputs() default, which
            # preserves it. See reset_outputs()'s docstring.
            self.reset_outputs(preserve_persistent=False)
        except Exception as error:
            LOGGER.error("close: resetting outputs failed: %r", error)
            self.close_problems.append(f"outputs LOW failed: {error}")
        try:
            self.ps.constant(OutputState.ZERO())
        except Exception as error:
            LOGGER.error("close: stopping the sequence failed: %r", error)
            self.close_problems.append(f"stop failed: {error}")
        self.ps = None
        self.sequence = None
        self.loop = None
        LOGGER.debug("Closed")
