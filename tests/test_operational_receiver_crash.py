"""Synthetic process death at commit/ACK boundaries, not device power loss."""
import hmac
import http.client
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
import uuid

from test_operational_receiver_prototype import (
    IdentityStoreFixture, OLD, PATH, ReceiverPrototype, batch, send,
)


CHILD = '''import os, sys
sys.path.insert(0, sys.argv[1])
from test_operational_receiver_prototype import IdentityStoreFixture, ReceiverPrototype, OLD
mode = sys.argv[3]
store = IdentityStoreFixture(sys.argv[2])
if mode == "before_commit":
    def trace(statement):
        if statement.strip().upper() == "COMMIT":
            os._exit(71)
    store.connection.set_trace_callback(trace)
class CrashReceiver(ReceiverPrototype):
    def _submit(self, *args):
        result = super()._submit(*args)
        if mode == "after_commit" and result == 204:
            os._exit(72)
        return result
with CrashReceiver(store, (OLD,)) as server:
    print(server.server_address[1], flush=True)
    server.handle_request()
'''


class ReceiverCrashTests(unittest.TestCase):
    def test_process_death_before_and_after_commit_no_ack_exact_retry(self):
        for mode, exit_code, receipt_count in (
            ("before_commit", 71, 0), ("after_commit", 72, 1),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                identifier = str(uuid.uuid4())
                body = batch(identifier, "voice_ready")
                tag = hmac.digest(OLD.secret,
                                  f"gpt-mini-operational-auth-v1\nPOST\n{PATH}\n{identifier}\n".encode() + body,
                                  "sha256").hex()
                process = subprocess.Popen(
                    [sys.executable, "-c", CHILD, str(Path(__file__).resolve().parent), directory, mode],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    self.assertTrue(select.select([process.stdout], [], [], 5)[0], "child readiness deadline")
                    port = int(process.stdout.readline().strip())
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    try:
                        conn.request("POST", PATH, body=body, headers={
                            "Content-Type": "application/json", "Idempotency-Key": identifier,
                            "X-GPT-Mini-Auth": tag,
                        })
                        with self.assertRaises(http.client.RemoteDisconnected):
                            conn.getresponse()
                    finally:
                        conn.close()
                    self.assertEqual(process.wait(timeout=3), exit_code)
                    with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD,)) as receiver:
                        self.assertEqual(store.count(), receipt_count)
                        self.assertEqual(store.connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                        self.assertEqual(send(receiver, identifier, body), (204, [identifier], b""))
                        self.assertEqual(send(receiver, identifier, body), (204, [identifier], b""))
                        self.assertEqual(store.count(), 1)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=3)
                    process.stdout.close()
                    process.stderr.close()


if __name__ == "__main__":
    unittest.main()
