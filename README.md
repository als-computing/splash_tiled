# ALS Tiled

A tiled-based data management system for the Advanced Light Source (ALS).

## Overview

This project provides a specialized Tiled server configuration for managing scientific data at the Advanced Light Source. It builds on the [Tiled](https://github.com/bluesky/tiled) framework to provide efficient data access and management capabilities.

## Features

- Built on the robust Tiled framework
- Docker containerization for easy deployment
- Support for Python 3.13
- Comprehensive CI/CD pipeline with GitHub Actions
- Reproducible development environment managed with [Pixi](https://pixi.sh/)

## Quick Start

### Using Docker

```bash
# Build the Docker image
docker build -t splash_tiled -f Containerfile .

# Run the container
docker run -p 8000:8000 splash_tiled
```

### Local Development

```bash
# Clone the repository
git clone https://github.com/als-computing/splash_tiled.git
cd splash_tiled

# Install and activate the environment
pixi install
pixi shell

# Run tests
pixi run test
```

## Installation

### Requirements

- [Pixi](https://pixi.sh/) (recommended)
- Python 3.13
- Docker (for containerized deployment)

### With Pixi (recommended)

```bash
# Install Pixi if needed
curl -sSf https://pixi.sh/install.sh | bash

# Install all dependencies
pixi install
```

Pixi manages all dependencies (including Python 3.13) and installs the package in editable mode automatically.

## Development

This project uses [Pixi](https://pixi.sh/) for reproducible environments.

### Setup

```bash
# Install Pixi if you don't have it
curl -sSf https://pixi.sh/install.sh | bash

# Install the environment
pixi install

# Start a shell in the environment
pixi shell
```

To update dependencies:
```bash
pixi update
```

### Running Tests

```bash
# Run all tests with coverage
pixi run test

# Or run pytest directly inside a pixi shell
pytest tests/test_specific.py
```

### Code Quality

The project uses Black, isort, flake8, and mypy for code quality.

```bash
pixi run lint      # Check formatting, imports, style, and types
pixi run format    # Auto-format code with black and isort
```

For more, see the [Pixi documentation](https://pixi.sh/docs/).

## Docker

### Building the Image

```bash
docker build -t splash_tiled -f Containerfile .
```

### Running the Container

```bash
# Basic run
docker run -p 8000:8000 splash_tiled

# With environment variables
docker run -p 8000:8000 -e TILED_SERVER_ENABLE_ORIGINS=* splash_tiled

# With volume mounting for data
docker run -p 8000:8000 -v /path/to/data:/data splash_tiled
```

### Developer Compose Stack

`docker-compose.yaml` builds every service from the project `Containerfile`:

- `postgres`: Postgres 17 with two databases: `catalog` (Tiled's catalog,
  including access tags) and `authn` (Tiled's logins and principals)
- `tiled`: the Tiled server
- `access-worker`: fetches User Office data and compiles access tags into
  the catalog on a schedule (see [TAGS.md](TAGS.md))
- `access-ctl`: the `access` CLI, run on demand (`profiles: [access]`)

The `tiled` service reads the passwords for its local users (`alice`, an
admin, and `bob`) from `.env`. Create it from the template and set them:

```bash
cp .env.example .env
```

Start the server and the sync worker:

```bash
docker compose up --build -d tiled access-worker
```

Set the sync schedule and beamlines with the `access-worker` environment
variables in `docker-compose.yaml`:

- `SYNC_CRON` (for example: `*/5 * * * *`)
- `BEAMLINES` (comma-separated list or `all`)

Stop everything:

```bash
docker compose down
```

## CI/CD

The project includes a comprehensive GitHub Actions workflow that:

1. **Linting**: Runs code quality checks (black, isort, flake8, mypy)
2. **Testing**: Executes the test suite with Python 3.13
3. **Building**: Creates Docker images for multiple architectures
4. **Publishing**: Pushes images to GitHub Container Registry

### Workflow Triggers

- Push to `main` or `develop` branches
- Pull requests to `main`
- Release publications

### Container Registry

Docker images are automatically published to:
```
ghcr.io/als-lbl/splash_tiled
```

## Configuration

The application can be configured through environment variables:

- `TILED_SERVER_ENABLE_ORIGINS`: Configure CORS origins
- `PYTHONPATH`: Python module search path

## User Office Sync

`update-tiled` loads ESAFs, proposals and beamline staff from the ALS User
Office into `user_office.db`. It then compiles access tags from that data into
the Tiled catalog, along with a `user:<id>` tag for every user in Tiled's
authentication database:

```bash
update-tiled sync \
   --beamline 7.0.2 \
   --beamline 12.3.2 \
   --user-office-db ./data/user_office.db \
   --tiled-config ./tiled_config/config.yaml
```

The catalog and authentication databases, the provider and the scopes are read
from the Tiled server's config, so they always match the server. The config
reads the database URIs from `TILED_CATALOG_URI` and `TILED_AUTHN_URI`, which
keeps passwords out of the process list. `--catalog-uri`, `--authn-uri` and
`--provider` override the config.

`fetch` and `update` run the two steps separately. `user_office.db` has these
tables:

- `beamline` for sync metadata per beamline
- `user` for PI, experimental lead, participant and staff identities
- `esaf` for the ESAF record itself
- `esaf_user` for user-to-ESAF roles
- `proposal` and `proposal_user` for proposals and their members
- `beamline_staff_user` for beamline staff groups

See [TAGS.md](TAGS.md) for how tags are generated and for the `access` CLI.

## Frame Uploader

`frame-uploader` copies detector frames to Tiled as they are written, so that
workflows do not have to wait for files to be synced to central storage. It is
for Bluesky step scans where each event is one frame.

```
RunEngine -> Publisher -> 0MQ proxy -> frame-uploader -> Tiled
                                             ^
                          areaDetector HDF5 file (local disk)
```

To try it locally with a simulated scan, see
[dev/frame_upload](dev/frame_upload/README.md).

Install it on a beamline machine that can read the HDF5 files at the paths
given in the Bluesky documents:

```bash
pip install "splash_tiled[frame-upload]"
```

Start Bluesky's 0MQ proxy and the uploader, each as its own process. The queue
file must be on a local disk:

```bash
bluesky-0MQ-proxy --in-address 127.0.0.1:5577 --out-address 127.0.0.1:5578

export TILED_API_KEY=...
frame-uploader run \
   --zmq-address tcp://localhost:5578 \
   --queue /var/lib/frame-uploader/queue.db \
   --tiled-uri https://tiled.example.org
```

Then publish documents from the Bluesky session:

```python
from bluesky.callbacks.zmq import Publisher

RE.subscribe(Publisher("localhost:5577"))
```

To log in with a Keycloak service account instead of an API key, unset
`TILED_API_KEY` and set:

```bash
export TILED_OIDC_TOKEN_URL=https://keycloak.example.org/realms/<realm>/protocol/openid-connect/token
export TILED_OIDC_CLIENT_ID=frame-uploader
export TILED_OIDC_CLIENT_SECRET=...
```

The uploader then uses short-lived access tokens and renews them itself. This
needs:

- **Tiled**: `ProxiedOIDCAuthenticator`, set up for the same Keycloak realm.
- **Keycloak client**: client authentication and service accounts turned on.
- **Access token**: `aud` includes the audience set in Tiled, and `scope`
  includes `read:metadata`, `read:data`, `write:metadata`, `write:data` and
  `create:node`. Set `TILED_OIDC_SCOPE` if those are optional scopes of the client.
- **Access tags**: Tiled knows the account by the token's `sub` (a UUID), so tag
  definitions must use that. It needs write access to the container that runs go
  into. For every tag it puts on runs, it must be an owner and have write access.

Requirements:

- **areaDetector**: if one HDF5 file holds the whole scan, turn on SWMR mode in
  the HDF5 plugin and flush every frame. Otherwise frames cannot be read until
  the file is closed. One file per frame works without SWMR.
- **Tiled**: `writable_storage` needs a SQL database as well as a directory,
  because scalar readings are stored as a table.

Keep the uploader running during scans. 0MQ does not store messages, so documents
published while it is down are lost. It then logs an error at the end of the run
if events are missing, and ignores runs whose start it missed. To rule this out,
subscribe `splash_tiled.frame_upload.QueueCallback(queue_path)` to the RunEngine
instead of `Publisher`, on the same machine, and omit `--zmq-address`.

Keep the proxy's ports private to the beamline: anyone who can reach them can
publish documents.

If Tiled is unreachable, documents wait in the queue and uploads resume where
they stopped, including after a restart. A run with another kind of problem,
such as a frame that never becomes readable, is set aside so that later runs
continue. `frame-uploader failed` lists those runs and `frame-uploader retry`
retries them. The HDF5 files must still be there when their frames are sent.

Access tags are read from each run's start document, as one tag or a list of
tags. The field is `tiled_access_tags` unless set with `--access-tags-field` or
`FRAME_UPLOADER_ACCESS_TAGS_FIELD`. It must hold complete tag names, such as
`SB-01482-001-raw`. A run without the field is uploaded without tags, and a
warning is logged. With Tiled's tag policy, only the uploader's own account can
then see it.

### Monitoring

The uploader sends traces and metrics with OpenTelemetry if an OTLP endpoint
(HTTP, usually port 4318) is set. Without one, telemetry is off:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318
export OTEL_RESOURCE_ATTRIBUTES=beamline=7.3.3   # optional, added to everything
```

The other standard `OTEL_*` variables apply. For example, `OTEL_SERVICE_NAME`
(default `frame-uploader`), `OTEL_TRACES_SAMPLER=traceidratio` with
`OTEL_TRACES_SAMPLER_ARG=0.1` to keep a tenth of the traces during fast scans, or
`OTEL_METRICS_EXPORTER=none` to send only traces.

Each queued document becomes a trace named `process <document>`, tagged with
`bluesky.run.uid`. For an event with a frame, it has `wait for frame` and
`upload frame` spans. Metrics, all prefixed `frame_uploader.`:

| Metric | What it shows |
|---|---|
| `queue.lag` | Age of the oldest waiting document: how far behind Tiled is |
| `queue.pending`, `runs.failed` | Documents waiting, and runs set aside |
| `documents.processed` | Writes to Tiled by `outcome`: `ok`, `retry` (Tiled unavailable) or `failed` |
| `documents.received`, `documents.ignored`, `events.missing` | What arrived over 0MQ, and what was lost or refused |
| `document.queue_time` | Time from queued to written in Tiled |
| `frame.wait_time`, `frame.upload_time`, `frame.bytes` | Waiting for the HDF5 file, sending to Tiled, and volume, by stream and data key |

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Run the test suite
5. Submit a pull request

### Code Style

This project follows:
- PEP 8 style guidelines
- Black code formatting
- Import sorting with isort
- Type hints where appropriate

## License

This project is licensed under the MIT License. See the LICENSE file for details.

## Support

For support and questions, please open an issue on the GitHub repository or contact the ALS team at contact@als.lbl.gov.

## Related Projects

- [Tiled](https://github.com/bluesky/tiled) - The underlying framework
- [Bluesky](https://github.com/bluesky/bluesky) - Data acquisition and analysis framework# splash_tiled
