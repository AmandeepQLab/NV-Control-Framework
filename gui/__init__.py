"""GUI package.

Every window imports from here, so this is where pyqtgraph's Export dialog
is patched once: it no longer offers HDF5 for image views, where
pyqtgraph's HDF5Exporter crashes (see gui/pyqtgraph_export.py).
"""

from gui.pyqtgraph_export import install_export_filter

install_export_filter()
