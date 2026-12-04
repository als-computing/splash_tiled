import asyncio
import sqlite3
from pathlib import Path

import pytest
import typer
import yaml  # type: ignore[import-untyped]
from tiled.access_control.access_tags import AccessTagsParser
from tiled.server.settings import DatabaseSettings

from splash_tiled.access_control.update_tiled import (
    build_generated_tag_definitions,
    normalize_database_uri,
    update_tiled,
)
from splash_tiled.access_control.user_office import (
    ensure_schema,
    sync_beamline,
    sync_beamline_staff_groups,
)

TEMPLATE = """
roles:
  facility_user:
    scopes: ["read:data", "read:metadata"]
  data_contributor:
    scopes: ["read:data", "read:metadata", "write:data", "write:metadata", "create:node"]
  facility_admin:
    scopes: ["read:data", "read:metadata", "write:data", "write:metadata",
             "delete:node", "delete:revision", "create:node", "register"]
tags:
  data_admin:
    users:
      - name: cara
        role: facility_admin
tag_owners:
  data_admin:
    users:
      - name: cara
"""

PI_ORCID = "0000-0002-3979-8844"
STAFF_ORCID = "0000-0001-0000-0001"

ESAF = {
    "Beamline": "12.3.2",
    "Description": "Microdiffraction of ARPES samples",
    "EsafFriendlyId": "SB-01482-001",
    "EsafId": 36017,
    "ExpLead": None,
    "IsExportControlled": "No",
    "Materials": [],
    "PI": {
        "Alsid": 11525,
        "Email": "pi@example.org",
        "LbnlId": "275451",
        "Name": "Test PI",
        "Orcid": PI_ORCID,
    },
    "Participants": [],
    "ProposalFriendlyId": "ALS-13362",
    "ProposalId": 19907,
    "ScheduledEvents": [],
    "Status": "Draft",
    "Title": "Microdiffraction of ARPES samples",
    "Version": 1,
}


@pytest.fixture
def template_path(tmp_path: Path) -> Path:
    path = tmp_path / "tag_definitions_stub.yaml"
    path.write_text(TEMPLATE.lstrip(), encoding="utf-8")
    return path


@pytest.fixture
def user_office_db(tmp_path: Path) -> Path:
    path = tmp_path / "user_office.db"
    with sqlite3.connect(path) as connection:
        ensure_schema(connection)
        sync_beamline_staff_groups(connection, {"12.3.2": [STAFF_ORCID]})
        sync_beamline(
            connection,
            beamline="12.3.2",
            esafs=[ESAF],
            synced_at="2026-12-03T00:00:00+00:00",
        )
    return path


def _scopes(catalog_uri: str, tag: str, user: str) -> set[str]:
    async def query() -> set[str]:
        parser = AccessTagsParser()
        await parser.connect(DatabaseSettings(uri=normalize_database_uri(catalog_uri)))
        try:
            return set(await parser.get_scopes_from_tag(tag, user))
        finally:
            await parser._engine.dispose()

    return asyncio.run(query())


def test_build_generated_tag_definitions(
    user_office_db: Path, template_path: Path
) -> None:
    generated = build_generated_tag_definitions(user_office_db, template_path)

    assert generated["tags"]["SB-01482-001-raw"] == {
        "groups": [
            {"name": "SB-01482-001", "role": "facility_user"},
            {"name": "12.3.2-staff", "role": "facility_user"},
        ],
        "auto_tags": [{"name": "12.3.2-staff"}],
    }
    assert generated["tags"]["SB-01482-001-processed"]["auto_tags"] == [
        {"name": "data_admin"},
        {"name": "12.3.2-staff"},
    ]
    assert "12.3.2-staff" in generated["tags"]
    assert generated["tag_owners"]["data_admin"]["users"] == [{"name": "cara"}]


def test_update_tiled_compiles_into_catalog(
    tmp_path: Path, user_office_db: Path, template_path: Path
) -> None:
    catalog_uri = str(tmp_path / "catalog.db")
    generated_yaml = tmp_path / "generated.yml"

    tag_count = update_tiled(
        user_office_db_path=user_office_db,
        catalog_uri=catalog_uri,
        tag_definitions_path=template_path,
        generated_yaml_path=generated_yaml,
    )

    assert tag_count == len(yaml.safe_load(generated_yaml.read_text())["tags"])
    assert not (tmp_path / "compiled_tags.db").exists()

    # ESAF member can read raw data and contribute processed data.
    assert _scopes(catalog_uri, "SB-01482-001-raw", PI_ORCID) == {
        "read:data",
        "read:metadata",
    }
    assert "write:data" in _scopes(catalog_uri, "SB-01482-001-processed", PI_ORCID)
    # Beamline staff reach the ESAF through the staff group.
    assert "read:data" in _scopes(catalog_uri, "SB-01482-001-raw", STAFF_ORCID)
    # data_admin is auto-tagged onto processed data.
    assert "register" in _scopes(catalog_uri, "SB-01482-001-processed", "cara")
    # Unrelated users get nothing.
    assert _scopes(catalog_uri, "SB-01482-001-raw", "nobody") == set()

    # Recompiling into the same catalog is idempotent.
    assert (
        update_tiled(
            user_office_db_path=user_office_db,
            catalog_uri=catalog_uri,
            tag_definitions_path=template_path,
        )
        == tag_count
    )
    assert "read:data" in _scopes(catalog_uri, "SB-01482-001-raw", PI_ORCID)


def test_update_tiled_requires_existing_user_office_db(
    tmp_path: Path, template_path: Path
) -> None:
    missing = tmp_path / "missing.db"

    with pytest.raises(typer.BadParameter, match="does not exist"):
        update_tiled(
            user_office_db_path=missing,
            catalog_uri=str(tmp_path / "catalog.db"),
            tag_definitions_path=template_path,
        )

    assert not missing.exists()


def test_query_tags_reads_catalog(
    tmp_path: Path, user_office_db: Path, template_path: Path
) -> None:
    from typer.testing import CliRunner

    from splash_tiled.access_control.inspect import app as query_app

    catalog_uri = str(tmp_path / "catalog.db")
    update_tiled(
        user_office_db_path=user_office_db,
        catalog_uri=catalog_uri,
        tag_definitions_path=template_path,
    )
    runner = CliRunner()

    result = runner.invoke(query_app, ["tags", PI_ORCID, "--catalog-uri", catalog_uri])
    assert result.exit_code == 0, result.output
    lines = {line.split()[0]: line for line in result.output.splitlines()[2:]}
    assert set(lines) >= {"SB-01482-001-raw", "SB-01482-001-processed"}
    assert "data_admin" not in lines
    assert "read:data, read:metadata" in lines["SB-01482-001-raw"]

    result = runner.invoke(query_app, ["tags", "cara", "--catalog-uri", catalog_uri])
    assert result.exit_code == 0, result.output
    data_admin = next(
        line for line in result.output.splitlines() if line.startswith("data_admin ")
    )
    assert data_admin.split()[2] == "yes"  # cara owns data_admin

    result = runner.invoke(
        query_app, ["tags", "--like", "%-raw", "--catalog-uri", catalog_uri]
    )
    assert result.exit_code == 0, result.output
    names = [line.split()[0] for line in result.output.splitlines()[2:]]
    assert names and all(name.endswith("-raw") for name in names)

    result = runner.invoke(
        query_app, ["tags", "--catalog-uri", str(tmp_path / "empty.db")]
    )
    assert result.exit_code != 0
    assert "not found" in result.output
    assert not (tmp_path / "empty.db").exists()

    uninitialized = tmp_path / "uninitialized.db"
    sqlite3.connect(uninitialized).close()
    result = runner.invoke(query_app, ["tags", "--catalog-uri", str(uninitialized)])
    assert result.exit_code != 0
    assert "No access tags" in result.output


def _many_tags(count: int) -> dict:
    tags = {
        f"tag-{i:05d}": {
            "users": [{"name": f"user-{i % 500}", "role": "facility_user"}]
        }
        for i in range(count)
    }
    return {
        "roles": {"facility_user": {"scopes": ["read:data", "read:metadata"]}},
        "tags": tags,
    }


def test_compile_handles_more_tags_than_bind_parameter_limit(
    tmp_path: Path, user_office_db: Path
) -> None:
    """20k tags bind 40k parameters in tiled's single upsert (limit ~32k)."""
    from splash_tiled.access_control.update_tiled import compile_into_catalog

    tag_definitions = _many_tags(20_000)
    catalog_uri = str(tmp_path / "catalog.db")

    def compile_once() -> None:
        asyncio.run(
            compile_into_catalog(
                tag_definitions=tag_definitions,
                user_office_db_path=user_office_db,
                catalog_uri=catalog_uri,
            )
        )

    # compile_into_catalog batches the update; recompiling exercises the
    # diff against existing rows as well as the initial insert.
    compile_once()
    compile_once()

    assert _scopes(catalog_uri, "tag-19999", "user-499") == {
        "read:data",
        "read:metadata",
    }
    assert _scopes(catalog_uri, "tag-00000", "user-1") == set()


def test_redact_database_uri_hides_password() -> None:
    from splash_tiled.access_control.update_tiled import redact_database_uri

    redacted = redact_database_uri("postgresql://tiled:s3cret@postgres:5432/catalog")
    assert "s3cret" not in redacted
    assert redacted == "postgresql://tiled:***@postgres:5432/catalog"
    assert redact_database_uri("/app/data/catalog.db") == "/app/data/catalog.db"
    assert "s3cret" not in redact_database_uri("postgresql://tiled:s3cret@[bad")


def test_update_command_does_not_print_password(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    user_office_db: Path,
    template_path: Path,
) -> None:
    from typer.testing import CliRunner

    from splash_tiled.access_control import update_tiled as module

    async def fake_compile(**kwargs) -> None:
        return None

    monkeypatch.setattr(module, "compile_into_catalog", fake_compile)
    uri = "postgresql://tiled:s3cret@postgres:5432/catalog"

    with caplog.at_level("INFO"):
        result = CliRunner().invoke(
            module.app,
            [
                "update",
                "--user-office-db",
                str(user_office_db),
                "--tag-definitions",
                str(template_path),
            ],
            env={"TILED_CATALOG_URI": uri},
        )

    assert result.exit_code == 0, result.output
    assert "postgresql://tiled:***@postgres:5432/catalog" in result.output
    assert "s3cret" not in result.output
    assert "s3cret" not in caplog.text
