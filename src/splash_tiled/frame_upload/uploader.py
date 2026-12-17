"""The uploader process: move queued documents and their frames to Tiled.

The public API is async, so other sources of work can share the event loop. The
Tiled client, Bluesky's writer, h5py and sqlite3 only have blocking APIs, so
those calls run in worker threads, one at a time to keep documents in order.
"""

import asyncio
import logging
import os
import sqlite3
from pathlib import Path

import httpx2
import typer
from tiled.client import from_uri
from tiled.client.container import Container

from splash_tiled.frame_upload.auth import ClientCredentialsAuth, TokenError
from splash_tiled.frame_upload.callback import QueueCallback
from splash_tiled.frame_upload.listener import listen
from splash_tiled.frame_upload.queue import DocumentQueue, QueuedDocument
from splash_tiled.frame_upload.writer import RunSession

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
        access_tags: list[str] | None = None,
    ) -> None:
        self._queue = queue
        self._client = client
        self._frame_timeout = frame_timeout
        self._access_tags = access_tags
        self._sessions: dict[str, RunSession] = {}

    async def step(self) -> bool:
        """Process one document. Return False if there was nothing to do.

        A temporary error is raised, and the document stays in the queue. Any
        other error sets the run aside so that later runs are not held up.

        Do not call this again until the previous call has finished.
        """
        item = await asyncio.to_thread(self._queue.next_pending)
        if item is None:
            return False
        try:
            await asyncio.to_thread(self._process, item)
        except Exception as error:
            # The session may be half-updated. Drop it, so that the next attempt
            # rebuilds it from the queue exactly as after a restart.
            self._sessions.pop(item.run, None)
            if is_temporary(error):
                raise
            logger.exception("Run %s set aside", item.run)
            await asyncio.to_thread(self._queue.mark_failed, item.run, repr(error))
            return True
        await asyncio.to_thread(self._queue.mark_done, item)
        if item.name == "stop":
            del self._sessions[item.run]
            logger.info("Run %s complete", item.run)
        return True

    def _process(self, item: QueuedDocument) -> None:
        self._session(item).process(item.name, item.doc)

    def _session(self, item: QueuedDocument) -> RunSession:
        session = self._sessions.get(item.run)
        if session is None:
            session = RunSession(self._client, self._frame_timeout, self._access_tags)
            for earlier in self._queue.processed(item.run):
                session.process(earlier.name, earlier.doc, replaying=True)
            self._sessions[item.run] = session
        return session

    async def run_forever(self) -> None:
        backoff = 1.0
        while True:
            try:
                if not await self.step():
                    await asyncio.sleep(POLL_SECONDS)
                backoff = 1.0
            except Exception as error:
                if not is_temporary(error):
                    raise
                logger.warning("Tiled unavailable, retry in %g s: %r", backoff, error)
                await asyncio.sleep(backoff)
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


async def listen_and_upload(
    uploader: Uploader, queue: Path, address: str, prefix: str
) -> None:
    """Receive and upload at the same time. Stops if either one fails."""
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(listen(address, QueueCallback(queue), prefix.encode()))
        tasks.create_task(uploader.run_forever())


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
    access_tag: list[str] = typer.Option(
        [], help="Tag for runs without `tiled_access_tags` in their start document."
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
    """
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    auth = service_account_auth(oidc_token_url, oidc_client_id, oidc_scope)
    # Held until asyncio.run returns, which is after its worker threads finish.
    lock = lock_queue(queue)
    try:
        client = from_uri(tiled_uri, auth=auth)
        for key in filter(None, tiled_path.split("/")):
            client = client[key]
        uploader = Uploader(
            DocumentQueue(queue), client, frame_timeout, access_tag or None
        )
        if zmq_address:
            asyncio.run(listen_and_upload(uploader, queue, zmq_address, zmq_prefix))
        else:
            asyncio.run(uploader.run_forever())
    except KeyboardInterrupt:
        logger.info("Stopped. Remaining documents stay in the queue.")
    finally:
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
