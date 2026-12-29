"""Host-only synthetic receipt collector. Not an authenticated service.

No executable entrypoint. The caller owns a private temporary directory and
loopback listener. No real diagnostic data, device, or server integration.
"""
import enum
import hashlib
import hmac
import http.server
import json
import pathlib
import sqlite3
import ssl
import uuid

BODY_CAP = 1024
BATCH_CAP = 32
RECEIPT_CAP = 128
PAGE_SIZE = 4096
PAGE_CAP = 128
DB_CAP = PAGE_SIZE * PAGE_CAP
# This is an opening guard, not a filesystem-level journal quota.
JOURNAL_OPEN_CAP = DB_CAP * 4
ACK_HEADER = "x-gpt-mini-batch-id"
AUTH_HEADER = "x-gpt-mini-auth"
AUTH_DOMAIN = b"gpt-mini-operational-auth-v1\nPOST\n/operational-events/v1\n"
EVENTS = frozenset((
    "voice_ready", "voice_unavailable", "alarm_scheduler_unavailable",
    "storage_write_failed",
))


class Acceptance(enum.Enum):
    NEW = "new"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def validate_body(body, key):
    """Validate only the existing typed envelope; preserve exact body bytes."""
    if not isinstance(body, bytes) or not 1 <= len(body) <= BODY_CAP:
        raise ValueError("body size")
    try:
        envelope = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
        if type(envelope) is not dict or set(envelope) != {"batch_id", "events"}:
            raise ValueError("envelope")
        batch_id = envelope["batch_id"]
        if type(batch_id) is not str or len(batch_id) != 36:
            raise ValueError("batch id")
        parsed = uuid.UUID(batch_id)
        if parsed.version != 4 or str(parsed) != batch_id or key != batch_id:
            raise ValueError("batch id")
        events = envelope["events"]
        if type(events) is not list or not 1 <= len(events) <= BATCH_CAP:
            raise ValueError("events")
        if any(type(event) is not str or event not in EVENTS for event in events):
            raise ValueError("events")
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("invalid envelope") from error
    return batch_id


def _open_fixture_database(directory, basename):
    """Shared bounded SQLite opener for dedicated synthetic fixture stores."""
    if basename not in {"receipts.sqlite", "identity.sqlite"}:
        raise ValueError("unknown fixture database")
    directory = pathlib.Path(directory)
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError("private fixture directory required")
    allowed_names = {basename, basename + "-journal"}
    for entry in directory.iterdir():
        if entry.name not in allowed_names or entry.is_symlink() or not entry.is_file():
            raise ValueError("not a fixture directory")
        if entry.name.endswith("-journal") and entry.stat().st_size > JOURNAL_OPEN_CAP:
            raise ValueError("journal oversized")
    path = directory / basename
    if path.exists() and path.stat().st_size > DB_CAP:
        raise ValueError("database oversized")
    db = sqlite3.connect(path, timeout=1, isolation_level=None)
    try:
        db.execute(f"PRAGMA page_size={PAGE_SIZE}")
        if db.execute("PRAGMA page_size").fetchone()[0] != PAGE_SIZE:
            raise ValueError("unexpected page size")
        if db.execute("PRAGMA page_count").fetchone()[0] > PAGE_CAP:
            raise ValueError("database oversized")
        if db.execute(f"PRAGMA max_page_count={PAGE_CAP}").fetchone()[0] != PAGE_CAP:
            raise ValueError("database page limit")
        if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise ValueError("journal mode")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA cache_size=-256")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA journal_size_limit=0")
        return path, db
    except BaseException:
        db.close()
        raise


class ReceiptStore:
    """Single-writer finite receipt history in a private fixture directory.

    The exact accepted body is also the event record: no separate append
    which can duplicate on lost ACK. Oldest accepted receipts are evicted in
    the same transaction as insertion. An expired ID has no guarantee.
    """
    def __init__(self, directory):
        self.path, self.connection = _open_fixture_database(directory, "receipts.sqlite")
        try:
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS receipts (
                    seq INTEGER PRIMARY KEY,
                    batch_id TEXT NOT NULL UNIQUE,
                    body BLOB NOT NULL CHECK(length(body) BETWEEN 1 AND 1024)
                )
            """)
            if self.count() > RECEIPT_CAP:
                raise ValueError("receipt limit")
        except BaseException:
            self.connection.close()
            raise

    def count(self):
        return self.connection.execute("SELECT count(*) FROM receipts").fetchone()[0]

    def accept(self, body, key):
        batch_id = validate_body(body, key)
        db = self.connection
        db.execute("BEGIN IMMEDIATE")
        try:
            existing = db.execute(
                "SELECT body FROM receipts WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if existing is not None:
                result = Acceptance.DUPLICATE if existing[0] == body else Acceptance.CONFLICT
            else:
                # One eviction at most, before insert; transaction rollback
                # restores the previous receipt if insertion/commit fails.
                if self.count() == RECEIPT_CAP:
                    db.execute("DELETE FROM receipts WHERE seq=(SELECT min(seq) FROM receipts)")
                db.execute("INSERT INTO receipts(batch_id, body) VALUES (?,?)", (batch_id, body))
                result = Acceptance.NEW
            db.execute("COMMIT")
            return result
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class CollectorHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(1)

    def log_message(self, *_):
        # Do not print request data or IDs.
        pass

    def _finish(self, status, batch_id=None):
        self.close_connection = True
        self.send_response(status)
        if batch_id is not None:
            self.send_header(ACK_HEADER, batch_id)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _single(self, name):
        values = self.headers.get_all(name, [])
        if len(values) != 1:
            raise ValueError("one header required")
        return values[0]

    def _authorize(self, body, key):
        # Original synthetic unauthenticated fixture, no production listener.
        return True

    def do_POST(self):
        if self.path != "/operational-events/v1":
            self._finish(404)
            return
        try:
            if self.headers.get_all("Transfer-Encoding"):
                raise ValueError("transfer coding not allowed")
            if self._single("Content-Type") != "application/json":
                raise ValueError("content type")
            length_text = self._single("Content-Length")
            if not length_text.isascii() or not length_text.isdecimal() or len(length_text) > 4:
                raise ValueError("length")
            length = int(length_text)
            if length > BODY_CAP:
                self._finish(413)
                return
            if length < 1:
                raise ValueError("length")
            key = self._single("Idempotency-Key")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("truncated body")
            if not self._authorize(body, key):
                self._finish(401)
                return
            result = self.server.store.accept(body, key)
        except ValueError:
            self._finish(400)
            return
        except sqlite3.Error:
            self._finish(503)
            return
        except (TimeoutError, OSError):
            self.close_connection = True
            return
        if result is Acceptance.CONFLICT:
            self._finish(409)
        else:
            # Only reached after COMMIT returned successfully.
            self._finish(204, key)


class LoopbackCollector(http.server.HTTPServer):
    """Local single-thread fixture; no production listener or launch command."""
    def __init__(self, store, handler=CollectorHandler):
        self.store = store
        super().__init__(("127.0.0.1", 0), handler)


class AuthenticatedCollectorHandler(CollectorHandler):
    """Synthetic authentication only; cleartext loopback is not remote TLS."""
    def _authorize(self, body, key):
        # The stdlib can normalize a leading // in self.path. Bind to the
        # exact request-line target as sent by the HTTP/1.1 fixture client.
        if self.requestline != "POST /operational-events/v1 HTTP/1.1":
            return False
        tags = self.headers.get_all(AUTH_HEADER, [])
        if len(tags) != 1 or len(tags[0]) != 64:
            return False
        tag = tags[0]
        if any(char not in "0123456789abcdef" for char in tag):
            return False
        # Exact method/path are fixed by do_POST before this callback.
        # Validate canonical UUID/body before computing authentication; no
        # database transaction or ACK occurs for invalid input.
        try:
            validate_body(body, key)
        except ValueError:
            return False
        mac = hmac.new(self.server.auth_key, digestmod=hashlib.sha256)
        mac.update(AUTH_DOMAIN)
        mac.update(key.encode("ascii"))
        mac.update(b"\n")
        mac.update(body)
        return hmac.compare_digest(mac.hexdigest(), tag)


class AuthenticatedLoopbackCollector(LoopbackCollector):
    """Explicit protected synthetic listener; no unauthenticated handler fallback."""
    def __init__(self, store, key, handler=AuthenticatedCollectorHandler):
        if type(key) is not bytes or len(key) != 32:
            raise ValueError("fixture authentication key must be 32 bytes")
        if not issubclass(handler, AuthenticatedCollectorHandler):
            raise ValueError("authenticated handler required")
        self.auth_key = key
        super().__init__(store, handler)


class TlsAuthenticatedLoopbackCollector(AuthenticatedLoopbackCollector):
    """Synthetic TLS server only, with a bounded local handshake."""
    def __init__(self, store, key, certfile, keyfile, handler=AuthenticatedCollectorHandler):
        self.tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls_context.load_cert_chain(certfile, keyfile)
        super().__init__(store, key, handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(1)
        try:
            return self.tls_context.wrap_socket(connection, server_side=True), address
        except BaseException:
            connection.close()
            raise
