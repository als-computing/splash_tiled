"""Write one Bluesky run to Tiled, uploading frames instead of registering files.

The layout is the one ``bluesky_tiled_plugins.TiledWriter`` produces, so its
``BlueskyRun`` client can read the result: a container per run and per stream,
with the events in a table named ``internal``.
"""

import logging
import math
import time
from collections import Counter
from typing import Any, Callable

import numpy as np
import pyarrow
from bluesky_tiled_plugins.utils import truncate_json_overflow
from bluesky_tiled_plugins.writing.tiled_writer import RunNormalizer
from event_model import DocumentRouter
from tiled.client.array import ArrayClient
from tiled.client.base import BaseClient
from tiled.client.container import Container
from tiled.client.dataframe import DataFrameClient
from tiled.client.utils import ClientError
from tiled.structures.array import ArrayStructure, BuiltinDtype
from tiled.structures.core import Spec, StructureFamily
from tiled.structures.data_source import DataSource
from tiled.utils import path_from_uri

from splash_tiled.frame_upload import telemetry
from splash_tiled.frame_upload.frames import wait_for_frame

logger = logging.getLogger(__name__)

TABLE = "internal"
DEFAULT_ACCESS_TAGS_FIELD = "tiled_access_tags"
# Arrays in events up to this size are table cells. Larger ones get a node.
MAX_ARRAY_SIZE_IN_TABLE = 16
COLUMN_TYPES = {
    "number": pyarrow.float64(),
    "integer": pyarrow.int64(),
    "boolean": pyarrow.bool_(),
}


def _create_or_get(
    parent: Container, key: str, create: Callable[[], BaseClient]
) -> tuple[Any, bool]:
    """Return the child and whether it is new. An earlier attempt may have made it."""
    try:
        return create(), True
    except ClientError as error:
        if error.response.status_code != 409:
            raise
        return parent[key], False


def _read_access_tags(start: dict[str, Any], field: str) -> list[str] | None:
    """The run's access tags: one string, or a list of them."""
    value = start.get(field)
    if not value:
        logger.warning(
            "Run %s has no access tags: %r is not in its start document",
            start["uid"],
            field,
        )
        return None
    tags = [value] if isinstance(value, str) else value
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError(f"{field!r} is not a tag or a list of tags: {value!r}")
    return tags


def _needs_own_array(data_key: dict[str, Any]) -> bool:
    shape = data_key.get("shape", ())
    if data_key["dtype"] != "array" or None in shape:
        return False  # Arrays of varying length stay in the table, as lists.
    if math.prod(shape) > MAX_ARRAY_SIZE_IN_TABLE:
        return True
    # Tables cannot hold arrays of strings in a readable form.
    dtype = data_key.get("dtype_numpy")
    return isinstance(dtype, str) and np.dtype(dtype).kind in "USO"


class _Stream:
    """One event stream: its container, the events table and any arrays."""

    def __init__(
        self, node: Container, is_new: bool, access_tags: list[str] | None
    ) -> None:
        self.node = node
        self.data_keys: dict[str, Any] = {}
        self.n_events = 0
        self._access_tags = access_tags
        self._arrays: dict[str, ArrayClient] = {}
        self._table: DataFrameClient | None = None
        self._rows_in_tiled: set[int] = set()
        if not is_new and TABLE in node:
            self._table = node[TABLE]
            self._rows_in_tiled = set(self._table.read(["seq_num"])["seq_num"])

    def has_row(self, seq_num: int) -> bool:
        """Whether an earlier attempt already wrote this event."""
        return seq_num in self._rows_in_tiled

    def write_row(self, row: dict[str, Any]) -> None:
        table = pyarrow.Table.from_pylist([row])
        if self._table is None:
            self._table = self._create_table(table.schema)
        # The server converts to the column types, and refuses if that loses data.
        self._table.append_partition(0, table)

    def _create_table(self, schema: pyarrow.Schema) -> DataFrameClient:
        for i, field in enumerate(schema):
            declared = self.data_keys.get(field.name, {}).get("dtype")
            # The first event alone can mislead: its value may be missing, or be
            # a whole number where later ones are not.
            if pyarrow.types.is_null(field.type):
                column_type = COLUMN_TYPES.get(declared, pyarrow.string())
            elif declared == "number" and pyarrow.types.is_integer(field.type):
                column_type = pyarrow.float64()
            else:
                continue
            schema = schema.set(i, field.with_type(column_type))
        return self.node.create_appendable_table(
            schema=schema,
            key=TABLE,
            metadata=truncate_json_overflow(
                {
                    key: spec
                    for key, spec in self.data_keys.items()
                    if key in schema.names
                }
            ),
            access_tags=self._access_tags,
        )

    def write_value(self, key: str, position: int, value: Any) -> None:
        """Write an array that came inside an event."""
        metadata = truncate_json_overflow(self.data_keys[key])
        array = self._arrays.get(key)
        try:
            block = np.asarray(
                [value], array.dtype if array else metadata["dtype_numpy"]
            )
        except (KeyError, TypeError, ValueError):
            block = np.asarray([value])  # The declared type can be missing or wrong.
        if block.dtype.kind == "O":
            block = np.asarray([value])
        # Named by size, so that xarray aligns arrays of equal length.
        dims = ("time", *(f"dim_{size}" for size in block.shape[1:]))
        metadata["dtype_numpy"] = block.dtype.str
        self.write_block(key, position, block, metadata, dims)

    def write_block(
        self,
        key: str,
        position: int,
        block: np.ndarray,
        metadata: dict[str, Any],
        dims: tuple[str, ...] | None = None,
    ) -> None:
        """Write to an array along its first axis, creating it if necessary."""
        if key not in self._arrays:
            self._arrays[key] = self._open_array(key, block, metadata, dims)
        # Writing at an explicit position makes it safe to send a block twice.
        self._arrays[key].patch(block, offset=(position,), extend=True)

    def _open_array(
        self,
        key: str,
        block: np.ndarray,
        metadata: dict[str, Any],
        dims: tuple[str, ...] | None,
    ) -> ArrayClient:
        structure = ArrayStructure(
            shape=block.shape,
            # One chunk per event. The first chunk fixes the size of all others.
            chunks=tuple((size,) for size in block.shape),
            data_type=BuiltinDtype.from_numpy_dtype(block.dtype),
            dims=dims,
        )
        source = DataSource(structure=structure, structure_family=StructureFamily.array)
        array, _ = _create_or_get(
            self.node,
            key,
            lambda: self.node.new(
                StructureFamily.array,
                [source],
                key=key,
                metadata=metadata,
                access_tags=self._access_tags,
            ),
        )
        return array

    def update_configuration(self, doc: dict[str, Any]) -> None:
        """Record a descriptor that changes the configuration during the run."""
        metadata = self.node.metadata
        updates = list(metadata.get("_config_updates", []))
        if doc["uid"] in {metadata["uid"], *(update["uid"] for update in updates)}:
            return
        update = {"uid": doc["uid"], "time": doc["time"]}
        if doc.get("configuration"):
            update["configuration"] = doc["configuration"]
        self.node.update_metadata(
            metadata={"_config_updates": truncate_json_overflow([*updates, update])},
            drop_revision=True,
        )

    def close(self) -> None:
        """Tell subscribers that no more data will come."""
        for child in self.node.values():
            child.close_stream()
        self.node.close_stream()


class FrameRunWriter(DocumentRouter):
    """Writes the normalized documents of one run.

    It can resume a partly written run: feed it the documents that were already
    processed with ``replaying`` set, then continue as normal.
    """

    def __init__(
        self, client: Container, frame_timeout: float, access_tags_field: str
    ) -> None:
        super().__init__()
        self.replaying = False
        self._client = client
        self._frame_timeout = frame_timeout
        self._access_tags_field = access_tags_field
        self._run: Any = None
        self._access_tags: list[str] | None = None
        self._streams: dict[str, _Stream] = {}  # By name.
        self._stream_names: dict[str, str] = {}  # By descriptor uid.
        self._resources: dict[str, dict[str, Any]] = {}
        self._frame_counts: Counter[tuple[str, str]] = Counter()
        self._first_index: dict[str, int] = {}

    def start(self, doc: dict[str, Any]) -> None:
        self._access_tags = _read_access_tags(doc, self._access_tags_field)
        # An instruction to the writer, not metadata. Other fields are kept.
        doc.pop(DEFAULT_ACCESS_TAGS_FIELD, None)
        specs = [
            Spec(spec) if isinstance(spec, str) else Spec(**spec)
            for spec in doc.pop("tiled_specs", None) or []
        ]
        self._run, _ = _create_or_get(
            self._client,
            doc["uid"],
            lambda: self._client.create_container(
                key=doc["uid"],
                metadata={"start": truncate_json_overflow(doc)},
                specs=[*specs, Spec("BlueskyRun", version="3.0")],
                access_tags=self._access_tags,
            ),
        )

    def descriptor(self, doc: dict[str, Any]) -> None:
        name = doc["name"]
        if name not in self._streams:
            metadata = {
                key: value
                for key, value in doc.items()
                if key not in ("name", "object_keys", "run_start")
            }
            node, is_new = _create_or_get(
                self._run,
                name,
                lambda: self._run.create_container(
                    key=name,
                    metadata=truncate_json_overflow(metadata),
                    specs=[
                        Spec("BlueskyEventStream", version="3.0"),
                        Spec("composite"),
                    ],
                    access_tags=self._access_tags,
                ),
            )
            # `base` is the plain container behind Bluesky's stream client.
            self._streams[name] = _Stream(node.base, is_new, self._access_tags)
        stream = self._streams[name]
        stream.data_keys.update(doc["data_keys"])
        stream.update_configuration(doc)
        self._stream_names[doc["uid"]] = name

    def event(self, doc: dict[str, Any]) -> None:
        stream = self._streams[self._stream_names[doc["descriptor"]]]
        position = stream.n_events
        stream.n_events += 1
        # The row is written last, so if it is there then so are the arrays.
        if self.replaying or stream.has_row(doc["seq_num"]):
            return
        row = {"seq_num": doc["seq_num"], "time": doc["time"]}
        for key, value in doc["data"].items():
            if _needs_own_array(stream.data_keys[key]):
                stream.write_value(key, position, value)
            else:
                row[key] = value
        row.update({f"ts_{key}": time for key, time in doc["timestamps"].items()})
        stream.write_row(row)

    def stream_resource(self, doc: dict[str, Any]) -> None:
        self._resources[doc["uid"]] = doc

    def stream_datum(self, doc: dict[str, Any]) -> None:
        resource = self._resources[doc["stream_resource"]]
        name = self._stream_names[doc["descriptor"]]
        key = resource["data_key"]

        start, stop = doc["indices"]["start"], doc["indices"]["stop"]
        if stop - start != 1:
            raise ValueError(
                f"Expected one frame per event, got {stop - start} for {name}/{key}"
            )
        # Frames go into the array in event order. Their position in the file is
        # the document's index, unless the run has moved on to another file: some
        # detectors then restart the index at 0 and others keep counting.
        position = self._frame_counts[name, key]
        offset = self._first_index.setdefault(resource["uid"], start if position else 0)
        self._frame_counts[name, key] += 1
        if self.replaying:
            return

        dataset = resource["parameters"]["dataset"]
        attributes = {"bluesky.stream": name, "bluesky.data_key": key}
        started = time.monotonic()
        with telemetry.tracer.start_as_current_span(
            "wait for frame", attributes={**attributes, "frame.index": position}
        ):
            frame = wait_for_frame(
                path_from_uri(resource["uri"]),
                dataset,
                start - offset,
                self._frame_timeout,
            )
        readable = time.monotonic()
        metadata = {"source_uri": resource["uri"], "source_dataset": dataset}
        with telemetry.tracer.start_as_current_span(
            "upload frame",
            attributes={
                **attributes,
                "frame.index": position,
                "frame.bytes": frame.nbytes,
            },
        ):
            self._streams[name].write_block(key, position, frame, metadata)
        telemetry.frame_wait_time.record(readable - started, attributes)
        telemetry.frame_upload_time.record(time.monotonic() - readable, attributes)
        telemetry.frame_bytes.add(frame.nbytes, attributes)
        logger.info("Uploaded frame %d of %s/%s", position, name, key)

    def stop(self, doc: dict[str, Any]) -> None:
        # What the normalizer changed in the documents.
        notes = doc.pop("_run_normalizer_notes", None)
        self._run.update_metadata(
            metadata={"stop": doc, **({"notes": notes} if notes else {})},
            drop_revision=True,
        )
        for stream in self._streams.values():
            stream.close()
        self._run.close_stream()


class RunSession:
    """The document pipeline for one run: normalize, then write."""

    def __init__(
        self,
        client: Container,
        frame_timeout: float,
        access_tags_field: str = DEFAULT_ACCESS_TAGS_FIELD,
    ) -> None:
        self._writer = FrameRunWriter(client, frame_timeout, access_tags_field)
        self._normalizer = RunNormalizer()
        self._normalizer.subscribe(self._writer)

    def process(self, name: str, doc: dict[str, Any], replaying: bool = False) -> None:
        self._writer.replaying = replaying
        self._normalizer(name, doc)
