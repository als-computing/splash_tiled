from __future__ import annotations

import logging
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import typer
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

app = typer.Typer(add_completion=False)


def utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()


def get_env(name: str, default: str) -> str:
    return os.environ.get(name, default).strip()


def resolve_path_option(
    option_value: Path | None,
    env_name: str,
    default: str,
) -> Path:
    if option_value is not None:
        return option_value
    return Path(get_env(env_name, default))


def resolve_cron_expression(cron: str) -> str:
    if not cron:
        raise typer.BadParameter("SYNC_CRON environment variable is required.")
    return cron


def parse_beamline_args(beamlines: str) -> list[str]:
    if beamlines == "all":
        return ["--all"]

    selected = [value.strip() for value in beamlines.split(",")]
    selected = [value for value in selected if value]
    if not selected:
        raise ValueError("No valid BEAMLINES configured. Use a CSV list or 'all'.")

    args: list[str] = []
    for beamline in selected:
        args.extend(["--beamline", beamline])
    return args


def sync_once(
    user_office_db: Path,
    tags_template: Path,
    generated_tags_yaml: Path | None,
    catalog_uri: str,
    api_url: str,
    beamlines: str,
) -> None:
    user_office_db.parent.mkdir(parents=True, exist_ok=True)
    debug_args = (
        ["--generated-yaml", str(generated_tags_yaml)] if generated_tags_yaml else []
    )

    start = time.monotonic()
    typer.echo(f"[{utc_now()}] Sync started")

    # Run in a subprocess so each sync gets a fresh interpreter and event loop.
    subprocess.run(
        [
            "python",
            "-m",
            "splash_tiled.access_control.update_tiled",
            "sync",
            *parse_beamline_args(beamlines),
            "--user-office-db",
            str(user_office_db),
            "--api-url",
            api_url,
            "--tag-definitions",
            str(tags_template),
            *debug_args,
        ],
        check=True,
        # Pass the catalog URI by environment, not argv: argv is visible to
        # anyone who can list processes, and the URI may hold a password.
        env={**os.environ, "TILED_CATALOG_URI": catalog_uri},
    )
    typer.echo(f"[{utc_now()}] Sync finished — total {time.monotonic() - start:.1f}s")


def run_sync(**kwargs) -> None:
    try:
        sync_once(**kwargs)
    except subprocess.CalledProcessError as exc:
        # Keep the scheduler alive; the next run retries.
        typer.echo(f"[{utc_now()}] Sync failed (exit {exc.returncode})", err=True)


@app.command()
def main(
    user_office_db: Path | None = typer.Option(
        None,
        "--user-office-db",
        help=(
            "Path to the User Office SQLite DB. If omitted, uses USER_OFFICE_DB "
            "(default: /app/data/user_office.db)."
        ),
    ),
    tags_template: Path | None = typer.Option(
        None,
        "--tags-template",
        help=(
            "Path to tag template YAML. If omitted, uses TAGS_TEMPLATE "
            "(default: /app/src/splash_tiled/access_control/"
            "tag_definitions_stub.yaml)."
        ),
    ),
    generated_tags_yaml: Path | None = typer.Option(
        None,
        "--generated-tags-yaml",
        help=(
            "Also dump the generated tag definitions to this YAML file, for "
            "debugging. If omitted, uses GENERATED_TAGS_YAML; unset writes "
            "nothing."
        ),
    ),
    catalog_uri: str | None = typer.Option(
        None,
        "--catalog-uri",
        help=(
            "Tiled catalog database (SQLite path or postgresql:// URI). If "
            "omitted, uses TILED_CATALOG_URI (default: /app/data/catalog.db)."
        ),
    ),
) -> None:
    cron_expr = resolve_cron_expression(get_env("SYNC_CRON", ""))
    sync_kwargs = {
        "user_office_db": resolve_path_option(
            user_office_db,
            env_name="USER_OFFICE_DB",
            default="/app/data/user_office.db",
        ),
        "tags_template": resolve_path_option(
            tags_template,
            env_name="TAGS_TEMPLATE",
            default="/app/src/splash_tiled/access_control/tag_definitions_stub.yaml",
        ),
        "generated_tags_yaml": generated_tags_yaml
        or (Path(value) if (value := get_env("GENERATED_TAGS_YAML", "")) else None),
        "catalog_uri": catalog_uri
        or get_env("TILED_CATALOG_URI", "/app/data/catalog.db"),
        "api_url": get_env(
            "API_URL",
            "https://als-esaf.als.lbl.gov/EsafInformation/GetEsaf",
        ),
        "beamlines": get_env("BEAMLINES", "all"),
    }

    scheduler = BlockingScheduler(timezone="UTC")

    # Prime the catalog's access tags on service startup.
    run_sync(**sync_kwargs)

    try:
        trigger = CronTrigger.from_crontab(cron_expr, timezone="UTC")
    except ValueError as exc:
        raise typer.BadParameter(
            f"Invalid --cron/SYNC_CRON expression: {cron_expr!r}"
        ) from exc

    scheduler.add_job(
        run_sync,
        trigger=trigger,
        id="user-office-sync",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
        kwargs=sync_kwargs,
    )
    logging.basicConfig()
    logging.getLogger("apscheduler").setLevel(logging.INFO)

    typer.echo(f"[{utc_now()}] APScheduler started with cron: {cron_expr} (UTC)")

    scheduler.start()


if __name__ == "__main__":
    app()
