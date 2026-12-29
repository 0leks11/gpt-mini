"""Finite model of receiver ACK ordering and rollback refusal, host-only.

A witness is a conservative committed prefix, not a report of which responses
the client received. No real persistence, transport or production is modeled.
"""
from collections import deque
from dataclasses import dataclass, replace
import hashlib
import json
import unittest

A, B, C = "receipt A", "receipt B", "different receipt"
LIMIT = 2


def witness_for(rows):
    return len(rows), hashlib.sha256(
        json.dumps(rows, separators=(",", ":")).encode()
    ).hexdigest()


def preserves_witness(rows, witness):
    n, digest = witness
    return len(rows) >= n and witness_for(rows[:n]) == (n, digest)


@dataclass(frozen=True)
class State:
    database: tuple = ()
    witness: tuple = witness_for(())
    acknowledged: tuple = ()
    pending: str = ""
    phase: str = "active"


def transitions(s, early_ack=False, check_digest=True, both_rollback=False):
    if s.phase == "active":
        if len(s.database) < LIMIT:
            for row in (A, B):
                if row not in s.database:
                    yield "durable database commit", replace(
                        s, database=s.database + (row,), pending=row, phase="committed")
        yield "crash", replace(s, phase="halted")
    if s.phase == "committed":
        yield "persist witness", replace(s, witness=witness_for(s.database), phase="witnessed")
        if early_ack:
            yield "ACK before witness", replace(
                s, acknowledged=s.acknowledged + (s.pending,), pending="", phase="active")
        yield "witness write failure / crash", replace(s, pending="", phase="halted")
    if s.phase == "witnessed":
        yield "ACK after witness", replace(
            s, acknowledged=s.acknowledged + (s.pending,), pending="", phase="active")
        yield "crash before ACK", replace(s, pending="", phase="halted")
    if s.phase == "halted":
        # Restore a prior DB, or substitute a row preserving length/high-water.
        for n in range(len(s.database)+1):
            yield "restore DB prefix", replace(s, database=s.database[:n], phase="restore")
        if s.database:
            yield "restore DB with changed first receipt", replace(
                s, database=(C,) + s.database[1:], phase="restore")
        if both_rollback:
            yield "restore both stores", replace(
                s, database=(), witness=witness_for(()), phase="restore")
    if s.phase == "restore":
        # Recovery is explicit; neither a crash nor a DB-looking-valid status
        # can automatically clear the incident.
        valid = preserves_witness(s.database, s.witness) if check_digest else len(s.database) >= s.witness[0]
        if valid:
            yield "operator verifies witness and accepts restore", replace(s, phase="accepted")


def safe(s):
    return s.phase != "accepted" or tuple(row for row in s.database if row in s.acknowledged) == s.acknowledged


def find_counterexample(**policy):
    queue = deque([(State(), ())])
    seen = set()
    while queue:
        state, trace = queue.popleft()
        if state in seen:
            continue
        seen.add(state)
        if not safe(state):
            return len(seen), trace
        for action, new in transitions(state, **policy):
            queue.append((new, trace + (action,)))
    return len(seen), None


class AcknowledgedPrefixTest(unittest.TestCase):
    def test_post_witness_ack_preserves_all_acknowledged_rows_in_model(self):
        count, trace = find_counterexample()
        self.assertGreater(count, 30)
        self.assertIsNone(trace)

    def test_early_ack_is_unsafe(self):
        _, trace = find_counterexample(early_ack=True)
        self.assertIsNotNone(trace)
        self.assertIn("ACK before witness", trace)
        self.assertIn("restore DB prefix", trace)

    def test_count_only_allows_wrong_payload(self):
        _, trace = find_counterexample(check_digest=False)
        self.assertIsNotNone(trace)
        self.assertIn("restore DB with changed first receipt", trace)

    def test_both_store_rollback_is_explicit_residual(self):
        _, trace = find_counterexample(both_rollback=True)
        self.assertIsNotNone(trace)
        self.assertIn("restore both stores", trace)

    def test_witness_is_order_sensitive(self):
        self.assertFalse(preserves_witness((B, A), witness_for((A, B))))
        self.assertTrue(preserves_witness((A, B), witness_for((A,))))

    def test_unacknowledged_but_witnessed_commit_is_safe_conservatism(self):
        state = State(database=(A,), witness=witness_for((A,)), phase="restore")
        self.assertIn("operator verifies witness and accepts restore", dict(transitions(state)))
        self.assertFalse(preserves_witness((), state.witness))
        self.assertFalse(preserves_witness((C,), state.witness))


if __name__ == "__main__":
    for p in ({}, {"early_ack": True}, {"check_digest": False}, {"both_rollback": True}):
        print(p, find_counterexample(**p))
    unittest.main()
