"""Batched replacement for tiled's ``update_access_tags_tables``.

tiled 0.2.23 writes the compiled tag state with single statements that bind
one parameter per tag or principal (a multi-row upsert, ``NOT IN`` lists).
At ALS scale (tens of thousands of ESAF/proposal tags) that exceeds the
bind-parameter limit of asyncpg (32767) and SQLite (32766), and the whole
compile fails.

This module is a copy of that function with every list-sized statement split
into batches. Semantics are unchanged: one transaction, the PostgreSQL
advisory lock, ids preserved by upsert, and tags still assigned to data are
retained with their grants revoked instead of deleted. Remove it once tiled
batches these statements itself.
"""

import logging
import time
import warnings
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from sys import intern
from typing import Any
from unittest import mock

from sqlalchemy import delete, func, insert, inspect, select, tuple_, update
from tiled.access_control import access_tags as tiled_access_tags
from tiled.access_control.access_tags import (
    ACCESS_TAGS_COMPILER_LOCK_KEY,
    ASSIGNMENT_TABLES,
    _upsert,
)
from tiled.catalog import orm

logger = logging.getLogger(__name__)

# Rows per statement. The widest statement binds 3 parameters per row, so
# this stays far below both drivers' limits.
BATCH_SIZE = 1000


def _batches(items: Iterable[Any], size: int = BATCH_SIZE) -> Iterator[list[Any]]:
    items = list(items)
    for start in range(0, len(items), size):
        yield items[start : start + size]  # noqa: E203 (black slice style)


async def update_access_tags_tables(engine, tags, owners, public_tags):
    """Synchronize the access tag tables with the compiled tag state.

    Drop-in replacement for
    ``tiled.access_control.access_tags.update_access_tags_tables``.
    """
    upsert = _upsert(engine)
    tags_table = orm.AccessTag.__table__
    users_table = orm.AccessTagsPrincipal.__table__
    access_grants_table = orm.AccessGrant.__table__
    tag_owners_table = orm.AccessTagOwnerAssociation.__table__

    all_tags = {name: (name in public_tags) for name in (*tags, *owners)}
    all_users = {user for users in tags.values() for user in users}
    all_users.update(user for users in owners.values() for user in users)
    start = time.monotonic()

    async with engine.begin() as connection:
        if engine.dialect.name == "postgresql":
            await connection.execute(
                select(func.pg_advisory_xact_lock(ACCESS_TAGS_COMPILER_LOCK_KEY))
            )

        # Upsert names, preserving the ids of existing rows.
        for batch in _batches(all_tags.items()):
            statement = upsert(tags_table).values(
                [{"name": name, "is_public": is_public} for name, is_public in batch]
            )
            await connection.execute(
                statement.on_conflict_do_update(
                    index_elements=["name"],
                    set_={"is_public": statement.excluded.is_public},
                )
            )
        for batch in _batches(all_users):
            await connection.execute(
                upsert(users_table)
                .values([{"name": name} for name in batch])
                .on_conflict_do_nothing(index_elements=["name"])
            )

        # Diff names in Python instead of binding every name into NOT IN.
        stale_tags = {
            name: tag_id
            for tag_id, name in await connection.execute(
                select(tags_table.c.id, tags_table.c.name)
            )
            if name not in all_tags
        }

        # Retain dropped tags that are still assigned to data (see tiled).
        retained_tag_ids: set[int] = set()
        if stale_tags:
            existing_table_names = await connection.run_sync(
                lambda sync_connection: set(inspect(sync_connection).get_table_names())
            )
            for assignment_table in ASSIGNMENT_TABLES:
                if assignment_table.name not in existing_table_names:
                    continue
                for batch in _batches(stale_tags.values()):
                    retained_tag_ids.update(
                        (
                            await connection.execute(
                                select(assignment_table.c.tag_id)
                                .distinct()
                                .where(assignment_table.c.tag_id.in_(batch))
                            )
                        ).scalars()
                    )
        if retained_tag_ids:
            retained_tag_names = sorted(
                name
                for name, tag_id in stale_tags.items()
                if tag_id in retained_tag_ids
            )
            warnings.warn(
                "These tags were dropped from the compiled tag definitions but "
                "are still assigned to data, so instead of being deleted they "
                f"are retained with all grants revoked: {retained_tag_names}",
                UserWarning,
            )
            for batch in _batches(retained_tag_ids):
                await connection.execute(
                    update(tags_table)
                    .where(tags_table.c.id.in_(batch))
                    .values(is_public=False)
                )

        # Delete outdated tags and principals; deletes cascade to grants/owners.
        deleted_tag_ids = [
            tag_id for tag_id in stale_tags.values() if tag_id not in retained_tag_ids
        ]
        for batch in _batches(deleted_tag_ids):
            await connection.execute(
                delete(tags_table).where(tags_table.c.id.in_(batch))
            )
        stale_user_ids = [
            user_id
            for user_id, name in await connection.execute(
                select(users_table.c.id, users_table.c.name)
            )
            if name not in all_users
        ]
        for batch in _batches(stale_user_ids):
            await connection.execute(
                delete(users_table).where(users_table.c.id.in_(batch))
            )

        tags_to_id = {
            intern(name): tag_id
            for tag_id, name in await connection.execute(
                select(tags_table.c.id, tags_table.c.name)
            )
        }
        users_to_id = {
            intern(name): user_id
            for user_id, name in await connection.execute(
                select(users_table.c.id, users_table.c.name)
            )
        }
        tags_users_scopes = {
            (tags_to_id[tag], users_to_id[user], scope)
            for tag, users in tags.items()
            for user, user_scopes in users.items()
            for scope in user_scopes
        }
        tag_owners = {
            (tags_to_id[tag], users_to_id[user])
            for tag, users in owners.items()
            for user in users
        }
        existing_tags_users_scopes = {
            tuple(row)
            for row in await connection.execute(
                select(
                    access_grants_table.c.tag_id,
                    access_grants_table.c.principal_id,
                    access_grants_table.c.scope,
                )
            )
        }
        existing_tag_owners = {
            tuple(row)
            for row in await connection.execute(
                select(tag_owners_table.c.tag_id, tag_owners_table.c.principal_id)
            )
        }

        grants_added = tags_users_scopes - existing_tags_users_scopes
        grants_removed = existing_tags_users_scopes - tags_users_scopes
        owners_added = tag_owners - existing_tag_owners
        owners_removed = existing_tag_owners - tag_owners

        for batch in _batches(grants_added):
            await connection.execute(
                insert(access_grants_table),
                [
                    {"tag_id": tag_id, "principal_id": user_id, "scope": scope}
                    for tag_id, user_id, scope in batch
                ],
            )
        for batch in _batches(grants_removed):
            await connection.execute(
                delete(access_grants_table).where(
                    tuple_(
                        access_grants_table.c.tag_id,
                        access_grants_table.c.principal_id,
                        access_grants_table.c.scope,
                    ).in_(batch)
                )
            )
        for batch in _batches(owners_added):
            await connection.execute(
                insert(tag_owners_table),
                [
                    {"tag_id": tag_id, "principal_id": user_id}
                    for tag_id, user_id in batch
                ],
            )
        for batch in _batches(owners_removed):
            await connection.execute(
                delete(tag_owners_table).where(
                    tuple_(
                        tag_owners_table.c.tag_id, tag_owners_table.c.principal_id
                    ).in_(batch)
                )
            )

    logger.info(
        "Wrote access tables in %.1fs: %d tags (%d deleted, %d retained), "
        "%d principals (%d deleted), grants +%d/-%d (%d total), "
        "owners +%d/-%d",
        time.monotonic() - start,
        len(all_tags),
        len(deleted_tag_ids),
        len(retained_tag_ids),
        len(all_users),
        len(stale_user_ids),
        len(grants_added),
        len(grants_removed),
        len(tags_users_scopes),
        len(owners_added),
        len(owners_removed),
    )


@contextmanager
def batched_tag_updates() -> Iterator[None]:
    """Use the batched update inside AccessTagsCompiler.compile()."""
    with mock.patch.object(
        tiled_access_tags, "update_access_tags_tables", update_access_tags_tables
    ):
        yield
