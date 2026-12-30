"""Opt-in loopback prototype composing the existing synthetic receiver fixtures.

Requires the standalone scripts/telemetry-fixtures directory on PYTHONPATH. There is
no entry point, real key loader, or listener until explicitly constructed.
One thread owns the listener and store, including fixture clock advances.
"""
from dataclasses import dataclass
import hashlib
import hmac
import re
import sqlite3
import uuid

from operational_collector_fixture import (
    AUTH_DOMAIN, AUTH_HEADER, BODY_CAP, CollectorHandler, LoopbackCollector, validate_body,
)
from operational_identity_store_fixture import (
    DEDUP_TICKS, RECEIPT_TICKS, TOMBSTONES_PER_DEVICE, IdentityStoreFixture, MAX_TICK, Outcome, verify_schema,
)


def verify_startup_integrity(store):
    """Check bounded synthetic persisted invariants before accepting traffic.

    A tombstone has no original payload, so its digest cannot be independently
    rederived. This is accidental-corruption detection, not authenticity proof.
    """
    db = store.connection
    # A single read snapshot also prevents an external reader/admin connection
    # from advancing the clock between the clock and receipt queries.
    db.execute("BEGIN")
    try:
        _verify_startup_snapshot(db, store.extra_schema)
    finally:
        db.execute("ROLLBACK")


def _verify_startup_snapshot(db, extra_schema):
    verify_schema(db, extra_schema)
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("fixture database structure invalid")
    clock = db.execute("SELECT singleton,tick,blocked FROM trusted_clock").fetchall()
    if len(clock) != 1:
        raise ValueError("fixture clock invalid")
    singleton, tick, blocked = clock[0]
    if (type(singleton) is not int or singleton != 1 or type(tick) is not int or not 0 <= tick <= MAX_TICK
            or type(blocked) is not int or blocked not in (0, 1)):
        raise ValueError("fixture clock invalid")
    counts = {}
    seen = set()
    allowed_devices = frozenset(("device-a", "device-b"))
    rows = db.execute("""
        SELECT device,batch_id,body,digest,receipt_until,dedup_until
        FROM namespaced_receipts LIMIT ?
    """, (len(allowed_devices) * TOMBSTONES_PER_DEVICE + 1,))
    for device, identifier, body, digest, receipt_until, dedup_until in rows:
        counts[device] = counts.get(device, 0) + 1
        try:
            valid_id = str(uuid.UUID(identifier)) == identifier
        except (ValueError, TypeError, AttributeError):
            valid_id = False
        if (device not in allowed_devices or not valid_id
                or (device, identifier) in seen
                or counts[device] > TOMBSTONES_PER_DEVICE
                or type(digest) is not bytes or len(digest) != 32
                or type(receipt_until) is not int or type(dedup_until) is not int
                or receipt_until < RECEIPT_TICKS
                or dedup_until - receipt_until != DEDUP_TICKS - RECEIPT_TICKS
                or not tick < dedup_until <= MAX_TICK
                or receipt_until - RECEIPT_TICKS > tick
                or (body is None) != (receipt_until <= tick)):
            raise ValueError("fixture receipt invariant invalid")
        seen.add((device, identifier))
        if body is not None:
            if type(body) is not bytes or validate_body(body, identifier) != identifier:
                raise ValueError("fixture receipt body invalid")
            if not hmac.compare_digest(hashlib.sha256(body).digest(), digest):
                raise ValueError("fixture receipt digest invalid")



@dataclass(frozen=True, repr=False)
class FixtureKey:
    slot: str
    secret: bytes
    not_before: int
    expires_at: int
    revoked: bool = False


class ReceiverHandler(CollectorHandler):
    def send_error(self, code, *_args, **_kwargs):
        # BaseHTTPRequestHandler can echo request-controlled data in errors.
        self._finish(code)

    def handle_expect_100(self):
        self._finish(417)
        return False

    def do_POST(self):
        if self.path != "/operational-events/v1":
            self._finish(404)
            return
        if self.requestline != "POST /operational-events/v1 HTTP/1.1":
            self._finish(400)
            return
        try:
            if any(name in self.headers for name in ("Transfer-Encoding", "Content-Encoding")):
                raise ValueError
            if self._single("Content-Type") != "application/json":
                raise ValueError
            length_text = self._single("Content-Length")
            if re.fullmatch(r"[0-9]{1,4}", length_text) is None or int(length_text) == 0:
                raise ValueError
            length = int(length_text)
            if length > BODY_CAP:
                self._finish(413)
                return
            batch_id = self._single("Idempotency-Key")
            if re.fullmatch(r"[0-9a-f-]{36}", batch_id) is None:
                raise ValueError
            tags = self.headers.get_all(AUTH_HEADER, [])
            if len(tags) != 1 or re.fullmatch(r"[0-9a-f]{64}", tags[0]) is None:
                self._finish(401)
                return
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            status = self.server._submit(batch_id, body, tags[0])
            self._finish(status, batch_id if status == 204 else None)
        except ValueError:
            self._finish(400)
        except sqlite3.Error:
            self._finish(503)
        except OSError:
            self.close_connection = True


class ReceiverPrototype(LoopbackCollector):
    """Fixed loopback listener with a bounded, immutable synthetic key set.

    The current client sends no key ID. Check every configured slot, including
    inactive ones, and accept only an eligible match. The two fixture devices
    have distinct namespaces; two A slots model a bounded rotation overlap.
    """

    def __init__(self, store, keys):
        if not isinstance(store, IdentityStoreFixture):
            raise ValueError("synthetic identity store required")
        if type(keys) not in (list, tuple) or not 1 <= len(keys) <= 3:
            raise ValueError("invalid synthetic key set")
        slots = set()
        secrets = set()
        for key in keys:
            if (type(key) is not FixtureKey
                    or key.slot not in ("a-current", "a-rotated", "b-current")
                    or type(key.secret) is not bytes or len(key.secret) != 32
                    or type(key.not_before) is not int or type(key.expires_at) is not int
                    or not 0 <= key.not_before < key.expires_at <= MAX_TICK
                    or type(key.revoked) is not bool
                    or key.slot in slots or key.secret in secrets):
                raise ValueError("invalid synthetic key set")
            slots.add(key.slot)
            secrets.add(key.secret)
        verify_startup_integrity(store)
        self._keys = tuple(keys)
        super().__init__(store, ReceiverHandler)

    def handle_error(self, *_):
        # The prototype has no request or exception logging.
        pass

    def _submit(self, batch_id, body, tag):
        received = bytes.fromhex(tag)
        message = AUTH_DOMAIN + batch_id.encode("ascii") + b"\n" + body
        now, blocked = self.store.clock()
        slot = None
        for key in self._keys:
            expected = hmac.digest(key.secret, message, "sha256")
            matched = hmac.compare_digest(expected, received)
            if matched and not key.revoked and key.not_before <= now < key.expires_at:
                slot = key.slot
        if slot is None:
            return 401
        if blocked:
            return 503
        outcome = self.store.accept(slot, batch_id, body)
        if outcome in (Outcome.NEW, Outcome.DUPLICATE_RECEIPT, Outcome.DUPLICATE_TOMBSTONE):
            return 204
        if outcome is Outcome.CONFLICT:
            return 409
        return 503
