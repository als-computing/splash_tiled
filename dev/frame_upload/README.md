# Try frame-uploader locally

Runs a simulated scan through the whole chain, with real Tiled, Keycloak and
Bluesky, and shows the uploader's traces and metrics in Aspire Dashboard:

```
h5 file -> RunEngine -> 0MQ proxy -> frame-uploader -> Tiled
                                       |        |
                               (login) |        | (traces, metrics)
                                  Keycloak    Aspire Dashboard
```

From the repository root, with Docker or Podman running:

```bash
pixi run -e dev try-frame-upload                          # made-up 30 MB frames
pixi run -e dev try-frame-upload /path/to/scan.h5         # your frames
pixi run -e dev try-frame-upload scan.h5 --dataset /entry/data/data --frames 10 --exposure 0.5
pixi run -e dev try-frame-upload down                     # remove everything
```

It prints how long each frame took to appear in Tiled, checks every pixel, and
prints a link to the images. The services keep running between scans, so
only the first one is slow to start. Your file is only read; frames are copied
one at a time into a new file in `work/`, which is emptied on every run.

| | |
|---|---|
| Tiled | <http://localhost:8010> (no login needed to browse) |
| Keycloak | <http://localhost:8180> (user `admin`) |
| Aspire Dashboard | <http://localhost:18888>: the uploader's traces and metrics, until it stops |
| Keycloak password | `.env` here, made up by the first run and not committed |
| Logs | `work/uploader.log`, `work/proxy.log` |

Access tokens last one minute here, so a longer scan also tests renewal. Access
tags are not tested: this Tiled has no access policy.

## Without containers

Every piece can also run as a plain process, each in its own terminal, from the
repository root. Use this to try the uploader against a Tiled server you
already have, or to run it in a debugger.

**1. Tiled.** Skip this if you have a server to use. Otherwise start a
throwaway one, whose data is deleted when it stops. The API key must be
letters and digits only:

```bash
export TILED_API_KEY=$(openssl rand -hex 16)
pixi run -e dev tiled serve catalog --temp --api-key $TILED_API_KEY --port 8020
```

**2. Bluesky's 0MQ proxy:**

```bash
pixi run -e dev bluesky-0MQ-proxy --in-address 127.0.0.1:5577 --out-address 127.0.0.1:5578
```

**3. The uploader**, with the same `TILED_API_KEY`:

```bash
export TILED_API_KEY=...
mkdir -p /tmp/frame-uploader
pixi run -e dev frame-uploader run \
   --zmq-address tcp://127.0.0.1:5578 \
   --queue /tmp/frame-uploader/queue.db \
   --tiled-uri http://localhost:8020
```

The queue must be on a local disk. Delete it to start afresh: a queue left by
an earlier run may refer to files that are gone.

**4. A simulated scan**, with the same `TILED_API_KEY` (it reads the frames
back from Tiled to check them):

```bash
export TILED_API_KEY=...
pixi run -e dev python dev/frame_upload/simulate_scan.py \
   --output-dir /tmp/frame-uploader --tiled-uri http://localhost:8020 \
   --frames 3 --exposure 0.3
```

Stop each with Ctrl-C. Documents not yet uploaded stay in the queue for the
next start.

To use another Tiled server, give its address as `--tiled-uri` to the uploader
and the scan, and an API key for it in `TILED_API_KEY`. Add `--tiled-path` if
runs must go into a container other than the root. If the server has an access
policy, simulated runs have no access tags, so only the uploader's own account
can see them.

To see traces and metrics, set `OTEL_EXPORTER_OTLP_ENDPOINT` for the uploader
to an OTLP receiver, such as the Aspire Dashboard above
(`http://localhost:4318`).
