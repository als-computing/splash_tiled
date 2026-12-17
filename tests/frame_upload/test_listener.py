"""Documents from bluesky's own 0MQ publisher and proxy."""

import asyncio
import logging
import os
import pickle
import subprocess
import sys

import numpy as np
import pytest
from bluesky.callbacks.zmq import Publisher

from splash_tiled.frame_upload import QueueCallback
from splash_tiled.frame_upload.listener import decode, listen
from splash_tiled.frame_upload.queue import DocumentQueue
from splash_tiled.frame_upload.uploader import Uploader, listen_and_upload
from tests.frame_upload.test_frame_upload import (  # noqa: F401
    FRAMES,
    assert_complete,
    client,
    documents,
    queue,
    write_file,
)

PROXY_SCRIPT = """
from bluesky.callbacks.zmq import Proxy
proxy = Proxy("tcp://127.0.0.1", "tcp://127.0.0.1")
print(proxy.in_port, proxy.out_port, flush=True)
proxy.start()
"""


@pytest.fixture
def proxy():
    """Bluesky's proxy in its own process, as (input address, output address)."""
    with subprocess.Popen(
        [sys.executable, "-c", PROXY_SCRIPT], stdout=subprocess.PIPE, text=True
    ) as process:
        yield process.stdout.readline().split()
        process.kill()


@pytest.fixture
def publish_to(proxy):
    """Create publishers that are closed even if the test fails.

    An open one would keep the interpreter from exiting.
    """
    publishers = []

    def create(**kwargs):
        publishers.append(Publisher(proxy[0], **kwargs))
        return publishers[-1]

    yield create
    for publisher in publishers:
        publisher.close()


async def wait_until(condition):
    async with asyncio.timeout(30):
        while not await asyncio.to_thread(condition):
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_published_scan_reaches_tiled(
    tmp_path, client, queue, proxy, publish_to  # noqa: F811
):
    docs = list(documents([write_file(tmp_path / "scan.h5", FRAMES)]))
    ignored = list(documents([tmp_path / "other.h5"]))
    publisher = publish_to(prefix=b"rsoxs")
    other = publish_to(prefix=b"rsoxs2")
    task = asyncio.create_task(
        listen_and_upload(
            Uploader(queue, client), tmp_path / "queue.db", proxy[1], "rsoxs"
        )
    )
    await asyncio.sleep(1)  # 0MQ drops messages until everyone is connected.
    for wanted, unwanted in zip(docs, ignored):
        publisher(*wanted)
        other(*unwanted)
    uid = docs[0][1]["uid"]
    await wait_until(lambda: uid in client and "stop" in client[uid].metadata)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_complete(client, uid)
    assert list(client) == [uid]


@pytest.mark.asyncio
async def test_bad_message_does_not_stop_the_listener(proxy, publish_to):
    received = []
    task = asyncio.create_task(listen(proxy[1], lambda *item: received.append(item)))
    publisher = publish_to()
    await asyncio.sleep(1)
    publisher._socket.send(b"junk")
    publisher("start", {"uid": "a"})
    await wait_until(lambda: received)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert received == [("start", {"uid": "a"})]


@pytest.mark.parametrize("protocol", range(2, pickle.HIGHEST_PROTOCOL + 1))
def test_decode_numpy_values(protocol):
    doc = {"x": np.float64(1.5), "y": np.arange(3), "z": [1, "a", None, (2,)]}
    prefix, name, decoded = decode(b"p event " + pickle.dumps(doc, protocol))
    assert (prefix, name) == (b"p", "event")
    assert decoded["x"] == 1.5 and decoded["z"] == doc["z"]
    np.testing.assert_array_equal(decoded["y"], doc["y"])


def test_pickle_cannot_run_code(tmp_path):
    target = tmp_path / "created"

    class Attack:
        def __reduce__(self):
            return os.mkdir, (str(target),)

    with pytest.raises(pickle.UnpicklingError, match="not allowed"):
        decode(b" start " + pickle.dumps({"uid": Attack()}))
    assert not target.exists()


@pytest.mark.asyncio
async def test_receiver_restarted_during_a_run(tmp_path, client, queue):  # noqa: F811
    docs = list(documents([write_file(tmp_path / "scan.h5", FRAMES)]))
    for doc in docs:
        QueueCallback(tmp_path / "queue.db")(*doc)
    uploader = Uploader(queue, client)
    while await uploader.step():
        pass
    assert_complete(client, docs[0][1]["uid"])


def test_lost_documents_are_reported(tmp_path, caplog):
    docs = list(documents([tmp_path / "scan.h5"]))
    path = tmp_path / "queue.db"

    callback = QueueCallback(path)
    for doc in docs[1:]:
        callback(*doc)
    assert DocumentQueue(path).next_pending() is None
    assert "start of its run was missed" in caplog.text

    caplog.clear()
    events = [i for i, (name, _) in enumerate(docs) if name == "event"]
    with caplog.at_level(logging.ERROR):
        for i, doc in enumerate(docs):
            if i != events[2]:
                callback(*doc)
    assert "received 4 of 5 events" in caplog.text
