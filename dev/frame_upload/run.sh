#!/usr/bin/env bash
# Start Tiled, Keycloak and Aspire Dashboard if needed, start the proxy and
# frame-uploader, run one simulated scan, then stop the proxy and uploader.
# See README.md.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
work="$here/work"

# Run inside the pixi dev environment, which has Python, Bluesky and the proxy.
if ! command -v bluesky-0MQ-proxy >/dev/null; then
  if [[ -n "${FRAME_UPLOAD_IN_PIXI:-}" ]] || ! command -v pixi >/dev/null; then
    echo "Needs the pixi dev environment: pixi run -e dev try-frame-upload" >&2
    exit 1
  fi
  FRAME_UPLOAD_IN_PIXI=1 exec pixi run --manifest-path "$root/pixi.toml" -e dev \
    "$here/run.sh" "$@"
fi

if docker compose version >/dev/null 2>&1; then
  compose=(docker compose)
else
  compose=(podman-compose)
fi

# Passwords for the services, made up on first use and kept out of git.
env_file="$here/.env"
if [[ ! -f "$env_file" ]]; then
  (
    umask 077
    cat >"$env_file" <<EOF
KEYCLOAK_ADMIN_PASSWORD=$(openssl rand -hex 16)
EOF
  )
fi
set -a
source "$env_file"
set +a
compose+=(-f "$here/docker-compose.yaml" --env-file "$env_file")

if [[ "${1:-}" == "down" ]]; then
  "${compose[@]}" down
  rm -rf "$work"
  exit
fi

wait_for() { # description, url
  echo "Waiting for $1"
  for _ in $(seq 120); do
    curl -sf "$2" >/dev/null && return
    sleep 1
  done
  echo "$1 did not start. Try: ${compose[*]} logs" >&2
  exit 1
}

realm=http://localhost:8180/realms/als
tiled=http://localhost:8010
dashboard=http://localhost:18888
if ! curl -sf "$tiled/api/v1/" >/dev/null || ! curl -sf "$realm" >/dev/null ||
  ! curl -sf "$dashboard/health" >/dev/null; then
  "${compose[@]}" up -d
  wait_for Keycloak "$realm"
  wait_for Tiled "$tiled/api/v1/"
  wait_for "Aspire Dashboard" "$dashboard/health"
fi

# Start clean: a queue left by an earlier run may refer to deleted files.
rm -rf "$work"
mkdir -p "$work"
export PYTHONPATH="$root/src${PYTHONPATH:+:$PYTHONPATH}"
unset TILED_API_KEY

# Send the uploader's traces and metrics to the dashboard. Metrics every 5 s,
# so that a short scan shows up.
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
export OTEL_METRIC_EXPORT_INTERVAL=5000

pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT

bluesky-0MQ-proxy --in-address 127.0.0.1:5577 --out-address 127.0.0.1:5578 \
  >"$work/proxy.log" 2>&1 &
pids+=($!)

TILED_OIDC_TOKEN_URL="$realm/protocol/openid-connect/token" \
TILED_OIDC_CLIENT_ID=frame-uploader \
TILED_OIDC_CLIENT_SECRET=dev-secret \
  python -m splash_tiled.frame_upload.uploader run \
  --zmq-address tcp://127.0.0.1:5578 --queue "$work/queue.db" --tiled-uri "$tiled" \
  >"$work/uploader.log" 2>&1 &
pids+=($!)

echo "Waiting for frame-uploader"
for _ in $(seq 60); do
  grep -q "Listening for documents" "$work/uploader.log" && break
  for pid in "${pids[@]}"; do
    if ! kill -0 "$pid" 2>/dev/null; then
      cat "$work/proxy.log" "$work/uploader.log" >&2
      exit 1
    fi
  done
  sleep 0.5
done

python "$here/simulate_scan.py" --output-dir "$work" "$@"
