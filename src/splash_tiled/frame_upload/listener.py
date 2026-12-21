"""Receive documents from ``bluesky.callbacks.zmq.Publisher`` through a 0MQ proxy."""

import io
import logging
import pickle
import threading
from collections.abc import Callable
from typing import Any

import zmq

from splash_tiled.frame_upload import telemetry

logger = logging.getLogger(__name__)

STOP_CHECK_MILLISECONDS = 100

# What pickled documents may contain besides Python's basic types.
_ALLOWED_GLOBALS = {
    ("_codecs", "encode"),
    ("collections", "OrderedDict"),
    ("numpy", "dtype"),
    ("numpy", "ndarray"),
    *(
        (f"numpy.{core}.{module}", name)
        for core in ("core", "_core")  # numpy 1 and numpy 2
        for module, name in (
            ("multiarray", "_reconstruct"),
            ("multiarray", "scalar"),
            ("numeric", "_frombuffer"),
        )
    ),
}


class _DocumentUnpickler(pickle.Unpickler):
    """Unpickle plain data only.

    An ordinary ``pickle.loads`` would let anyone who can reach the proxy run
    code in this process.
    """

    def find_class(self, module: str, name: str) -> Any:
        if (module, name) not in _ALLOWED_GLOBALS:
            raise pickle.UnpicklingError(f"{module}.{name} is not allowed")
        return super().find_class(module, name)


def decode(message: bytes) -> tuple[bytes, str, dict[str, Any]]:
    """Split a message into the publisher's prefix, document name and document."""
    prefix, name, body = message.split(b" ", 2)
    return prefix, name.decode(), _DocumentUnpickler(io.BytesIO(body)).load()


def listen(
    address: str,
    callback: Callable[[str, dict[str, Any]], None],
    stop: threading.Event,
    prefix: bytes = b"",
) -> None:
    """Pass documents to ``callback`` until ``stop`` is set.

    ``address`` is the proxy's output port, such as ``tcp://localhost:5578``. If
    ``prefix`` is given, documents from publishers with another one are ignored.
    """
    with zmq.Context() as context, context.socket(zmq.SUB) as socket:
        socket.setsockopt(zmq.RCVHWM, 0)  # Never drop messages on our side.
        socket.setsockopt(zmq.LINGER, 0)
        socket.setsockopt(zmq.SUBSCRIBE, prefix + b" " if prefix else b"")
        socket.connect(address)
        logger.info("Listening for documents on %s", address)
        while not stop.is_set():
            if not socket.poll(STOP_CHECK_MILLISECONDS):
                continue
            message = socket.recv()
            try:
                _, name, doc = decode(message)
            except Exception:
                logger.exception("Ignored a message that is not a Bluesky document")
                telemetry.documents_ignored.add(1, {"reason": "undecodable"})
                continue
            callback(name, doc)
