# BC-250 Telemetry Web Monitor

The web frontend for the `apu_telemetry` daemon: a small Python HTTP server
(`server.py`) that reads `/run/apu_telemetry.json` and serves it as raw JSON
plus the dashboard page.

## How it works

1. `apu-telemetry.service` updates `/run/apu_telemetry.json` roughly every
   700 ms.
2. `bc250-web.service` runs `server.py` in the background, waiting for
   requests.
3. On each request, the server either returns that JSON as-is or serves a
   static dashboard file — it never touches the daemon directly.

## Endpoints and dashboards

- `/` — redirect to `/v2/` (the only dashboard).
- `/v2/` — animated board diagram.
- `/api/telemetry` — the raw contents of `/run/apu_telemetry.json`, served
  with CORS enabled.

## Install

Handled automatically by the top-level `./install.sh` (see the main
[README](../README.md)) — it fills in `bc250-web.service`'s user and working
directory, then enables and starts the service.

## Configuration

Set as `Environment=` lines in `/etc/systemd/system/bc250-web.service` by
`install.sh`. Edit the unit and run `sudo systemctl daemon-reload` to change:

- `BC250_WEB_PORT` — port to listen on, default `8090`.

## Checking it's running

```bash
sudo systemctl status bc250-web.service
```

Then open `http://localhost:8090` (or `http://<board-ip>:8090` from another
machine).

## Logs

```bash
journalctl -u bc250-web.service -f
```
