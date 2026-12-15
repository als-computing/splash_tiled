import asyncio
import logging

import numpy as np
import pytest
import pytest_asyncio
from tiled.client import Context, from_context
from tiled.client.register import Settings, register
from tiled.ndslice import NDBlock
from tiled.server.app import build_app_from_config
from tiled.utils import ensure_uri, safe_json_dump

from splash_tiled.bl11012.adapters.fits import (
    FITS_SEQUENCE_MIMETYPE,
    FITS_SEQUENCE_PATTERN,
    FITS_TIMESTAMP_PATTERN,
    FITSSequenceAdapter,
    _sequence_key,
)
from tests.bl11012.samples import SAMPLE_FITS_DATA, make_fits, make_fits_sequence

FITS_ADAPTER = "splash_tiled.bl11012.adapters.fits:FITSAdapter"
FITS_SEQUENCE_ADAPTER = "splash_tiled.bl11012.adapters.fits:FITSSequenceAdapter"
FITS_WALKER = "splash_tiled.bl11012.adapters.fits:group_fits_sequences"
FITS_MIMETYPE = "application/fits"
ADAPTERS_BY_MIMETYPE = {
    FITS_MIMETYPE: FITS_ADAPTER,
    FITS_SEQUENCE_MIMETYPE: FITS_SEQUENCE_ADAPTER,
}

EXPECTED_STACK = np.stack([SAMPLE_FITS_DATA + i for i in range(3)]).astype(np.uint16)


def _read(paths):
    return FITSSequenceAdapter.from_uris(*[ensure_uri(p) for p in paths])


# --- Direct adapter behaviour -------------------------------------------------


def test_sequence_stacks_frames_along_first_axis(tmp_path):
    adapter = _read(make_fits_sequence(tmp_path))
    structure = adapter.structure()
    assert adapter.structure_family == "array"
    assert structure.shape == (3, 3, 3)
    assert structure.chunks == ((1, 1, 1), (3,), (3,))


def test_sequence_preserves_values_and_native_byte_order(tmp_path):
    arr = _read(make_fits_sequence(tmp_path)).read()
    assert arr.dtype == np.uint16
    assert arr.dtype.byteorder in ("=", "|")
    np.testing.assert_array_equal(arr, EXPECTED_STACK)


@pytest.mark.parametrize(
    "selection",
    [1, slice(1, 3), (2, slice(None), 0), (slice(0, 2), 1)],
    ids=["frame", "frame-range", "frame-column", "range-row"],
)
def test_sequence_read_slices_match_numpy(tmp_path, selection):
    adapter = _read(make_fits_sequence(tmp_path))
    np.testing.assert_array_equal(adapter.read(selection), EXPECTED_STACK[selection])


def test_sequence_loads_listed_frames_for_lazy_reads(tmp_path):
    """Tiled's lazy per-frame path hands the loader a list of frame indices."""
    adapter = _read(make_fits_sequence(tmp_path))
    np.testing.assert_array_equal(
        adapter._load_from_files([0, 2]), EXPECTED_STACK[[0, 2]]
    )


def test_sequence_read_block_returns_one_frame(tmp_path):
    adapter = _read(make_fits_sequence(tmp_path))
    np.testing.assert_array_equal(
        adapter.read_block(NDBlock((2, 0, 0))), EXPECTED_STACK[2:3]
    )


def test_sequence_constant_cards_stay_top_level(tmp_path):
    metadata = _read(make_fits_sequence(tmp_path)).metadata()

    safe_json_dump(metadata)  # must not raise

    assert metadata["EPU Polarization"] == 100.0
    assert metadata["FLAG"] is True
    assert metadata["image_hdu"]["EXTNAME"] == "Images"
    assert "Beamline Energy" not in metadata


def test_sequence_varying_cards_are_listed_per_frame(tmp_path):
    frames = _read(make_fits_sequence(tmp_path)).metadata()["frames"]
    assert frames["Beamline Energy"] == [270.0, 280.0, 290.0]
    assert frames["filenames"] == [
        "scan-00000.fits",
        "scan-00001.fits",
        "scan-00002.fits",
    ]


def test_sequence_card_missing_from_a_frame_is_none(tmp_path):
    paths = make_fits_sequence(tmp_path, energies=(270.0, 280.0))
    paths.append(make_fits(tmp_path, filename="scan-00002.fits", include_decoy=False))
    frames = _read(paths).metadata()["frames"]
    assert frames["Beamline Energy"] == [270.0, 280.0, None]


def test_sequence_izeros_are_listed_per_frame(tmp_path):
    metadata = _read(make_fits_sequence(tmp_path)).metadata()
    layout = metadata["extensions"]["Izeros"]
    assert layout["rows"] == 2
    assert "data" not in layout
    izeros = metadata["frames"]["extensions"]["Izeros"]["data"]["0"]
    np.testing.assert_allclose(izeros, [[0, 0.5], [1, 1.5], [2, 2.5]])


def test_sequence_caller_metadata_overrides_file_cards(tmp_path):
    uris = [ensure_uri(p) for p in make_fits_sequence(tmp_path)]
    metadata = FITSSequenceAdapter.from_uris(
        *uris, metadata={"FLAG": False, "extra": 1}
    ).metadata()
    assert metadata["FLAG"] is False
    assert metadata["extra"] == 1


def test_sequence_carries_spec_once(tmp_path):
    adapter = _read(make_fits_sequence(tmp_path))
    names = [spec.name for spec in adapter.specs]
    assert names.count("als-bl11012-fits-sequence") == 1
    rebuilt = FITSSequenceAdapter(
        [ensure_uri(p) for p in make_fits_sequence(tmp_path)], specs=adapter.specs
    )
    assert [s.name for s in rebuilt.specs].count("als-bl11012-fits-sequence") == 1


def test_sequence_from_uris_requires_files():
    with pytest.raises(ValueError, match="at least one file"):
        FITSSequenceAdapter.from_uris()


# --- Registration through a Tiled server --------------------------------------


def _tiled_config(tmp_path):
    return {
        "trees": [
            {
                "tree": "catalog",
                "path": "/",
                "args": {
                    "uri": str(tmp_path / "catalog.db"),
                    "readable_storage": [str(tmp_path)],
                    "init_if_not_exists": True,
                    "adapters_by_mimetype": ADAPTERS_BY_MIMETYPE,
                },
            }
        ],
        "file_extensions": {"fits": FITS_MIMETYPE},
    }


@pytest_asyncio.fixture
async def sequence_client(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    make_fits_sequence(data, name="hq_PS300_89829-")
    # Unpadded numbers must still stack in numeric order (2 before 10).
    make_fits_sequence(
        data, name="unpadded-", energies=[float(e) for e in range(11)], width=1
    )
    # Snapshots named by acquisition time (MMDDhhmmss), as in the 2016 data,
    # with no scan sidecar: one node per file.
    for stamp in ("0313174844", "0313174851"):
        make_fits(data, filename=f"Captured Image {stamp}.fits", include_decoy=False)
    # Any trailing number is a frame number, as in Tiled's TIFF grouping.
    make_fits_sequence(data, name="scan_", energies=(270.0, 280.0))
    make_fits(data, filename="single.fits")  # no frame number: stays a single node
    with Context.from_app(build_app_from_config(_tiled_config(tmp_path))) as context:
        client = from_context(context)
        await register(
            client,
            data,
            walkers=[FITS_WALKER],
            adapters_by_mimetype=ADAPTERS_BY_MIMETYPE,
            mimetypes_by_file_ext={".fits": FITS_MIMETYPE},
        )
        yield client


@pytest.mark.asyncio
async def test_walker_groups_numbered_frames_into_sequences(sequence_client):
    assert set(sequence_client) == {
        "hq_PS300_89829-",
        "unpadded-",
        "Captured Image 0313174844",
        "Captured Image 0313174851",
        "scan_",
        "single",
    }
    assert sequence_client["hq_PS300_89829-"].shape == (3, 3, 3)
    assert sequence_client["scan_"].shape == (2, 3, 3)
    assert sequence_client["single"].shape == (3, 3)


@pytest.mark.asyncio
async def test_walker_orders_unpadded_frames_numerically(sequence_client):
    frames = sequence_client["unpadded-"].metadata["frames"]
    assert frames["Beamline Energy"] == [float(e) for e in range(11)]
    assert frames["filenames"][:3] == [
        "unpadded-0.fits",
        "unpadded-1.fits",
        "unpadded-2.fits",
    ]


@pytest.mark.asyncio
async def test_server_reads_whole_sequence_and_slices(sequence_client):
    node = sequence_client["hq_PS300_89829-"]
    np.testing.assert_array_equal(node.read(), EXPECTED_STACK)
    np.testing.assert_array_equal(node[1], EXPECTED_STACK[1])
    np.testing.assert_array_equal(node[1:, 0, :], EXPECTED_STACK[1:, 0, :])


@pytest.mark.asyncio
async def test_server_node_records_mimetype_metadata_and_spec(sequence_client):
    node = sequence_client["hq_PS300_89829-"]
    assert node.data_sources()[0].mimetype == FITS_SEQUENCE_MIMETYPE
    assert len(node.data_sources()[0].assets) == 3
    assert node.metadata["frames"]["Beamline Energy"] == [270.0, 280.0, 290.0]
    assert any(spec.name == "als-bl11012-fits-sequence" for spec in node.specs)


@pytest.mark.asyncio
async def test_timestamped_snapshots_are_not_stacked(sequence_client):
    """'Captured Image <MMDDhhmmss>.fits' files are separate acquisitions."""
    node = sequence_client["Captured Image 0313174844"]
    assert node.shape == (3, 3)
    assert node.data_sources()[0].mimetype == FITS_MIMETYPE
    assert any(spec.name == "als-bl11012-fits" for spec in node.specs)


# Sequence-name stems, with the key Tiled's TIFF walker
# gives the same stem (key_from_filename applied to it). Only the trailing
# whitespace case may differ.
TIFF_NAMING_CASES = [
    ("hq_PS300_89829-", "hq_PS300_89829-"),
    ("unpadded_", "unpadded_"),
    ("PS_284.2eV_100-", "PS_284"),  # Tiled's default key_from_filename
    ("_unnamed", "_unnamed"),
    ("Captured Image ", "Captured Image"),  # the one deliberate difference
    ("Image\t", "Image"),
]


@pytest.mark.parametrize("stem,expected", TIFF_NAMING_CASES)
def test_sequence_key_follows_tiff_naming_except_trailing_whitespace(stem, expected):
    settings = Settings.init()
    assert settings.key_from_filename(stem).rstrip() == expected  # TIFF key, rstripped
    assert _sequence_key(stem, settings) == expected


def test_sequence_key_honours_custom_key_from_filename():
    settings = Settings.init(key_from_filename="tiled.client.register:identity")
    assert _sequence_key("PS_284.2eV_100-", settings) == "PS_284.2eV_100-"
    assert _sequence_key("   ", settings) == "_unnamed"


# --- Metadata merge: constant once, everything else per frame ------------------


def _write_frames(tmp_path, *, cards=None, izeros=None):
    """Write one frame per entry; an ``izeros`` entry of None leaves out the table."""
    count = len(cards if cards is not None else izeros)
    cards = cards or [{}] * count
    izeros = izeros or [(1.0,)] * count
    return [
        make_fits(
            tmp_path,
            filename=f"scan-{i:05d}.fits",
            include_decoy=False,
            include_izeros=izeros[i] is not None,
            izeros_values=izeros[i] or (),
            primary_cards=cards[i],
        )
        for i in range(count)
    ]


def test_sequence_table_rows_that_vary_are_listed_per_frame(tmp_path):
    """Real scans have 72-80 Izeros rows per frame; one 'rows' value is wrong."""
    metadata = _read(_write_frames(tmp_path, izeros=[(1.0, 2.0), (3.0,)])).metadata()
    assert "rows" not in metadata["extensions"]["Izeros"]
    assert metadata["extensions"]["Izeros"]["columns"] == ["0"]
    per_frame = metadata["frames"]["extensions"]["Izeros"]
    assert per_frame["rows"] == [2, 1]
    np.testing.assert_allclose(per_frame["data"]["0"][1], [3.0])


def test_sequence_table_missing_from_first_frame_is_kept(tmp_path):
    metadata = _read(_write_frames(tmp_path, izeros=[None, (5.0,)])).metadata()
    per_frame = metadata["frames"]["extensions"]["Izeros"]
    assert per_frame["data"]["0"] == [None, [5.0]]
    assert per_frame["rows"] == [None, 1]


def test_sequence_value_of_another_type_is_not_constant(tmp_path):
    cards = [{"SETTING": True}, {"SETTING": 1}]
    metadata = _read(_write_frames(tmp_path, cards=cards)).metadata()
    assert "SETTING" not in metadata
    assert metadata["frames"]["SETTING"] == [True, 1]


def test_sequence_card_comments_are_stored_once(tmp_path):
    cards = [{"HIERARCH Beamline Energy": (e, "[eV] Motor")} for e in (270.0, 280.0)]
    metadata = _read(_write_frames(tmp_path, cards=cards)).metadata()
    assert metadata["comments"]["Beamline Energy"] == "[eV] Motor"
    assert metadata["frames"]["Beamline Energy"] == [270.0, 280.0]
    assert "comments" not in metadata["frames"]


# --- Walker behaviour ---------------------------------------------------------


def _register_directory(tmp_path, data):
    config = _tiled_config(tmp_path)
    with Context.from_app(build_app_from_config(config)) as context:
        client = from_context(context)
        asyncio.run(
            register(
                client,
                data,
                walkers=[FITS_WALKER],
                adapters_by_mimetype=ADAPTERS_BY_MIMETYPE,
                mimetypes_by_file_ext={".fits": FITS_MIMETYPE},
            )
        )
        return {key: client[key].metadata for key in client}


def test_walker_breaks_frame_number_ties_by_file_name(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    for name in ("dup-1.fits", "dup-01.fits"):
        make_fits(data, filename=name, include_decoy=False)
    metadata = _register_directory(tmp_path, data)
    assert metadata["dup-"]["frames"]["filenames"] == ["dup-01.fits", "dup-1.fits"]


def test_walker_reports_through_tiled_registration_logger(tmp_path, caplog):
    """`tiled register --verbose` only shows Tiled's registration logger."""
    data = tmp_path / "data"
    data.mkdir()
    make_fits_sequence(data, name="good-")
    make_fits(data, filename="bad-00000.fits")
    (data / "bad-00001.fits").write_bytes(b"")
    with caplog.at_level(logging.INFO, logger="tiled.client.register"):
        metadata = _register_directory(tmp_path, data)
    assert set(metadata) == {"good-"}
    messages = [
        r.getMessage() for r in caplog.records if r.name == "tiled.client.register"
    ]
    assert any("3 FITS frames into a sequence 'good-'" in m for m in messages)
    assert any("SKIPPED" in m and "'bad-'" in m for m in messages)


@pytest.mark.parametrize(
    "number,is_timestamp",
    [
        ("0313174921", True),  # Captured Image 0313174921.fits
        ("1231235959", True),
        ("1313174921", False),  # month 13
        ("0332174921", False),  # day 32
        ("0313244921", False),  # hour 24
        ("0000000001", False),  # a zero-padded frame number
        ("00001", False),
        ("20160313174921", False),  # not MMDDhhmmss
    ],
)
def test_timestamp_pattern_matches_mmddhhmmss_only(number, is_timestamp):
    assert (FITS_TIMESTAMP_PATTERN.fullmatch(number) is not None) is is_timestamp


def test_walker_stacks_timestamped_frames_with_scan_sidecar(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    for stamp in ("0313174921", "0313174930"):
        make_fits(data, filename=f"S {stamp}.fits", include_decoy=False)
    (data / "S AI.txt").write_text("CCD\nScan Type: CCD Only, no motor movement\n")
    metadata = _register_directory(tmp_path, data)
    assert metadata["S"]["frames"]["filenames"] == [
        "S 0313174921.fits",
        "S 0313174930.fits",
    ]


def test_walker_keeps_timestamped_file_apart_from_frames_of_same_stem(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    for name in ("X 0313174921.fits", "X 1.fits", "X 2.fits"):
        make_fits(data, filename=name, include_decoy=False)
    metadata = _register_directory(tmp_path, data)
    assert set(metadata) == {"X", "X 0313174921"}
    assert metadata["X"]["frames"]["filenames"] == ["X 1.fits", "X 2.fits"]


@pytest.mark.parametrize(
    "filename,groups",
    [
        ("hq_PS300_89829-00000.fits", ("hq_PS300_89829-", "00000")),
        ("scan_00001.fits", ("scan_", "00001")),
        ("img7.fits", ("img", "7")),
        ("00001.fits", ("", "00001")),
        ("u-00001.FITS", None),  # case-sensitive, like Tiled's TIFF grouping
        ("single.fits", None),
    ],
)
def test_sequence_pattern_matches_like_tiff_grouping(filename, groups):
    match = FITS_SEQUENCE_PATTERN.match(filename)
    assert (match.groups() if match else None) == groups
