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

- `tiled`: the Tiled server, with its catalog at `./data/catalog.db`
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

## Beamline Adapters

Beamline-specific Tiled adapters live in `src/splash_tiled/bl<NNN>/adapters/`. Each beamline
has a pip extra for its file-format dependencies, and its mimetypes are mapped in
`tiled_config/config.yaml`.

| Beamline | Extra | File types | Adapter |
|---|---|---|---|
| 7.3.3 (SAXS/WAXS) | `bl733` | `.edf`, `.gb` | `EDFAdapter`, `GeneralBinaryPilatus2MAdapter` |
| 11.0.1.2 (RSoXS) | `bl11012` | `.fits`, numbered `.fits` series | `FITSAdapter`, `FITSSequenceAdapter` |

```bash
pip install -e ".[bl733,bl11012]"
```

### Registering BL11.0.1.2 data

The `bl11012` extra requires Tiled 0.2.15 or later.

BL11.0.1.2 writes one FITS file per frame (`<scan>-00000.fits`, `<scan>-00001.fits`, ...).
To register each scan as one `(frames, rows, cols)` array, the way Tiled groups TIFF
sequences, pass the FITS walker to `tiled register`. Register each data directory under its
own prefix below `/bl11012`:

```bash
tiled register <server> /path/to/2016-03-13 \
  --prefix /bl11012/2016-03-13 \
  --api-key "$TILED_API_KEY" \
  --verbose \
  --walker splash_tiled.bl11012.adapters.fits:group_fits_sequences \
  --ext '.fits=application/fits' \
  --adapter 'application/fits=splash_tiled.bl11012.adapters.fits:FITSAdapter' \
  --adapter 'multipart/related;type=application/fits=splash_tiled.bl11012.adapters.fits:FITSSequenceAdapter'
```

**Each run replaces everything under its `--prefix`.** `tiled register` deletes the
prefix's existing entries, then registers what is in the directory now. The files on disk
are never modified. In practice:

- Re-running the command for a directory refreshes it. Scans or frames removed from disk
  disappear from the catalog.
- Directories registered under different prefixes (`/bl11012/2016-03-13` and
  `/bl11012/2016-03-14`) do not affect each other.
- Registering into a shared parent prefix such as `/bl11012` removes every directory
  registered below it. Without `--prefix`, the target is the catalog root, so **the whole
  catalog, including other beamlines, is replaced.**

How scans are registered:

- **Grouping.** As in Tiled's TIFF grouping, files named `<name><digits>.fits` that share
  `<name>` become one sequence node (`JB_D20_32272-00001.fits`, `scan_00001.fits`). Frames
  are ordered by number, so `scan-2` comes before `scan-10`; ties such as `scan-1` and
  `scan-01` are ordered by file name. The exception is a number that is an acquisition
  time, MMDDhhmmss: those files are grouped only if the scan sidecar `<name>AI.txt` is in
  the same directory. Snapshots (`Captured Image 0313174921.fits`) have no sidecar, so each
  is registered as its own node with `FITSAdapter`, like every other FITS file without a
  trailing number. Without `--walker`, every frame becomes its own 2-D node instead.
- **Keys.** Sequence keys follow Tiled's TIFF grouping (`JB_D20_32272-00001.fits` gives
  `JB_D20_32272-`), except that trailing whitespace is removed, because Tiled's web UI
  cannot open a key that ends in a space. Single files keep their name without the
  extension (`Captured Image 0313174921`).
- **Metadata.** Values that are the same in every frame are stored once; values that change
  (energy, polarization, timestamps) are listed per frame under `frames`. Card comments,
  which carry the units (`[eV] Motor`), are under `comments`. Each frame's `Izeros` table is
  under `frames.extensions.Izeros.data`, with its row count under `rows` when that varies.
- **Unreadable frames.** If any frame of a scan cannot be read, the whole scan is skipped
  rather than registered with a gap. With `--verbose`, the log shows each grouped and
  skipped scan.

## User Office Sync

`update-tiled` loads ESAFs, proposals and beamline staff from the ALS User
Office into `user_office.db`. It then compiles access tags from that data into
the Tiled catalog:

```bash
update-tiled sync \
   --beamline 7.0.2 \
   --beamline 12.3.2 \
   --user-office-db ./data/user_office.db \
   --catalog-uri ./data/catalog.db
```

`fetch` and `update` run the two steps separately. `user_office.db` has these
tables:

- `beamline` for sync metadata per beamline
- `user` for PI, experimental lead, participant and staff identities
- `esaf` for the ESAF record itself
- `esaf_user` for user-to-ESAF roles
- `proposal` and `proposal_user` for proposals and their members
- `beamline_staff_user` for beamline staff groups

See [TAGS.md](TAGS.md) for how tags are generated and for the `access` CLI.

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
