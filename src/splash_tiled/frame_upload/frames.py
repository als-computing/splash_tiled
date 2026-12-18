"""Read single frames from an HDF5 file that may still be being written."""

import itertools
import time
from pathlib import Path

import h5py
import hdf5plugin  # noqa: F401  (registers areaDetector's compression filters)
import numpy as np


class FrameNotReady(Exception):
    """The frame did not become readable in time."""


def read_frame(path: Path, dataset: str, index: int) -> np.ndarray | None:
    """Return frame ``index`` with a leading axis of length 1, or None if not there.

    The dataset's first axis counts frames, so a frame is whatever is left: an
    image, a waveform, or a single value such as a detector's sum. The file must
    be closed, or open for writing in SWMR mode.
    """
    try:
        with h5py.File(path, "r", swmr=True) as file:
            if dataset not in file:
                return None
            data = file[dataset]
            if data.ndim == 0:
                raise ValueError(
                    f"{path}:{dataset} is a single value; expected one per frame"
                )
            if index >= data.shape[0] or not _is_written(data, index):
                return None
            return data[index][np.newaxis]
    except OSError:  # Missing, or open for writing without SWMR.
        return None


def _is_written(data: h5py.Dataset, index: int) -> bool:
    """Whether the frame's chunks exist, not only the space for them.

    The dataset grows before the pixels are written. Reading in between would
    silently return the fill value.
    """
    if data.chunks is None:
        return True
    depth, *frame_chunks = data.chunks
    corners = itertools.product(
        *(range(0, size, chunk) for size, chunk in zip(data.shape[1:], frame_chunks))
    )
    return all(
        data.id.get_chunk_info_by_coord((index - index % depth, *corner)).byte_offset
        is not None
        for corner in corners
    )


def wait_for_frame(
    path: Path, dataset: str, index: int, timeout: float, poll: float = 0.05
) -> np.ndarray:
    deadline = time.monotonic() + timeout
    while True:
        frame = read_frame(path, dataset, index)
        if frame is not None:
            return frame
        if time.monotonic() >= deadline:
            raise FrameNotReady(
                f"Frame {index} of {path}:{dataset} was not readable after "
                f"{timeout:g} s. Is SWMR mode on, and is every frame flushed?"
            )
        time.sleep(poll)
