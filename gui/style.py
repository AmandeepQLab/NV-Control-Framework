"""One place for the GUI's look: spacing, colours, cards and helpers.

Every window builds its control column from these helpers and from
gui/widgets/collapsible_section.py::CollapsibleSection, so a new feature
reuses the same look instead of hand-rolling margins, colours or
column-width measurement (see CLAUDE.md "GUI layout rules").

The app stylesheet (apply_app_style) only matches widgets this module marks:
group boxes with the dynamic property card="true", and the collapsible
section's own named parts. Everything else -- pyqtgraph's PlotWidget,
ImageView and their internal buttons and group boxes -- keeps the native
look. Nothing here changes any value a control holds.
"""

from PyQt6.QtGui import QPalette
from PyQt6.QtWidgets import (
    QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QSpinBox,
)

# ---- layout constants (pixels) --------------------------------------------

COLUMN_SPACING = 8          # between cards/sections in a control column
COLUMN_BOTTOM_MARGIN = 12   # below the last card/section of a scrolling column
SCROLLBAR_GAP = 4           # between a scrolling column's content and its bar
CONTROL_SCROLL_AREA_NAME = "controlScrollArea"
CARD_MARGINS = (10, 6, 10, 8)  # inside a card or section body
ROW_SPACING = 6             # between rows of a form
SECTION_INDENT = 6          # body indent under a section header

# ---- colours ----------------------------------------------------------------

WARNING_COLOR = "#c06000"   # warnings in labels (e.g. zero direction)

# Run/stop buttons (gui/widgets/run_button.py): named colours, with the text
# colour explicit so the button reads the same in light and dark themes.
RUN_IDLE_BACKGROUND = "green"
RUN_RUNNING_BACKGROUND = "red"
RUN_BLOCKED_BACKGROUND = "#707070"
RUN_TEXT = "white"
RUN_BLOCKED_TEXT = "#f0f0f0"

# Magnet window power button: on / off (unchanged named colours).
MAGNET_ON_BACKGROUND = "lightgreen"
MAGNET_OFF_BACKGROUND = "lightgray"

CARD_PROPERTY = "card"

# The card title is bold through the card's own font; "> QWidget" resets the
# card's direct children (and so everything inside them) to normal weight.
# QGroupBox::title ignores font-weight. Don't nest cards: a card directly
# inside a card would get the normal weight.
APP_STYLESHEET = """
QGroupBox[card="true"] {
    border: 1px solid palette(mid);
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 6px;
    font-weight: bold;
}
QGroupBox[card="true"] > QWidget {
    font-weight: normal;
}
QGroupBox[card="true"]::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 8px;
    padding: 0px 3px;
}
QFrame#collapsibleSection {
    border: 1px solid palette(mid);
    border-radius: 6px;
}
QToolButton#sectionToggle {
    border: none;
    font-weight: bold;
    padding: 2px 0px;
}
QScrollArea#controlScrollArea QScrollBar:vertical {
    background: palette(window);
    width: 12px;
    margin: 0px;
}
QScrollArea#controlScrollArea QScrollBar::handle:vertical {
    background: palette(mid);
    border-radius: 4px;
    min-height: 24px;
    margin: 2px;
}
QScrollArea#controlScrollArea QScrollBar::handle:vertical:hover {
    background: palette(dark);
}
QScrollArea#controlScrollArea QScrollBar::add-line:vertical,
QScrollArea#controlScrollArea QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollArea#controlScrollArea QScrollBar::add-page:vertical,
QScrollArea#controlScrollArea QScrollBar::sub-page:vertical {
    background: none;
}
"""


def apply_app_style(app):
    """Install the app stylesheet once, from the app's entry point."""
    app.setStyleSheet(APP_STYLESHEET)


# ---- building blocks --------------------------------------------------------

def mark_card(group_box):
    """Give an existing QGroupBox the card look (border, radius, title)."""
    group_box.setProperty(CARD_PROPERTY, True)
    return group_box


def card(title, parent=None, form=True):
    """A card: QGroupBox(title) with the card look and a form (or vertical)
    layout using the shared margins. Returns (group_box, layout)."""
    from PyQt6.QtWidgets import QVBoxLayout

    box = mark_card(QGroupBox(title, parent))
    layout = form_layout(box) if form else QVBoxLayout(box)
    layout.setContentsMargins(*CARD_MARGINS)
    layout.setSpacing(ROW_SPACING)
    return box, layout


def form_layout(parent=None):
    """Label/field rows: labels left, fields stretching to the column edge,
    so fields line up within a card and fill its width."""
    layout = QFormLayout(parent) if parent is not None else QFormLayout()
    layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.DontWrapRows)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setVerticalSpacing(ROW_SPACING)
    return layout


def button_row(*buttons):
    """Related buttons side by side, sharing the width equally."""
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    for button in buttons:
        row.addWidget(button, 1)
    return row


def double_spin(minimum, maximum, decimals, value, suffix="", tooltip="", step=None):
    """QDoubleSpinBox with the unit in its suffix (" GHz", " s", " G", ...)."""
    spin = QDoubleSpinBox()
    spin.setRange(minimum, maximum)
    spin.setDecimals(decimals)
    if step is not None:
        spin.setSingleStep(step)
    spin.setValue(value)
    if suffix:
        spin.setSuffix(suffix if suffix.startswith(" ") else " " + suffix)
    if tooltip:
        spin.setToolTip(tooltip)
    return spin


def int_spin(minimum, maximum, value, suffix="", tooltip=""):
    """QSpinBox with an optional unit suffix."""
    spin = QSpinBox()
    spin.setRange(minimum, maximum)
    spin.setValue(value)
    if suffix:
        spin.setSuffix(suffix if suffix.startswith(" ") else " " + suffix)
    if tooltip:
        spin.setToolTip(tooltip)
    return spin


def set_unit_suffix(spin, unit):
    """Move a unit into an existing spin box's suffix (value unchanged)."""
    spin.setSuffix(" " + unit if unit else "")
    return spin


def muted(label):
    """Secondary text (status, summaries): the palette's placeholder colour,
    so it follows light and dark themes."""
    label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
    return label


def warning_style(label, on=True):
    label.setStyleSheet(f"color: {WARNING_COLOR};" if on else "")
    return label


def status_label(text="", tooltip=""):
    """A word-wrapped status line for the fixed area under a run button."""
    label = QLabel(text)
    label.setWordWrap(True)
    if tooltip:
        label.setToolTip(tooltip)
    return label


# Characters after which a WrappingLabel may break a long word (paths,
# file names), so a word without spaces never sets the label's width.
_BREAK_AFTER = ("\\", "/", "_")
_ZERO_WIDTH_SPACE = "\u200b"
WRAPPING_LABEL_MIN_WIDTH = 60


class WrappingLabel(QLabel):
    """A word-wrapped label that never asks for width: its size hints are at
    most WRAPPING_LABEL_MIN_WIDTH px wide (the height follows the width it
    is given), and a long word (a file path) may break after \\ / _. So a
    long status message wraps instead of widening its column or moving a
    splitter. text() returns the text as set; the tooltip is *tooltip*
    followed by the full text."""

    def __init__(self, text="", tooltip="", parent=None):
        super().__init__(parent)
        self.setWordWrap(True)
        self._base_tooltip = tooltip or ""
        self._full_text = ""
        self.setText(text)

    def setText(self, text):  # noqa: N802 (Qt name)
        self._full_text = "" if text is None else str(text)
        shown = self._full_text
        for character in _BREAK_AFTER:
            shown = shown.replace(character, character + _ZERO_WIDTH_SPACE)
        super().setText(shown)
        self._refresh_tooltip()

    def text(self):
        return self._full_text

    def setToolTip(self, tooltip):  # noqa: N802 (Qt name)
        self._base_tooltip = tooltip or ""
        self._refresh_tooltip()

    def base_tooltip(self):
        return self._base_tooltip

    def _refresh_tooltip(self):
        parts = [p for p in (self._base_tooltip, self._full_text) if p]
        super().setToolTip("\n\n".join(parts))

    def minimumSizeHint(self):  # noqa: N802 (Qt name)
        hint = super().minimumSizeHint()
        hint.setWidth(min(hint.width(), WRAPPING_LABEL_MIN_WIDTH))
        return hint

    def sizeHint(self):  # noqa: N802 (Qt name)
        hint = super().sizeHint()
        hint.setWidth(min(hint.width(), WRAPPING_LABEL_MIN_WIDTH))
        return hint


def wrapping_label(text="", tooltip=""):
    """A WrappingLabel: for status lines whose text can be long."""
    return WrappingLabel(text, tooltip)


def control_column(content):
    """The scrolling control column of an experiment window.

    Returns (scroll_area, layout): *content*'s vertical layout, with a
    bottom margin so the last section's border is never flush with (and
    cut by) the bottom edge, and the scroll area around it: vertical bar as
    needed (drawn solid by the app stylesheet, so it is plainly visible
    whenever the content overflows), horizontal bar off. Add the controls
    to the layout, then a stretch, then call fit_column_width().
    """
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QScrollArea, QVBoxLayout

    layout = QVBoxLayout(content)
    layout.setContentsMargins(0, 0, SCROLLBAR_GAP, COLUMN_BOTTOM_MARGIN)
    layout.setSpacing(COLUMN_SPACING)

    scroll_area = QScrollArea()
    scroll_area.setObjectName(CONTROL_SCROLL_AREA_NAME)
    scroll_area.setWidgetResizable(True)
    scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)
    scroll_area.setWidget(content)
    return scroll_area, layout


def fit_column_width(scroll_area, content, also_measure=()):
    """Set *scroll_area*'s minimum width to *content*'s width plus the
    vertical scrollbar, so horizontal scrolling (off) is never needed.

    CollapsibleSection already reports its body's width while collapsed.
    *also_measure*: other widgets that are hidden now but may be shown
    later; they are shown just for the measurement.
    """
    hidden = [w for w in also_measure if w.isHidden()]
    for widget in hidden:
        widget.setVisible(True)
    width = content.sizeHint().width()
    for widget in hidden:
        widget.setVisible(False)
    scroll_area.setMinimumWidth(
        width
        + scroll_area.verticalScrollBar().sizeHint().width()
        + 2 * scroll_area.frameWidth()
    )
    return scroll_area.minimumWidth()
