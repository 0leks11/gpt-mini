"""Synthetic HTTP integration of exact client HMAC and the SQLite horizon."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import http.client
import json
import pathlib
import sys
import tempfile
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "telemetry-fixtures")]

from operational_identity_store_fixture import IdentityStoreFixture
from operational_receiver_prototype import FixtureKey, ReceiverPrototype

PATH = "/operational-events/v1"
OLD = FixtureKey("a-current", b"a" * 32, 0, 4)
NEXT = FixtureKey("a-rotated", b"r" * 32, 2, 20)
OTHER = FixtureKey("b-current", b"b" * 32, 0, 20)


def batch(batch_id, *events):
    return json.dumps({"batch_id": batch_id, "events": events}, separators=(",", ":")).encode()


def send(server, batch_id, body, key=OLD, tag=None, method="POST", path=PATH, **extra):
    # Independent expression of the Rust wire framing; no server signer.
    if tag is None and key is not None:
        message = f"gpt-mini-operational-auth-v1\n{method}\n{path}\n{batch_id}\n".encode() + body
        tag = hmac.new(key.secret, message, hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "Idempotency-Key": batch_id, **extra}
    if tag is not None:
        headers["X-GPT-Mini-Auth"] = tag

    def request():
        conn = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.headers.get_all("X-GPT-Mini-Batch-Id", []), response.read()
        finally:
            conn.close()

    server.timeout = 2
    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(request)
        server.handle_request()
        return result.result(timeout=3)


class ReceiverTests(unittest.TestCase):
    def test_authentication_and_exact_framing_before_writes(self):
        with tempfile.TemporaryDirectory() as directory, IdentityStoreFixture(directory) as store:
            id1 = str(uuid.uuid4())
            body = batch(id1, "voice_ready")
            signature = hmac.digest(
                OLD.secret, f"gpt-mini-operational-auth-v1\nPOST\n{PATH}\n{id1}\n".encode() + body,
                "sha256",
            ).hex()
            with ReceiverPrototype(store, (OLD, NEXT)) as server:
                cases = [
                    (401, {"key": None}),
                    (401, {"tag": signature.upper()}),
                    (401, {"tag": "0" * 64}),
                    (401, {"key": OTHER}),
                    (401, {"key": NEXT}),
                    (404, {"path": PATH + "?extra", "tag": signature}),
                    (400, {"path": "/" + PATH, "tag": signature}),
                    (501, {"method": "GET", "tag": signature}),
                    (400, {"Content-Encoding": "gzip"}),
                    (400, {"Transfer-Encoding": "chunked"}),
                    (401, {"x-gpt-mini-auth": signature}),
                    (417, {"Expect": "100-continue"}),
                ]
                for status, kwargs in cases:
                    with self.subTest(status=status, headers=list(kwargs)):
                        self.assertEqual(send(server, id1, body, **kwargs), (status, [], b""))
                self.assertEqual(send(server, id1, batch(id1, "voice_unavailable"), tag=signature),
                                 (401, [], b""))
                self.assertEqual(send(server, str(uuid.uuid4()), body, tag=signature), (401, [], b""))
                self.assertEqual(store.count(), 0)
                self.assertEqual(send(server, id1, body, tag=signature), (204, [id1], b""))

    def test_signed_invalid_type_shape_and_size_have_no_ack(self):
        with tempfile.TemporaryDirectory() as directory, IdentityStoreFixture(directory) as store:
            id1 = str(uuid.uuid4())
            with ReceiverPrototype(store, (OLD,)) as server:
                for body in (
                    batch(id1), batch(id1, "unknown"), batch(id1, {"text": "synthetic"}),
                    batch(id1, *("voice_ready",) * 33), b"\xff",
                    batch(str(uuid.uuid4()), "voice_ready"), b"{}",
                    b'{"batch_id":"' + id1.encode() + b'","events":[],"events":["voice_ready"]}',
                ):
                    self.assertEqual(send(server, id1, body), (400, [], b""))
                self.assertEqual(send(server, id1, b"x" * 1025), (413, [], b""))
                self.assertEqual(send(server, id1, batch(id1, "voice_ready"),
                                      **{"Content-Type": "text/plain"}), (400, [], b""))
                self.assertEqual(store.count(), 0)

    def test_durable_idempotency_conflict_rotation_and_device_isolation(self):
        id1 = str(uuid.uuid4())
        body = batch(id1, "voice_ready")
        changed = batch(id1, "storage_write_failed")
        with tempfile.TemporaryDirectory() as directory:
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD, NEXT, OTHER)) as server:
                self.assertEqual(send(server, id1, body), (204, [id1], b""))
                self.assertEqual(send(server, id1, changed, key=OTHER), (204, [id1], b""))
                self.assertEqual(store.count(), 2)
                store.advance(2)
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD, NEXT, OTHER)) as server:
                self.assertEqual(send(server, id1, body, key=NEXT), (204, [id1], b""))
                self.assertEqual(send(server, id1, changed, key=NEXT), (409, [], b""))
                self.assertEqual(send(server, id1, changed, key=OTHER), (204, [id1], b""))
                store.advance(4)
                self.assertEqual(send(server, id1, body), (401, [], b""))
                self.assertEqual(store.count(), 2)
            revoked = FixtureKey(NEXT.slot, NEXT.secret, 2, 20, revoked=True)
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (revoked, OTHER)) as server:
                self.assertEqual(send(server, id1, body, key=NEXT), (401, [], b""))
                self.assertEqual(store.count(), 2)

    def test_capacity_and_clock_refusal_never_ack_uncommitted_batch(self):
        with tempfile.TemporaryDirectory() as directory, IdentityStoreFixture(directory) as store:
            ids = [str(uuid.uuid4()) for _ in range(5)]
            with ReceiverPrototype(store, (OLD, NEXT)) as server:
                for id1 in ids[:4]:
                    self.assertEqual(send(server, id1, batch(id1, "voice_ready")), (204, [id1], b""))
                self.assertEqual(send(server, ids[4], batch(ids[4], "voice_ready")), (503, [], b""))
                self.assertEqual(send(server, ids[0], batch(ids[0], "voice_ready")), (204, [ids[0]], b""))
                self.assertEqual(store.count(), 4)
                store.advance(5)
                self.assertEqual(store.count(), 0)
                self.assertEqual(send(server, ids[4], batch(ids[4], "voice_ready"), key=NEXT),
                                 (204, [ids[4]], b""))
                store.advance(4)
                self.assertEqual(send(server, ids[4], batch(ids[4], "voice_ready"), key=NEXT),
                                 (503, [], b""))

    def test_sqlite_write_refusal_never_emits_ack(self):
        with tempfile.TemporaryDirectory() as directory, IdentityStoreFixture(directory) as store:
            id1 = str(uuid.uuid4())
            body = batch(id1, "storage_write_failed")
            with ReceiverPrototype(store, (OLD,)) as server:
                # Inject a write fault only after the exact startup schema gate.
                store.connection.execute("""
                    CREATE TRIGGER fixture_write_refusal BEFORE INSERT ON namespaced_receipts
                    BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END
                """)
                self.assertEqual(send(server, id1, body), (503, [], b""))
                self.assertEqual(store.count(), 0)
                store.connection.execute("DROP TRIGGER fixture_write_refusal")
                self.assertEqual(send(server, id1, body), (204, [id1], b""))
                self.assertEqual(store.count(), 1)

    def test_sqlite_page_exhaustion_preserves_receipts_and_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            first = str(uuid.uuid4())
            first_body = batch(first, "voice_ready")
            pending = str(uuid.uuid4())
            pending_body = batch(pending, *("alarm_scheduler_unavailable",) * 32)
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD, OTHER)) as server:
                self.assertEqual(send(server, first, first_body), (204, [first], b""))
                db = store.connection
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                original_cap = db.execute("PRAGMA max_page_count").fetchone()[0]
                self.assertEqual(db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0], pages)
                # A near-limit valid envelope requires another SQLite page; no
                # synthetic trigger or monkey-patched database failure.
                self.assertEqual(send(server, pending, pending_body, key=OTHER), (503, [], b""))
                self.assertEqual(store.count(), 1)
                self.assertEqual(send(server, first, first_body), (204, [first], b""))
                self.assertEqual(store.count(), 1)
                self.assertEqual(db.execute(f"PRAGMA max_page_count={original_cap}").fetchone()[0], original_cap)
                self.assertEqual(send(server, pending, pending_body, key=OTHER), (204, [pending], b""))
                self.assertEqual(send(server, pending, pending_body, key=OTHER), (204, [pending], b""))
                self.assertEqual(store.count(), 2)
            with IdentityStoreFixture(directory) as reopened, ReceiverPrototype(reopened, (OLD, OTHER)) as server:
                self.assertEqual(send(server, first, first_body), (204, [first], b""))
                self.assertEqual(send(server, pending, pending_body, key=OTHER), (204, [pending], b""))
                self.assertEqual(reopened.count(), 2)

    def test_bad_or_ambiguous_key_sets_refused_before_listener(self):
        with tempfile.TemporaryDirectory() as directory, IdentityStoreFixture(directory) as store:
            for keys in ((), (OLD, OLD), (OLD, FixtureKey("b-current", OLD.secret, 0, 20)),
                         (FixtureKey("b-current", b"x", 0, 20),),
                         (FixtureKey("b-current", OTHER.secret, 5, 5),)):
                with self.assertRaisesRegex(ValueError, "invalid synthetic key set"):
                    ReceiverPrototype(store, keys)
