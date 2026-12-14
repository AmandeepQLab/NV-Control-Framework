"""CollapsibleSection: a titled block of controls that can be folded away.

    [v] Title                                   [x] On
        one-line summary (only while collapsed)
        body: the section's controls

- The arrow/title button only shows or hides the body. It never changes a
  setting: controls in a collapsed body keep their values and are read by
  get_config() exactly as when shown.
- An optional header checkbox is for features that are on/off settings
  (dense points, stability check, averaging, ...). It is the feature's own
  existing QCheckBox, moved into the header, so its signals and the config
  key it drives are unchanged. Ticking it also expands the section;
  unticking leaves the section as it is.
- The summary line tells what the folded controls are set to. It is
  refreshed from a provider callable whenever a control in the body (or
  the header checkbox) changes, or when refresh_summary() is called.
- The section reports its body's width even while collapsed, so a control
  column sized from it never clips when the section is opened.
- Collapsed, the section is exactly as tall as its header (and summary):
  its vertical size policy is Fixed, so a layout stretch factor never
  keeps empty space under a folded section; the space goes to the other
  widgets (e.g. the image). Expanded, its own size policy applies again.
- summary_inline=True puts the summary on the header line, right of the
  title (one line, elided), for wide sections such as Count statistics.
- Open/closed state can be remembered across restarts (QSettings). It is
  off unless the app's entry point calls enable_state_persistence(), so
  tests, scripts and harnesses always get the documented defaults. The
  same store keeps a few layout values (load_layout_state()/
  save_layout_state(), e.g. the Zero Field queue dock's height) and the
  image views' display preferences (load_display_state()/
  save_display_state(): levels mode, percentiles, manual range, colormap
  of views whose colormap is not in setupInfo.json). Never an experiment
  setting.
"""

import os

from PyQt6.QtCore import QSettings, QSize, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractButton, QAbstractSpinBox, QCheckBox, QComboBox, QFrame,
    QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QToolButton, QVBoxLayout,
    QWidget,
)

from gui import style

QWIDGETSIZE_MAX = (1 << 24) - 1  # Qt's "no maximum" for widget sizes

SETTINGS_ORGANIZATION = "NV Control"
SETTINGS_APPLICATION = "nv_control"
# Points QSettings at an INI file instead of the registry (checks, scratch runs).
SETTINGS_FILE_ENV = "NV_CONTROL_UI_STATE_FILE"

_state_store = None


def enable_state_persistence(settings=None):
    """Remember open/closed sections from now on. Called by the app's main().

    Without *settings*: the registry (HKCU\\Software\\NV Control\\nv_control),
    or the INI file named by the NV_CONTROL_UI_STATE_FILE environment
    variable. Only section open/closed state is stored -- never a setting.
    """
    global _state_store
    if settings is None:
        path = os.environ.get(SETTINGS_FILE_ENV)
        settings = (
            QSettings(path, QSettings.Format.IniFormat) if path
            else QSettings(SETTINGS_ORGANIZATION, SETTINGS_APPLICATION)
        )
    _state_store = settings
    return settings


def disable_state_persistence():
    global _state_store
    _state_store = None


def state_persistence_enabled():
    return _state_store is not None


def load_layout_state(key, default=None):
    """A remembered layout value (e.g. a dock's height) stored under
    "layout/<key>", or *default* when persistence is off (tests, scripts)
    or nothing is stored. Layout only: never a setting."""
    if _state_store is None:
        return default
    value = _state_store.value(f"layout/{key}")
    return default if value is None else value


def save_layout_state(key, value):
    """Remember a layout value; a no-op unless persistence is enabled."""
    if _state_store is None:
        return
    _state_store.setValue(f"layout/{key}", value)
    _state_store.sync()


def load_display_state(key, default=None):
    """A remembered image-display preference stored under "display/<key>"
    (levels, colormap), or *default* when persistence is off (tests,
    scripts) or nothing is stored. Display only: never an experiment
    setting, never in setupInfo.json."""
    if _state_store is None:
        return default
    value = _state_store.value(f"display/{key}")
    return default if value is None else value


def save_display_state(key, value):
    """Remember a display preference; a no-op unless persistence is enabled."""
    if _state_store is None:
        return
    _state_store.setValue(f"display/{key}", value)
    _state_store.sync()


def _to_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    return bool(value)


_CHANGE_SIGNALS = (
    (QCheckBox, "toggled"),
    (QAbstractButton, None),
    (QAbstractSpinBox, "valueChanged"),
    (QComboBox, "currentTextChanged"),
    (QLineEdit, "textChanged"),
)


class CollapsibleSection(QFrame):
    expanded_changed = pyqtSignal(bool)

    def __init__(self, title, *, expanded=False, checkbox=None,
                 settings_key=None, tooltip="", body=None,
                 summary_inline=False, parent=None):
        """*body*: an existing widget to fold instead of the default form
        body (it then takes the section's extra height, e.g. a table).
        *summary_inline*: show the summary on the header line instead of
        a line of its own."""
        super().__init__(parent)
        self.setObjectName("collapsibleSection")
        self._title = title
        self._settings_key = settings_key
        self._summary_provider = None
        self._summary_text = ""

        outer = QVBoxLayout(self)
        left, top, right, bottom = style.CARD_MARGINS
        outer.setContentsMargins(left - 4, 2, right, bottom - 4)
        outer.setSpacing(2)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        self.toggle_button = QToolButton()
        self.toggle_button.setObjectName("sectionToggle")
        self.toggle_button.setText(title.replace("&", "&&"))  # no mnemonic
        self.toggle_button.setCheckable(True)
        self.toggle_button.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.toggle_button.setToolTip(
            tooltip or f"Show or hide the \"{title}\" settings. Only hides "
            "them: values are kept and used as set."
        )
        header.addWidget(self.toggle_button)

        self.summary_label = QLabel()
        self.summary_label.setObjectName("sectionSummary")
        # Never widen the column for a long summary: wrap (or, inline, cut)
        # to the width given.
        self.summary_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        style.muted(self.summary_label)
        self._summary_inline = bool(summary_inline)
        if self._summary_inline:
            self.summary_label.setContentsMargins(8, 0, 0, 0)
            header.addWidget(self.summary_label, 1)
            # Keeps the title on the left while the summary is hidden.
            header.addStretch(0)
        else:
            header.addStretch(1)

        self.header_checkbox = checkbox
        if checkbox is not None:
            header.addWidget(checkbox)
            checkbox.toggled.connect(self._on_header_checkbox)
        outer.addLayout(header)

        if not self._summary_inline:
            self.summary_label.setWordWrap(True)
            self.summary_label.setContentsMargins(style.SECTION_INDENT + 14, 0, 0, 2)
            outer.addWidget(self.summary_label)

        if body is None:
            self.body = QWidget()
            self.body.setObjectName("sectionBody")
            self._body_layout = style.form_layout(self.body)
            self._body_layout.setContentsMargins(style.SECTION_INDENT, 2, 0, 2)
            outer.addWidget(self.body)
        else:
            self.body = body
            self._body_layout = body.layout()
            outer.addWidget(self.body, 1)

        # The size policy and maximum height while expanded; collapsed
        # uses Fixed vertically and no maximum (Qt's layouts ignore a Fixed
        # policy when a maximum height is set, and stretch up to it).
        self._expanded_vertical_policy = self.sizePolicy().verticalPolicy()
        self._expanded_maximum_height = self.maximumHeight()

        if _state_store is not None and settings_key:
            stored = _state_store.value(self._state_key())
            if stored is not None:
                expanded = _to_bool(stored)
        self.toggle_button.setChecked(bool(expanded))
        self._apply_expanded(bool(expanded))
        self.toggle_button.toggled.connect(self._on_toggled)

    # ---- public API ------------------------------------------------------

    def title(self):
        return self._title

    def body_layout(self):
        """The body's QFormLayout: addRow(label, field) or addRow(widget)."""
        return self._body_layout

    def is_expanded(self):
        return self.toggle_button.isChecked()

    def set_expanded(self, expanded):
        self.toggle_button.setChecked(bool(expanded))

    def set_summary(self, text):
        """Static summary text (used while collapsed)."""
        self._summary_text = text or ""
        self._update_summary_visibility()

    def set_summary_provider(self, provider):
        """provider() -> summary text. Re-evaluated when any control now in
        the body, or the header checkbox, changes."""
        self._summary_provider = provider
        for widget in self.body.findChildren(QWidget):
            self.watch(widget)
        if self.header_checkbox is not None:
            self.header_checkbox.toggled.connect(self.refresh_summary)
        self.refresh_summary()

    def watch(self, widget):
        """Refresh the summary when *widget*'s value changes."""
        for kind, signal in _CHANGE_SIGNALS:
            if isinstance(widget, kind):
                if signal is None:
                    if isinstance(widget, QAbstractButton) and widget.isCheckable():
                        widget.toggled.connect(self.refresh_summary)
                else:
                    getattr(widget, signal).connect(self.refresh_summary)
                return

    def refresh_summary(self, *_args):
        if self._summary_provider is not None:
            self._summary_text = self._summary_provider() or ""
        self._update_summary_visibility()

    def summary(self):
        return self._summary_text

    # ---- size: report the body's width even when collapsed ---------------

    def _with_body_width(self, hint, body_hint):
        margins = self.layout().contentsMargins()
        width = body_hint.width() + margins.left() + margins.right()
        return QSize(max(hint.width(), width), hint.height())

    def sizeHint(self):
        return self._with_body_width(super().sizeHint(), self.body.sizeHint())

    def minimumSizeHint(self):
        return self._with_body_width(
            super().minimumSizeHint(), self.body.minimumSizeHint()
        )

    # ---- internals ---------------------------------------------------------

    def _state_key(self):
        return f"sections/{self._settings_key}/expanded"

    def _on_toggled(self, expanded):
        self._apply_expanded(expanded)
        if _state_store is not None and self._settings_key:
            _state_store.setValue(self._state_key(), bool(expanded))
            _state_store.sync()
        self.expanded_changed.emit(expanded)

    def _apply_expanded(self, expanded):
        self.toggle_button.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        self.body.setVisible(expanded)
        self._update_summary_visibility()
        self._apply_vertical_policy()

    def setSizePolicy(self, *args):
        """Keep the caller's vertical policy for the expanded state."""
        super().setSizePolicy(*args)
        if hasattr(self, "_expanded_vertical_policy") and not getattr(
                self, "_setting_own_policy", False):
            self._expanded_vertical_policy = self.sizePolicy().verticalPolicy()
            self._apply_vertical_policy()

    def setMaximumHeight(self, height):
        """Keep the caller's maximum height for the expanded state."""
        self._expanded_maximum_height = height
        if self.is_expanded():
            super().setMaximumHeight(height)

    def _apply_vertical_policy(self):
        """Collapsed: Fixed with no maximum height, i.e. exactly the header
        (and summary) height; expanded: the section's own policy and
        maximum height."""
        expanded = self.is_expanded()
        policy = self.sizePolicy()
        policy.setVerticalPolicy(
            self._expanded_vertical_policy if expanded
            else QSizePolicy.Policy.Fixed)
        self._setting_own_policy = True
        try:
            super().setSizePolicy(policy)
        finally:
            self._setting_own_policy = False
        super().setMaximumHeight(
            self._expanded_maximum_height if expanded else QWIDGETSIZE_MAX)
        self.updateGeometry()

    def _update_summary_visibility(self):
        self.summary_label.setText(self._summary_text)
        self.summary_label.setVisible(
            bool(self._summary_text) and not self.toggle_button.isChecked()
        )

    def _on_header_checkbox(self, checked):
        if checked:
            self.set_expanded(True)
