"""Run a Bluesky energy scan that replays frames from an HDF5 file.

A simulated detector copies one frame per event into a new file, the way
areaDetector does in SWMR mode, and emits the same documents as ophyd. The scan
is published over 0MQ. The script then checks what arrived in Tiled.
"""

import argparse
import itertools
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import h5py
import hdf5plugin  # noqa: F401  (registers compression filters)
import numpy as np
from bluesky import RunEngine
from bluesky.callbacks.zmq import Publisher
from bluesky.plans import scan
from event_model import compose_resource
from ophyd.sim import SynAxis
from ophyd.status import Status
from tiled.client import from_uri
from tiled.client.container import Container

DATASET = "/entry/data/data"


def find_frames(file: h5py.File, path: str | None) -> h5py.Dataset:
    """The given dataset, or the largest one that contains images."""
    if path:
        return file[path]
    found: list[h5py.Dataset] = []
    file.visititems(
        lambda _, item: (
            found.append(item)
            if isinstance(item, h5py.Dataset)
            and item.ndim >= 2
            and item.dtype.kind in "uif"
            else None
        )
    )
    if not found:
        raise SystemExit(f"No image dataset in {file.filename}. Use --dataset.")
    return max(found, key=lambda item: item.size)


def synthetic_frames() -> Iterator[np.ndarray]:
    """A ring that grows with each frame, about 30 MB per frame."""
    y, x = np.ogrid[-1936:1936, -1936:1936]
    radius = np.hypot(x, y)
    noise = np.random.default_rng(0).poisson(50, radius.shape)
    for i in itertools.count():
        ring = 5000 * np.exp(-(((radius - 300 - 60 * i) / 40) ** 2))
        yield (ring + noise).astype("uint16")


class ReplayDetector:
    """Writes the next frame to ``path`` on each trigger."""

    name = "detector"
    parent = None

    def __init__(
        self,
        frames: Iterator[np.ndarray],
        shape: tuple[int, int],
        dtype: np.dtype,
        path: Path,
        exposure: float,
    ) -> None:
        self._frames = frames
        self._shape = shape
        self._path = path
        self._exposure = exposure
        self._file = h5py.File(path, "w", libver="latest")
        self._data = self._file.create_dataset(
            DATASET, (0, *shape), dtype, maxshape=(None, *shape), chunks=(1, *shape)
        )
        self._file.swmr_mode = True
        self._resource: Any = None
        self._asset_docs: list[tuple[str, dict]] = []
        self.written_at: list[float] = []

    def trigger(self) -> Status:
        status = Status()
        threading.Thread(target=self._acquire, args=(status,), daemon=True).start()
        return status

    def _acquire(self, status: Status) -> None:
        try:
            time.sleep(self._exposure)
            index = len(self.written_at)
            frame = next(self._frames)
            self._data.resize(index + 1, axis=0)
            self._data[index] = frame
            self._data.flush()
            self.written_at.append(time.time())
            status.set_finished()
        except Exception as error:
            status.set_exception(error)

    def describe(self) -> dict[str, Any]:
        return {
            "detector_image": {
                "source": "sim",
                "dtype": "array",
                "shape": [1, *self._shape],
                "external": "FILESTORE:",
            }
        }

    def read(self) -> dict[str, Any]:
        if self._resource is None:
            self._resource = compose_resource(
                spec="AD_HDF5",
                root="/",
                resource_path=str(self._path),
                resource_kwargs={"frame_per_point": 1},
            )
            self._asset_docs.append(("resource", self._resource.resource_doc))
        datum = self._resource.compose_datum(
            datum_kwargs={"point_number": len(self.written_at) - 1}
        )
        self._asset_docs.append(("datum", datum))
        return {
            "detector_image": {"value": datum["datum_id"], "timestamp": time.time()}
        }

    def collect_asset_docs(self) -> Iterator[tuple[str, dict]]:
        docs, self._asset_docs = self._asset_docs, []
        yield from docs

    def describe_configuration(self) -> dict[str, Any]:
        return {}

    def read_configuration(self) -> dict[str, Any]:
        return {}

    def frame(self, index: int) -> np.ndarray:
        return self._data[index]

    def close(self) -> None:
        self._file.close()


def watch_arrivals(client: Container, uids: list[str], count: int, out: list[float]):
    """Record when each frame first becomes visible in Tiled."""
    while len(out) < count:
        try:
            visible = client[uids[0]]["primary"]["detector_image"].shape[0]
        except (IndexError, KeyError):
            visible = 0
        out.extend([time.time()] * (visible - len(out)))
        time.sleep(0.02)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("source", nargs="?", help="HDF5 file; default is made-up data")
    parser.add_argument("--dataset", help="path in the file; default is the largest")
    parser.add_argument("--frames", type=int, help="stop after this many frames")
    parser.add_argument("--exposure", type=float, default=1.0, help="seconds per frame")
    parser.add_argument("--timeout", type=float, default=120, help="seconds to wait")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--publish-to", default="127.0.0.1:5577")
    parser.add_argument("--tiled-uri", default="http://localhost:8010")
    args = parser.parse_args()

    if args.source:
        source = find_frames(h5py.File(args.source, "r"), args.dataset)
        available = int(np.prod(source.shape[:-2]))
        shape, dtype = source.shape[-2:], source.dtype
        # Read lazily: one frame at a time, whatever the leading dimensions are.
        frames = (source[index] for index in np.ndindex(source.shape[:-2]))
        count = min(args.frames or available, available)
        print(f"Replaying {count} of {available} frames from {source.name}")
    else:
        frames, shape, dtype = synthetic_frames(), (3872, 3872), np.dtype("uint16")
        count = args.frames or 5
        print(f"Replaying {count} made-up frames")
    if count < 1:
        raise SystemExit("There are no frames to replay.")

    path = (args.output_dir / f"scan_{int(time.time())}.h5").resolve()
    detector = ReplayDetector(frames, shape, dtype, path, args.exposure)
    client = from_uri(args.tiled_uri)
    uids: list[str] = []
    arrived: list[float] = []
    watcher = threading.Thread(
        target=watch_arrivals, args=(client, uids, count, arrived), daemon=True
    )

    run_engine = RunEngine()
    publisher = Publisher(args.publish_to)
    time.sleep(1)  # 0MQ drops messages until the connection is made.
    run_engine.subscribe(publisher)
    run_engine.subscribe(lambda _, doc: uids.append(doc["uid"]), "start")
    watcher.start()
    run_engine(scan([detector], SynAxis(name="energy"), 280, 280 + count - 1, count))

    watcher.join(args.timeout)
    if len(arrived) < count:
        raise SystemExit(
            f"Only {len(arrived)} of {count} frames arrived. See uploader.log."
        )
    for i, (written, seen) in enumerate(zip(detector.written_at, arrived)):
        print(f"frame {i}: in Tiled {seen - written:.2f} s after it was written")
    image = client[uids[0]]["primary"]["detector_image"]
    for i in range(count):
        if not np.array_equal(image[i], detector.frame(i), equal_nan=dtype.kind == "f"):
            raise SystemExit(f"Frame {i} in Tiled differs from the file")
    detector.close()
    print(f"OK: all {count} frames match, {shape[0]}x{shape[1]} {dtype}")
    print(f"{args.tiled_uri}/ui/browse/{uids[0]}/primary/detector_image")


if __name__ == "__main__":
    main()
