"""Documents from bluesky's own 0MQ publisher and proxy."""

import logging
import os
import pickle
import subprocess
import sys
import threading
import time
from contextlib import contextmanager

import httpx2
import numpy as np
import pytest
import zmq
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


def wait_until(condition):
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


@contextmanager
def running(target, *args):
    """Run ``target(*args, stop)`` in a thread, and check that it stops."""
    stop = threading.Event()
    thread = threading.Thread(target=target, args=(*args, stop), daemon=True)
    thread.start()
    time.sleep(1)  # 0MQ drops messages until everyone is connected.
    try:
        yield
        assert thread.is_alive()
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive()


def test_published_scan_reaches_tiled(
    tmp_path, client, queue, proxy, publish_to  # noqa: F811
):
    docs = list(documents([write_file(tmp_path / "scan.h5", FRAMES)]))
    ignored = list(documents([tmp_path / "other.h5"]))
    publisher = publish_to(prefix=b"rsoxs")
    other = publish_to(prefix=b"rsoxs2")
    uid = docs[0][1]["uid"]
    uploader = Uploader(queue, client)
    with running(listen_and_upload, uploader, tmp_path / "queue.db", proxy[1], "rsoxs"):
        for wanted, unwanted in zip(docs, ignored):
            publisher(*wanted)
            other(*unwanted)
        wait_until(lambda: uid in client and "stop" in client[uid].metadata)
    assert_complete(client, uid)
    assert list(client) == [uid]


def test_bad_message_does_not_stop_the_listener(proxy, publish_to):
    received = []
    publisher = publish_to()
    with running(listen, proxy[1], lambda *item: received.append(item)):
        publisher._socket.send(b"junk")
        publisher("start", {"uid": "a"})
        wait_until(lambda: received)
    assert received == [("start", {"uid": "a"})]


def test_documents_are_queued_while_tiled_is_down(
    tmp_path, client, queue, proxy, publish_to, monkeypatch  # noqa: F811
):
    """A scan continues during an outage, and is uploaded afterwards."""
    down = threading.Event()
    down.set()
    original = type(client).create_container

    def create_container(self, *args, **kwargs):
        if down.is_set():
            raise httpx2.ConnectError("down")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(client), "create_container", create_container)
    docs = list(documents([write_file(tmp_path / "scan.h5", FRAMES)]))
    uid = docs[0][1]["uid"]
    publisher = publish_to()
    uploader = Uploader(queue, client)
    reader = DocumentQueue(tmp_path / "queue.db")
    with running(listen_and_upload, uploader, tmp_path / "queue.db", proxy[1], ""):
        for doc in docs:
            publisher(*doc)
        wait_until(lambda: sum(reader.counts(uid).values()) == len(docs))
        assert uid not in client
        down.clear()
        wait_until(lambda: uid in client and "stop" in client[uid].metadata)
    reader.close()
    assert_complete(client, uid)


def test_uploading_stops_if_the_listener_fails(
    tmp_path, client, queue, monkeypatch  # noqa: F811
):
    errors = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    stop = threading.Event()
    listen_and_upload(
        Uploader(queue, client), tmp_path / "queue.db", "nonsense", "", stop
    )
    assert errors[0].exc_type is zmq.ZMQError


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


def test_receiver_restarted_during_a_run(tmp_path, client, queue):  # noqa: F811
    docs = list(documents([write_file(tmp_path / "scan.h5", FRAMES)]))
    for doc in docs:
        QueueCallback(tmp_path / "queue.db")(*doc)
    uploader = Uploader(queue, client)
    while uploader.step():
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
