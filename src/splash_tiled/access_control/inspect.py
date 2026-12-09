from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Annotated, Optional

import typer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from tiled.catalog import orm
from tiled.utils import SCHEME_PATTERN

from splash_tiled.access_control.update_tiled import (
    normalize_database_uri,
    redact_database_uri,
)

app = typer.Typer(
    help="Query the ESAF database.",
    no_args_is_help=True,
    add_completion=False,
)

_DB_OPTION = typer.Option(
    Path("tags/user_office.db"),
    "--db-path",
    envvar="USER_OFFICE_DB",
    help="Path to the User Office SQLite database.",
)

_CATALOG_URI_OPTION = typer.Option(
    ...,
    "--catalog-uri",
    envvar="TILED_CATALOG_URI",
    help="Tiled catalog database (SQLite path or postgresql:// URI).",
)


def _connect(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        typer.echo(f"Database not found: {db_path}", err=True)
        raise typer.Exit(1)
    return sqlite3.connect(db_path)


@app.command("user-esafs")
def user_esafs(
    orcid: Annotated[str, typer.Argument(help="User ORCID.")],
    db_path: Path = _DB_OPTION,
) -> None:
    """List ESAFs a user belongs to, with beamline, role, status, and title."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT e.esaf_friendly_id, e.beamline_name, eu.role, e.status, e.title
            FROM esaf_user eu
            JOIN user u ON u.user_key = eu.user_key
            JOIN esaf e ON e.esaf_id = eu.esaf_id
            WHERE u.orcid = ?
            ORDER BY e.beamline_name, e.esaf_friendly_id, eu.role
            """,
            (orcid,),
        ).fetchall()
    if not rows:
        typer.echo(f"No ESAFs found for {orcid}")
        return
    typer.echo(f"{'ESAF':<20} {'BEAMLINE':<12} {'ROLE':<16} {'STATUS':<12} TITLE")
    typer.echo("-" * 90)
    for esaf_id, beamline, role, status, title in rows:
        title_col = (title or "")[:28]
        typer.echo(
            f"{esaf_id or '':<20} {beamline:<12} {role:<16} {(status or ''):<12} {title_col}"
        )


@app.command("user-proposals")
def user_proposals(
    orcid: Annotated[str, typer.Argument(help="User ORCID.")],
    db_path: Path = _DB_OPTION,
) -> None:
    """List proposal groups a user belongs to."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT e.esaf_friendly_id, e.beamline_name, eu.role
            FROM esaf_user eu
            JOIN user u ON u.user_key = eu.user_key
            JOIN esaf e ON e.esaf_id = eu.esaf_id
            WHERE u.orcid = ?
            ORDER BY e.beamline_name, e.esaf_friendly_id, eu.role
            """,
            (orcid,),
        ).fetchall()
    if not rows:
        typer.echo(f"No proposals found for {orcid}")
        return
    typer.echo(f"{'ESAF':<20} {'BEAMLINE':<12} ROLE")
    typer.echo("-" * 45)
    for esaf_id, beamline, role in rows:
        typer.echo(f"{esaf_id:<20} {beamline:<12} {role}")


@app.command("user-beamlines")
def user_beamlines(
    orcid: Annotated[str, typer.Argument(help="User ORCID.")],
    db_path: Path = _DB_OPTION,
) -> None:
    """List beamline staff groups a user belongs to."""
    with _connect(db_path) as conn:
        name_row = conn.execute(
            "SELECT name FROM user WHERE orcid = ?", (orcid,)
        ).fetchone()
        rows = conn.execute(
            "SELECT beamline_name FROM beamline_staff_user WHERE user_name = ? ORDER BY beamline_name",
            (orcid,),
        ).fetchall()
    if not rows:
        typer.echo(f"No beamline staff groups found for {orcid}")
        return
    label = name_row[0] if name_row and name_row[0] else orcid
    typer.echo(f"{label} ({orcid})")
    typer.echo("-" * 40)
    for (beamline,) in rows:
        typer.echo(beamline)


def _esaf_where(
    beamline: Optional[str], proposal: Optional[str]
) -> tuple[str, list[str], str]:
    clauses = ["esaf_friendly_id IS NOT NULL"]
    params: list[str] = []
    if beamline:
        clauses.append("beamline_name = ?")
        params.append(beamline)
    if proposal:
        clauses.append("esaf_friendly_id LIKE ?")
        params.append(f"%{proposal}%")
    order = "esaf_friendly_id" if beamline else "beamline_name, esaf_friendly_id"
    return " AND ".join(clauses), params, order


@app.command("proposals")
def proposals(
    beamline: Optional[str] = typer.Option(
        None, "--beamline", help="Filter by exact beamline name."
    ),
    proposal: Optional[str] = typer.Option(
        None, "--proposal", help="Filter by proposal ID substring (case-insensitive)."
    ),
    db_path: Path = _DB_OPTION,
) -> None:
    """List distinct proposals, with optional filters."""
    where, params, order = _esaf_where(beamline, proposal)
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT DISTINCT esaf_friendly_id, beamline_name, status FROM esaf WHERE {where} ORDER BY {order}",
            params,
        ).fetchall()
    if not rows:
        typer.echo("No proposals found.")
        return
    typer.echo(f"{'ESAF':<20} {'BEAMLINE':<12} STATUS")
    typer.echo("-" * 45)
    for esaf_id, bl, status in rows:
        typer.echo(f"{esaf_id:<20} {bl:<12} {status or ''}")


@app.command("esaf")
def esaf(
    beamline: Optional[str] = typer.Option(
        None, "--beamline", help="Filter by exact beamline name."
    ),
    proposal: Optional[str] = typer.Option(
        None, "--proposal", help="Filter by proposal ID substring (case-insensitive)."
    ),
    db_path: Path = _DB_OPTION,
) -> None:
    """List ESAFs with title, with optional filters."""
    where, params, order = _esaf_where(beamline, proposal)
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT DISTINCT esaf_friendly_id, beamline_name, status, title FROM esaf WHERE {where} ORDER BY {order}",
            params,
        ).fetchall()
    if not rows:
        typer.echo("No ESAFs found.")
        return
    typer.echo(f"{'ESAF':<20} {'BEAMLINE':<12} {'STATUS':<12} TITLE")
    typer.echo("-" * 80)
    for esaf_id, bl, status, title in rows:
        title_col = (title or "")[:36]
        typer.echo(f"{esaf_id:<20} {bl:<12} {(status or ''):<12} {title_col}")


@app.command("beamlines")
def beamlines(
    db_path: Path = _DB_OPTION,
) -> None:
    """List distinct beamline groups."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name, esaf_count FROM beamline ORDER BY name"
        ).fetchall()
    if not rows:
        typer.echo("No beamlines found.")
        return
    typer.echo(f"{'BEAMLINE':<16} ESAFS")
    typer.echo("-" * 24)
    for name, count in rows:
        typer.echo(f"{name:<16} {count}")


@app.command("proposal-members")
def proposal_members(
    esaf_friendly_id: Annotated[
        str, typer.Argument(help="ESAF friendly ID (e.g. ALS-13362-001).")
    ],
    db_path: Path = _DB_OPTION,
) -> None:
    """List members of a proposal group."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT u.orcid, u.name, eu.role
            FROM esaf_user eu
            JOIN user u ON u.user_key = eu.user_key
            JOIN esaf e ON e.esaf_id = eu.esaf_id
            WHERE e.esaf_friendly_id = ?
            ORDER BY eu.role, u.orcid
            """,
            (esaf_friendly_id,),
        ).fetchall()
    if not rows:
        typer.echo(f"No members found for {esaf_friendly_id}")
        return
    typer.echo(f"{'ORCID':<22} {'NAME':<28} ROLE")
    typer.echo("-" * 60)
    for orcid, name, role in rows:
        typer.echo(f"{orcid or '':<22} {(name or ''):<28} {role}")


@app.command("beamline-members")
def beamline_members(
    beamline: Annotated[str, typer.Argument(help="Beamline name (e.g. 12.3.2).")],
    db_path: Path = _DB_OPTION,
) -> None:
    """List staff members of a beamline group."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT bsu.user_name, u.name
            FROM beamline_staff_user bsu
            LEFT JOIN user u ON u.orcid = bsu.user_name
            WHERE bsu.beamline_name = ?
            ORDER BY u.name, bsu.user_name
            """,
            (beamline,),
        ).fetchall()
    if not rows:
        typer.echo(f"No staff found for beamline {beamline}")
        return
    typer.echo(f"{'ORCID':<22} NAME")
    typer.echo("-" * 50)
    for orcid, name in rows:
        typer.echo(f"{orcid:<22} {name or ''}")


def _scope_value(scope: object) -> str:
    return str(getattr(scope, "value", scope))


async def _query_catalog_tags(
    catalog_uri: str, orcid: Optional[str], like: Optional[str]
) -> list[tuple[str, bool, list[str], str]]:
    """Return (tag, is_public, sorted scopes, owner column) per tag.

    With an ORCID, scopes are that principal's grants and the owner column is
    'yes'/'no'. Without one, scopes are every scope granted on the tag and the
    owner column is the number of owners.
    """
    tag = orm.AccessTag.__table__
    principal = orm.AccessTagsPrincipal.__table__
    grant = orm.AccessGrant.__table__
    owner = orm.AccessTagOwnerAssociation.__table__

    grants_statement = select(tag.c.name, grant.c.scope).select_from(
        grant.join(tag, tag.c.id == grant.c.tag_id).join(
            principal, principal.c.id == grant.c.principal_id
        )
    )
    owners_statement = select(tag.c.name, principal.c.name).select_from(
        owner.join(tag, tag.c.id == owner.c.tag_id).join(
            principal, principal.c.id == owner.c.principal_id
        )
    )
    tags_statement = select(tag.c.name, tag.c.is_public)
    if orcid is not None:
        grants_statement = grants_statement.where(principal.c.name == orcid)
        owners_statement = owners_statement.where(principal.c.name == orcid)
    if like:
        grants_statement = grants_statement.where(tag.c.name.like(like))
        owners_statement = owners_statement.where(tag.c.name.like(like))
        tags_statement = tags_statement.where(tag.c.name.like(like))

    if not SCHEME_PATTERN.match(catalog_uri) and not Path(catalog_uri).exists():
        # Connecting would create an empty SQLite file.
        raise typer.BadParameter(
            f"Catalog database not found: {catalog_uri}", param_hint="--catalog-uri"
        )
    engine = create_async_engine(normalize_database_uri(catalog_uri))
    try:
        async with engine.connect() as conn:
            existing = await conn.run_sync(
                lambda sync_conn: sync_conn.dialect.has_table(sync_conn, tag.name)
            )
            if not existing:
                raise typer.BadParameter(
                    f"No access tags in {redact_database_uri(catalog_uri)}. "
                    "Run 'access compile tiled'.",
                    param_hint="--catalog-uri",
                )
            is_public = dict((await conn.execute(tags_statement)).all())
            scopes: dict[str, set[str]] = {}
            for name, scope in await conn.execute(grants_statement):
                scopes.setdefault(name, set()).add(_scope_value(scope))
            owners: dict[str, set[str]] = {}
            for name, owner_name in await conn.execute(owners_statement):
                owners.setdefault(name, set()).add(owner_name)
    finally:
        await engine.dispose()

    names = set(scopes) | set(owners) if orcid is not None else set(is_public)
    return [
        (
            name,
            bool(is_public.get(name)),
            sorted(scopes.get(name, ())),
            (
                ("yes" if name in owners else "no")
                if orcid is not None
                else str(len(owners.get(name, ())))
            ),
        )
        for name in sorted(names)
    ]


@app.command("tags")
def tags(
    orcid: Annotated[
        Optional[str], typer.Argument(help="User ORCID. If omitted, lists all tags.")
    ] = None,
    like: Optional[str] = typer.Option(
        None,
        "--like",
        help="Filter tag names with SQL LIKE pattern. Use % for any "
        "sequence (e.g. '%SB-01510-001%') and _ for a single character. Not regex.",
    ),
    catalog_uri: str = _CATALOG_URI_OPTION,
) -> None:
    """List access tags compiled into the Tiled catalog.

    With an ORCID, shows that user's tags with scopes and ownership.
    Without an ORCID, lists all tags with an optional --like filter."""
    rows = asyncio.run(_query_catalog_tags(catalog_uri, orcid, like))
    if not rows:
        typer.echo(f"No tags found for {orcid}" if orcid else "No tags found.")
        return
    owner_header = "OWNER" if orcid is not None else "OWNERS"
    typer.echo(f"{'TAG':<40} {'PUBLIC':<8} {owner_header:<8} SCOPES")
    typer.echo("-" * 90)
    for name, public, scopes, owner_column in rows:
        typer.echo(
            f"{name:<40} {'yes' if public else 'no':<8} {owner_column:<8} "
            f"{', '.join(scopes)}"
        )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
