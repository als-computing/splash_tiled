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
