from __future__ import annotations

from pathlib import Path
from typing import Annotated, Optional

import typer
from tiled.client import from_uri
from tiled.structures.core import StructureFamily

from splash_tiled.access_control.inspect import app as query_app
from splash_tiled.access_control.tiled_settings import (
    TILED_CONFIG_ENV,
    TiledSettings,
    resolve_tiled_settings,
)
from splash_tiled.access_control.update_tiled import (
    redact_database_uri,
    update_tiled,
)
from splash_tiled.access_control.user_office import (
    ALL_BEAMLINES,
    DEFAULT_API_URL,
    DEFAULT_PROPOSALS_BY_BL_URL,
    run,
)

app = typer.Typer(
    help="ALS access control management.", add_completion=False, no_args_is_help=True
)
compile_app = typer.Typer(
    help="Build the User Office database and compile tags into Tiled.",
    no_args_is_help=True,
    add_completion=False,
)

app.add_typer(query_app, name="query")
app.add_typer(compile_app, name="compile")

_ESAF_DB = typer.Option(
    Path("tags/user_office.db"),
    "--esaf-db",
    envvar="USER_OFFICE_DB",
    help="User Office SQLite database.",
)
_TILED_CONFIG = typer.Option(
    None,
    "--tiled-config",
    envvar=TILED_CONFIG_ENV,
    help=(
        "Tiled server config file or directory. The catalog, authentication "
        "database, provider and scopes are read from it unless given below."
    ),
)
_CATALOG_URI = typer.Option(
    None,
    "--catalog-uri",
    help="Tiled catalog database. Default: catalog.uri from the tiled config.",
)
_AUTHN_URI = typer.Option(
    None,
    "--authn-uri",
    help="Tiled authentication database. Default: database.uri from the config.",
)
_PROVIDER = typer.Option(
    None,
    "--provider",
    help="Provider for 'user:<id>' tags. Default: the access policy's provider.",
)
_GENERATED_YAML = typer.Option(
    None,
    "--generated-yaml",
    help="Also write the generated tag definitions to this YAML file (debugging).",
)
_TAG_DEFS = typer.Option(
    None,
    "--tag-definitions",
    help="Tag definitions stub YAML. Defaults to the package stub.",
)
_API_URL = typer.Option(DEFAULT_API_URL, "--api-url", help="ESAF API base URL.")
_PROPOSALS_BY_BL_URL = typer.Option(
    DEFAULT_PROPOSALS_BY_BL_URL,
    "--proposals-by-bl-url",
    help="Proposals-by-beamline API base URL.",
)
_TIMEOUT = typer.Option(30.0, "--timeout", help="HTTP timeout in seconds.")


@compile_app.command("useroffice")
def compile_useroffice(
    esaf_db: Path = _ESAF_DB,
    api_url: str = _API_URL,
    proposals_by_bl_url: str = _PROPOSALS_BY_BL_URL,
    timeout: float = _TIMEOUT,
) -> None:
    """Fetch all beamlines and staff from the User Office APIs into the ESAF database."""
    raise typer.Exit(
        run(
            beamlines=ALL_BEAMLINES,
            db_path=esaf_db,
            api_url=api_url,
            proposals_by_bl_url=proposals_by_bl_url,
            timeout=timeout,
        )
    )


def _update_tiled(
    esaf_db: Path,
    settings: TiledSettings,
    tag_definitions: Optional[Path],
    generated_yaml: Optional[Path],
) -> None:
    tag_count = update_tiled(
        user_office_db_path=esaf_db,
        settings=settings,
        tag_definitions_path=tag_definitions,
        generated_yaml_path=generated_yaml,
    )
    typer.echo(
        f"Compiled {tag_count} tags into {redact_database_uri(settings.catalog_uri)}"
    )


@compile_app.command("tiled")
def compile_tiled(
    esaf_db: Path = _ESAF_DB,
    tiled_config: Optional[Path] = _TILED_CONFIG,
    catalog_uri: Optional[str] = _CATALOG_URI,
    authn_uri: Optional[str] = _AUTHN_URI,
    provider: Optional[str] = _PROVIDER,
    generated_yaml: Optional[Path] = _GENERATED_YAML,
    tag_definitions: Optional[Path] = _TAG_DEFS,
) -> None:
    """Compile access tags from the User Office database into the Tiled catalog."""
    settings = resolve_tiled_settings(
        tiled_config=tiled_config,
        catalog_uri=catalog_uri,
        authn_uri=authn_uri,
        provider=provider,
    )
    _update_tiled(esaf_db, settings, tag_definitions, generated_yaml)


@compile_app.command("all")
def compile_all(
    esaf_db: Path = _ESAF_DB,
    tiled_config: Optional[Path] = _TILED_CONFIG,
    catalog_uri: Optional[str] = _CATALOG_URI,
    authn_uri: Optional[str] = _AUTHN_URI,
    provider: Optional[str] = _PROVIDER,
    generated_yaml: Optional[Path] = _GENERATED_YAML,
    tag_definitions: Optional[Path] = _TAG_DEFS,
    api_url: str = _API_URL,
    proposals_by_bl_url: str = _PROPOSALS_BY_BL_URL,
    timeout: float = _TIMEOUT,
) -> None:
    """Fetch from User Office APIs then compile tags into the Tiled catalog."""
    # Resolve first: a bad config should fail before a long fetch.
    settings = resolve_tiled_settings(
        tiled_config=tiled_config,
        catalog_uri=catalog_uri,
        authn_uri=authn_uri,
        provider=provider,
    )
    exit_code = run(
        beamlines=ALL_BEAMLINES,
        db_path=esaf_db,
        api_url=api_url,
        proposals_by_bl_url=proposals_by_bl_url,
        timeout=timeout,
    )
    if exit_code != 0:
        raise typer.Exit(exit_code)
    _update_tiled(esaf_db, settings, tag_definitions, generated_yaml)


def _tag_recursive(node, tags: list[str], errors: list[str]) -> int:
    current_tags = (node.access_blob or {}).get("tags", [])
    if set(current_tags) == set(tags):
        typer.echo(f"  {node.uri}  (already set, skipping)")
        count = 0
    else:
        typer.echo(f"  {node.uri}  →  {tags}")
        try:
            node.patch_metadata(
                access_blob_patch={"tags": tags},
                content_type="application/merge-patch+json",
            )
            count = 1
        except Exception as exc:
            errors.append(f"  {node.uri}: {exc}")
            typer.echo(f"    ERROR: {exc}", err=True)
            count = 0
    if node.structure_family == StructureFamily.container:
        for key in node:
            count += _tag_recursive(node[key], tags, errors)
    return count


@app.command("set-access-tags")
def tag_path_command(
    path: Annotated[
        str, typer.Argument(help="Path within tiled (e.g. beamlines/12.3.2).")
    ],
    tags: Annotated[
        list[str],
        typer.Argument(
            help="Access tags to apply (space-separated, e.g. SB-01234-001 12.3.2-staff)."
        ),
    ],
    uri: str = typer.Option(
        "http://localhost:8000", "--uri", help="Tiled server base URI."
    ),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", envvar="TILED_API_KEY", help="Tiled API key."
    ),
) -> None:
    """Recursively apply access tags to a tiled node and all its descendants.

    Example: access set-access-tags beamlines/12.3.2 SB-01234-001 12.3.2-staff --uri http://tiled:8000
    """
    client = from_uri(uri, api_key=api_key)
    node = client
    for part in (p for p in path.split("/") if p):
        node = node[part]
    errors: list[str] = []
    count = _tag_recursive(node, tags, errors)
    typer.echo(f"Tagged {count} nodes.")
    if errors:
        typer.echo(f"Skipped {len(errors)} nodes with errors:", err=True)
        for msg in errors:
            typer.echo(msg, err=True)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
