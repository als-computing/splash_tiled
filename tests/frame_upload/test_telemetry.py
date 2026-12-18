"""Traces and metrics, collected in memory instead of sent over OTLP."""

import sqlite3
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import httpx2
import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    InMemoryMetricReader,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode

from splash_tiled.frame_upload import QueueCallback, telemetry
from splash_tiled.frame_upload.queue import DocumentQueue
from splash_tiled.frame_upload.uploader import Uploader
from tests.frame_upload.test_frame_upload import (  # noqa: F401
    FRAMES,
    callback,
    client,
    documents,
    drain,
    queue,
    write_file,
)

DELTA = AggregationTemporality.DELTA


@pytest.fixture(scope="session")
def collected() -> tuple[InMemorySpanExporter, InMemoryMetricReader]:
    """Install SDK providers once: OpenTelemetry allows only one per process."""
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    trace.set_tracer_provider(tracer_provider)
    # Delta, so that each test sees only what it recorded itself.
    reader = InMemoryMetricReader(
        preferred_temporality={Counter: DELTA, Histogram: DELTA}
    )
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    return spans, reader


@pytest.fixture
def spans(collected: tuple[InMemorySpanExporter, InMemoryMetricReader]) -> Iterator:
    exporter, reader = collected
    exporter.clear()
    reader.get_metrics_data()  # Discard what earlier tests recorded.
    yield exporter


@pytest.fixture
def reader(
    collected: tuple[InMemorySpanExporter, InMemoryMetricReader], spans: Any
) -> InMemoryMetricReader:
    return collected[1]


def points(reader: InMemoryMetricReader) -> dict[str, list[Any]]:
    """Data points of every metric recorded since the last call, by name."""
    found: dict[str, list[Any]] = {}
    data = reader.get_metrics_data()
    for resource in data.resource_metrics if data else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                found.setdefault(metric.name, []).extend(metric.data.data_points)
    return found


def total(found: dict[str, list[Any]], name: str, **attributes: str) -> float:
    return sum(
        point.value
        for point in found.get(name, [])
        if attributes.items() <= dict(point.attributes).items()
    )


def test_scan_is_traced_and_measured(
    tmp_path, client, queue, callback, reader  # noqa: F811
):
    path = write_file(tmp_path / "scan.h5", FRAMES)
    docs = list(documents([path]))
    for doc in docs:
        callback(*doc)
    drain(Uploader(queue, client))

    found = points(reader)
    assert total(found, "frame_uploader.documents.received") == len(docs)
    assert total(found, "frame_uploader.documents.processed", outcome="ok") == len(docs)
    assert total(found, "frame_uploader.frame.bytes") == FRAMES.nbytes
    uploads = found["frame_uploader.frame.upload_time"]
    assert sum(point.count for point in uploads) == len(FRAMES)
    assert dict(uploads[0].attributes) == {
        "bluesky.stream": "primary",
        "bluesky.data_key": "image",
    }
    assert sum(p.count for p in found["frame_uploader.document.queue_time"]) == len(
        docs
    )


def test_frame_spans_are_children_of_their_document(
    tmp_path, client, queue, callback, spans  # noqa: F811
):
    path = write_file(tmp_path / "scan.h5", FRAMES)
    docs = list(documents([path]))
    for doc in docs:
        callback(*doc)
    drain(Uploader(queue, client))

    finished = spans.get_finished_spans()
    by_id = {span.context.span_id: span for span in finished}
    uploads = [span for span in finished if span.name == "upload frame"]
    assert [span.attributes["frame.index"] for span in uploads] == [0, 1, 2, 3, 4]
    assert len([span for span in finished if span.name == "wait for frame"]) == 5
    parent = by_id[uploads[0].parent.span_id]
    # The normalizer turns each classic event into a stream_datum, then the event.
    assert parent.name == "process event"
    assert parent.attributes["bluesky.run.uid"] == docs[0][1]["uid"]
    assert {span.name for span in finished} >= {"process start", "process stop"}


def test_run_set_aside_is_an_error(
    tmp_path, client, queue, callback, spans, reader  # noqa: F811
):
    docs = list(documents([tmp_path / "scan.h5"]))
    docs[0][1]["esaf"] = {"id": 5}
    for doc in docs:
        callback(*doc)
    drain(Uploader(queue, client, access_tags_field="esaf"))

    [start] = spans.get_finished_spans()
    assert start.name == "process start"
    assert start.status.status_code == StatusCode.ERROR
    assert start.events[0].name == "exception"
    found = points(reader)
    assert total(found, "frame_uploader.documents.processed", outcome="failed") == 1


def test_missing_events_and_missed_starts_are_counted(tmp_path, reader):
    docs = list(documents([tmp_path / "scan.h5"]))
    events = [i for i, (name, _) in enumerate(docs) if name == "event"]
    receive = QueueCallback(tmp_path / "queue.db")
    receive("descriptor", docs[1][1])  # Its start was missed.
    for i, doc in enumerate(docs):
        if i != events[2]:
            receive(*doc)

    found = points(reader)
    assert total(found, "frame_uploader.events.missing") == 1
    assert total(found, "frame_uploader.documents.ignored", reason="start_missed") == 1


def test_queue_gauges(tmp_path, reader):
    docs = list(documents([tmp_path / "scan.h5"]))
    receive = QueueCallback(tmp_path / "queue.db")
    for doc in docs[:3]:
        receive(*doc)
    telemetry.observe_queue(DocumentQueue(tmp_path / "queue.db"))

    found = points(reader)
    assert total(found, "frame_uploader.queue.pending") == 3
    assert 0 <= total(found, "frame_uploader.queue.lag") < 60
    assert total(found, "frame_uploader.runs.failed") == 0


def test_queue_made_by_an_older_version_is_upgraded(tmp_path):
    path = tmp_path / "queue.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE document (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "run TEXT NOT NULL, name TEXT NOT NULL, doc TEXT NOT NULL, "
            "done INTEGER NOT NULL DEFAULT 0)"
        )
        db.execute("INSERT INTO document (run, name, doc) VALUES ('r', 'start', '{}')")
    db.close()

    upgraded = DocumentQueue(path)
    upgraded.put("r", "descriptor", {"uid": "d"})
    old = upgraded.next_pending()
    assert old is not None and old.queued_at is None
    upgraded.mark_done(old)
    new = upgraded.next_pending()
    assert new is not None and new.queued_at is not None
    count, oldest = upgraded.backlog()
    assert count == 1 and oldest == new.queued_at


@pytest.mark.parametrize(
    "environment,expected",
    [
        ({}, False),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}, True),
        ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c:4318/v1/traces"}, True),
        (
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318",
                "OTEL_SDK_DISABLED": "true",
            },
            False,
        ),
    ],
)
def test_telemetry_is_off_without_an_endpoint(monkeypatch, environment, expected):
    for variable in (
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_SDK_DISABLED",
    ):
        monkeypatch.delenv(variable, raising=False)
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)
    assert telemetry.enabled() is expected
    if not expected:
        assert telemetry.configure() is None


def test_requests_to_tiled_carry_the_trace(spans):
    """So that a Tiled server that traces too joins the uploader's trace."""
    from opentelemetry.instrumentation.httpx import HTTPX2ClientInstrumentor

    received: dict[str, str | None] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received["traceparent"] = self.headers.get("traceparent")
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    telemetry._trace_http_requests()
    try:
        with telemetry.tracer.start_as_current_span("upload frame") as span:
            httpx2.get(f"http://127.0.0.1:{server.server_port}/")
    finally:
        HTTPX2ClientInstrumentor().uninstrument()
        server.shutdown()

    _, trace_id, _, _ = (received["traceparent"] or "").split("-")
    assert trace_id == trace.format_trace_id(span.get_span_context().trace_id)
