"""Mouse wheel only changes an input widget that has keyboard focus.

Scrolling a control column with the mouse wheel used to change whichever
combo box or spin box happened to pass under the pointer (on 2026-12-20 it
switched the lock-in Coupling from DC to AC during a measurement).

install_wheel_guard(app) installs one application-wide event filter, so
every QComboBox and QAbstractSpinBox (QSpinBox, QDoubleSpinBox, date/time
edits and any subclass) in every window, including ones built later, is
covered:

- At Polish (before a widget is first shown) a WheelFocus focus policy is
  lowered to StrongFocus, so the wheel can no longer give the widget focus.
  A widget that someone set to NoFocus/TabFocus/ClickFocus keeps its policy.
- A wheel event over such a widget without keyboard focus is ignored and
  goes to the parent, so the scroll area around it scrolls as usual.
- Once the widget has focus (clicked or tabbed into) the wheel changes its
  value as before.
"""

from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtWidgets import QAbstractSpinBox, QComboBox

GUARDED_TYPES = (QComboBox, QAbstractSpinBox)


class WheelGuard(QObject):
    """Application event filter; see the module docstring."""

    def eventFilter(self, obj, event):
        etype = event.type()
        if etype == QEvent.Type.Wheel:
            if isinstance(obj, GUARDED_TYPES) and not obj.hasFocus():
                # Ignored + handled: Qt passes a real (spontaneous) wheel
                # event on to the parent widget, so the panel scrolls.
                event.ignore()
                return True
        elif etype == QEvent.Type.Polish:
            if (
                isinstance(obj, GUARDED_TYPES)
                and obj.focusPolicy() == Qt.FocusPolicy.WheelFocus
            ):
                obj.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        return False


_guard = None


def install_wheel_guard(app):
    """Install the guard on *app* once; later calls do nothing. Returns it."""
    global _guard
    if _guard is None:
        _guard = WheelGuard(app)
        app.installEventFilter(_guard)
    return _guard


def remove_wheel_guard(app):
    """Remove the guard again (tests)."""
    global _guard
    if _guard is not None:
        app.removeEventFilter(_guard)
        _guard.deleteLater()
        _guard = None
