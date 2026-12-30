"""
Embedded Range-Request HTTP server for 1-click MapLibre GL JS browser preview from QGIS.

Serves:
- `/viewer/index.html` from the plugin's bundled viewer directory
- `/output/*` from ANY user-selected output directory (containing style.json, *.pmtiles, sprites/, fonts/)
Automatically picks a free localhost port and runs in a daemon thread so QGIS never freezes.
"""

from __future__ import annotations

from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import threading
from typing import Optional
import urllib.parse
import webbrowser

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class _DualRootRangeHandler(SimpleHTTPRequestHandler):
    """Serves /viewer/* from viewer_dir and /output/* from output_dir with HTTP 206 Range support."""

    viewer_dir: str = ""
    output_dir: str = ""

    def translate_path(self, path: str) -> str:
        parsed = urllib.parse.urlsplit(path).path
        clean = urllib.parse.unquote(parsed).lstrip("/")
        if clean.startswith("output/"):
            rel = clean[len("output/") :]
            return os.path.normpath(os.path.join(self.output_dir, *rel.split("/")))
        if clean.startswith("viewer/"):
            rel = clean[len("viewer/") :]
            return os.path.normpath(os.path.join(self.viewer_dir, *rel.split("/")))
        return os.path.normpath(os.path.join(self.viewer_dir, *clean.split("/")))

    def end_headers(self) -> None:
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Range, Origin, Content-Type")
        self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges, ETag")
        super().end_headers()

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.end_headers()

    def send_head(self):
        range_header = self.headers.get("Range")
        if not range_header:
            return super().send_head()

        path = self.translate_path(self.path)
        if os.path.isdir(path) or not os.path.isfile(path):
            return super().send_head()

        m = _RANGE_RE.match(range_header.strip())
        if not m:
            self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "Invalid Range header")
            return None

        file_size = os.path.getsize(path)
        start_str, end_str = m.group(1), m.group(2)
        if start_str == "" and end_str == "":
            self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "Empty Range")
            return None

        if start_str == "":
            start = max(0, file_size - int(end_str))
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str != "" else file_size - 1

        if start >= file_size or end < start:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{file_size}")
            self.end_headers()
            return None

        end = min(end, file_size - 1)
        length = end - start + 1

        f = open(path, "rb")
        f.seek(start)
        self._range_remaining = length

        ctype = self.guess_type(path)
        mtime = os.path.getmtime(path)
        etag = f'"{file_size}-{int(mtime)}"'
        self.send_response(HTTPStatus.PARTIAL_CONTENT)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Content-Length", str(length))
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", self.date_time_string(mtime))
        self.end_headers()
        return f

    def copyfile(self, source, outputfile) -> None:
        remaining = getattr(self, "_range_remaining", None)
        if remaining is None:
            return super().copyfile(source, outputfile)
        self._range_remaining = None
        bufsize = 64 * 1024
        while remaining > 0:
            chunk = source.read(min(bufsize, remaining))
            if not chunk:
                break
            outputfile.write(chunk)
            remaining -= len(chunk)

    def log_message(self, format: str, *args) -> None:
        pass


class EmbeddedPreviewServer:
    """Singleton-style background preview server managed by the QGIS plugin."""

    def __init__(self) -> None:
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.port: Optional[int] = None
        self.current_output_dir: Optional[str] = None

    def start_and_open(self, output_dir: str, viewer_dir: str, open_browser: bool = True) -> str:
        abs_out = os.path.abspath(output_dir)
        abs_viewer = os.path.abspath(viewer_dir)

        with self._lock:
            self._stop_locked()

            handler_cls = type(
                "BoundRangeHandler",
                (_DualRootRangeHandler,),
                {"viewer_dir": abs_viewer, "output_dir": abs_out},
            )
            # Port 0 asks the OS for any available free local port (avoids WinError 10013 conflicts)
            self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            self.port = self._server.server_address[1]
            self.current_output_dir = abs_out

            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="VtpkMergerPreviewServer",
                daemon=True,
            )
            self._thread.start()

        url = f"http://127.0.0.1:{self.port}/viewer/index.html"
        if open_browser:
            webbrowser.open(url)
        return url

    def _stop_locked(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
            self._thread = None
            self.port = None

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()


PREVIEW_SERVER = EmbeddedPreviewServer()
