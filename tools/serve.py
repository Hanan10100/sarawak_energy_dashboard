#!/usr/bin/env python3
"""Tiny local web server for the dashboard (standard library only).

    python tools/serve.py            -> http://localhost:8000/
    python tools/serve.py 8080       -> http://localhost:8080/   (custom port)

Why not `python -m http.server`?  The map asks for vector tiles everywhere; where a tile has no
features there is no file.  This server answers those requests with an empty tile (HTTP 200) instead
of 404 so the browser console stays clean, and it sets the right content types / cache headers.
"""
import http.server
import socketserver
import sys
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      '.pbf': 'application/x-protobuf', '.bin': 'application/octet-stream',
                      '.json': 'application/json', '.js': 'text/javascript', '.css': 'text/css',
                      '.geojson': 'application/geo+json'}

    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def do_GET(self):
        p = Path(self.translate_path(self.path.split('?', 1)[0]))
        if self.path.split('?', 1)[0].endswith('.pbf') and not p.exists():
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-protobuf')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        super().do_GET()

    def end_headers(self):
        # "no-cache" = always revalidate (cheap 304 on localhost) so a rebuilt dataset shows up immediately
        self.send_header('Cache-Control', 'no-cache')
        super().end_headers()

    def log_message(self, fmt, *args):
        if len(args) > 1 and str(args[1]).startswith(('4', '5')):
            super().log_message(fmt, *args)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    for p in range(port, port + 20):
        try:
            srv = Server(('127.0.0.1', p), Handler)
            break
        except OSError:
            continue
    else:
        raise SystemExit('No free port found')
    url = f'http://localhost:{p}/'
    print(f'Sarawak Energy Dashboard running at {url}   (Ctrl+C to stop)')
    if '--no-browser' not in sys.argv:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')
