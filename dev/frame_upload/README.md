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
