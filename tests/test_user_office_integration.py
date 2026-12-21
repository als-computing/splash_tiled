import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest
import yaml  # type: ignore[import-untyped]
from tiled.access_control.access_tags import AccessTagsParser
from tiled.server.settings import DatabaseSettings

from splash_tiled.access_control.tiled_settings import resolve_tiled_settings
from splash_tiled.access_control.update_tiled import (
    normalize_database_uri,
    update_tiled,
)
from splash_tiled.access_control.user_office import (
    DEFAULT_API_URL,
    ensure_schema,
    fetch_beamline_staff,
    fetch_esafs,
    get_beamline_staff_groups,
    sync_beamline,
    sync_beamline_staff_groups,
)


@pytest.mark.user_office
def test_live_user_office_sync_compiles_stub_entries(tmp_path: Path) -> None:
    """Hit the live User Office API, sync ESAFs and beamline staff, compile tags into a Tiled catalog, and verify it.

    Fetches real ESAF records for beamline 12.3.2 and the full beamline-staff
    payload, writes them into a fresh SQLite DB, then runs update_tiled against
    the repo's tag_definitions_stub.yaml.  Asserts that:

    - The catalog defines a 'data_admin' tag.
    - Every user listed under 'data_admin' in the stub has been granted at least
      the full set of 'facility_admin' scopes on it.

    Skipped automatically if the User Office API is unreachable.
    """
    repo_root = Path(__file__).resolve().parents[1]
    stub_path = (
        repo_root
        / "src"
        / "splash_tiled"
        / "access_control"
        / "tag_definitions_stub.yaml"
    )

    esaf_db_path = tmp_path / "user_office.db"
    generated_yaml_path = tmp_path / "tag_definitions.generated.yml"
    catalog_uri = str(tmp_path / "catalog.db")

    beamline = "12.3.2"
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        try:
            staff_payload = fetch_beamline_staff(client)
            esafs = fetch_esafs(client, beamline=beamline, api_url=DEFAULT_API_URL)
        except httpx.HTTPError as exc:
            pytest.skip(f"User Office API unavailable: {exc}")

    with sqlite3.connect(esaf_db_path) as connection:
        ensure_schema(connection)
        sync_beamline_staff_groups(
            connection,
            get_beamline_staff_groups(staff_payload),
        )
        sync_beamline(
            connection,
            beamline=beamline,
            esafs=esafs,
            synced_at="2026-04-28T00:00:00+00:00",
        )

    update_tiled(
        user_office_db_path=esaf_db_path,
        settings=resolve_tiled_settings(
            catalog_uri=catalog_uri,
            authn_uri=str(tmp_path / "authn.db"),
            provider="local",
        ),
        tag_definitions_path=stub_path,
        generated_yaml_path=generated_yaml_path,
    )

    stub = yaml.safe_load(stub_path.read_text(encoding="utf-8"))
    data_admin_users = [
        item["name"]
        for item in ((stub.get("tags") or {}).get("data_admin") or {}).get("users", [])
    ]
    facility_admin_scopes = set(
        ((stub.get("roles") or {}).get("facility_admin") or {}).get("scopes", [])
    )

    async def scopes_for(tag: str, user: str) -> set[str]:
        parser = AccessTagsParser()
        await parser.connect(DatabaseSettings(uri=normalize_database_uri(catalog_uri)))
        try:
            assert await parser.is_tag_defined(tag)
            return {str(scope) for scope in await parser.get_scopes_from_tag(tag, user)}
        finally:
            await parser._engine.dispose()

    for user_name in data_admin_users:
        user_scopes = asyncio.run(scopes_for("data_admin", user_name))
        assert facility_admin_scopes.issubset(user_scopes)
