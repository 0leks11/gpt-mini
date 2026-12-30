"""Synthetic single-owner SQLite/control-directory witness; no entry point."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

from operational_identity_store_fixture import IdentityStoreFixture, MAX_TICK, TOMBSTONES_PER_DEVICE

WITNESS = "checkpoint"
STAGING = "checkpoint.next"
CONTROL_BYTES = 256
RECEIPT_LIMIT = 2 * TOMBSTONES_PER_DEVICE


class WitnessError(sqlite3.OperationalError):
    """Ambiguous or inconsistent checkpoint; refuse service and ACK."""


def _encode(value):
    return json.dumps(value, separators=(",", ":")).encode("ascii")


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


class WitnessedStore(IdentityStoreFixture):
    """Require an exact control checkpoint; never auto-promote a newer DB."""

    extra_schema = {"checkpoint": """CREATE TABLE checkpoint (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        generation INTEGER NOT NULL CHECK(generation>=0),
        chain TEXT NOT NULL CHECK(length(chain)=64)
    )"""}

    def __init__(self, data, control, *, initialize=False):
        control = Path(control)
        self.control = os.open(control, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self._confirmed = None
        self._incident = False
        try:
            metadata = os.fstat(self.control)
            if stat.S_IMODE(metadata.st_mode) != 0o700 or metadata.st_uid != os.geteuid():
                raise WitnessError("private control directory required")
            if os.path.samefile(data, control):
                raise WitnessError("separate fixture directories required")
            fcntl.flock(self.control, fcntl.LOCK_EX | fcntl.LOCK_NB)
            entries = set(os.listdir(self.control))
            database_exists = (Path(data) / "identity.sqlite").exists()
            if initialize:
                if entries or database_exists:
                    raise WitnessError("initialization requires fresh storage")
            elif entries != {WITNESS} or not database_exists:
                raise WitnessError("incomplete checkpoint pair")
            super().__init__(data)
            try:
                self.connection.execute("PRAGMA synchronous=EXTRA")
                if self.connection.execute("PRAGMA synchronous").fetchone() != (3,):
                    raise WitnessError("EXTRA sync required")
                if initialize:
                    tick, state = self._snapshot(self.connection)
                    self.connection.execute(
                        "INSERT INTO checkpoint VALUES (1,0,?)",
                        (_digest(["genesis", os.urandom(32).hex(), state]),),
                    )
                    self._publish(self._checkpoint(self.connection))
                self._confirmed = self._checkpoint(self.connection)
                self._check_control(sync=True)
            except BaseException:
                super().close()
                raise
        except BaseException:
            os.close(self.control)
            raise

    def _snapshot(self, db):
        tick, blocked = self._clock(db)
        rows = db.execute("""
            SELECT device,batch_id,body,digest,receipt_until,dedup_until
            FROM namespaced_receipts ORDER BY device,batch_id LIMIT ?
        """, (RECEIPT_LIMIT + 1,)).fetchall()
        if len(rows) > RECEIPT_LIMIT:
            raise WitnessError("fixture receipt cap")
        receipts = [
            (device, identifier, None if body is None else hashlib.sha256(body).hexdigest(),
             digest.hex(), receipt_until, dedup_until)
            for device, identifier, body, digest, receipt_until, dedup_until in rows
        ]
        return tick, _digest(["state-v1", tick, blocked, receipts])

    def _checkpoint(self, db):
        row = db.execute("SELECT generation,chain FROM checkpoint WHERE singleton=1").fetchone()
        if row is None:
            raise WitnessError("missing database generation")
        tick, state = self._snapshot(db)
        generation, chain = row
        return ["witness-v1", generation, tick, state, chain]

    def _check_control(self, *, sync=False):
        if set(os.listdir(self.control)) != {WITNESS}:
            raise WitnessError("unexpected control entries")
        fd = os.open(WITNESS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.control)
        with os.fdopen(fd, "rb") as source:
            metadata = os.fstat(source.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                    or source.read(CONTROL_BYTES + 1) != _encode(self._confirmed)):
                raise WitnessError("checkpoint mismatch")
            if sync:
                os.fsync(source.fileno())
        if sync:
            os.fsync(self.control)

    def _publish(self, checkpoint):
        payload = _encode(checkpoint)
        if len(payload) > CONTROL_BYTES:
            raise WitnessError("checkpoint exceeds control budget")
        fd = os.open(STAGING, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.control)
        with os.fdopen(fd, "wb") as target:
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
        os.replace(STAGING, WITNESS, src_dir_fd=self.control, dst_dir_fd=self.control)
        os.fsync(self.control)

    @contextmanager
    def _transaction(self):
        if self._confirmed is None:
            # The base constructor is the only unguarded transaction.
            with super()._transaction() as db:
                yield db
            return
        if self._incident:
            raise WitnessError("checkpoint incident")
        try:
            self._check_control()
            candidate = self._confirmed
            with super()._transaction() as db:
                if self._checkpoint(db) != self._confirmed:
                    raise WitnessError("database rollback or divergence")
                yield db
                tick, state = self._snapshot(db)
                if state != self._confirmed[3]:
                    generation = self._confirmed[1] + 1
                    if generation > MAX_TICK:
                        raise WitnessError("generation exhausted")
                    chain = _digest(["transition-v1", self._confirmed[4], generation, tick, state])
                    db.execute("UPDATE checkpoint SET generation=?,chain=? WHERE singleton=1",
                               (generation, chain))
                    candidate = ["witness-v1", generation, tick, state, chain]
            if candidate != self._confirmed:
                self._publish(candidate)
                self._confirmed = candidate
        except (OSError, sqlite3.Error):
            self._incident = True
            raise WitnessError("checkpoint operation failed") from None

    def close(self):
        try:
            super().close()
        finally:
            os.close(self.control)
