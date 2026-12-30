"""Local-only synthetic SQLite identity/replay horizon fixture.

No network/listener, actual key material, production credential resolver,
or persistent trusted-clock implementation. Symbolic verified IDs are
fixture inputs, not a real authentication or administration API.
"""
from contextlib import contextmanager
import enum
import hashlib
import hmac
import os
import pathlib
import stat

from operational_collector_fixture import _open_fixture_database, validate_body

# Match tiny synthetic policy-model example, not production configuration.
RECEIPT_TICKS = 2
DEDUP_TICKS = 5
TOMBSTONES_PER_DEVICE = 4
MAX_TICK = (1 << 63) - 1  # SQLite signed INTEGER
_DEVICES = {
    "a-current": "device-a",
    "a-rotated": "device-a",
    "b-current": "device-b",
}
_REVOKED = frozenset(("a-revoked",))
_EXPIRED = frozenset(("a-expired",))


# DDL is a deliberately exact fixed fixture contract. Existing DBs may have
# whitespace differences, but not altered constraints, triggers or indexes.
_SCHEMA = {
    "trusted_clock": """CREATE TABLE trusted_clock (
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        tick INTEGER NOT NULL CHECK(tick>=0),
                        blocked INTEGER NOT NULL CHECK(blocked IN (0,1))
                    )""",
    "namespaced_receipts": """CREATE TABLE namespaced_receipts (
                        device TEXT NOT NULL CHECK(device IN ('device-a','device-b')),
                        batch_id TEXT NOT NULL CHECK(length(batch_id)=36),
                        body BLOB CHECK(body IS NULL OR length(body) BETWEEN 1 AND 1024),
                        digest BLOB NOT NULL CHECK(length(digest)=32),
                        receipt_until INTEGER NOT NULL CHECK(receipt_until>=0),
                        dedup_until INTEGER NOT NULL CHECK(dedup_until>receipt_until),
                        PRIMARY KEY(device,batch_id)
                    ) WITHOUT ROWID""",
}


def verify_schema(db, extra_schema=None):
    actual = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master").fetchall()
    expected = {("table", name, name, " ".join(sql.split()))
                for name, sql in (_SCHEMA | (extra_schema or {})).items()}
    observed = {(kind, name, table, " ".join(sql.split()) if sql is not None else None)
                for kind, name, table, sql in actual}
    if observed != expected or len(actual) != len(expected):
        raise ValueError("unexpected fixture schema")


class Outcome(enum.Enum):
    NEW = "new"
    DUPLICATE_RECEIPT = "duplicate_receipt"
    DUPLICATE_TOMBSTONE = "duplicate_tombstone"
    CONFLICT = "conflict"
    CAPACITY = "capacity"
    UNKNOWN_KEY = "unknown_key"
    REVOKED_KEY = "revoked_key"
    EXPIRED_KEY = "expired_key"
    CLOCK_BLOCKED = "clock_blocked"
    CLOCK_RANGE = "clock_range"
    CLOCK_ADVANCED = "clock_advanced"
    STORAGE_CORRUPT = "storage_corrupt"


def live_receipt_valid(batch_id, body, digest):
    if type(body) is not bytes or type(digest) is not bytes or len(digest) != 32:
        return False
    try:
        if validate_body(body, batch_id) != batch_id:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(hashlib.sha256(body).digest(), digest)


class IdentityStoreFixture:
    """Persist namespaced receipt/tombstone and sticky trusted-time latch.

    A transaction returns only after commit. Existing keys resolve to
    fixed synthetic stable identities; callers cannot supply device IDs.
    Logical body expiry does not prove physical secure erasure.
    """
    extra_schema = {}

    def __init__(self, directory):
        directory = pathlib.Path(directory)
        metadata = directory.lstat()
        if (not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o700
                or metadata.st_uid != os.geteuid()):
            raise ValueError("private owner fixture directory required")
        self.storage_blocked = False
        new_file = not (directory / "identity.sqlite").exists()
        self.path, self.connection = _open_fixture_database(directory, "identity.sqlite")
        try:
            with self._transaction() as db:
                if new_file:
                    # Never treat an existing empty database as a new clock.
                    if db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] != 0:
                        raise ValueError("unexpected fixture schema")
                    for sql in (_SCHEMA | self.extra_schema).values():
                        db.execute(sql)
                    db.execute("INSERT INTO trusted_clock VALUES (1,0,0)")
                verify_schema(db, self.extra_schema)
                if db.execute("SELECT count(*) FROM trusted_clock").fetchone()[0] != 1:
                    raise ValueError("invalid fixture clock")
                if db.execute("""
                    SELECT 1 FROM namespaced_receipts GROUP BY device HAVING count(*)>?
                """, (TOMBSTONES_PER_DEVICE,)).fetchone() is not None:
                    raise ValueError("fixture receipt cap")
        except BaseException:
            self.connection.close()
            raise

    @contextmanager
    def _transaction(self):
        db = self.connection
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    @staticmethod
    def _clock(db):
        return db.execute("SELECT tick,blocked FROM trusted_clock WHERE singleton=1").fetchone()

    def clock(self):
        return self._clock(self.connection)

    def count(self):
        return self.connection.execute("SELECT count(*) FROM namespaced_receipts").fetchone()[0]

    def _block_storage(self):
        # The damaged database cannot be trusted to persist its own incident.
        # This latch is process-local; reopening still needs a full startup
        # integrity check and explicitly authorized recovery in production.
        self.storage_blocked = True
        return Outcome.STORAGE_CORRUPT

    def advance(self, tick):
        """Trusted synthetic admin clock update, not incoming request time."""
        if type(tick) is not int or not 0 <= tick <= MAX_TICK:
            raise ValueError("invalid synthetic clock")
        if self.storage_blocked:
            return Outcome.STORAGE_CORRUPT
        with self._transaction() as db:
            current, blocked = self._clock(db)
            if blocked:
                return Outcome.CLOCK_BLOCKED
            if tick < current:
                # Do not throw and roll back this fail-closed decision.
                db.execute("UPDATE trusted_clock SET blocked=1 WHERE singleton=1")
                return Outcome.CLOCK_BLOCKED
            # Do not erase a corrupt live payload by expiring it into a
            # tombstone. Abort before mutating time or receipts.
            for identifier, body, digest in db.execute(
                "SELECT batch_id,body,digest FROM namespaced_receipts WHERE body IS NOT NULL"
            ):
                if not live_receipt_valid(identifier, body, digest):
                    return self._block_storage()
            db.execute("UPDATE trusted_clock SET tick=? WHERE singleton=1", (tick,))
            db.execute("DELETE FROM namespaced_receipts WHERE dedup_until<=?", (tick,))
            db.execute("UPDATE namespaced_receipts SET body=NULL WHERE receipt_until<=? AND body IS NOT NULL", (tick,))
            return Outcome.CLOCK_ADVANCED

    def accept(self, symbolic_verified_key, batch_id, body):
        """A symbolic already-verified fixture identity, no real auth key."""
        if symbolic_verified_key in _REVOKED:
            return Outcome.REVOKED_KEY
        if symbolic_verified_key in _EXPIRED:
            return Outcome.EXPIRED_KEY
        device = _DEVICES.get(symbolic_verified_key)
        if device is None:
            return Outcome.UNKNOWN_KEY
        batch_id = validate_body(body, batch_id)
        digest = hashlib.sha256(body).digest()
        if self.storage_blocked:
            return Outcome.STORAGE_CORRUPT
        with self._transaction() as db:
            now, blocked = self._clock(db)
            if blocked:
                return Outcome.CLOCK_BLOCKED
            row = db.execute(
                "SELECT body,digest FROM namespaced_receipts WHERE device=? AND batch_id=?",
                (device, batch_id),
            ).fetchone()
            if row is not None:
                if row[0] is not None:
                    if not live_receipt_valid(batch_id, row[0], row[1]):
                        return self._block_storage()
                    return Outcome.DUPLICATE_RECEIPT if row[0] == body else Outcome.CONFLICT
                if type(row[1]) is not bytes or len(row[1]) != 32:
                    return self._block_storage()
                return Outcome.DUPLICATE_TOMBSTONE if hmac.compare_digest(row[1], digest) else Outcome.CONFLICT
            count = db.execute(
                "SELECT count(*) FROM namespaced_receipts WHERE device=?", (device,)
            ).fetchone()[0]
            if count >= TOMBSTONES_PER_DEVICE:
                # Never evict a live tombstone to fit new work.
                return Outcome.CAPACITY
            if now > MAX_TICK - DEDUP_TICKS:
                return Outcome.CLOCK_RANGE
            db.execute("""
                INSERT INTO namespaced_receipts
                (device,batch_id,body,digest,receipt_until,dedup_until)
                VALUES (?,?,?,?,?,?)
            """, (device, batch_id, body, digest, now + RECEIPT_TICKS, now + DEDUP_TICKS))
            return Outcome.NEW

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
