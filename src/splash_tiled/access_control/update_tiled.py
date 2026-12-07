"""Sync ALS User Office data into Tiled's access tags.

Two steps, runnable separately or together:

1. ``fetch``  -- pull ESAFs, proposals and beamline staff from the User Office
   APIs into a local SQLite database (``user_office.db``).
2. ``update`` -- generate tag definitions from ``user_office.db`` and compile
   them directly into the Tiled catalog database. Tiled (>= 0.2.23) reads
   access tags from the catalog, so no separate ``compiled_tags.db`` exists.

``sync`` runs both. The catalog, authentication database, provider and
scopes are read from tiled's own config (``--tiled-config`` / TILED_CONFIG),
so they always match the server; each can be overridden by its own option.
Every option can also be set by environment variable.
"""

import asyncio
import logging
import sqlite3
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import typer
import yaml  # type: ignore[import-untyped]
from sqlalchemy.engine import make_url
from tiled.access_control.access_tags import AccessTagsCompiler
from tiled.server.settings import DatabaseSettings
from tiled.utils import SCHEME_PATTERN, ensure_specified_sql_driver

from splash_tiled.access_control.batched_tags import batched_tag_updates
from splash_tiled.access_control.tiled_settings import (
    TILED_CONFIG_ENV,
    TiledSettings,
    resolve_tiled_settings,
)
from splash_tiled.access_control.user_office import (
    DEFAULT_API_URL,
    DEFAULT_PROPOSALS_BY_BL_URL,
    Beamline,
    get_beamline_staff_group_map,
    get_beamlines_by_proposal,
    get_esaf_friendly_ids_by_beamline,
    get_esaf_orcid_map,
    get_proposal_orcid_map,
    resolve_beamlines,
)
from splash_tiled.access_control.user_office import run as fetch_user_office

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"


@contextmanager
def log_step(label: str, detail: str = "") -> Iterator[None]:
    """Log the start of a step (with detail) and how long it took."""
    logger.info("%s%s...", label, f" {detail}" if detail else "")
    start = time.monotonic()
    yield
    logger.info("%s done in %.1fs", label, time.monotonic() - start)


def _log_warning(message, category, filename, lineno, file=None, line=None):
    """Send warnings (e.g. from tiled) to the log as one plain line."""
    logger.warning("%s", message)


app = typer.Typer(
    help="Fetch User Office data and compile it into Tiled's access tags.",
    no_args_is_help=True,
    add_completion=False,
)


def get_default_user_office_db_path() -> Path:
    return Path("user_office.db")


def get_default_tag_definitions_path() -> Path:
    return Path(__file__).resolve().parent / "tag_definitions_stub.yaml"


# ---------------------------------------------------------------------------
# Tag definition generation
# ---------------------------------------------------------------------------


def load_user_office_groups(user_office_db_path: Path) -> dict[str, list[str]]:
    with sqlite3.connect(user_office_db_path) as connection:
        groups = get_esaf_orcid_map(connection)
        groups.update(get_proposal_orcid_map(connection))
        beamline_staff_groups = get_beamline_staff_group_map(connection)
        for beamline_name, staff_orcids in beamline_staff_groups.items():
            groups[f"{beamline_name}-staff"] = staff_orcids
        return groups


def load_tag_definitions_template(tag_definitions_path: Path) -> dict[str, Any]:
    with tag_definitions_path.open("r", encoding="utf-8") as file:
        loaded = yaml.safe_load(file) or {}

    if not isinstance(loaded, dict):
        raise typer.BadParameter(
            f"Expected a mapping at the top level of {tag_definitions_path}.",
            param_hint="--tag-definitions",
        )

    return loaded


def build_generated_tag_definitions(
    user_office_db_path: Path,
    tag_definitions_path: Path,
) -> dict[str, Any]:
    template = load_tag_definitions_template(tag_definitions_path)
    with sqlite3.connect(user_office_db_path) as connection:
        esaf_ids_by_beamline = get_esaf_friendly_ids_by_beamline(connection)
        beamline_staff_groups = get_beamline_staff_group_map(connection)
        beamlines_by_proposal = get_beamlines_by_proposal(connection)

    esaf_friendly_id_set = {
        esaf_friendly_id
        for esaf_friendly_ids in esaf_ids_by_beamline.values()
        for esaf_friendly_id in esaf_friendly_ids
    }
    proposal_friendly_id_set = set(beamlines_by_proposal.keys())
    generated_names = {
        f"{id_}{suffix}"
        for id_ in esaf_friendly_id_set | proposal_friendly_id_set
        for suffix in ("", "-raw", "-processed")
    }

    template_tags = template.get("tags") or {}
    if not isinstance(template_tags, dict):
        raise typer.BadParameter(
            f"Expected 'tags' to be a mapping in {tag_definitions_path}.",
            param_hint="--tag-definitions",
        )

    generated_tags = {
        name: value
        for name, value in template_tags.items()
        if name not in generated_names
    }
    template_tag_count = len(generated_tags)

    all_beamlines_with_staff = set(esaf_ids_by_beamline) | set(beamline_staff_groups)
    for beamline_name in all_beamlines_with_staff:
        beamline_staff_group_name = f"{beamline_name}-staff"
        generated_tags.setdefault(
            beamline_staff_group_name,
            {
                "groups": [
                    {
                        "name": beamline_staff_group_name,
                        "role": "facility_user",
                    }
                ]
            },
        )

    for beamline_name, esaf_friendly_ids in esaf_ids_by_beamline.items():
        beamline_staff_group_name = f"{beamline_name}-staff"
        for esaf_friendly_id in esaf_friendly_ids:
            generated_tags[f"{esaf_friendly_id}-raw"] = {
                "groups": [
                    {"name": esaf_friendly_id, "role": "facility_user"},
                    {"name": beamline_staff_group_name, "role": "facility_user"},
                ],
                "auto_tags": [{"name": beamline_staff_group_name}],
            }
            generated_tags[f"{esaf_friendly_id}-processed"] = {
                "groups": [
                    {"name": esaf_friendly_id, "role": "data_contributor"},
                    {"name": beamline_staff_group_name, "role": "data_contributor"},
                ],
                "auto_tags": [
                    {"name": "data_admin"},
                    {"name": beamline_staff_group_name},
                ],
            }

    for proposal_friendly_id, beamline_names in beamlines_by_proposal.items():
        proposal_groups_read = [{"name": proposal_friendly_id, "role": "facility_user"}]
        proposal_groups_write = [
            {"name": proposal_friendly_id, "role": "data_contributor"}
        ]
        proposal_auto_tags_raw = []
        proposal_auto_tags_processed = [{"name": "data_admin"}]
        for beamline_name in beamline_names:
            beamline_staff_group_name = f"{beamline_name}-staff"
            proposal_groups_read.append(
                {"name": beamline_staff_group_name, "role": "facility_user"}
            )
            proposal_groups_write.append(
                {"name": beamline_staff_group_name, "role": "data_contributor"}
            )
            proposal_auto_tags_raw.append({"name": beamline_staff_group_name})
            proposal_auto_tags_processed.append({"name": beamline_staff_group_name})
        generated_tags[f"{proposal_friendly_id}-raw"] = {
            "groups": proposal_groups_read,
            "auto_tags": proposal_auto_tags_raw,
        }
        generated_tags[f"{proposal_friendly_id}-processed"] = {
            "groups": proposal_groups_write,
            "auto_tags": proposal_auto_tags_processed,
        }

    logger.info(
        "Generated %d tags: %d ESAFs and %d proposals (raw + processed each), "
        "%d beamline staff tags, %d template tags",
        len(generated_tags),
        len(esaf_friendly_id_set),
        len(proposal_friendly_id_set),
        len(all_beamlines_with_staff),
        template_tag_count,
    )
    return {
        "roles": template.get("roles") or {},
        "tags": generated_tags,
        "tag_owners": template.get("tag_owners") or {},
    }


def write_tag_definitions_yaml(
    tag_definitions: dict[str, Any],
    output_yaml_path: Path,
) -> Path:
    resolved_output_yaml_path = output_yaml_path.expanduser().resolve()
    resolved_output_yaml_path.parent.mkdir(parents=True, exist_ok=True)

    with resolved_output_yaml_path.open("w", encoding="utf-8") as file:
        yaml.safe_dump(tag_definitions, file, sort_keys=False)

    return resolved_output_yaml_path


def generate_tag_definitions_yaml(
    user_office_db_path: Path,
    tag_definitions_path: Path,
    output_yaml_path: Path,
) -> Path:
    generated_tag_definitions = build_generated_tag_definitions(
        user_office_db_path=user_office_db_path,
        tag_definitions_path=tag_definitions_path,
    )
    return write_tag_definitions_yaml(generated_tag_definitions, output_yaml_path)


def build_group_parser(user_office_db_path: Path):
    groups = load_user_office_groups(user_office_db_path)
    logger.info(
        "Loaded %d groups (%d distinct members) from %s",
        len(groups),
        len({member for members in groups.values() for member in members}),
        user_office_db_path,
    )

    def group_parser(groupname):
        return groups.get(groupname, [])

    return group_parser


# ---------------------------------------------------------------------------
# Compile into the Tiled catalog
# ---------------------------------------------------------------------------


def require_user_office_db(user_office_db_path: Path) -> Path:
    """Fail if the User Office DB is missing.

    sqlite3.connect() would silently create an empty database, and compiling
    an empty tag set into the catalog deletes every generated tag that is not
    assigned to data.
    """
    if not user_office_db_path.is_file():
        raise typer.BadParameter(
            f"User Office database {user_office_db_path} does not exist. "
            "Run 'fetch' first.",
            param_hint="--user-office-db",
        )
    return user_office_db_path


def normalize_database_uri(uri: str) -> str:
    """Turn a bare SQLite path into a URI; pass real URIs through unchanged."""
    if not SCHEME_PATTERN.match(uri):
        uri = f"sqlite:///{Path(uri).expanduser().resolve()}"
    return ensure_specified_sql_driver(uri)


def redact_database_uri(uri: str) -> str:
    """Return the URI with any password masked, for logs and messages."""
    if not SCHEME_PATTERN.match(uri):
        return uri  # a bare SQLite path has no credentials
    try:
        return make_url(uri).render_as_string(hide_password=True)
    except Exception:
        return "<unparseable database URI>"


async def compile_into_catalog(
    tag_definitions: dict[str, Any],
    user_office_db_path: Path,
    settings: TiledSettings,
) -> None:
    compiler = AccessTagsCompiler(
        list(settings.scopes),
        tag_definitions,
        DatabaseSettings(uri=normalize_database_uri(settings.catalog_uri)),
        build_group_parser(user_office_db_path),
        authn_database_settings=DatabaseSettings(
            uri=normalize_database_uri(settings.authn_uri)
        ),
        provider=settings.provider,
    )
    try:
        compiler.load_tag_config()
        # load_tag_config() reads roles and tags from a dict but skips
        # tag_owners (it only reads them from a YAML file), so add them here.
        compiler.tag_owners.update(tag_definitions.get("tag_owners") or {})
        # A 'user:<id>' tag for every principal tiled has seen log in, so
        # data can be tagged to a single user. tiled warns and loads none if
        # the authn database is not initialized yet (no one has logged in).
        with log_step(
            "Loading principal tags",
            f"for provider {settings.provider!r} from "
            f"{redact_database_uri(settings.authn_uri)}",
        ):
            await compiler.load_principal_tags()
        logger.info("Loaded %d principal tags", len(compiler.principal_tags))
        # tiled's own update binds every tag into one statement, which
        # overflows driver parameter limits at ALS scale.
        with (
            log_step("Compiling", f"into {redact_database_uri(settings.catalog_uri)}"),
            batched_tag_updates(),
        ):
            await compiler.compile()
        logger.info(
            "Compiled %d tags (%d public), %d with owners",
            len(compiler.compiled_tags),
            len(compiler.compiled_public),
            len(compiler.compiled_tag_owners),
        )
    finally:
        # Engines are pooled per settings and bound to this event loop; dispose
        # them so a later asyncio.run() in the same process starts clean.
        await compiler._engine.dispose()
        await compiler._authn_engine.dispose()


def update_tiled(
    user_office_db_path: Path,
    settings: TiledSettings,
    tag_definitions_path: Path | None = None,
    generated_yaml_path: Path | None = None,
) -> int:
    """Compile tags from user_office.db into the Tiled catalog.

    Returns the number of tags defined. The definitions are compiled from
    memory; generated_yaml_path, if given, also dumps them for inspection.
    """
    require_user_office_db(user_office_db_path)
    tag_definitions_path = tag_definitions_path or get_default_tag_definitions_path()
    start = time.monotonic()
    logger.info(
        "Updating Tiled access tags: catalog %s, authn %s, provider %r, " "%d scopes",
        redact_database_uri(settings.catalog_uri),
        redact_database_uri(settings.authn_uri),
        settings.provider,
        len(settings.scopes),
    )
    with log_step(
        "Generating tag definitions",
        f"from {user_office_db_path} and {tag_definitions_path.name}",
    ):
        tag_definitions = build_generated_tag_definitions(
            user_office_db_path=user_office_db_path,
            tag_definitions_path=tag_definitions_path,
        )

    if generated_yaml_path is not None:
        written = write_tag_definitions_yaml(tag_definitions, generated_yaml_path)
        logger.info("Wrote generated tag definitions to %s", written)

    asyncio.run(
        compile_into_catalog(
            tag_definitions=tag_definitions,
            user_office_db_path=user_office_db_path,
            settings=settings,
        )
    )
    logger.info("Update finished in %.1fs", time.monotonic() - start)

    return len(tag_definitions["tags"])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_USER_OFFICE_DB = typer.Option(
    get_default_user_office_db_path(),
    "--user-office-db",
    envvar="USER_OFFICE_DB",
    help="User Office SQLite database (created by 'fetch').",
)
_BEAMLINE = typer.Option(
    [],
    "--beamline",
    help="Beamline to fetch. Repeat for multiple beamlines.",
)
_ALL = typer.Option(False, "--all", help="Fetch every known beamline.")
_API_URL = typer.Option(
    DEFAULT_API_URL, "--api-url", envvar="API_URL", help="ESAF API base URL."
)
_PROPOSALS_BY_BL_URL = typer.Option(
    DEFAULT_PROPOSALS_BY_BL_URL,
    "--proposals-by-bl-url",
    envvar="PROPOSALS_BY_BL_URL",
    help="Proposals-by-beamline API base URL.",
)
_TIMEOUT = typer.Option(30.0, "--timeout", help="HTTP timeout in seconds.")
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
    help=(
        "Tiled catalog database (SQLite path or postgresql:// URI). "
        "Default: catalog.uri from the tiled config."
    ),
)
_TAG_DEFINITIONS = typer.Option(
    None,
    "--tag-definitions",
    envvar="TAGS_TEMPLATE",
    help="Tag definitions template YAML. Defaults to the packaged stub.",
)
_GENERATED_YAML = typer.Option(
    None,
    "--generated-yaml",
    envvar="GENERATED_TAGS_YAML",
    help="Also write the generated tag definitions to this YAML file (debugging).",
)
_AUTHN_URI = typer.Option(
    None,
    "--authn-uri",
    help=(
        "Tiled authentication database, read for 'user:<id>' principal tags. "
        "Default: database.uri from the tiled config."
    ),
)
_PROVIDER = typer.Option(
    None,
    "--provider",
    help=(
        "Provider whose identities become 'user:<id>' tags. Default: "
        "access_control.args.provider from the tiled config."
    ),
)


def _fetch(
    user_office_db: Path,
    beamline: list[Beamline],
    sync_all: bool,
    api_url: str,
    proposals_by_bl_url: str,
    timeout: float,
) -> int:
    return fetch_user_office(
        beamlines=resolve_beamlines(beamline, sync_all),
        db_path=user_office_db,
        api_url=api_url,
        proposals_by_bl_url=proposals_by_bl_url,
        timeout=timeout,
    )


def _update(
    user_office_db: Path,
    tag_definitions: Path | None,
    generated_yaml: Path | None,
    settings: TiledSettings,
) -> None:
    tag_count = update_tiled(
        user_office_db_path=user_office_db,
        settings=settings,
        tag_definitions_path=tag_definitions,
        generated_yaml_path=generated_yaml,
    )
    typer.echo(
        f"Compiled {tag_count} tags into {redact_database_uri(settings.catalog_uri)}"
    )


@app.command("fetch")
def fetch_command(
    user_office_db: Path = _USER_OFFICE_DB,
    beamline: list[Beamline] = _BEAMLINE,
    sync_all: bool = _ALL,
    api_url: str = _API_URL,
    proposals_by_bl_url: str = _PROPOSALS_BY_BL_URL,
    timeout: float = _TIMEOUT,
) -> None:
    """Fetch ESAFs, proposals and beamline staff into user_office.db."""
    raise typer.Exit(
        _fetch(
            user_office_db, beamline, sync_all, api_url, proposals_by_bl_url, timeout
        )
    )


@app.command("update")
def update_command(
    user_office_db: Path = _USER_OFFICE_DB,
    tag_definitions: Path | None = _TAG_DEFINITIONS,
    generated_yaml: Path | None = _GENERATED_YAML,
    tiled_config: Path | None = _TILED_CONFIG,
    catalog_uri: str | None = _CATALOG_URI,
    authn_uri: str | None = _AUTHN_URI,
    provider: str | None = _PROVIDER,
) -> None:
    """Compile access tags from user_office.db into the Tiled catalog."""
    settings = resolve_tiled_settings(
        tiled_config=tiled_config,
        catalog_uri=catalog_uri,
        authn_uri=authn_uri,
        provider=provider,
    )
    _update(user_office_db, tag_definitions, generated_yaml, settings)


@app.command("sync")
def sync_command(
    user_office_db: Path = _USER_OFFICE_DB,
    beamline: list[Beamline] = _BEAMLINE,
    sync_all: bool = _ALL,
    api_url: str = _API_URL,
    proposals_by_bl_url: str = _PROPOSALS_BY_BL_URL,
    timeout: float = _TIMEOUT,
    tag_definitions: Path | None = _TAG_DEFINITIONS,
    generated_yaml: Path | None = _GENERATED_YAML,
    tiled_config: Path | None = _TILED_CONFIG,
    catalog_uri: str | None = _CATALOG_URI,
    authn_uri: str | None = _AUTHN_URI,
    provider: str | None = _PROVIDER,
) -> None:
    """Fetch from the User Office, then update the Tiled catalog.

    The catalog is not touched if the fetch fails.
    """
    # Resolve first: a bad config should fail before a long fetch.
    settings = resolve_tiled_settings(
        tiled_config=tiled_config,
        catalog_uri=catalog_uri,
        authn_uri=authn_uri,
        provider=provider,
    )
    exit_code = _fetch(
        user_office_db, beamline, sync_all, api_url, proposals_by_bl_url, timeout
    )
    if exit_code != 0:
        typer.echo("Fetch failed; Tiled catalog not updated.", err=True)
        raise typer.Exit(exit_code)
    _update(user_office_db, tag_definitions, generated_yaml, settings)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    # Route warnings (e.g. tiled's "authentication database is not
    # initialized" or retained tags) into the log with a timestamp.
    warnings.showwarning = _log_warning
    app()


if __name__ == "__main__":
    main()
