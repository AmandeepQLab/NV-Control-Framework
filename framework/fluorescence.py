"""Utilities for reporting fluorescence from camera images."""

import numpy as np

from framework.roi import extract_roi


def mean_fluorescence(frame, roi=None):
    """Return mean camera counts per pixel in an image-local ROI.

    ``roi`` is an optional software-analysis ROI.  A camera acquisition ROI
    must not be passed here: hardware-cropped frames are already local.
    """
    # float64 accumulator whatever the frame's dtype (float32 planes of a
    # saved Zero Field file); identical to before for integer / float64.
    return np.mean(extract_roi(frame, roi), dtype=np.float64)
