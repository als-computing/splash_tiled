"""Read the settings update-tiled needs from tiled's own server config.

The catalog, the authentication database, the provider and the scopes all
have to match what the tiled server uses, so by default they are read from
its config file (or config directory) rather than repeated on the command
line. Any of them can still be given explicitly, which takes precedence.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from tiled.access_control.scopes import ALL_SCOPES
from tiled.utils import parse

# What tiled itself defaults to when `tiled serve config` gets no path.
TILED_CONFIG_ENV = "TILED_CONFIG"

# A ${VAR} or $VAR left in a value after expansion: the variable is unset.
_UNEXPANDED = re.compile(r"\$(\{\w+\}|\w+)")


@dataclass(frozen=True)
class TiledSettings:
    catalog_uri: str
    authn_uri: str
    provider: str
    scopes: tuple[str, ...]


def load_tiled_config(path: Path) -> dict[str, Any]:
    """Parse a tiled config file or directory, expanding ${VAR} like tiled.

    Only parsed, not validated: validation would build the authenticators,
    which need secrets (user passwords) update-tiled has no use for.
    """
    if not path.exists():
        raise typer.BadParameter(
            f"Tiled config {path} does not exist.", param_hint="--tiled-config"
        )
    if not path.is_dir():
        return parse(path)
    config: dict[str, Any] = {}
    for file in sorted(path.iterdir()):
        if file.is_file() and file.suffix in (".yml", ".yaml"):
            config.update(parse(file))
    return config


def _value(config: dict[str, Any], *keys: str) -> Any:
    node: Any = config
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    if isinstance(node, str) and (not node or _UNEXPANDED.search(node)):
        return None  # empty, or an environment variable that is not set
    return node


def _catalog_uri(config: dict[str, Any]) -> str | None:
    if uri := _value(config, "catalog", "uri"):
        return uri
    # Older layout: the catalog mounted as a tree.
    for tree in config.get("trees") or []:
        if str(tree.get("tree", "")) in ("catalog", "tiled.catalog:from_uri"):
            if uri := _value(tree, "args", "uri"):
                return uri
    return None


def resolve_tiled_settings(
    tiled_config: Path | None = None,
    catalog_uri: str | None = None,
    authn_uri: str | None = None,
    provider: str | None = None,
    scopes: Sequence[str] | None = None,
) -> TiledSettings:
    """Explicit values win; anything left unset is read from tiled's config.

    tiled_config defaults to $TILED_CONFIG. The URIs and the provider must
    come from one or the other; scopes default to all of tiled's scopes, as
    they do for the access policy.
    """
    if tiled_config is None and (env := os.environ.get(TILED_CONFIG_ENV)):
        tiled_config = Path(env)
    config = load_tiled_config(tiled_config) if tiled_config else {}
    source = f"tiled config {tiled_config}" if tiled_config else "no tiled config"

    catalog_uri = catalog_uri or _catalog_uri(config)
    if not catalog_uri:
        raise typer.BadParameter(
            f"No catalog database: pass --catalog-uri, or point --tiled-config "
            f"at a config with catalog.uri set ({source}).",
            param_hint="--catalog-uri",
        )
    authn_uri = authn_uri or _value(config, "database", "uri")
    if not authn_uri:
        raise typer.BadParameter(
            f"No authentication database: pass --authn-uri, or point "
            f"--tiled-config at a config with database.uri set ({source}).",
            param_hint="--authn-uri",
        )
    provider = provider or _value(config, "access_control", "args", "provider")
    if not provider:
        raise typer.BadParameter(
            f"No authentication provider: pass --provider, or point "
            f"--tiled-config at a config with access_control.args.provider "
            f"set ({source}).",
            param_hint="--provider",
        )
    scopes = scopes or _value(config, "access_control", "args", "scopes") or ALL_SCOPES
    return TiledSettings(
        catalog_uri=catalog_uri,
        authn_uri=authn_uri,
        provider=provider,
        scopes=tuple(scopes),
    )
