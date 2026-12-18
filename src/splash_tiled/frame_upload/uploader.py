"""The uploader process: move queued documents and their frames to Tiled."""

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

import httpx2
import typer
from opentelemetry.trace import Status, StatusCode
from tiled.client import from_uri
from tiled.client.container import Container

from splash_tiled.frame_upload import telemetry
from splash_tiled.frame_upload.auth import ClientCredentialsAuth, TokenError
from splash_tiled.frame_upload.callback import QueueCallback
from splash_tiled.frame_upload.listener import listen
from splash_tiled.frame_upload.queue import DocumentQueue, QueuedDocument
from splash_tiled.frame_upload.writer import DEFAULT_ACCESS_TAGS_FIELD, RunSession

logger = logging.getLogger(__name__)
app = typer.Typer(
    help="Push detector frames to Tiled as they are written.",
    no_args_is_help=True,
    add_completion=False,
)

POLL_SECONDS = 0.05
MAX_BACKOFF_SECONDS = 60.0


def is_temporary(error: Exception) -> bool:
    """Whether a server, login or network is at fault, rather than this run."""
    if isinstance(error, httpx2.HTTPStatusError):
        status = error.response.status_code
        # 401 is a problem with our login, which affects every run.
        return status >= 500 or status in (401, 429)
    return isinstance(error, (httpx2.TransportError, TokenError))


class Uploader:
    def __init__(
        self,
        queue: DocumentQueue,
        client: Container,
        frame_timeout: float = 60.0,
        access_tags_field: str = DEFAULT_ACCESS_TAGS_FIELD,
    ) -> None:
        self._queue = queue
        self._client = client
        self._frame_timeout = frame_timeout
        self._access_tags_field = access_tags_field
        self._sessions: dict[str, RunSession] = {}

    def step(self) -> bool:
        """Process one document. Return False if there was nothing to do.

        A temporary error is raised, and the document stays in the queue. Any
        other error sets the run aside so that later runs are not held up.
        """
        item = self._queue.next_pending()
        if item is None:
            return False
        attributes = {"bluesky.run.uid": item.run, "bluesky.document.name": item.name}
        with telemetry.tracer.start_as_current_span(
            f"process {item.name}", attributes=attributes
        ) as span:
            try:
                self._session(item).process(item.name, item.doc)
            except Exception as error:
                # The session may be half-updated. Drop it, so that the next
                # attempt rebuilds it from the queue exactly as after a restart.
                self._sessions.pop(item.run, None)
                if is_temporary(error):
                    self._count(item, "retry")
                    raise  # The span records it.
                span.record_exception(error)
                span.set_status(Status(StatusCode.ERROR, repr(error)))
                logger.exception("Run %s set aside", item.run)
                self._queue.mark_failed(item.run, repr(error))
                self._count(item, "failed")
                return True
        self._count(item, "ok")
        if item.queued_at is not None:
            telemetry.queue_time.record(
                time.time() - item.queued_at, {"bluesky.document.name": item.name}
            )
        self._queue.mark_done(item)
        if item.name == "stop":
            del self._sessions[item.run]
            logger.info("Run %s complete", item.run)
        return True

    def _session(self, item: QueuedDocument) -> RunSession:
        session = self._sessions.get(item.run)
        if session is None:
            session = RunSession(
                self._client, self._frame_timeout, self._access_tags_field
            )
            earlier = self._queue.processed(item.run)
            if earlier:
                with telemetry.tracer.start_as_current_span(
                    "resume run", attributes={"documents.replayed": len(earlier)}
                ):
                    for done in earlier:
                        session.process(done.name, done.doc, replaying=True)
            self._sessions[item.run] = session
        return session

    @staticmethod
    def _count(item: QueuedDocument, outcome: str) -> None:
        telemetry.documents_processed.add(
            1, {"bluesky.document.name": item.name, "outcome": outcome}
        )

    def run(self, stop: threading.Event) -> None:
        """Process documents as they arrive, until ``stop`` is set."""
        backoff = 1.0
        while not stop.is_set():
            try:
                if not self.step():
                    stop.wait(POLL_SECONDS)
                backoff = 1.0
            except Exception as error:
                if not is_temporary(error):
                    raise
                logger.warning("Tiled unavailable, retry in %g s: %r", backoff, error)
                stop.wait(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)


def lock_queue(path: Path) -> sqlite3.Connection:
    """Allow one uploader per queue. Released when the connection closes."""
    lock = sqlite3.connect(f"{path}.lock", isolation_level=None, timeout=0)
    try:
        lock.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError as error:
        lock.close()
        raise RuntimeError(f"Another uploader is using {path}") from error
    return lock


def listen_and_upload(
    uploader: Uploader, queue: Path, address: str, prefix: str, stop: threading.Event
) -> None:
    """Receive and upload at the same time. Stops if either one fails.

    Receiving has its own thread, so that documents reach the disk right away
    even while a frame is being sent or Tiled is down.
    """

    def receive() -> None:
        try:
            listen(address, QueueCallback(queue), stop, prefix.encode())
        finally:
            stop.set()

    listener = threading.Thread(target=receive, name="listener")
    listener.start()
    try:
        uploader.run(stop)
    finally:
        stop.set()
        listener.join()


def service_account_auth(
    token_url: str, client_id: str, scope: str
) -> ClientCredentialsAuth | None:
    """Client credentials login if configured, else None to use TILED_API_KEY.

    The secret is read only from the environment: command line arguments are
    visible to every user of the machine.
    """
    secret = os.environ.get("TILED_OIDC_CLIENT_SECRET", "")
    if not (token_url or client_id or secret):
        return None
    if not (token_url and client_id and secret):
        raise typer.BadParameter(
            "Client credentials login needs --oidc-token-url, --oidc-client-id "
            "and TILED_OIDC_CLIENT_SECRET."
        )
    if os.environ.get("TILED_API_KEY"):
        raise typer.BadParameter(
            "Both TILED_API_KEY and client credentials are set. Unset one."
        )
    return ClientCredentialsAuth(token_url, client_id, secret, scope)


QUEUE_OPTION = typer.Option(
    ..., "--queue", envvar="FRAME_UPLOADER_QUEUE", help="Queue file, on a local disk."
)


@app.command()
def run(
    queue: Path = QUEUE_OPTION,
    tiled_uri: str = typer.Option(..., envvar="TILED_URI"),
    zmq_address: str = typer.Option(
        "",
        envvar="FRAME_UPLOADER_ZMQ_ADDRESS",
        help="Output of bluesky's 0MQ proxy, e.g. tcp://localhost:5578. If not "
        "given, only upload what is put in the queue by other means.",
    ),
    zmq_prefix: str = typer.Option(
        "",
        envvar="FRAME_UPLOADER_ZMQ_PREFIX",
        help="Accept only documents from publishers with this prefix.",
    ),
    tiled_path: str = typer.Option(
        "", envvar="TILED_PATH", help="Existing container to write runs into."
    ),
    access_tags_field: str = typer.Option(
        DEFAULT_ACCESS_TAGS_FIELD,
        envvar="FRAME_UPLOADER_ACCESS_TAGS_FIELD",
        help="Field of the start document with the run's access tag or tags.",
    ),
    frame_timeout: float = typer.Option(
        60.0, help="Seconds to wait for a frame to be readable in its file."
    ),
    oidc_token_url: str = typer.Option(
        "", envvar="TILED_OIDC_TOKEN_URL", help="Identity provider's token endpoint."
    ),
    oidc_client_id: str = typer.Option("", envvar="TILED_OIDC_CLIENT_ID"),
    oidc_scope: str = typer.Option(
        "",
        envvar="TILED_OIDC_SCOPE",
        help="Space-separated scopes to request, if not granted by default.",
    ),
) -> None:
    """Upload until stopped.

    To log in, set TILED_API_KEY, or set TILED_OIDC_CLIENT_SECRET and the --oidc
    options to use a service account of the identity provider.

    To send traces and metrics with OpenTelemetry, set OTEL_EXPORTER_OTLP_ENDPOINT
    (OTLP over HTTP, such as http://collector:4318).
    """
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    auth = service_account_auth(oidc_token_url, oidc_client_id, oidc_scope)
    lock = lock_queue(queue)
    stop = threading.Event()
    stop_telemetry = None
    try:
        stop_telemetry = telemetry.configure()
        if stop_telemetry:
            # Its own connection: the gauges are read on the exporter's thread.
            telemetry.observe_queue(DocumentQueue(queue))
        client = from_uri(tiled_uri, auth=auth)
        for key in filter(None, tiled_path.split("/")):
            client = client[key]
        uploader = Uploader(
            DocumentQueue(queue), client, frame_timeout, access_tags_field
        )
        if zmq_address:
            listen_and_upload(uploader, queue, zmq_address, zmq_prefix, stop)
            # Only reached if the listener failed. Its error is already printed.
            raise typer.Exit(1)
        uploader.run(stop)
    except KeyboardInterrupt:
        logger.info("Stopped. Remaining documents stay in the queue.")
    finally:
        if stop_telemetry:
            stop_telemetry()
        lock.close()


@app.command()
def failed(queue: Path = QUEUE_OPTION) -> None:
    """List runs that were set aside, and why."""
    for uid, error in DocumentQueue(queue).failed():
        typer.echo(f"{uid}  {error}")


@app.command()
def retry(queue: Path = QUEUE_OPTION) -> None:
    """Retry the runs that were set aside, from where they stopped."""
    typer.echo(f"Retrying {DocumentQueue(queue).retry_failed()} run(s)")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
