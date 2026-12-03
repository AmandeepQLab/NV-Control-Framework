"""Who is using the Pulse Streamer outside an experiment.

Experiments (ODMR, Zero Field) stream their own sequences, and so does the
Lock-in Camera window (its reference loop on ch4). Only one may do so at a
time: a new stream replaces the running one. Experiments are tracked by
MainWindow (_running_experiments, used by the Lock-in Camera window to
refuse while one runs); this module is the other direction: a tool that
holds the Pulse Streamer claims it here, and the experiment windows check
busy_reason() in their pre-start checks, before anything starts.

Lock-free reads, a lock for claim/release. Keyed by the Pulse Streamer
object; nothing here touches the device.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_owners = {}  # id(pulse_streamer) -> owner description


class PulseStreamerBusy(RuntimeError):
    pass


def claim(pulse_streamer, owner: str) -> None:
    """Mark *pulse_streamer* as used by *owner* (re-claiming is fine).
    PulseStreamerBusy if someone else holds it."""
    if pulse_streamer is None:
        return
    with _lock:
        current = _owners.get(id(pulse_streamer))
        if current is not None and current != owner:
            raise PulseStreamerBusy(f"The Pulse Streamer is in use by {current}.")
        _owners[id(pulse_streamer)] = owner


def release(pulse_streamer, owner: str) -> None:
    if pulse_streamer is None:
        return
    with _lock:
        if _owners.get(id(pulse_streamer)) == owner:
            del _owners[id(pulse_streamer)]


def owner(pulse_streamer):
    if pulse_streamer is None:
        return None
    return _owners.get(id(pulse_streamer))


def busy_reason(pulse_streamer):
    """Why an experiment can't start now, or None."""
    current = owner(pulse_streamer)
    if current is None:
        return None
    return (f"The Pulse Streamer is in use by {current} (lock-in reference loop "
            "or test burst). Stop it there before starting an experiment.")


def reset():
    """Forget every claim (tests)."""
    with _lock:
        _owners.clear()
