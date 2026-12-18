"""Traces and metrics for frame-uploader, sent with OpenTelemetry over OTLP.

Off unless an OTLP endpoint is set with the standard environment variables,
such as ``OTEL_EXPORTER_OTLP_ENDPOINT=http://collector:4318``. The protocol is
HTTP. The other standard variables apply as usual: ``OTEL_SERVICE_NAME``,
``OTEL_RESOURCE_ATTRIBUTES``, ``OTEL_TRACES_SAMPLER``, ``OTEL_SDK_DISABLED``...

The instruments below can be used before or without ``configure``: until then
they do nothing. Only ``configure`` needs the SDK, so a RunEngine that imports
``QueueCallback`` loads just the OpenTelemetry API.
"""

import logging
import os
import time
from collections.abc import Callable, Iterable
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING

from opentelemetry import metrics, trace
from opentelemetry.metrics import CallbackOptions, Observation

from splash_tiled.frame_upload.queue import DocumentQueue

if TYPE_CHECKING:
    from opentelemetry.sdk.resources import Resource

logger = logging.getLogger(__name__)

SERVICE_NAME = "frame-uploader"
# For durations in seconds. The default buckets are meant for milliseconds.
SECONDS_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)

tracer = trace.get_tracer("splash_tiled.frame_upload")
meter = metrics.get_meter("splash_tiled.frame_upload")

documents_received = meter.create_counter(
    "frame_uploader.documents.received",
    unit="{document}",
    description="Documents put in the queue.",
)
documents_ignored = meter.create_counter(
    "frame_uploader.documents.ignored",
    unit="{document}",
    description="Messages and documents that were not put in the queue.",
)
events_missing = meter.create_counter(
    "frame_uploader.events.missing",
    unit="{event}",
    description="Events counted by a stop document that never arrived.",
)
documents_processed = meter.create_counter(
    "frame_uploader.documents.processed",
    unit="{document}",
    description="Attempts to write a queued document to Tiled, by outcome.",
)
queue_time = meter.create_histogram(
    "frame_uploader.document.queue_time",
    unit="s",
    description="Time from a document being queued to being written to Tiled.",
    explicit_bucket_boundaries_advisory=SECONDS_BUCKETS,
)
frame_wait_time = meter.create_histogram(
    "frame_uploader.frame.wait_time",
    unit="s",
    description="Time spent waiting for a frame to be readable in its file.",
    explicit_bucket_boundaries_advisory=SECONDS_BUCKETS,
)
frame_upload_time = meter.create_histogram(
    "frame_uploader.frame.upload_time",
    unit="s",
    description="Time to send one frame to Tiled.",
    explicit_bucket_boundaries_advisory=SECONDS_BUCKETS,
)
frame_bytes = meter.create_counter(
    "frame_uploader.frame.bytes",
    unit="By",
    description="Bytes of frame data sent to Tiled.",
)


def enabled() -> bool:
    """Whether an OTLP endpoint is configured and the SDK is not disabled."""
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return False
    return any(
        os.environ.get(variable)
        for variable in (
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        )
    )


def _signal_on(signal: str) -> bool:
    """Whether to export a signal: traces or metrics."""
    name = signal.upper()
    if os.environ.get(f"OTEL_{name}_EXPORTER", "").strip().lower() == "none":
        return False
    return bool(
        os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        or os.environ.get(f"OTEL_EXPORTER_OTLP_{name}_ENDPOINT")
    )


def _resource() -> "Resource":
    from opentelemetry.sdk.resources import Resource

    attributes: dict[str, str] = {}
    if not os.environ.get("OTEL_SERVICE_NAME"):
        attributes["service.name"] = SERVICE_NAME
    try:
        attributes["service.version"] = version("splash_tiled")
    except PackageNotFoundError:
        pass
    # Attributes given here win over OTEL_RESOURCE_ATTRIBUTES.
    return Resource.create(attributes)


def configure() -> Callable[[], None] | None:
    """Start exporting traces and metrics, if an OTLP endpoint is configured.

    Call once per process, before any work is done.

    Returns:
        A function that flushes and stops the exporters, to call on exit, or
        None if telemetry is off.
    """
    if not enabled():
        return None
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter,
    )
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = _resource()
    providers: list[TracerProvider | MeterProvider] = []
    if _signal_on("traces"):
        tracer_provider = TracerProvider(resource=resource)
        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(tracer_provider)
        providers.append(tracer_provider)
        _trace_http_requests()
    if _signal_on("metrics"):
        reader = PeriodicExportingMetricReader(OTLPMetricExporter())
        meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
        metrics.set_meter_provider(meter_provider)
        providers.append(meter_provider)
    logger.info(
        "OpenTelemetry: exporting traces %s, metrics %s",
        "on" if _signal_on("traces") else "off",
        "on" if _signal_on("metrics") else "off",
    )

    def shutdown() -> None:
        for provider in providers:
            provider.shutdown()

    return shutdown


def _trace_http_requests() -> None:
    """Trace requests to Tiled and the identity provider, and pass the trace on.

    The Tiled client sends a ``traceparent`` header, so a Tiled server that
    exports traces too records its handling of each request in the same trace,
    under the uploader's span. Must run before the Tiled client is created.
    """
    try:
        from opentelemetry.instrumentation.httpx import HTTPX2ClientInstrumentor
    except ImportError:
        logger.warning(
            "opentelemetry-instrumentation-httpx is not installed: requests to "
            "Tiled are not traced"
        )
        return
    HTTPX2ClientInstrumentor().instrument()


def observe_queue(queue: DocumentQueue) -> None:
    """Report the queue's backlog as gauges.

    The gauges are read on the exporter's thread, so ``queue`` must be a
    connection used for nothing else.
    """

    def pending(options: CallbackOptions) -> Iterable[Observation]:
        count, _ = queue.backlog()
        yield Observation(count)

    def lag(options: CallbackOptions) -> Iterable[Observation]:
        _, oldest = queue.backlog()
        yield Observation(time.time() - oldest if oldest is not None else 0.0)

    def failed(options: CallbackOptions) -> Iterable[Observation]:
        yield Observation(len(queue.failed()))

    meter.create_observable_gauge(
        "frame_uploader.queue.pending",
        callbacks=[pending],
        unit="{document}",
        description="Documents waiting to be written to Tiled, not counting "
        "those of runs set aside.",
    )
    meter.create_observable_gauge(
        "frame_uploader.queue.lag",
        callbacks=[lag],
        unit="s",
        description="How long the oldest waiting document has been in the queue.",
    )
    meter.create_observable_gauge(
        "frame_uploader.runs.failed",
        callbacks=[failed],
        unit="{run}",
        description="Runs set aside after an error, until retried.",
    )
