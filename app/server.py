#!/usr/bin/env python3
"""The HTTP server: `python3 server.py`. Stdlib only (ThreadingHTTPServer, one thread per connection).

It maps a method and path to a command of gpsync.py (ROUTES), reads the query string and a form body into one dict of
parameters, and sends back what the handler stored with `emit`. Requests are logged as `METHOD /path STATUS`, without
the query string, because the access token travels there. The front page's successful refreshes are not logged.

HOST (default 0.0.0.0) is the address to listen on. With GPSYNC_EXIT_ON_STDIN_EOF=1 the server ends its jobs and exits when
its standard input closes: the desktop app holds the other end, so this also happens if the app dies.

At start it fails the jobs a previous container left half-done and sweeps expired files; a thread then sweeps every
10 minutes (a container can stay up for months).
"""
import os
import signal
import socketserver
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

import gpsync

ROUTES = [  # (method, path, command)
    ("GET", "/", "index"),
    ("POST", "/get", "start"),
    ("GET", "/get", "start"),
    ("GET", "/job", "job"),
    ("POST", "/stop", "stop"),
    ("POST", "/delete", "delete"),
    ("POST", "/make", "make"),
    ("POST", "/delete-all", "delete-all"),
    ("POST", "/api/jobs", "api-create"),
    ("GET", "/api/get", "api-create"),
    ("GET", "/api/jobs", "api-list"),
    ("GET", "/api/job", "api-job"),
    ("DELETE", "/api/job", "api-delete"),
    ("POST", "/api/job/stop", "api-stop"),
    ("POST", "/api/job/stems", "api-retry-stems"),
    ("POST", "/api/job/make", "api-make"),
    ("POST", "/api/job/stem-upload", "api-stem-upload"),
    ("POST", "/api/job/custom-stems", "api-custom-stems"),
    ("GET", "/custom", "custom"),
    ("POST", "/custom", "custom-start"),
    ("GET", "/api/job/file", "api-file"),
    ("GET", "/api/search", "api-search"),
    ("GET", "/api/audio", "api-audio"),
    ("GET", "/openapi.json", "openapi"),
    ("GET", "/opensearch.xml", "opensearch"),
    ("GET", "/healthz", "health"),
]
BY_ROUTE = {(m, p): c for m, p, c in ROUTES}
PATHS = {p for _, p, _ in ROUTES}
MAX_BODY = 64 * 1024   # a form is a few hundred bytes
FORM = "application/x-www-form-urlencoded"
SWEEP_EVERY = 600      # seconds


def parse_params(query, body="", content_type=""):
    """Query-string values and, for a form body, its values. The first value of a name wins, and the body comes first."""
    params = {}
    pairs = parse_qsl(body, keep_blank_values=True) if content_type.split(";")[0].strip().lower() == FORM else []
    for k, v in pairs + parse_qsl(query, keep_blank_values=True):
        params.setdefault(k, v)
    return params


class Upload:
    """A request body that is read as it arrives: `length` bytes, `left` of them still to come."""

    def __init__(self, stream, length):
        self.stream, self.length, self.left = stream, length, length

    def read(self, size):
        chunk = self.stream.read(min(size, self.left)) if self.left else b""
        self.left -= len(chunk)
        return chunk


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"   # on Windows this would let two servers share a port

    def server_bind(self):
        # HTTPServer's own looks up the host's name (socket.getfqdn) before it listens, which nothing here uses and which
        # takes half a minute on a Mac whose reverse DNS does not answer.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60   # an idle or stalled client does not hold a thread for ever
    server_version = "gpsync"
    sys_version = ""

    def log_request(self, code="-", size="-"):
        if code == 200 and self.headers.get("X-Poll"):
            return   # the front page asks every few seconds, which would bury everything else
        print(f"{self.command} {urlsplit(self.path).path} {code}", file=sys.stderr, flush=True)

    def log_message(self, fmt, *args):   # protocol errors
        print(fmt % args, file=sys.stderr, flush=True)

    def send_plain(self, status, text, extra=()):
        body = text.encode()
        self.send_response(status)
        for line in ("Content-Type: text/plain; charset=utf-8", f"Content-Length: {len(body)}", *extra):
            self.send_header(*line.split(": ", 1))
        self.end_headers()
        self.wfile.write(body)

    def handle_request(self):
        url = urlsplit(self.path)
        raw = self.headers.get("Content-Length", "0")
        length = int(raw) if raw.isdigit() else -1
        command = BY_ROUTE.get((self.command, url.path))
        upload = None
        if command == gpsync.UPLOAD_COMMAND and 0 <= length <= gpsync.MAX_UPLOAD:
            upload, body = Upload(self.rfile, length), ""   # a file: the handler streams it to disk
        elif length < 0 or length > MAX_BODY:
            self.close_connection = True   # the body is not read, so the connection cannot be reused
            return self.send_plain(413, "Request body too large.", ["Connection: close"])
        else:
            body = self.rfile.read(length).decode("utf-8", "replace") if length else ""   # always read it, for keep-alive
        if not command:
            if url.path in PATHS:
                allow = ", ".join(sorted({m for m, p, _ in ROUTES if p == url.path}))
                return self.send_plain(405, "Method not allowed.", [f"Allow: {allow}"])
            return self.send_plain(404, "Not found.")
        params = parse_params(url.query, body, self.headers.get("Content-Type", ""))
        try:
            status, lines, payload = gpsync.dispatch(command, params, dict(self.headers.items()), upload)
        except (ConnectionError, TimeoutError):
            raise
        except Exception:
            traceback.print_exc()
            self.close_connection = self.close_connection or bool(upload and upload.left)
            return self.send_plain(500, "Internal error.")
        if upload and upload.left:   # refused: the rest of the file is not read
            self.close_connection = True
            lines = [*lines, "Connection: close"]
        self.send_response(status)
        for line in lines:
            self.send_header(*line.split(": ", 1))
        self.end_headers()
        if isinstance(payload, bytes):
            self.wfile.write(payload)
        else:   # a file: stream it
            with open(payload, "rb") as f:
                while chunk := f.read(1 << 20):
                    self.wfile.write(chunk)

    def do_any(self):
        try:
            self.handle_request()
        except (ConnectionError, TimeoutError):
            self.close_connection = True   # the client went away

    do_GET = do_POST = do_DELETE = do_any


def sweep_forever():
    while True:
        time.sleep(SWEEP_EVERY)
        try:
            gpsync.sweep()
        except Exception:
            traceback.print_exc()


def make_server(port, host="0.0.0.0"):
    return Server((host, port), Handler)


def main():
    gpsync.JOBS.mkdir(parents=True, exist_ok=True)
    gpsync.recover()   # fail jobs a previous container left unfinished
    gpsync.sweep()
    threading.Thread(target=sweep_forever, daemon=True).start()
    if threading.current_thread() is threading.main_thread():   # not on Android, where the app runs this on a thread
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "0.0.0.0")
    server = make_server(port, host)
    if os.environ.get("GPSYNC_EXIT_ON_STDIN_EOF") == "1":
        threading.Thread(target=exit_on_eof, args=(server,), daemon=True).start()
    print(f"listening on {host}:{port}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    finally:
        if os.environ.get("GPSYNC_EXIT_ON_STDIN_EOF") == "1":
            gpsync.stop_runners()


def exit_on_eof(server):
    while sys.stdin.buffer.read(4096):
        pass
    server.shutdown()


if __name__ == "__main__":
    main()
