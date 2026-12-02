"""The coil state as a Qt signal, for windows that display it.

The single source of truth for the coil state is the Magnet object itself:
its cached per-axis model field, commanded current and relay polarity, and
whether it is enabled (Magnet.get_vector(), get_polarities(), is_enabled(),
MagnetAxis.get_current(); all cached, no I/O). Magnet calls its state
listeners after every change, whoever made it: the Magnet window, an ODMR
scan, a Zero Field run or queue, the post-experiment action, shutdown.

MagnetStateNotifier registers one such listener and re-emits it as
``changed(state)``, with ``state`` = coil_state(magnet): a snapshot taken in
the commanding thread right after the command finished, so a display never
shows an axis half-way through the next command. The listener runs in the
thread that commanded the magnet (an experiment's worker thread, for a
scan); emitting a Qt signal from there is safe, and a slot of a GUI-thread
object connected to ``changed`` runs on the GUI thread (queued). MainWindow owns one notifier per app; the Magnet window
listens only to it, so experiments never talk to the Magnet window.
"""

import logging

from PyQt6.QtCore import QObject, pyqtSignal

LOGGER = logging.getLogger(__name__)

_AXES = ("x", "y", "z")


def coil_state(magnet):
    """The magnet's cached coil state as a plain dict (reads only, no I/O).

    {"enabled": bool, "axes": {"x": {"field_mT", "current_A", "polarity"},
    ...}}. Fields are calibration-model values in mT (None = unknown),
    currents the last commanded supply currents in A (None = unknown),
    polarity a MagnetDirection or None (relay not synchronized).
    """
    axes = {}
    for name in _AXES:
        axis = getattr(magnet, name)
        axes[name] = {
            "field_mT": axis.get_field(),
            "current_A": axis.get_current(),
            "polarity": axis.get_polarity(),
        }
    return {"enabled": bool(magnet.is_enabled()), "axes": axes}


class MagnetStateNotifier(QObject):
    """Emits ``changed(coil_state)`` after every change of the coil state."""

    changed = pyqtSignal(object)

    def __init__(self, magnet, parent=None):
        super().__init__(parent)
        self.magnet = None
        self.attach(magnet)

    def attach(self, magnet):
        """Listen to this magnet (None: to nothing)."""
        self.detach()
        self.magnet = magnet
        add = getattr(magnet, "add_state_listener", None)
        if callable(add):
            add(self._on_magnet_changed)

    def detach(self):
        magnet, self.magnet = self.magnet, None
        remove = getattr(magnet, "remove_state_listener", None)
        if callable(remove):
            remove(self._on_magnet_changed)

    def _on_magnet_changed(self):
        magnet = self.magnet
        if magnet is None:
            return
        state = coil_state(magnet)
        try:
            self.changed.emit(state)
        except RuntimeError:
            # This object was deleted (e.g. a hardware release after the
            # window was gone): nobody is left to show the state.
            LOGGER.debug("Magnet state notifier already deleted")
