"""Image-display colormaps: the shared list and where each view keeps its choice.

Every image view (live view, Zero Field image, lock-in image, ODMR analysis
map) keeps its colormap in the app's UI-state store (QSettings, the
registry or the INI file named by NV_CONTROL_UI_STATE_FILE) under
"display/<view>/colormap": load_view_colormap() / save_view_colormap().
The value stored is the matplotlib colormap name ("viridis", "gray_r",
"RdBu"); the combo box shows the COLORMAPS text.

setupInfo.json is never written. Until 2026-12-14 the live view and the
Zero Field image saved theirs there (display.live_view_colormap,
display.zfe_colormap). Those entries are now only read, once, as the
starting value when the UI-state key is missing (legacy_colormap()); the
app works the same without them.
"""

import logging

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

# View keys in the UI-state store, and the setupInfo.json display.* keys
# they used to be saved under (read once, see load_view_colormap()).
LIVE_VIEW_KEY = "live_view"
ZFE_VIEW_KEY = "zfe"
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


def load_view_colormap(view_key, default=DEFAULT_COLORMAP, cfg=None, legacy_key=None):
    """Combo-box text remembered for an image view in the UI-state store
    (collapsible_section.load_display_state, key "display/<view>/colormap").

    If nothing is stored yet and *legacy_key* is given, the value the view
    used to keep in setupInfo.json (cfg.config["display"][legacy_key]) is
    read -- read only -- and stored in the UI-state store, so it is the
    starting value once and the file is not consulted again. Otherwise
    *default*. Unknown values give *default*.
    """
    from gui.widgets.collapsible_section import load_display_state
    stored = load_display_state(f"{view_key}/colormap", None)
    if stored:
        text = colormap_text(stored)
        if text is not None:
            return text
        LOGGER.warning("Unknown colormap %r stored for %s; using %s.",
                       stored, view_key, default)
        return default
    if legacy_key is not None:
        text = legacy_colormap(cfg, legacy_key)
        if text is not None:
            LOGGER.info("Colormap for %s taken from setupInfo.json display.%s "
                        "(%s); from now on kept in the UI-state store.",
                        view_key, legacy_key, text)
            save_view_colormap(view_key, text)
            return text
    return default


def save_view_colormap(view_key, name):
    """Remember a view's colormap in the UI-state store (a no-op unless the
    app enabled persistence). Never writes setupInfo.json."""
    from gui.widgets.collapsible_section import save_display_state
    key = colormap_key(name)
    if key is not None:
        save_display_state(f"{view_key}/colormap", key)


def legacy_colormap(cfg, key):
    """Combo-box text of the old setupInfo.json display.<key> entry, or None
    if it is absent or unknown. Read only.

    cfg is a ConfigManager (or None, e.g. in tests without a config).
    """
    stored = None
    try:
        stored = cfg.config["display"][key]
    except (AttributeError, KeyError, TypeError):
        return None
    if isinstance(stored, str):
        text = colormap_text(stored)
        if text is not None:
            return text
    LOGGER.warning("Unknown colormap %r in setupInfo.json display.%s; ignored.", stored, key)
    return None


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
