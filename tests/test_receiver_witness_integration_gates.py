"""Actual synthetic HTTP receipt horizon: two witness design counterexamples."""
import hashlib
import tempfile
import unittest
import uuid

from test_operational_receiver_prototype import (
    IdentityStoreFixture, OLD, OTHER, ReceiverPrototype, batch, send,
)


def state(store):
    return store.clock(), store.connection.execute(
        "SELECT device,batch_id,digest,receipt_until,dedup_until "
        "FROM namespaced_receipts ORDER BY device,batch_id"
    ).fetchall()


class WitnessIntegrationGateTests(unittest.TestCase):
    def test_namespace_required_even_for_identical_acknowledged_batch(self):
        ident = str(uuid.uuid4())
        body = batch(ident, "voice_ready")
        observed = []
        for key in (OLD, OTHER):
            with tempfile.TemporaryDirectory() as directory, IdentityStoreFixture(directory) as store:
                with ReceiverPrototype(store, (OLD, OTHER)) as server:
                    self.assertEqual(send(server, ident, body, key=key), (204, [ident], b""))
                observed.append(state(store))
        self.assertEqual(observed[0][0], observed[1][0])
        # Digest and UUID alone cannot distinguish the device that was ACKed.
        self.assertEqual(observed[0][1][0][1:], observed[1][1][0][1:])
        self.assertNotEqual(observed[0], observed[1])

    def test_identical_live_snapshot_and_clock_after_distinct_ack_history(self):
        final_states = []
        for event in ("voice_ready", "voice_unavailable"):
            with tempfile.TemporaryDirectory() as directory, IdentityStoreFixture(directory) as store:
                ident = str(uuid.uuid4())
                body = batch(ident, event)
                with ReceiverPrototype(store, (OLD, OTHER)) as server:
                    self.assertEqual(send(server, ident, body, key=OLD), (204, [ident], b""))
                    self.assertEqual(store.advance(2).value, "clock_advanced")
                    row = store.connection.execute("SELECT body,digest FROM namespaced_receipts").fetchone()
                    self.assertIsNone(row[0])
                    self.assertEqual(row[1], hashlib.sha256(body).digest())
                    self.assertEqual(store.advance(5).value, "clock_advanced")
                    self.assertEqual(store.count(), 0)
                final_states.append(state(store))
        # Legal retirement erases the current view, not the historical fact
        # of an ACK. Preserve a witness transition/clock floor rather than
        # inventing a permanent payload retention requirement.
        self.assertEqual(final_states[0], final_states[1])
        self.assertEqual(final_states[0], ((5, 0), []))


if __name__ == "__main__":
    unittest.main()
