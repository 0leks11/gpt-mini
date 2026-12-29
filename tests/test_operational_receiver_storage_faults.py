"""Synthetic receiver tests for EXTRA, real SQLite locks, corrupted header.

These tests never access existing databases or start a production receiver.
"""
import hashlib
import sqlite3
import tempfile
import unittest
import uuid

from test_operational_receiver_prototype import (
    IdentityStoreFixture, OLD, NEXT, OTHER, ReceiverPrototype, batch, send,
)


def enable_extra(store):
    db = store.connection
    db.execute("PRAGMA synchronous=EXTRA")
    if db.execute("PRAGMA synchronous").fetchone()[0] != 3:
        raise AssertionError("SQLite EXTRA not enabled")
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
        raise AssertionError("rollback DELETE not enabled")


class ReceiverStorageFaultTests(unittest.TestCase):
    def test_extra_read_lock_commit_busy_then_exact_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            first, pending = str(uuid.uuid4()), str(uuid.uuid4())
            first_body, pending_body = batch(first, "voice_ready"), batch(pending, "voice_ready")
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD,)) as server:
                enable_extra(store)
                self.assertEqual(send(server, first, first_body), (204, [first], b""))
                # Separate connection holds a SHARED lock; INSERT may succeed
                # but COMMIT needs EXCLUSIVE. No synthetic trigger.
                reader = sqlite3.connect(store.path, isolation_level=None, timeout=0.1)
                try:
                    reader.execute("BEGIN")
                    self.assertEqual(reader.execute("SELECT COUNT(*) FROM namespaced_receipts").fetchone()[0], 1)
                    # Isolated test deadline shorter than the HTTP client.
                    store.connection.execute("PRAGMA busy_timeout=100")
                    statements = []
                    store.connection.set_trace_callback(
                        lambda sql: statements.append(sql.strip().split()[0].upper())
                    )
                    try:
                        self.assertEqual(send(server, pending, pending_body), (503, [], b""))
                    finally:
                        store.connection.set_trace_callback(None)
                    self.assertIn("INSERT", statements)
                    self.assertIn("COMMIT", statements)
                    self.assertIn("ROLLBACK", statements)
                    self.assertFalse(store.connection.in_transaction)
                    self.assertEqual(reader.execute("SELECT COUNT(*) FROM namespaced_receipts").fetchone()[0], 1)
                finally:
                    reader.close()
                self.assertEqual(store.count(), 1)
                self.assertEqual(send(server, first, first_body), (204, [first], b""))
                self.assertEqual(send(server, pending, pending_body), (204, [pending], b""))
                self.assertEqual(send(server, pending, pending_body), (204, [pending], b""))
                self.assertEqual(store.count(), 2)
                self.assertEqual(store.connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD,)) as server:
                enable_extra(store)  # synchronous applies per connection
                self.assertEqual(send(server, pending, pending_body), (204, [pending], b""))
                self.assertEqual(store.count(), 2)

    def test_corrupt_header_refuses_startup_without_reinitializing(self):
        with tempfile.TemporaryDirectory() as directory:
            first = str(uuid.uuid4())
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD,)) as server:
                enable_extra(store)
                self.assertEqual(send(server, first, batch(first, "voice_ready")), (204, [first], b""))
                path = store.path
            # Corrupt only a fresh synthetic database created by this test.
            with path.open("r+b") as file:
                file.write(b"CORRUPT-FIXTURE!")
            corrupted = path.read_bytes()
            with self.assertRaises(sqlite3.DatabaseError):
                IdentityStoreFixture(directory)
            self.assertEqual(path.read_bytes(), corrupted)
            # No blank replacement DB or listener established.
            self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])


    def test_sqlite_integrity_does_not_prove_accepted_body_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD,)) as server:
                self.assertEqual(send(server, identifier, body), (204, [identifier], b""))
                path = store.path
            raw = path.read_bytes()
            self.assertEqual(raw.count(body), 1)
            # Change only one actual persisted payload byte, not SQLite layout.
            changed = body.replace(b"voice_ready", b"voice_rebdy")
            self.assertEqual(len(body), len(changed))
            offset = raw.index(body)
            with path.open("r+b") as f:
                f.seek(offset)
                f.write(changed)
            with IdentityStoreFixture(directory) as store:
                self.assertEqual(store.connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                stored_body, stored_digest = store.connection.execute(
                    "SELECT body,digest FROM namespaced_receipts WHERE batch_id=?", (identifier,)
                ).fetchone()
                self.assertEqual(stored_body, changed)
                self.assertEqual(stored_digest, hashlib.sha256(body).digest())
                self.assertNotEqual(hashlib.sha256(stored_body).digest(), stored_digest)
                with self.assertRaises(ValueError):
                    ReceiverPrototype(store, (OLD,))
            self.assertEqual(path.read_bytes(), raw[:offset] + changed + raw[offset + len(body):])

    def test_startup_detects_valid_json_body_tampering_and_preserves_tombstones(self):
        with tempfile.TemporaryDirectory() as directory:
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD, NEXT)) as server:
                self.assertEqual(send(server, identifier, body), (204, [identifier], b""))
                # A different valid JSON envelope with the same identifier must
                # fail startup if its persisted digest still belongs to the old body.
                store.connection.execute("UPDATE namespaced_receipts SET body=?",
                                         (batch(identifier, "voice_unavailable"),))
            with IdentityStoreFixture(directory) as store:
                with self.assertRaisesRegex(ValueError, "digest"):
                    ReceiverPrototype(store, (OLD,))
                store.connection.execute("UPDATE namespaced_receipts SET body=?", (body,))
                store.advance(2)
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (NEXT,)) as server:
                self.assertEqual(send(server, identifier, body, key=NEXT), (204, [identifier], b""))
                self.assertEqual(store.count(), 1)



    def test_startup_rejects_missing_primary_key_with_duplicate_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD,)) as server:
                self.assertEqual(send(server, identifier, body), (204, [identifier], b""))
                db = store.connection
                db.execute("ALTER TABLE namespaced_receipts RENAME TO original_receipts")
                db.execute("CREATE TABLE namespaced_receipts AS SELECT * FROM original_receipts")
                db.execute("INSERT INTO namespaced_receipts SELECT * FROM original_receipts")
                db.execute("DROP TABLE original_receipts")
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(store.count(), 2)
                with self.assertRaisesRegex(ValueError, "schema"):
                    ReceiverPrototype(store, (OLD,))
                self.assertFalse(db.in_transaction)
                self.assertEqual(store.count(), 2)

    def test_startup_blocked_clock_remains_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            with IdentityStoreFixture(directory) as store:
                store.advance(2)
                store.advance(1)
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (NEXT,)) as server:
                self.assertEqual(send(server, identifier, body, key=NEXT), (503, [], b""))
                self.assertEqual(store.count(), 0)


    def test_live_digest_corruption_returns_no_ack_and_preserves_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD, NEXT, OTHER)) as server:
                self.assertEqual(send(server, identifier, body), (204, [identifier], b""))
                store.connection.execute("UPDATE namespaced_receipts SET digest=?", (b"x" * 32,))
                self.assertEqual(send(server, identifier, body), (503, [], b""))
                another = str(uuid.uuid4())
                another_body = batch(another, "voice_ready")
                self.assertEqual(send(server, another, another_body, key=OTHER), (503, [], b""))
                self.assertEqual(send(server, another, another_body, key=None), (401, [], b""))
                self.assertTrue(store.storage_blocked)
                self.assertEqual(store.advance(2).value, "storage_corrupt")
                self.assertEqual(store.clock(), (0, 0))
                self.assertEqual(store.connection.execute("SELECT body FROM namespaced_receipts").fetchone()[0], body)
                self.assertEqual(store.count(), 1)


    def test_startup_rejects_altered_table_without_duplicate_or_data_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD,)) as server:
                self.assertEqual(send(server, identifier, body), (204, [identifier], b""))
                db = store.connection
                db.execute("ALTER TABLE namespaced_receipts RENAME TO original_receipts")
                db.execute("CREATE TABLE namespaced_receipts AS SELECT * FROM original_receipts")
                db.execute("DROP TABLE original_receipts")
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(store.count(), 1)
                with self.assertRaisesRegex(ValueError, "schema"):
                    ReceiverPrototype(store, (OLD,))
                path = store.path
            before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, "schema"):
                IdentityStoreFixture(directory)
            self.assertEqual(path.read_bytes(), before)

    def test_startup_refuses_unexpected_trigger_even_with_valid_rows(self):
        with tempfile.TemporaryDirectory() as directory, IdentityStoreFixture(directory) as store:
            store.connection.execute("""
                CREATE TRIGGER unexpected AFTER INSERT ON namespaced_receipts
                BEGIN SELECT 1; END
            """)
            with self.assertRaisesRegex(ValueError, "schema"):
                ReceiverPrototype(store, (OLD,))
            self.assertFalse(store.connection.in_transaction)
            self.assertEqual(store.count(), 0)


if __name__ == "__main__":
    unittest.main()
