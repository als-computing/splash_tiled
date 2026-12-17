"""End-to-end tests: simulated areaDetector file -> queue -> uploader -> Tiled."""

import asyncio
import multiprocessing
import time

import h5py
import httpx2
import numpy as np
import pytest
from event_model import compose_run
from tiled.catalog import from_uri as catalog_from_uri
from tiled.client import Context, from_context
from tiled.client.array import ArrayClient
from tiled.client.dataframe import DataFrameClient
from tiled.server.app import build_app

from splash_tiled.frame_upload import QueueCallback
from splash_tiled.frame_upload.queue import DocumentQueue
from splash_tiled.frame_upload.uploader import Uploader, lock_queue

DATASET = "/entry/data/data"
FRAMES = np.random.default_rng(0).integers(1, 60000, (5, 32, 48), dtype="uint16")


@pytest.fixture
def client(tmp_path):
    storage = [str(tmp_path / "store"), f"sqlite:///{tmp_path}/tables.db"]
    # Not tiled.catalog.in_memory: it shares one database connection, so requests
    # made at the same time break each other's transactions.
    catalog = catalog_from_uri(
        f"sqlite:///{tmp_path}/catalog.db",
        writable_storage=storage,
        init_if_not_exists=True,
    )
    with Context.from_app(build_app(catalog)) as context:
        yield from_context(context)


@pytest.fixture
def queue(tmp_path):
    queue = DocumentQueue(tmp_path / "queue.db")
    yield queue
    queue.close()


@pytest.fixture
def callback(tmp_path, queue):
    return QueueCallback(tmp_path / "queue.db")


def write_file(path, frames):
    with h5py.File(path, "w") as file:
        file.create_dataset(DATASET, data=frames, chunks=(1, *frames.shape[1:]))
    return path


def documents(paths, n_frames=len(FRAMES), waveform=False):
    """An energy scan as classic ophyd emits it, one datum per event."""
    run = compose_run()
    yield "start", run.start_doc
    keys = {
        "energy": {"source": "sim", "dtype": "number", "shape": []},
        "image": {
            "source": "sim",
            "dtype": "array",
            "shape": [1, 32, 48],
            "external": "FILESTORE:",
        },
    }
    if waveform:
        keys["wave"] = {"source": "sim", "dtype": "array", "shape": [20]}
    stream = run.compose_descriptor(name="primary", data_keys=keys)
    yield "descriptor", stream.descriptor_doc
    per_file = n_frames // len(paths)
    for i in range(n_frames):
        if i % per_file == 0:
            resource = run.compose_resource(
                spec="AD_HDF5",
                root="/",
                resource_path=str(paths[i // per_file]),
                resource_kwargs={"frame_per_point": 1},
            )
            yield "resource", resource.resource_doc
        datum = resource.compose_datum(datum_kwargs={"point_number": i % per_file})
        yield "datum", datum
        data = {"energy": np.float64(280 + i), "image": datum["datum_id"]}
        if waveform:
            data["wave"] = np.full(20, i)
        yield "event", stream.compose_event(
            data=data,
            timestamps=dict.fromkeys(data, time.time()),
            filled={"image": False},
        )
    yield "stop", run.compose_stop()


async def drain(uploader):
    while await uploader.step():
        pass


def assert_complete(client, uid):
    run = client[uid]
    assert run.metadata["stop"]["exit_status"] == "success"
    np.testing.assert_array_equal(run["primary"]["image"].read(), FRAMES)
    table = run["primary"].base["internal"].read()
    assert list(table["seq_num"]) == [1, 2, 3, 4, 5]
    assert list(table["energy"]) == [280, 281, 282, 283, 284]


@pytest.mark.asyncio
async def test_one_file_per_scan(tmp_path, client, queue, callback):
    path = write_file(tmp_path / "scan.h5", FRAMES)
    docs = list(documents([path]))
    for doc in docs:
        callback(*doc)
    await drain(Uploader(queue, client))
    path.unlink()  # The data in Tiled must not depend on the local file.
    assert_complete(client, docs[0][1]["uid"])
    assert queue.processed(docs[0][1]["uid"]) == []


@pytest.mark.asyncio
async def test_one_file_per_frame(tmp_path, client, queue, callback):
    paths = [write_file(tmp_path / f"{i}.h5", FRAMES[[i]]) for i in range(5)]
    docs = list(documents(paths))
    for doc in docs:
        callback(*doc)
    await drain(Uploader(queue, client))
    assert_complete(client, docs[0][1]["uid"])


def swmr_writer(path, go, written):
    """Like areaDetector in SWMR mode: one open file, flushed per frame."""
    with h5py.File(path, "w", libver="latest") as file:
        data = file.create_dataset(
            DATASET, (0, 32, 48), "uint16", maxshape=(None, 32, 48), chunks=(1, 32, 48)
        )
        file.swmr_mode = True
        written.release()
        for i, frame in enumerate(FRAMES):
            go.acquire()
            data.resize(i + 1, axis=0)
            data.flush()  # The space is visible before the pixels are.
            time.sleep(0.2)
            data[i] = frame
            data.flush()
            written.release()
        go.acquire()  # Keep the file open until the test is finished.


@pytest.mark.asyncio
async def test_frames_arrive_while_file_is_open(tmp_path, client, queue, callback):
    path = tmp_path / "live.h5"
    spawn = multiprocessing.get_context("spawn")
    go, written = spawn.Semaphore(0), spawn.Semaphore(0)
    process = spawn.Process(target=swmr_writer, args=(path, go, written))
    process.start()
    try:
        assert written.acquire(timeout=30)
        docs = list(documents([path]))
        uid = docs[0][1]["uid"]
        uploader = Uploader(queue, client, frame_timeout=10)
        seen = 0
        for name, doc in docs:
            callback(name, doc)
            if name == "event":
                go.release()  # The event is queued before the frame is on disk.
            await drain(uploader)
            if name == "event":
                seen += 1
                image = client[uid]["primary"]["image"].read()
                np.testing.assert_array_equal(image, FRAMES[:seen])
        assert process.is_alive()
        assert_complete(client, uid)
    finally:
        go.release()
        process.join(10)
        process.terminate()


@pytest.mark.parametrize("applied", [False, True])
@pytest.mark.parametrize(
    "owner, method",
    [(ArrayClient, "patch"), (DataFrameClient, "append_partition")],
)
@pytest.mark.asyncio
async def test_resume_after_lost_request(
    tmp_path, client, queue, callback, monkeypatch, owner, method, applied
):
    """Each request fails once, before or after the server has acted on it."""
    original = getattr(owner, method)
    calls = []

    def flaky(self, *args, **kwargs):
        calls.append(1)
        if len(calls) % 2:
            if applied:
                original(self, *args, **kwargs)
            raise httpx2.ReadTimeout("lost")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, flaky)
    path = write_file(tmp_path / "scan.h5", FRAMES)
    docs = list(documents([path], waveform=True))
    for doc in docs:
        callback(*doc)
    uploader = Uploader(queue, client)
    failures = 0
    while True:
        try:
            if not await uploader.step():
                break
        except httpx2.ReadTimeout:
            failures += 1
            assert failures < 50
    assert failures >= 3  # Rows that did arrive are not sent again.
    uid = docs[0][1]["uid"]
    assert_complete(client, uid)
    wave = client[uid]["primary"]["wave"].read()
    np.testing.assert_array_equal(wave[:, 0], range(5))


@pytest.mark.asyncio
async def test_restart_at_every_document(
    tmp_path, client, queue, callback, monkeypatch
):
    path = write_file(tmp_path / "scan.h5", FRAMES)
    docs = list(documents([path]))
    for doc in docs:
        callback(*doc)
    uploads = []
    original = ArrayClient.patch
    monkeypatch.setattr(
        ArrayClient,
        "patch",
        lambda self, *a, **k: uploads.append(1) or original(self, *a, **k),
    )
    while await Uploader(queue, client).step():
        pass
    assert_complete(client, docs[0][1]["uid"])
    assert len(uploads) == 5  # Frames already in Tiled are not sent again.


@pytest.mark.asyncio
async def test_unreadable_frame_does_not_block_next_run(
    tmp_path, client, queue, callback
):
    missing = tmp_path / "missing.h5"
    bad, good = list(documents([missing])), list(
        documents([write_file(tmp_path / "good.h5", FRAMES)])
    )
    for doc in bad + good:
        callback(*doc)
    uploader = Uploader(queue, client, frame_timeout=0)
    await drain(uploader)
    assert_complete(client, good[0][1]["uid"])
    ((run, error),) = queue.failed()
    assert run == bad[0][1]["uid"] and "FrameNotReady" in error

    write_file(missing, FRAMES)
    assert queue.retry_failed() == 1
    await drain(uploader)
    assert_complete(client, run)


@pytest.mark.asyncio
async def test_interleaved_runs_are_kept_apart(tmp_path, client, queue, callback):
    path = write_file(tmp_path / "scan.h5", FRAMES)
    first, second = list(documents([path])), list(documents([path]))
    for pair in zip(first, second):
        for doc in pair:
            callback(*doc)
    await drain(Uploader(queue, client))
    assert_complete(client, first[0][1]["uid"])
    assert_complete(client, second[0][1]["uid"])


@pytest.mark.asyncio
async def test_event_loop_stays_free_while_waiting_for_a_frame(
    tmp_path, client, queue, callback
):
    path = tmp_path / "late.h5"
    docs = list(documents([path]))
    for doc in docs:
        callback(*doc)
    task = asyncio.create_task(Uploader(queue, client).run_forever())
    slowest = 0.0
    for _ in range(100):
        before = time.monotonic()
        await asyncio.sleep(0.01)
        slowest = max(slowest, time.monotonic() - before)
    assert slowest < 0.5
    assert queue.next_pending().name == "event"  # Still waiting for the file.

    write_file(path, FRAMES)
    while await asyncio.to_thread(queue.next_pending):
        assert not task.done()
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_complete(client, docs[0][1]["uid"])


def test_callback_never_raises(callback):
    callback("start", {"uid": "x", "bad": object()})


def test_only_one_uploader_per_queue(tmp_path):
    lock = lock_queue(tmp_path / "queue.db")
    with pytest.raises(RuntimeError, match="Another uploader"):
        lock_queue(tmp_path / "queue.db")
    lock.close()
    lock_queue(tmp_path / "queue.db").close()
