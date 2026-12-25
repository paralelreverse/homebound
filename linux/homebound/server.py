"""HTTPS API (TLS, certificate pinned by the phone) and the UDP discovery responder."""

from __future__ import annotations

import json
import logging
import os
import re
import select
import socket
import ssl
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import APP_NAME
from .certgen import server_ssl_context
from .core import ApiError
from .crypt import Damaged, SealedReader
from .link import LinkError
from .storage import StorageError

log = logging.getLogger("homebound.server")

MAX_JSON = 32 << 20
_SHA = r"(?P<sha>[0-9a-f]{64})"
_UID = r"(?P<uid>[A-Za-z0-9_-]{8,40})"
_DEV = r"(?P<source>[0-9a-f]{16})"
_TID = r"(?P<tid>[A-Za-z0-9_-]{16})"

# (method, regex, handler name, needs auth)
ROUTES = [
    ("GET", r"/api/v1/hello", "hello", False),
    ("POST", r"/api/v1/pair", "pair", False),
    ("GET", r"/api/v1/status", "status", True),
    ("POST", r"/api/v1/session/start", "session_start", True),
    ("POST", r"/api/v1/session/finish", "session_finish", True),
    ("POST", r"/api/v1/files/check", "files_check", True),
    ("POST", r"/api/v1/files/deleted", "files_deleted", True),
    ("GET", r"/api/v1/files/lost", "files_lost", True),
    ("GET", r"/api/v1/files/known", "files_known", True),
    ("POST", r"/api/v1/uploads", "upload_create", True),
    ("GET", rf"/api/v1/uploads/{_UID}", "upload_status", True),
    ("PUT", rf"/api/v1/uploads/{_UID}", "upload_data", True),
    ("POST", rf"/api/v1/uploads/{_UID}/complete", "upload_complete", True),
    ("GET", r"/api/v1/transcodes", "transcodes", True),
    ("GET", rf"/api/v1/transcodes/{_SHA}/download", "transcode_download", True),
    ("POST", rf"/api/v1/transcodes/{_SHA}/replaced", "transcode_replaced", True),
    ("POST", rf"/api/v1/transcodes/{_SHA}/discard", "transcode_discard", True),
    ("GET", r"/api/v1/restore/sources", "restore_sources", True),
    ("GET", rf"/api/v1/restore/{_DEV}/manifest", "restore_manifest", True),
    ("GET", rf"/api/v1/restore/{_DEV}/browse", "restore_browse", True),
    ("GET", rf"/api/v1/restore/{_DEV}/file", "restore_file", True),
    ("GET", r"/api/v1/link/stream", "link_stream", True),
    ("POST", r"/api/v1/link/events", "link_events", True),
    ("POST", r"/api/v1/link/transfers", "link_announce", True),
    ("PUT", rf"/api/v1/link/transfers/{_TID}", "link_receive", True),
    ("GET", rf"/api/v1/link/transfers/{_TID}", "link_download", True),
    ("POST", rf"/api/v1/link/transfers/{_TID}/result", "link_result", True),
]
_COMPILED = [(m, re.compile(p + r"/?$"), h, a) for m, p, h, a in ROUTES]


class DriveError(ConnectionError):
    """Reading a file failed after a part of it was sent: all we can do is to close the connection."""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = APP_NAME
    sys_version = ""
    timeout = 300  # seconds of socket inactivity

    # ------------------------------------------------------------ plumbing
    def log_message(self, fmt, *args):  # noqa: D401 - route to logging
        log.debug("%s %s", self.client_address[0], fmt % args)

    @property
    def core(self):
        return self.server.core

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def _dispatch(self, method: str):
        path = self.path.split("?", 1)[0]
        self._body_read = False
        self._consumed = 0
        try:
            for m, rx, name, auth in _COMPILED:
                match = rx.match(path)
                if match and m == method:
                    dev = self.core.authenticate(self.headers.get("Authorization"),
                                                 self.client_address[0]) if auth else None
                    getattr(self, "h_" + name)(dev, **match.groupdict())
                    return
            raise ApiError(404, "not_found")
        except ApiError as e:
            self._drain_or_close()
            self._json({"error": e.code, "message": e.message, **e.extra}, e.status)
        except StorageError as e:
            self._drain_or_close()
            self._json({"error": "storage_unavailable", "message": str(e)}, 507)
        except LinkError as e:
            self._drain_or_close()
            self._json({"error": "link", "message": str(e)}, 409)
        except (ConnectionError, TimeoutError, ssl.SSLError):  # the phone left, which is nothing special
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            log.exception("request failed")
            self.core.events.log(f"Server error on {method} {path}: {e}", "error")
            self._drain_or_close()
            self._json({"error": "internal", "message": str(e)}, 500)

    def _drain_or_close(self):
        """After an error the request body may be partly unread.  A small rest is read and dropped
        (closing with unread data makes some systems reset the connection before the phone sees
        the answer); otherwise the connection is not reused."""
        if getattr(self, "_body_read", False):
            return
        rest = int(self.headers.get("Content-Length") or 0) - getattr(self, "_consumed", 0)
        if rest <= 0:
            return
        if rest <= 1 << 20:
            try:
                self.rfile.read(rest)
                self._body_read = True
                return
            except OSError:
                pass
        self.close_connection = True

    def _counted(self):
        """The request body stream, counting what the handler reads from it."""
        handler, raw = self, self.rfile

        class Counted:
            def read(self, n=-1):
                b = raw.read(n)
                handler._consumed += len(b)
                return b
        return Counted()

    def _json(self, obj, status: int = 200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _query(self) -> dict:
        return dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))

    def _send_file(self, path, stored: bool = True):
        """Stream a file, honouring "Range: bytes=N-" so interrupted downloads resume, and "bytes=N-M" for a part.
        stored: it belongs to the backup, where files can be encrypted."""
        try:
            f = self.core.vault.open(path) if stored else open(path, "rb")
        except Damaged as e:  # the phone tries again, and gets another copy then
            self.close_connection = True
            raise DriveError(str(e)) from None
        except OSError:
            raise ApiError(404, "file_missing", "The file is missing from the backup drive.") from None
        with f:
            self._send_open_file(f, f.size if isinstance(f, SealedReader) else os.fstat(f.fileno()).st_size)

    def _send_open_file(self, f, size: int):
        start, end = 0, size
        m = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", "").strip())
        if m:
            start = int(m.group(1))
            if start >= size and size > 0:
                raise ApiError(416, "bad_range")
            if m.group(2):
                end = max(start, min(size, int(m.group(2)) + 1))
        partial = start > 0 or end < size
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(end - start))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end - 1}/{size}")
        self.end_headers()
        f.seek(start)
        while True:
            try:
                chunk = f.read(1 << 20 if end == size else min(1 << 20, end - f.tell()))
            except OSError as e:  # the drive, not the connection
                self.close_connection = True
                raise DriveError(str(e)) from None
            if not chunk:
                break
            self.wfile.write(chunk)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_JSON:
            raise ApiError(413, "too_large")
        raw = self.rfile.read(length) if length else b""
        self._body_read = True
        if not raw:
            return {}
        try:
            obj = json.loads(raw)
        except ValueError:
            raise ApiError(400, "bad_json") from None
        if not isinstance(obj, dict):
            raise ApiError(400, "bad_json")
        return obj

    # ------------------------------------------------------------ handlers
    def h_hello(self, dev):
        self._json(self.core.hello())

    def h_pair(self, dev):
        self._json(self.core.pair(self._body(), self.client_address[0]))

    def h_status(self, dev):
        self._json(self.core.device_status(dev))

    def h_session_start(self, dev):
        self._json(self.core.session_start(dev, self._body()))

    def h_session_finish(self, dev):
        self._json(self.core.session_finish(dev, self._body()))

    def h_files_check(self, dev):
        self._json(self.core.check_files(dev, self._body().get("files", [])))

    def h_files_deleted(self, dev):
        self._json(self.core.mark_deleted(dev, self._body().get("paths", [])))

    def h_files_lost(self, dev):
        self._json(self.core.lost_files(dev, self._query().get("after", "")))

    def h_files_known(self, dev):
        self._json(self.core.known_files(dev, self._query().get("after", "")))

    def h_upload_create(self, dev):
        self._json(self.core.create_upload(dev, self._body()))

    def h_upload_status(self, dev, uid):
        up = self.core.get_upload(dev, uid)
        self.core.take_over_upload(uid)  # a phone that asks isn't sending (any more)
        part = self.core.upload_part_path(up)
        self._json({"id": uid, "offset": self.core.upload_size(up, part), "size": up["size"]})

    def h_upload_data(self, dev, uid):
        self.core.get_upload(dev, uid)
        try:
            offset = int(self.headers.get("X-Upload-Offset", "0"))
            length = int(self.headers["Content-Length"])
        except (TypeError, ValueError, KeyError):
            raise ApiError(400, "bad_request", "X-Upload-Offset and Content-Length are required") from None
        with self.core.receiving_upload(uid, self.connection):
            up = self.core.get_upload(dev, uid)  # it may have been completed in the meantime
            new_size = self.core.write_upload(dev, up, offset, length, self._counted())
            self._body_read = True
        self._json({"offset": new_size})

    def h_upload_complete(self, dev, uid):
        self._body()
        self._json(self.core.complete_upload(dev, uid))

    def h_transcodes(self, dev):
        self._json(self.core.transcodes_for(dev))

    def h_transcode_download(self, dev, sha):
        self._send_file(self.core.transcode_output(dev, sha))

    def h_transcode_replaced(self, dev, sha):
        self._body()
        self._json(self.core.transcode_finished(dev, sha, replaced=True))

    def h_transcode_discard(self, dev, sha):
        self._body()
        self._json(self.core.transcode_finished(dev, sha, replaced=False))

    def h_restore_sources(self, dev):
        self._json(self.core.restore_sources(dev))

    def h_restore_manifest(self, dev, source):
        q = self._query()
        cats = [c for c in q.get("categories", "").split(",") if c]
        try:
            limit = int(q.get("limit", 2000))
        except ValueError:
            limit = 2000
        self._json(self.core.restore_manifest(dev, source, cats, q.get("after", ""), limit,
                                              include_deleted=q.get("deleted") == "1"))

    def h_restore_browse(self, dev, source):
        q = self._query()
        try:
            offset, limit = int(q.get("offset", 0)), int(q.get("limit", 500))
        except ValueError:
            raise ApiError(400, "bad_request", "offset and limit must be numbers") from None
        self._json(self.core.restore_browse(dev, source, q.get("path", ""), q.get("search", ""), q.get("deleted") == "1",
                                            [c for c in q.get("categories", "").split(",") if c], offset, limit))

    def h_restore_file(self, dev, source):
        q = self._query()
        if not q.get("path"):
            raise ApiError(400, "bad_request", "path is required")
        small = q.get("small") == "1"
        def find():
            return self.core.restore_file(dev, source, q["path"], small, verify=q.get("verify") == "1")
        file = find()
        if not file.exists():  # it was encrypted this moment, and has another name now
            file = find()
        try:
            self._send_file(file)
        except DriveError:
            if not small:
                self.core.restore_read_failed(source, q["path"])
            raise

    # ---------------------------------------------------------- phone link
    def _link(self):
        if not self.core.link.enabled:
            raise ApiError(503, "link_off", "The desktop app is not running on this PC.")
        return self.core.link

    def h_link_stream(self, dev):
        """Stays open: one JSON message per line, chunked, until either side goes away."""
        # The phone sends nothing more on this connection, so "something to read" means that it closed it.
        messages = self._link().stream(dev, gone=lambda: bool(select.select([self.connection], [], [], 0)[0]))
        self.close_connection = True
        # Notice within a minute when the phone left without saying goodbye.
        for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3), ("TCP_USER_TIMEOUT", 30000)):
            if hasattr(socket, name):
                self.connection.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for msg in messages:
                line = json.dumps(msg).encode() + b"\n"
                self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        except OSError:  # the phone is gone
            pass
        finally:
            messages.close()

    def h_link_events(self, dev):
        events = self._body().get("events")
        self._link().handle(dev, events if isinstance(events, list) else [])
        self._json({"ok": True})

    def h_link_announce(self, dev):
        b = self._body()
        self._json({"id": self._link().announce(dev, b.get("name"), b.get("size"))["id"]})

    def h_link_receive(self, dev, tid):
        try:
            length = int(self.headers["Content-Length"])
        except (TypeError, ValueError, KeyError):
            raise ApiError(400, "bad_request", "Content-Length is required") from None
        self._link().receive(dev, tid, length, self._counted())
        self._body_read = True
        self._json({"ok": True})

    def h_link_download(self, dev, tid):
        link = self._link()
        t = link.outgoing(dev, tid)
        try:
            self._send_file(Path(t["path"]), stored=t.get("stored", False))
        except OSError:  # nobody will report the result any more
            link.interrupted(t)
            raise

    def h_link_result(self, dev, tid):
        self._link().file_result(dev, tid, str(self._body().get("error") or ""))
        self._json({"ok": True})


class HomeboundHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, addr, core, ssl_ctx: ssl.SSLContext):
        self.core = core
        self.ssl_ctx = ssl_ctx
        super().__init__(addr, Handler)

    def finish_request(self, request, client_address):
        # TLS handshake runs in the per-connection thread, so a slow or
        # malicious client can't block the accept loop.
        request.settimeout(20)
        try:
            tls = self.ssl_ctx.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        try:
            self.RequestHandlerClass(tls, client_address, self)
        except (ssl.SSLError, OSError, ConnectionError):
            pass
        finally:
            try:
                tls.close()
            except OSError:
                pass


def start_https_server(core, port: int) -> HomeboundHTTPServer:
    ctx = server_ssl_context(core.cert_path, core.key_path)
    srv = HomeboundHTTPServer(("0.0.0.0", port), core, ctx)
    t = threading.Thread(target=srv.serve_forever, name="homebound-https", daemon=True)
    t.start()
    return srv


class DiscoveryResponder(threading.Thread):
    """Answers UDP broadcasts from paired phones looking for this PC.

    Phone sends:  {"t": "homebound-discover", "server_id": "<id>"}
    We answer:    {"t": "homebound-here", "server_id": ..., "name": ..., "port": ...}
    The phone then connects with TLS and checks the pinned certificate, so a
    spoofed answer can't do more than waste a connection attempt.
    """

    def __init__(self, core, port: int):
        super().__init__(name="homebound-discovery", daemon=True)
        self.core = core
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", port))
        self.sock.settimeout(1.0)
        self.stopping = False

    def stop(self):
        self.stopping = True

    def run(self):
        while not self.stopping:
            try:
                data, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                msg = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(msg, dict) or msg.get("t") != "homebound-discover":
                continue
            sid = self.core.config.get("server_id")
            if msg.get("server_id") not in (None, sid):
                continue
            reply = {"t": "homebound-here", "server_id": sid, "name": self.core.config.get("server_name"),
                     "port": self.core.config.get("port")}
            try:
                self.sock.sendto(json.dumps(reply).encode(), addr)
            except OSError:
                pass
        self.sock.close()
