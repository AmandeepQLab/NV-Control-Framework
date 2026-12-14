"""Image-display colormaps: the shared list and where each view keeps its choice.

The live view and the Zero Field image keep their colormap in the "display"
section of setupInfo.json, each under its own key. The value stored is the
matplotlib colormap name ("viridis", "gray_r", "RdBu"); the combo box shows
the COLORMAPS text. Other views (lock-in camera, ODMR analysis map) keep
theirs in the app's UI-state store (load_view_colormap()/save_view_colormap()).

Saving rewrites only the "display" section's text, so the rest of
setupInfo.json (its formatting included) is left byte-for-byte intact. If
that targeted edit can't be made safely, the whole file is re-serialised
instead -- same content, normalised formatting.
"""

import json
import logging
import os
import re
import tempfile
from pathlib import Path

import pyqtgraph as pg
from PyQt6.QtCore import Qt

LOGGER = logging.getLogger(__name__)

# The one colormap list of every selector in the app: (combo-box text,
# matplotlib name). The matplotlib name is what is stored; the five
# original entries keep their names and stored values. All come with
# matplotlib, already installed.
COLORMAPS = (
    ("Gray", "gray"),
    ("Gray (inverted)", "gray_r"),
    ("Viridis", "viridis"),
    ("Plasma", "plasma"),
    ("Inferno", "inferno"),
    ("Magma", "magma"),
    ("Cividis", "cividis"),
    ("Turbo", "turbo"),
    ("Hot", "hot"),
    ("Bone", "bone"),
    ("Cool-warm (diverging)", "coolwarm"),
    ("RdBu (diverging)", "RdBu"),
    ("Seismic (diverging)", "seismic"),
)
COLORMAP_NAMES = [text for text, _ in COLORMAPS]
DIVERGING_COLORMAPS = frozenset({"coolwarm", "RdBu", "seismic"})
DEFAULT_COLORMAP = "Gray"

LIVE_VIEW_COLORMAP_KEY = "live_view_colormap"
ZFE_COLORMAP_KEY = "zfe_colormap"

DIVERGING_TOOLTIP = (
    "Diverging colour map: the centre colour marks the middle of the range. "
    "For signed data (lock-in I/Q, phase, differences, ratio - 1) tick "
    "\"Symmetric around 0\" under Levels, so that 0 is the centre colour.")


def colormap_key(name):
    """The matplotlib name for a combo-box entry (or a stored value), any
    capitalisation; None if it is not in the list."""
    wanted = str(name).strip().lower()
    for text, key in COLORMAPS:
        if wanted in (text.lower(), key.lower()):
            return key
    return None


def colormap_text(name):
    """The combo-box text for an entry or stored value; None if unknown."""
    key = colormap_key(name)
    for text, candidate in COLORMAPS:
        if candidate == key:
            return text
    return None


def is_diverging(name):
    return colormap_key(name) in DIVERGING_COLORMAPS


def colormap_for(name):
    """The pyqtgraph ColorMap for a combo-box entry such as "Viridis"."""
    key = colormap_key(name)
    if key is None:
        raise ValueError(f"Unknown colormap {name!r}")
    return pg.colormap.get(key, source="matplotlib")


def populate_colormap_combo(combo, tooltip=""):
    """Fill *combo* with the shared list; diverging entries get a tooltip
    suggesting "Symmetric around 0" (only suggested, never forced)."""
    combo.clear()
    combo.addItems(COLORMAP_NAMES)
    for index, (_, key) in enumerate(COLORMAPS):
        if key in DIVERGING_COLORMAPS:
            combo.setItemData(index, DIVERGING_TOOLTIP, Qt.ItemDataRole.ToolTipRole)
    combo.setMaxVisibleItems(len(COLORMAPS))
    if tooltip:
        combo.setToolTip(
            tooltip + " Diverging maps (Cool-warm, RdBu, Seismic) suit signed "
            "data; use them with \"Symmetric around 0\" under Levels.")


def load_view_colormap(view_key, default=DEFAULT_COLORMAP):
    """Combo-box text remembered for an image view in the app's UI-state
    store (QSettings; see collapsible_section.load_display_state), else
    *default*. For views whose colormap is not in setupInfo.json."""
    from gui.widgets.collapsible_section import load_display_state
    return colormap_text(load_display_state(f"{view_key}/colormap", "") or "") or default


def save_view_colormap(view_key, name):
    from gui.widgets.collapsible_section import save_display_state
    key = colormap_key(name)
    if key is not None:
        save_display_state(f"{view_key}/colormap", key)


def load_colormap(cfg, key):
    """Combo-box text for the saved colormap; "Gray" if absent or unknown.

    cfg is a ConfigManager (or None, e.g. in tests without a config).
    """
    stored = None
    try:
        stored = cfg.config["display"][key]
    except (AttributeError, KeyError, TypeError):
        pass
    if isinstance(stored, str):
        text = colormap_text(stored)
        if text is not None:
            return text
        LOGGER.warning("Unknown colormap %r for display.%s; using Gray.", stored, key)
    return DEFAULT_COLORMAP


def select_colormap(combo, name):
    """Show name in combo without emitting currentTextChanged."""
    index = combo.findText(name)
    if index < 0:
        index = combo.findText(DEFAULT_COLORMAP)
    combo.blockSignals(True)
    try:
        combo.setCurrentIndex(index)
    finally:
        combo.blockSignals(False)


def save_colormap(cfg, key, name):
    """Persist one display's colormap. Never raises: a failed save is logged."""
    config_path = getattr(cfg, "config_path", None)
    if config_path is None:
        return
    value = colormap_key(name) or name.lower()
    config = getattr(cfg, "config", None)
    if isinstance(config, dict):
        display = config.setdefault("display", {})
        if isinstance(display, dict):
            display[key] = value
    try:
        path = Path(config_path)
        with open(path, "r", encoding="utf-8", newline="") as handle:
            text = handle.read()
        _write_atomically(path, update_display_text(text, key, value))
    except (OSError, ValueError) as error:
        LOGGER.warning("Could not save display.%s to %s: %s", key, config_path, error)


def update_display_text(text, key, value):
    """Return text with display[key] = value, changing nothing else if possible."""
    data = json.loads(text)
    expected = json.loads(text)
    if not isinstance(expected.get("display"), dict):
        expected["display"] = {}
    expected["display"][key] = value

    try:
        updated = _edit_display_text(text, data, key, value)
        if json.loads(updated) == expected:
            return updated
    except (ValueError, IndexError):
        pass
    LOGGER.warning("Rewriting the config file in full to store display.%s.", key)
    return json.dumps(expected, indent=4) + "\n"


def _edit_display_text(text, data, key, value):
    entry = f'"{key}": {json.dumps(value)}'
    block = re.search(r'"display"\s*:\s*\{[^{}]*\}', text)
    if isinstance(data.get("display"), dict) and block is not None:
        body = block.group(0)
        key_pattern = re.compile(r'("%s"\s*:\s*)"(?:[^"\\]|\\.)*"' % re.escape(key))
        if key_pattern.search(body):
            new_body = key_pattern.sub(
                lambda match: match.group(1) + json.dumps(value), body, count=1
            )
        else:
            opening = body.index("{") + 1
            inner = body[opening:-1]
            # Appended as the section's last member.
            separator = "," if inner.strip() else ""
            new_body = body[:opening] + inner.rstrip() + f"{separator}\n        {entry}\n    }}"
        return text[: block.start()] + new_body + text[block.end():]

    # No display section yet: append one as the root object's last member.
    closing = text.rindex("}")
    head = text[:closing].rstrip()
    return head + f',\n    "display": {{\n        {entry}\n    }}\n' + text[closing:]


def _write_atomically(path, text):
    descriptor, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
