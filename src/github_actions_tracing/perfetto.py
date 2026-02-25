"""Local server for opening Perfetto traces in the browser.

Serves a small HTML page that opens Perfetto UI in a new tab and
transfers the trace data via postMessage. The server shuts down
automatically once the trace has been sent.
"""

import threading
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

_OPENER_HTML = (Path(__file__).parent / "perfetto_opener.html").read_text()


def open_in_perfetto(trace_bytes: bytes, title: str):
    """Start a local HTTP server and open a trace in Perfetto UI.

    Serves three endpoints:
    - GET /        — the opener HTML page
    - GET /trace   — the raw trace bytes
    - POST /shutdown — triggers server shutdown (used by navigator.sendBeacon)

    The server blocks until shutdown is triggered by the browser page.
    """
    html = _OPENER_HTML.replace("{{TRACE_TITLE}}", title).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/trace":
                self._respond(200, trace_bytes, "application/octet-stream")
            else:
                self._respond(200, html, "text/html")

        def do_POST(self):
            if self.path == "/shutdown":
                self._respond(200, b"")
                threading.Thread(target=self.server.shutdown, daemon=True).start()

        def _respond(self, code, body, content_type=None):
            """Send a complete HTTP response."""
            self.send_response(code)
            if content_type:
                self.send_header("Content-Type", content_type)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    print(f"Opening http://127.0.0.1:{port} — click the button to send the trace to Perfetto UI")
    webbrowser.open(f"http://127.0.0.1:{port}")
    server.serve_forever()
    server.server_close()
