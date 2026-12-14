"""Keep pyqtgraph's right-click Export dialog from offering HDF5 where it crashes.

pyqtgraph's HDF5Exporter only exports plot curves: its export() reads
`self.item.curves[0]`. On an image view the selected item is a PlotItem with
no curves (the main window's live view: IndexError) or a ViewBox / the whole
scene (no `curves` at all: AttributeError), so "Export > HDF5" crashed. The
dialog's format list is global (every registered exporter for every item),
so this filters it per selected item: HDF5 is offered only for a PlotItem
that has at least one curve. Image views keep every other format (Image
File PNG/JPG/..., SVG, ...). Raw camera frames are saved with the live
view's "Save frame" button instead (framework/frame_saving.py).

install_export_filter() patches ExportDialog.updateFormatList once per
process; gui/__init__.py calls it, so every window gets it.
"""

from __future__ import annotations

from pyqtgraph.GraphicsScene import exportDialog
from pyqtgraph.graphicsItems.PlotItem import PlotItem

_INSTALLED_FLAG = "_nv_control_export_filter"


def _is_hdf5_exporter(exporter_class):
    return exporter_class.__name__ == "HDF5Exporter"


def exporter_offered(exporter_class, item):
    """Whether *exporter_class* is listed for the selected graphics *item*."""
    if _is_hdf5_exporter(exporter_class):
        return isinstance(item, PlotItem) and bool(getattr(item, "curves", None))
    return True


def _selected_item(dialog):
    tree_item = dialog.ui.itemTree.currentItem()
    return None if tree_item is None else getattr(tree_item, "gitem", None)


def install_export_filter():
    """Patch pyqtgraph's ExportDialog (idempotent)."""
    cls = exportDialog.ExportDialog
    if getattr(cls, _INSTALLED_FLAG, False):
        return
    original = cls.updateFormatList

    def updateFormatList(self):
        original(self)
        item = _selected_item(self)
        format_list = self.ui.formatList
        for row in reversed(range(format_list.count())):
            if not exporter_offered(format_list.item(row).expClass, item):
                format_list.takeItem(row)
        if format_list.count() and format_list.currentRow() < 0:
            format_list.setCurrentRow(0)

    cls.updateFormatList = updateFormatList
    setattr(cls, _INSTALLED_FLAG, True)
