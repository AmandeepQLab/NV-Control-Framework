"""The mouse wheel changes a combo box or spin box only while it has focus.

See gui/wheel_guard.py. Unfocused, the wheel event is ignored (a real one
then scrolls the surrounding panel); focused, it changes the value as before.
"""

import sys
import unittest

from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QLineEdit,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from gui.wheel_guard import install_wheel_guard, remove_wheel_guard

_APP = QApplication.instance() or QApplication(sys.argv[:1])


class _CustomSpin(QDoubleSpinBox):
    """A subclass, as the app's own spin boxes may be."""


def wheel(widget, steps=-1):
    """Send one wheel event (steps × 120 = notches; negative = towards the
    user, which moves a combo box down and a spin box down) to *widget*."""
    centre = QPointF(widget.rect().center())
    global_pos = QPointF(widget.mapToGlobal(widget.rect().center()))
    event = QWheelEvent(
        centre,
        global_pos,
        QPoint(0, 0),
        QPoint(0, 120 * steps),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, event)


class WheelGuardTest(unittest.TestCase):
    def setUp(self):
        install_wheel_guard(_APP)
        self.window = QScrollArea()
        self.window.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        self.other = QLineEdit()
        self.combo = QComboBox()
        self.combo.addItems(["DC", "AC"])
        self.spin = QSpinBox()
        self.spin.setRange(0, 100)
        self.spin.setValue(50)
        self.dspin = _CustomSpin()
        self.dspin.setRange(0.0, 10.0)
        self.dspin.setValue(5.0)
        for w in (self.other, self.combo, self.spin, self.dspin):
            layout.addWidget(w)
        self.window.setWidget(content)
        self.window.resize(300, 300)
        self.window.show()
        self.window.activateWindow()
        if not QTest.qWaitForWindowActive(self.window):
            self.window.close()
            self.skipTest("test window could not be made active (no focus)")
        self.other.setFocus()
        QApplication.processEvents()
        self.assertTrue(self.other.hasFocus())

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        QApplication.processEvents()
        remove_wheel_guard(_APP)

    def focus(self, widget):
        widget.setFocus(Qt.FocusReason.MouseFocusReason)
        QApplication.processEvents()
        self.assertTrue(widget.hasFocus())

    def test_focus_policy_is_strong(self):
        for w in (self.combo, self.spin, self.dspin):
            self.assertEqual(w.focusPolicy(), Qt.FocusPolicy.StrongFocus)

    def test_unfocused_combo_ignores_wheel(self):
        wheel(self.combo)
        self.assertEqual(self.combo.currentText(), "DC")
        self.assertFalse(self.combo.hasFocus())

    def test_unfocused_spin_boxes_ignore_wheel(self):
        wheel(self.spin)
        wheel(self.dspin)
        self.assertEqual(self.spin.value(), 50)
        self.assertEqual(self.dspin.value(), 5.0)

    def test_focused_combo_changes_with_wheel(self):
        self.focus(self.combo)
        wheel(self.combo)
        self.assertEqual(self.combo.currentText(), "AC")

    def test_focused_spin_boxes_change_with_wheel(self):
        self.focus(self.spin)
        wheel(self.spin, steps=1)
        self.assertEqual(self.spin.value(), 51)
        self.focus(self.dspin)
        wheel(self.dspin, steps=1)
        self.assertNotEqual(self.dspin.value(), 5.0)


if __name__ == "__main__":
    unittest.main()
