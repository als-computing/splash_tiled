"""Sort Bluesky documents into the on-disk queue."""

import logging
from pathlib import Path
from typing import Any

from splash_tiled.frame_upload import telemetry
from splash_tiled.frame_upload.queue import DocumentQueue

logger = logging.getLogger(__name__)


class QueueCallback:
    """Append every document to the on-disk queue.

    ``frame-uploader`` feeds this from 0MQ. It can also be subscribed directly
    to a RunEngine on the same machine::

        RE.subscribe(QueueCallback("/var/lib/frame-uploader/queue.db"))

    Each call is one small local write, so it does not slow the scan down.

    Errors are logged, not raised: a problem with the Tiled copy must not stop
    data collection.
    """

    def __init__(self, queue_path: str | Path) -> None:
        self._queue = DocumentQueue(queue_path)
        # Which run each descriptor and resource belongs to, so that documents
        # of interleaved runs are kept apart. Restored from the queue, in case
        # this process was restarted during a run.
        self._parents: dict[str, str] = {}
        self._runs: list[str] = []
        for run, name, uid in self._queue.identities():
            self._remember(run, name, uid)

    def __call__(self, name: str, doc: dict[str, Any]) -> None:
        try:
            run = doc["uid"] if name == "start" else self._run_of(name, doc)
            if name != "start" and run not in self._runs:
                logger.warning(
                    "Ignored %r document: the start of its run was missed", name
                )
                telemetry.documents_ignored.add(
                    1, {"bluesky.document.name": name, "reason": "start_missed"}
                )
                return
            if name == "stop":
                self._check_complete(run, doc)
            self._queue.put(run, name, doc)
            self._remember(run, name, doc.get("uid", ""))
            telemetry.documents_received.add(1, {"bluesky.document.name": name})
        except Exception:
            logger.exception("Could not queue %r document for Tiled", name)
            telemetry.documents_ignored.add(
                1, {"bluesky.document.name": name, "reason": "error"}
            )

    def _remember(self, run: str, name: str, uid: str) -> None:
        if name == "start":
            self._runs.append(run)
        elif name == "stop":
            self._runs.remove(run)
            self._parents = {k: v for k, v in self._parents.items() if v != run}
        elif name in ("descriptor", "resource", "stream_resource"):
            self._parents[uid] = run

    def _run_of(self, name: str, doc: dict[str, Any]) -> str:
        if "run_start" in doc:
            return doc["run_start"]
        if name in ("resource", "stream_resource"):
            # These may not say which run they belong to. Assume the latest.
            return self._runs[-1] if self._runs else ""
        return self._parents.get(doc.get("descriptor") or doc.get("resource", ""), "")

    def _check_complete(self, run: str, stop: dict[str, Any]) -> None:
        """Warn if events were lost on the way, which 0MQ does silently."""
        expected = sum((stop.get("num_events") or {}).values())
        counts = self._queue.counts(run)
        received = counts.get("event", 0)
        if received < expected and "event_page" not in counts:
            logger.error(
                "Run %s is incomplete: received %d of %d events",
                run,
                received,
                expected,
            )
            telemetry.events_missing.add(expected - received)
