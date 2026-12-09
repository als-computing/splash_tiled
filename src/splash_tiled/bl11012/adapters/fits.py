"""Adapter for ALS CCD FITS files from beamline 11.0.1.2 (RSoXS).

The primary HDU only holds metadata (NAXIS=0, about 120 motor and analog
cards). The detector frame lives in an IMAGE extension named ``Images``, and
small BINTABLE extensions such as ``Izeros`` hold per-frame readbacks. The
same layout is written at 7.3.3. Plain single-image FITS files are handled by
the fallbacks in ``_pick_image_hdu``.

A scan writes one file per frame (``<name>-00000.fits``, ``<name>-00001.fits``,
...). ``FITSSequenceAdapter`` stacks such a series into one array, the way
Tiled's ``TiffSequenceAdapter`` stacks TIFFs, and ``group_fits_sequences`` is
the ``register`` walker that groups the files into one node per scan.
"""

import builtins
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from astropy.io import fits
from tiled.adapters.array import ArrayAdapter
from tiled.adapters.sequence import FileSequenceAdapter
from tiled.adapters.utils import init_adapter_from_catalog
from tiled.catalog.orm import Node
from tiled.structures.array import ArrayStructure
from tiled.structures.core import Spec
from tiled.structures.data_source import Asset, DataSource, Management
from tiled.type_aliases import JSON
from tiled.utils import ensure_uri, path_from_uri

logger = logging.getLogger(__name__)
# The walker reports through Tiled's registration logger, as Tiled's own TIFF
# grouping does, so `tiled register --verbose` shows which scans were grouped
# or skipped. Looked up by name to keep tiled.client out of the server import.
registration_logger = logging.getLogger("tiled.client.register")
LOADING_MESSAGE = "Loading FITS file produced by ALS beamline 11.0.1.2: %s"

#: Mimetype of a stacked series of FITS frames, after Tiled's
#: ``multipart/related;type=image/tiff`` for TIFF sequences.
FITS_SEQUENCE_MIMETYPE = "multipart/related;type=application/fits"

#: A frame of a sequence, matched as Tiled matches TIFF frames
#: (``IMG_SEQUENCE_STEM_PATTERNS``): any trailing number is a frame number
#: (``hq_PS300_89829-00000.fits``, ``scan_00000.fits``).
FITS_SEQUENCE_PATTERN = re.compile(r"^(.*?)(\d+)\.fits$")

#: A trailing number that is an acquisition time, MMDDhhmmss. Snapshots are
#: named this way (``Captured Image 0313174921.fits``) and are separate
#: acquisitions, not frames of one scan, so such files are stacked only when
#: the scan sidecar (``FITS_SIDECAR_SUFFIX``) is present.
FITS_TIMESTAMP_PATTERN = re.compile(
    r"(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])([01]\d|2[0-3])[0-5]\d[0-5]\d"
)

#: The acquisition software writes ``<stem>AI.txt`` next to the frames of every
#: scan (``JB_D20_32272-AI.txt``); snapshots have none.
FITS_SIDECAR_SUFFIX = "AI.txt"

#: Key used if a sequence's key would otherwise be empty, matching Tiled's
#: ``IMG_SEQUENCE_EMPTY_NAME_ROOT`` for TIFF sequences.
FITS_SEQUENCE_EMPTY_NAME_ROOT = "_unnamed"

FITS_SPEC = Spec("als-bl11012-fits", version="1.0")
FITS_SEQUENCE_SPEC = Spec("als-bl11012-fits-sequence", version="1.0")

#: EXTNAME of the image extension these detectors write (matched case-insensitively).
PREFERRED_EXTNAME = "images"

#: Non-image extensions with at most this many rows are copied into metadata.
MAX_TABLE_ROWS = 1024

_COMMENTARY_KEYWORDS = ("COMMENT", "HISTORY")


def _image_ndim(hdu: Any) -> int:
    """Return the number of data axes of an image HDU, or 0 for other HDUs."""
    if not getattr(hdu, "is_image", False):
        return 0
    return len(getattr(hdu, "shape", ()) or ())


def _pick_image_hdu(hdulist: fits.HDUList) -> tuple[int, Any]:
    """Locate the HDU holding the detector frame.

    Order of preference:
      1. An image HDU whose EXTNAME is ``Images`` (case-insensitive) with at
         least 2-D data. It is never passed over for another HDU because of
         its dimensionality.
      2. The first 2-D image extension.
      3. The primary HDU, if it carries at least 2-D data.

    Args:
        hdulist: An open FITS HDU list.

    Returns:
        The index of the chosen HDU and the HDU itself.

    Raises:
        ValueError: If no HDU contains image data.
    """
    for index, hdu in enumerate(hdulist):
        extname = str(hdu.header.get("EXTNAME", "")).strip().lower()
        if extname == PREFERRED_EXTNAME and _image_ndim(hdu) >= 2:
            return index, hdu
    for index, hdu in enumerate(hdulist):
        if index == 0:
            continue
        if _image_ndim(hdu) == 2:
            return index, hdu
    primary = hdulist[0]
    if _image_ndim(primary) >= 2:
        return 0, primary
    extensions = ", ".join(
        f"{i}:{h.header.get('EXTNAME', h.__class__.__name__)}"
        for i, h in enumerate(hdulist)
    )
    raise ValueError(f"No image HDU found in FITS file (extensions: {extensions})")


def _safe_str(value: Any) -> str:
    """Stringify ``value``, replacing lone surrogates that orjson rejects."""
    return str(value).encode("utf-8", "replace").decode("utf-8")


def _card_value(value: Any) -> Any:
    """Convert a FITS card value into a JSON-safe Python value."""
    if isinstance(value, fits.card.Undefined):
        return None
    if isinstance(value, bool):  # must precede int: bool is an int
        return value
    if isinstance(value, str):
        return _safe_str(value)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, complex):
        return [value.real, value.imag]
    return _safe_str(value)


def _header_to_dict(header: fits.Header) -> dict[str, Any]:
    """Flatten an astropy Header into a JSON-safe dict.

    Iterates over ``header.cards`` rather than ``dict(header)`` so that
    HIERARCH cards keep their full long keyword ("EPU Polarization") and so
    that repeated COMMENT/HISTORY cards collect into a list.

    Args:
        header: The FITS header to convert.

    Returns:
        A mapping of keyword to value.
    """
    out: dict[str, Any] = {}
    commentary: dict[str, list[str]] = {}
    for card in header.cards:
        try:
            keyword, value = card.keyword, card.value
        except Exception:  # unparseable card: skip rather than fail the read
            logger.warning(
                "Skipping unparseable FITS card: %r", getattr(card, "image", card)
            )
            continue
        keyword = str(keyword).strip()
        if not keyword:
            continue
        if keyword in _COMMENTARY_KEYWORDS:
            commentary.setdefault(keyword, []).append(_safe_str(value).strip())
            continue
        out[keyword] = _card_value(value)
    out.update(commentary)
    return out


def _header_comments(header: fits.Header) -> dict[str, str]:
    """Collect the comment field of each card, which carries units at BL11.0.1.2.

    For example ``HIERARCH Beamline Energy = 270.0 / [eV] Motor`` gives
    ``{"Beamline Energy": "[eV] Motor"}``. Keywords match ``_header_to_dict``;
    COMMENT/HISTORY cards and cards with an empty comment are left out.

    Args:
        header: The FITS header to read.

    Returns:
        A mapping of keyword to comment.
    """
    out: dict[str, str] = {}
    for card in header.cards:
        try:
            keyword, comment = str(card.keyword).strip(), card.comment
        except Exception:  # unparseable card: already logged by _header_to_dict
            continue
        if keyword and keyword not in _COMMENTARY_KEYWORDS and comment:
            out[keyword] = _safe_str(comment).strip()
    return out


def _table_to_dict(hdu: Any, index: int) -> dict[str, Any]:
    """Summarise a TABLE/BINTABLE extension, including its data if small.

    Args:
        hdu: The table HDU.
        index: Position of the HDU in the file.

    Returns:
        A summary with ``index``, ``extname``, ``rows`` and ``columns``, plus
        ``data`` (column name to values) when the table has at most
        ``MAX_TABLE_ROWS`` rows.
    """
    columns = [str(n) for n in (hdu.columns.names if hdu.columns else [])]
    rows = int(hdu.header.get("NAXIS2", 0))
    summary: dict[str, Any] = {
        "index": index,
        "extname": str(hdu.header.get("EXTNAME", "")).strip() or None,
        "rows": rows,
        "columns": columns,
    }
    if 0 < rows <= MAX_TABLE_ROWS:
        data = hdu.data
        summary["data"] = {name: np.asarray(data[name]).tolist() for name in columns}
    return summary


def _native_array(hdu: Any) -> np.ndarray:
    """Return the HDU's data as a C-contiguous array in native byte order.

    Tiled's JSON serializer rejects non-native byte order, and astropy returns
    big-endian arrays for HDUs it does not rescale.
    """
    array = np.asarray(hdu.data)
    native_dtype = array.dtype.newbyteorder("=")
    if array.dtype != native_dtype:
        array = array.astype(native_dtype)
    return np.ascontiguousarray(array)


def _hdulist_metadata(hdulist: fits.HDUList, image_index: int) -> dict[str, Any]:
    """Build the node metadata for one FITS file.

    Args:
        hdulist: An open FITS HDU list.
        image_index: Index of the HDU holding the detector frame.

    Returns:
        The primary-header cards, the image header nested under ``image_hdu``
        (so its BITPIX/NAXIS/EXTNAME cards do not clobber the primary header's,
        which is where the motors live), and table extensions under
        ``extensions`` when there are any. Card comments, which hold the
        units, are under ``comments`` and ``image_hdu["comments"]``.
    """
    image_header: dict[str, Any] = _header_to_dict(hdulist[image_index].header)
    image_header["index"] = image_index
    image_comments = _header_comments(hdulist[image_index].header)
    if image_comments:
        image_header["comments"] = image_comments
    extensions: dict[str, Any] = {}
    for index, hdu in enumerate(hdulist):
        if index == image_index or getattr(hdu, "is_image", False):
            continue
        if getattr(hdu, "columns", None) is None:
            continue
        name = str(hdu.header.get("EXTNAME", "")).strip() or f"HDU{index}"
        extensions[name] = _table_to_dict(hdu, index)

    metadata: dict[str, Any] = {
        **_header_to_dict(hdulist[0].header),
        "image_hdu": image_header,
    }
    comments = _header_comments(hdulist[0].header)
    if comments:
        metadata["comments"] = comments
    if extensions:
        metadata["extensions"] = extensions
    return metadata


def _open(filepath: str | Path) -> fits.HDUList:
    # memmap=False is required: astropy refuses to memory-map an image HDU
    # that carries BZERO/BSCALE, and these frames set BZERO=32768 to store
    # unsigned counts in a signed int16 HDU.
    return fits.open(Path(filepath), memmap=False)


def read_fits_frame(filepath: str | Path) -> np.ndarray:
    """Read the detector frame of one FITS file.

    Args:
        filepath: Path to the FITS file.

    Returns:
        The frame as a native-byte-order, C-contiguous array.

    Raises:
        OSError: If the file is empty or not a FITS file.
        ValueError: If no HDU holds image data.
    """
    with _open(filepath) as hdulist:
        _, hdu = _pick_image_hdu(hdulist)
        return _native_array(hdu)


def read_fits_metadata(filepath: str | Path) -> dict[str, Any]:
    """Read the metadata of one FITS file without loading its frame.

    Args:
        filepath: Path to the FITS file.

    Returns:
        The metadata ``FITSAdapter`` would give the file.

    Raises:
        OSError: If the file is empty or not a FITS file.
        ValueError: If no HDU holds image data.
    """
    with _open(filepath) as hdulist:
        index, _ = _pick_image_hdu(hdulist)
        return _hdulist_metadata(hdulist, index)


_MISSING = object()


def _split_constant(
    per_frame: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, list[Any]]]:
    """Split per-frame mappings into fields constant across frames and the rest.

    A field is constant only if every frame has it with an equal value of the
    same type, so ``True`` in one frame and ``1`` in another is not constant.

    Args:
        per_frame: One mapping per frame, in stacking order.

    Returns:
        The constant fields with their value, and the other fields with one
        value per frame (``None`` where a frame lacks the field).
    """
    keys: dict[str, None] = {}  # ordered set
    for fields in per_frame:
        keys.update(dict.fromkeys(fields))
    constant: dict[str, Any] = {}
    varying: dict[str, list[Any]] = {}
    for key in keys:
        values = [fields.get(key, _MISSING) for fields in per_frame]
        first = values[0]
        if all(
            v is not _MISSING and type(v) is type(first) and v == first for v in values
        ):
            constant[key] = first
        else:
            varying[key] = [None if v is _MISSING else v for v in values]
    return constant, varying


def _merge_frame_metadata(
    per_frame: Sequence[dict[str, Any]], filenames: Sequence[str]
) -> dict[str, Any]:
    """Combine the metadata of the frames of a sequence.

    Every field that is the same in all frames is stored once; every other
    field is listed per frame under ``frames``, ``None`` where a frame lacks
    it. This applies to the primary-header cards (energy, polarization,
    timestamps... vary), to their ``comments`` and to the layout of each
    table extension (``rows`` can vary). The table data of each frame
    (``Izeros``) is always listed per frame under
    ``frames["extensions"][name]["data"]``. ``image_hdu`` comes from the first
    frame.

    Args:
        per_frame: The metadata of each frame, as ``read_fits_metadata``
            returns it, in stacking order.
        filenames: The file name of each frame, in the same order.

    Returns:
        The metadata of the sequence node.
    """
    nested = ("image_hdu", "extensions", "comments")
    cards, varying_cards = _split_constant(
        [{k: v for k, v in frame.items() if k not in nested} for frame in per_frame]
    )
    metadata: dict[str, Any] = dict(cards)
    frames: dict[str, Any] = {"filenames": list(filenames), **varying_cards}

    comments, varying_comments = _split_constant(
        [frame.get("comments", {}) for frame in per_frame]
    )
    if comments:
        metadata["comments"] = comments
    if varying_comments:
        frames["comments"] = varying_comments

    metadata["image_hdu"] = per_frame[0]["image_hdu"]

    names: dict[str, None] = {}  # every extension any frame has, in order
    for frame in per_frame:
        names.update(dict.fromkeys(frame.get("extensions", {})))
    if names:
        layouts: dict[str, Any] = {}
        frame_tables: dict[str, Any] = {}
        for name in names:
            tables = [frame.get("extensions", {}).get(name, {}) for frame in per_frame]
            layout, varying_layout = _split_constant(
                [{k: v for k, v in table.items() if k != "data"} for table in tables]
            )
            columns: dict[str, None] = {}
            for table in tables:
                columns.update(dict.fromkeys(table.get("columns", [])))
            layouts[name] = layout
            frame_tables[name] = {
                **varying_layout,
                "data": {
                    column: [table.get("data", {}).get(column) for table in tables]
                    for column in columns
                },
            }
        metadata["extensions"] = layouts
        frames["extensions"] = frame_tables
    metadata["frames"] = frames
    return metadata


def _with_spec(specs: list[Spec] | None, spec: Spec) -> list[Spec]:
    out = list(specs or [])
    if spec not in out:
        out.append(spec)
    return out


class FITSAdapter(ArrayAdapter):
    """Serve one BL11.0.1.2 FITS file as a 2-D array.

    The frame is read in full at construction; the headers become the node
    metadata as described in ``_hdulist_metadata``.
    """

    def __init__(
        self,
        data_uri: str,
        structure: ArrayStructure | None = None,
        metadata: JSON | None = None,
        specs: list[Spec] | None = None,
        **kwargs: Any,
    ) -> None:
        """Read the frame and headers of the FITS file at ``data_uri``.

        Args:
            data_uri: ``file://`` URI of the FITS file.
            structure: The array structure; inferred from the frame if omitted.
            metadata: Merged over the metadata read from the headers.
            specs: Specs for the node; ``FITS_SPEC`` is added if missing.
            **kwargs: Passed to ``ArrayAdapter``.

        Raises:
            OSError: If the file is empty or not a FITS file.
            ValueError: If no HDU holds image data.
        """
        filepath = path_from_uri(data_uri)
        logger.debug(LOADING_MESSAGE, filepath)

        with _open(filepath) as hdulist:
            index, image_hdu = _pick_image_hdu(hdulist)
            array = _native_array(image_hdu)
            file_metadata = _hdulist_metadata(hdulist, index)
        metadata = {**file_metadata, **(metadata or {})}
        specs = _with_spec(specs, FITS_SPEC)
        super().__init__(
            array=array,
            structure=structure or ArrayStructure.from_array(array),
            metadata=metadata,
            specs=specs,
            **kwargs,
        )

    @classmethod
    def from_catalog(
        cls,
        data_source: DataSource,
        node: Node,
        /,
        **kwargs: Any,
    ) -> "FITSAdapter":
        """Build the adapter for a registered node, as the catalog requires.

        Args:
            data_source: The node's data source, holding the file's asset.
            node: The catalog node.
            **kwargs: Passed to the constructor.

        Returns:
            The adapter.
        """
        return init_adapter_from_catalog(cls, data_source, node, **kwargs)

    @classmethod
    def from_uris(
        cls,
        data_uri: str,
        **kwargs: Any,
    ) -> "FITSAdapter":
        """Build the adapter from a file URI, as ``tiled register`` does.

        Args:
            data_uri: ``file://`` URI of the FITS file.
            **kwargs: Passed to the constructor.

        Returns:
            The adapter.
        """
        return cls(data_uri, **kwargs)


class FITSSequenceAdapter(FileSequenceAdapter):
    """Stack a series of BL11.0.1.2 FITS frames into one array.

    Each file holds one frame; the files define the left-most dimension, so a
    scan of N frames of H x W pixels reads as an (N, H, W) array. Modelled on
    Tiled's ``TiffSequenceAdapter``: reading, slicing, chunking and lazy
    per-frame asset resolution all come from ``FileSequenceAdapter``.

    Build it with ``from_uris`` to get the FITS headers as metadata (see
    ``_merge_frame_metadata``). The constructor reads no headers, because the
    catalog builds the adapter for every request, sometimes from only the
    frames that request needs, and passes the metadata stored at registration.
    """

    def __init__(
        self,
        data_uris: Iterable[str] | None = None,
        structure: ArrayStructure | None = None,
        *,
        metadata: JSON | None = None,
        specs: list[Spec] | None = None,
        chunks: tuple[tuple[int, ...], ...] | None = None,
    ) -> None:
        """Set up the sequence without reading any headers.

        Args:
            data_uris: ``file://`` URIs of the frames, in stacking order.
            structure: The stacked array structure; inferred from the first
                frame if omitted.
            metadata: The node metadata.
            specs: Specs for the node; ``FITS_SEQUENCE_SPEC`` is added if
                missing.
            chunks: The stored chunking, when the structure reshapes it.
        """
        # data_uris is passed through untouched: from the catalog it may be a
        # partially populated mapping the base class resolves lazily.
        super().__init__(
            data_uris,
            structure,
            metadata=metadata,
            specs=_with_spec(specs, FITS_SEQUENCE_SPEC),
            chunks=chunks,
        )

    @classmethod
    def from_uris(cls, *data_uris: str, **kwargs: Any) -> "FITSSequenceAdapter":
        """Build the adapter from frame URIs, reading every frame's headers.

        Args:
            *data_uris: ``file://`` URIs of the frames, in stacking order.
            **kwargs: Passed to the constructor. A ``metadata`` mapping is
                merged over the metadata read from the headers.

        Returns:
            The adapter.

        Raises:
            ValueError: If no URI is given, or a frame holds no image data.
            OSError: If a frame is empty or not a FITS file.
        """
        filepaths = [path_from_uri(uri) for uri in data_uris]
        if not filepaths:
            raise ValueError("A FITS sequence needs at least one file")
        for filepath in filepaths:
            logger.debug(LOADING_MESSAGE, filepath)
        metadata = _merge_frame_metadata(
            [read_fits_metadata(fp) for fp in filepaths],
            [Path(fp).name for fp in filepaths],
        )
        metadata.update(kwargs.pop("metadata", None) or {})
        return cls(data_uris=list(data_uris), metadata=metadata, **kwargs)

    def _load_from_files(
        self, slice: builtins.slice | int | Iterable[int] = slice(None)
    ) -> np.ndarray:
        if isinstance(slice, int):
            return self._read_one(self.filepaths[slice])[np.newaxis, ...]
        selected = (
            [self.filepaths[i] for i in slice]
            if isinstance(slice, Iterable)
            else self.filepaths[slice]
        )
        if not selected:
            shape = self.structure().shape[1:]
            dtype = self.structure().data_type.to_numpy_dtype()
            return np.empty((0, *shape), dtype=dtype)
        return np.stack(self._map_read(selected))

    def _read_one(self, filepath: str) -> np.ndarray:
        return read_fits_frame(filepath)


def _frame_order(path: Path) -> tuple[int, str]:
    """Sort key for the frames of a sequence: frame number, then file name.

    The file name breaks ties (``scan-1.fits`` and ``scan-01.fits``) so the
    order does not depend on the order the filesystem lists the files in.
    """
    match = FITS_SEQUENCE_PATTERN.match(path.name)
    return (int(match.group(2)) if match else -1), path.name


def _sequence_key(name: str, settings: Any) -> str:
    """Return the node key for a sequence whose shared file-name stem is ``name``.

    Follows Tiled's TIFF-sequence naming (``settings.key_from_filename`` applied
    to the stem) with one difference: trailing whitespace is removed. Tiled's
    web UI builds node links from raw keys, and a browser drops trailing spaces
    at the end of a URL, so a key such as ``"Captured Image "`` opens as
    ``"Captured Image"`` and the node fails to load (404).
    """
    return settings.key_from_filename(name).rstrip() or FITS_SEQUENCE_EMPTY_NAME_ROOT


async def group_fits_sequences(
    node: Any,
    path: Path,
    files: list[Path],
    directories: list[Path],
    settings: Any,
) -> tuple[list[Path], list[Path]]:
    """``register`` walker that groups numbered FITS frames into sequences.

    Files are matched as Tiled's TIFF grouping matches them: files named
    ``<name><digits>.fits`` that share ``<name>`` become one node holding a
    ``FITSSequenceAdapter``. Frames are ordered by their number (so unpadded
    numbers still sort 2 before 10). The one exception is a number that is an
    acquisition time, MMDDhhmmss: such files are grouped only if the scan
    sidecar ``<name>AI.txt`` is in the same directory. Without it, as for
    snapshots (``Captured Image 0313174921.fits``), they are left to the next
    walker, which registers one node per file. Keys follow Tiled's TIFF
    grouping: ``hq_PS300_89829-00000.fits`` gives ``hq_PS300_89829-``, and a
    dot in ``<name>`` truncates the key under the default
    ``key_from_filename``; trailing whitespace is removed (see
    ``_sequence_key``). A lone numbered file is a one-frame sequence. Other
    files and all directories go on to the next walker.

    Pass it to ``tiled register`` with
    ``--walker splash_tiled.bl11012.adapters.fits:group_fits_sequences``.

    Args:
        node: The Tiled client node to register under.
        path: The directory being walked.
        files: The files in ``path`` not yet handled by an earlier walker.
        directories: The subdirectories of ``path``.
        settings: The ``register`` settings.

    Returns:
        The files and directories this walker did not handle.
    """
    unhandled_files: list[Path] = []
    sequences: dict[str, list[Path]] = {}
    names = {file.name for file in files}  # the listing Tiled already made
    for file in files:
        match = FITS_SEQUENCE_PATTERN.match(file.name)
        if match and file.is_file():
            stem, number = match.groups()
            is_snapshot = (
                FITS_TIMESTAMP_PATTERN.fullmatch(number) is not None
                and f"{stem}{FITS_SIDECAR_SUFFIX}" not in names
            )
            if not is_snapshot:
                sequences.setdefault(stem, []).append(file)
                continue
        unhandled_files.append(file)
    for name, sequence in sequences.items():
        await register_fits_sequence(
            node, name, sorted(sequence, key=_frame_order), settings
        )
    return unhandled_files, directories


# Duplicates Tiled's register_image_sequence rather than calling it: that
# function takes the mimetype from its module-level IMG_SEQUENCE_MIMETYPES
# table, which has no FITS entry, and raises for any other extension. Adding
# one would mean mutating Tiled's module state. Reusing it would also lose the
# trailing-whitespace fix in _sequence_key. Keep the node-building part in
# step with Tiled's when upgrading.
async def register_fits_sequence(
    node: Any, name: str, sequence: list[Path], settings: Any
) -> None:
    """Register ``sequence`` as one FITS-sequence node named after ``name``.

    The counterpart of Tiled's ``register_image_sequence``, whose mimetype
    table has no FITS entry. The adapter comes from the settings'
    ``adapters_by_mimetype`` when ``FITS_SEQUENCE_MIMETYPE`` is mapped there,
    and is ``FITSSequenceAdapter`` otherwise.

    Args:
        node: The Tiled client node to register under.
        name: The shared file-name stem of the frames.
        sequence: The frame files, in stacking order.
        settings: The ``register`` settings.
    """
    # Imported here so the server, which imports this module for the
    # adapters, does not need the client-side registration dependencies.
    from tiled.client.register import (
        create_node_or_drop_collision,
        dict_or_none,
    )

    adapter_class = settings.adapters_by_mimetype.get(
        FITS_SEQUENCE_MIMETYPE, FITSSequenceAdapter
    )
    registration_logger.info(
        "    Grouped %d FITS frames into a sequence '%s'", len(sequence), name
    )
    # Mirrors Tiled's register_image_sequence: one bad frame skips the whole
    # scan (with its traceback logged) rather than stopping the registration
    # or registering a stack that cannot be read in full.
    try:
        adapter = adapter_class.from_uris(*[ensure_uri(fp) for fp in sequence])
    except Exception:
        registration_logger.exception(
            "    SKIPPED: Error constructing adapter for '%s'", name
        )
        return
    await create_node_or_drop_collision(
        node,
        key=_sequence_key(name, settings),
        structure_family=adapter.structure_family,
        metadata=dict(adapter.metadata()),
        specs=adapter.specs,
        data_sources=[
            DataSource(
                structure_family=adapter.structure_family,
                mimetype=FITS_SEQUENCE_MIMETYPE,
                structure=dict_or_none(adapter.structure()),
                parameters={},
                management=Management.external,
                assets=[
                    Asset(
                        data_uri=ensure_uri(fp),
                        is_directory=False,
                        size=fp.stat().st_size,
                        parameter="data_uris",
                        num=i,
                    )
                    for i, fp in enumerate(sequence)
                ],
            )
        ],
    )
