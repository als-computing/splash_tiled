# Access Control: Tags

This package implements tag-based access control for the Tiled catalog. Access to
nodes (arrays, containers) is governed by **tags**. Tag definitions are generated
from ALS User Office data and compiled directly into the Tiled **catalog
database** (Tiled ≥ 0.2.23), where `TagBasedAccessPolicy` reads them at request
time. There is no separate compiled-tags database.

---

## Pipeline

```
User Office APIs ──fetch──▶ user_office.db ──update──▶ Tiled catalog DB
 (ESAFs, proposals,          (SQLite)        │          (access_tags,
  beamline staff)                            │           access_grants, ...)
                                             ▼
               tag_definitions_stub.yaml + generated tags
               (built in memory; optionally dumped to YAML)
```

1. **fetch** pulls ESAFs, proposals and beamline staff into `user_office.db`.
2. **update** generates tag definitions from `user_office.db` plus the static
   template, resolves every group to ORCIDs, and loads a principal tag for
   every user in Tiled's authentication database. It then upserts the result
   into the catalog's access tag tables in a single transaction.

Both steps are implemented in
[`update_tiled.py`](src/splash_tiled/access_control/update_tiled.py).

---

## Definitions

### Role

A named set of Tiled scopes, defined in
[`tag_definitions_stub.yaml`](src/splash_tiled/access_control/tag_definitions_stub.yaml):

| Role | Scopes |
|---|---|
| `facility_user` | `read:data`, `read:metadata` |
| `data_contributor` | read + `write:data`, `write:metadata`, `create:node` |
| `facility_admin` | read + write + `delete:node`, `delete:revision`, `create:node`, `register` |

### Tag

A named set of principals (users, or groups resolved to users) and the role each
holds. A node is tagged by attaching one or more tag names to its access blob; a
principal's scopes on the node are the union of their scopes across its tags.

```yaml
SB-01482-001-raw:
  groups:
    - name: SB-01482-001   # resolved to a list of ORCIDs at compile time
      role: facility_user
```

### Auto-tag

`auto_tags` lists other tags whose grants are **merged into this tag at compile
time**. Every principal of an auto-tag receives the scopes it holds in that
auto-tag on any node carrying this tag. Nothing extra is attached to the node.

```yaml
SB-01482-001-processed:
  auto_tags:
    - name: data_admin       # data admins get their facility_admin scopes here
    - name: 12.3.2-staff     # beamline staff get their scopes here
```

### Tag owner

Principals allowed to *apply* a tag to a node, defined under `tag_owners`. If a
tag has no owners, only Tiled admins can apply it.

### Removed tags

Each update replaces the full set of tag definitions. A tag that disappears from
the generated definitions is deleted from the catalog, unless it is still
assigned to data: then Tiled keeps it, with every grant revoked, so the
assignments survive. If the tag is regenerated later, its grants resume.

---

## Generated tags

### ESAF tags

Each ESAF has a **friendly ID** such as `SB-01482-001`. Two tags are generated
per ESAF:

```yaml
SB-01482-001-raw:
  groups:
    - {name: SB-01482-001, role: facility_user}   # ESAF participants
    - {name: 12.3.2-staff, role: facility_user}   # beamline staff
  auto_tags:
    - name: 12.3.2-staff

SB-01482-001-processed:
  groups:
    - {name: SB-01482-001, role: data_contributor}
    - {name: 12.3.2-staff, role: data_contributor}
  auto_tags:
    - name: data_admin
    - name: 12.3.2-staff
```

Raw data is read-only for participants and staff. Processed data can also be
written by them, and data admins have full access.

### Proposal tags

Each proposal (e.g. `ALS-13362`) gets `<proposal>-raw` and
`<proposal>-processed` tags with the same shape. The proposal group contains
everyone on the proposal plus everyone on any of its ESAFs. Staff of every
beamline the proposal ran on are included.

### Beamline staff tags

Each beamline gets a `<beamline>-staff` tag (e.g. `12.3.2-staff`), populated from
the User Office beamline staff endpoint:

```yaml
12.3.2-staff:
  groups:
    - {name: 12.3.2-staff, role: facility_user}
```

Staff tags can be applied directly to a node, for example for commissioning data
with no ESAF.

### Principal tags

Every user who has logged in to Tiled through the `local` provider gets a
`user:<id>` tag (e.g. `user:bob`) granting that user their role's scopes.
Tagging a node `user:bob` shares it with bob alone. Service principals get
`service:<uuid>` tags.

They are read from Tiled's authentication database (`TILED_AUTHN_URI`) on
every update. A user who has never logged in has no principal yet, so no tag
until the next update after their first login. If the database cannot be
read, Tiled warns and compiles the other tags without them.

### Static / administrative tags

Tags such as `data_admin` are defined in
[`tag_definitions_stub.yaml`](src/splash_tiled/access_control/tag_definitions_stub.yaml)
with named users:

```yaml
data_admin:
  users:
    - name: 0000-0002-1539-0297
      role: facility_admin
```

They are merged into the generated definitions and compiled with them. A
template tag whose name collides with a generated ESAF or proposal tag is
replaced by the generated one.

### Access summary

```
node tagged with SB-01482-001-processed
        │
        ├─ SB-01482-001 group  →  ESAF participants  (data_contributor)
        ├─ 12.3.2-staff group  →  beamline staff     (data_contributor)
        │
        └─ auto_tags merged in at compile time:
               data_admin      →  data admins        (facility_admin)
               12.3.2-staff    →  beamline staff     (facility_user)
```

---

## Running an update

### `update-tiled`

```bash
update-tiled fetch  --all --user-office-db data/user_office.db
update-tiled update --user-office-db data/user_office.db --tiled-config tiled_config/config.yaml
update-tiled sync   --all --user-office-db data/user_office.db --tiled-config tiled_config/config.yaml
```

- The Tiled settings are read from the server's own config (`--tiled-config`,
  or `TILED_CONFIG`; a file or a directory), with `${VAR}` expanded as Tiled
  does. Each can be overridden by an option:

  | Setting | Config key | Option |
  |---|---|---|
  | Catalog database | `catalog.uri` | `--catalog-uri` |
  | Authentication database (read only) | `database.uri` | `--authn-uri` |
  | Provider for `user:<id>` tags | `access_control.args.provider` | `--provider` |
  | Scopes | `access_control.args.scopes` | — (all Tiled scopes if unset) |

- The catalog, authn database and provider are required. If one is neither
  passed nor in the config, or its `${VAR}` is unset, the command errors out.
- `fetch` and `sync` take `--beamline <bl>` (repeatable) or `--all`.
- `sync` leaves the catalog untouched if the fetch fails.
- `update` refuses to run if `user_office.db` does not exist. An empty
  database would delete every generated tag.
- `--generated-yaml <path>` also dumps the generated definitions to YAML,
  for debugging. Nothing is written by default.

Tiled reads tags from the catalog on every request, so changes take effect
without a server restart.

### The `access` CLI

```
access compile all            # fetch from User Office APIs, then compile into Tiled
access compile useroffice     # fetch only (writes user_office.db)
access compile tiled          # compile from an existing user_office.db

access query beamlines
access query proposals [--beamline 12.3.2] [--proposal SB]
access query esaf    [--beamline 12.3.2] [--proposal SB]
access query proposal-members <esaf-friendly-id>
access query beamline-members <beamline>
access query user-proposals   <orcid>
access query user-beamlines   <orcid>
access query tags [<orcid>] [--like '%-raw']
```

- The `user_office.db` path defaults to `tags/user_office.db`
  (`--esaf-db` / `--db-path`, or `USER_OFFICE_DB`).
- `compile tiled` and `compile all` read the Tiled settings like
  `update-tiled` (`--tiled-config` or `TILED_CONFIG`, with the same overrides).
- `query tags` needs the catalog (`--catalog-uri`, or `TILED_CATALOG_URI`).
- `query tags <orcid>` lists that user's tags, scopes and ownership.
- Without an ORCID, `query tags` lists every tag with all granted scopes and
  its owner count.

### Running from a container

The `access-ctl` service in `docker-compose.yaml` has `profiles: [access]`, so it
never starts automatically. Run it on demand:

Compose mounts `tiled_config/config.yaml` and sets `TILED_CONFIG`, plus the
`TILED_CATALOG_URI` and `TILED_AUTHN_URI` the config refers to (the `catalog`
and `authn` databases in the `postgres` service):

```bash
podman-compose run --rm access-ctl compile all
podman-compose run --rm access-ctl query beamline-members 12.3.2
podman-compose run --rm access-ctl query tags 0000-0002-3979-8844
```

The `authn` database is created by
[`postgres/initdb/10-create-authn-db.sh`](postgres/initdb/10-create-authn-db.sh)
when the `postgres-data` volume is first initialized. On an existing volume,
create it once by hand:

```bash
podman-compose exec postgres createdb -U tiled authn
```

### Scheduled sync (`access-worker`)

The `access-worker` service runs
[`scripts/sync_scheduler.py`](scripts/sync_scheduler.py). It runs `update-tiled
sync` once at startup and then on the `SYNC_CRON` schedule. A failed run is
logged and retried on the next schedule.

| Variable | Default | Description |
|---|---|---|
| `SYNC_CRON` | — | Cron expression for automatic sync (required) |
| `BEAMLINES` | `all` | Comma-separated beamline list, or `all` |
| `USER_OFFICE_DB` | `/app/data/user_office.db` | User Office SQLite database |
| `TILED_CONFIG` | — | Tiled server config: catalog, authn database, provider, scopes (required) |
| `TAGS_TEMPLATE` | `/app/src/.../tag_definitions_stub.yaml` | Static tag definitions template |
| `GENERATED_TAGS_YAML` | unset | Debugging: also dump the generated definitions to this YAML file |
| `API_URL` | ESAF API | ESAF API base URL |

---

## Tests

Unit tests in `tests/test_update_tiled.py` compile into a temporary SQLite
catalog. They check the resulting permissions through Tiled's own
`AccessTagsParser` and cover `access query tags`. No network access is needed.

An integration test, `tests/test_user_office_integration.py`, fetches live data
from the User Office API. It compiles that data into a catalog and checks that
the `data_admin` users get their `facility_admin` scopes. It is skipped by
default:

```bash
pixi run pytest -m user_office
# or
pytest -m user_office
```

The test is also skipped if the User Office API is unreachable.
