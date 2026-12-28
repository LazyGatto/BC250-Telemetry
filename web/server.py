import http.server
import socketserver
import json
import os

import topology
import overclock
import telemetry

PORT = int(os.environ.get("BC250_WEB_PORT", 8090))
DIRECTORY = os.path.dirname(os.path.abspath(__file__))

# Companion to /run/apu_telemetry.json, written by web/extra_telemetry.py
# (Arctic Fan Controller + nct6686 VRM temps). Merged into each snapshot on
# serve, not by the daemon, so the main C++ daemon stays untouched.
EXTRA_TELEMETRY_PATH = '/run/apu_telemetry_extra.json'


def merge_extra(snapshot, extra):
    # Top-level keys from the extra file add to / override the snapshot.
    # "cooling" is a sub-merge so the main daemon's pump fan_rpm/fan_pwm_pct
    # survive alongside the extra daemon's fan readings under the same key.
    merged = dict(snapshot)
    for key, value in extra.items():
        if key == 'cooling' and isinstance(value, dict):
            cooling = dict(merged.get('cooling') or {})
            cooling.update(value)
            merged[key] = cooling
        else:
            merged[key] = value
    return merged


def read_extra():
    # A missing or corrupt extra file must never take down the main snapshot,
    # so every failure path returns None and the caller serves it unchanged.
    try:
        with open(EXTRA_TELEMETRY_PATH) as source:
            data = json.load(source)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# The only dashboard: v2 (animated board diagram). "/" 302-redirects to
# "/v2/" (see do_GET below). The old BC250_DEFAULT_DASHBOARD env var and the
# v1 fallback are gone — v1 (index.html/app.js/style.css) was removed.
DEFAULT_DASHBOARD = "v2"

class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIRECTORY, **kwargs)

    def end_headers(self):
        # Static files change per release, so never let a client (or a proxy)
        # hold on to a stale copy: the ?v= cache-bust query strings and this
        # header together force a re-fetch every time.
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        super().end_headers()

    def _send_json(self, payload, status=200, *, allow_nan=True):
        # Serialize BEFORE sending headers: if json.dumps raises (e.g. a
        # non-finite value under allow_nan=False), we must not have already
        # committed a 200 with no body. Sending Content-Length also lets
        # clients detect a truncated response.
        try:
            body = json.dumps(payload, allow_nan=allow_nan).encode()
        except ValueError:
            status = 503
            body = json.dumps({'error': 'telemetry contained non-finite values'}).encode()
        self.send_response(status)
        self.send_header('Content-type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # The daemon owns the complete snapshot, including memory telemetry.
        if self.path == '/api/telemetry':
            snapshot = telemetry.read_telemetry()
            # Fold in the extra collector (Arctic fans, nct VRM temps) when it
            # is present and the main snapshot is healthy — a broken main
            # daemon still reports 503 on its own, untouched by extra.
            if 'error' not in snapshot:
                extra = read_extra()
                if extra:
                    snapshot = merge_extra(snapshot, extra)
            # A missing/corrupt snapshot degrades to an error object; report
            # it as 503 so monitoring can tell a broken daemon from a healthy
            # one. The frontend already treats any error body as a failure.
            self._send_json(snapshot, 503 if 'error' in snapshot else 200, allow_nan=False)
        # Core/CU counts: queried fresh per request, not cached — the
        # frontend only calls this once per page load, so there's no need to
        # cache it server-side, and a fresh read means a live WGP/core
        # unlock shows up correctly if the page happens to be reloaded.
        elif self.path == '/api/topology':
            self._send_json(topology.read_topology())
        # Same once-per-page-load cadence as /api/topology — this is config
        # state (an OC file edit, a service (de)activation), not telemetry.
        elif self.path == '/api/overclock':
            self._send_json(overclock.read_overclock())
        elif self.path == '/' and DEFAULT_DASHBOARD == 'v2':
            self.send_response(302)
            self.send_header('Location', '/v2/')
            self.end_headers()
        else:
            # Fall through to serving regular static files (index.html, style.css)
            super().do_GET()

def main():
    print("=========================================")
    print(f" Web server running on port {PORT}")
    print(f" Open in your browser: http://localhost:{PORT}")
    print(f" Default dashboard at \"/\": {DEFAULT_DASHBOARD}")
    print("=========================================")

    # Allow instant server restarts instead of waiting for the kernel to release the port
    socketserver.TCPServer.allow_reuse_address = True
    # Threaded so a slow endpoint (topology/overclock shell out to systemctl)
    # cannot stall the fast /api/telemetry poll for every other client.
    with http.server.ThreadingHTTPServer(("", PORT), Handler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped.")


if __name__ == '__main__':
    main()
