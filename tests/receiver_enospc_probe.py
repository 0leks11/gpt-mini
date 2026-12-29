"""Explicit opt-in synthetic host probe for a dedicated <=128 KiB tmpfs.

Do not run on a real receiver or device. Mount only the relevant fixture
files read-only into a network-disabled disposable container. No real keys.
"""
import errno
import os
from pathlib import Path
import platform
import sqlite3
import tempfile
import uuid

from test_operational_receiver_prototype import (
    IdentityStoreFixture, OLD, OTHER, ReceiverPrototype, batch, send,
)


def main():
    root = Path("/sandbox")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not any(m.split(" - ")[0].split()[4] == str(root)
               and m.split(" - ")[1].split()[0] == "tmpfs" for m in mounts):
        raise RuntimeError("dedicated tmpfs required")
    fs = os.statvfs(root)
    capacity = fs.f_blocks * fs.f_frsize
    if not 0 < capacity <= 128 * 1024 or any(root.iterdir()):
        raise RuntimeError("empty, bounded 128 KiB test mount required")
    print("platform", platform.machine(), "sqlite", sqlite3.sqlite_version,
          "isolated_capacity", capacity, flush=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        first_id = str(uuid.uuid4())
        first = batch(first_id, "voice_ready")
        pending_id = str(uuid.uuid4())
        pending = batch(pending_id, *("alarm_scheduler_unavailable",) * 32)
        with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD, OTHER)) as receiver:
            assert send(receiver, first_id, first) == (204, [first_id], b"")
            filler = root / "synthetic-fill.bin"
            full = False
            try:
                with filler.open("xb", buffering=0) as stream:
                    # Bound attempts even if a filesystem reports inconsistent capacity.
                    for _ in range(capacity // 4096 + 2):
                        try:
                            stream.write(b"X" * 4096)
                        except OSError as error:
                            if error.errno != errno.ENOSPC:
                                raise
                            full = True
                            break
                fs = os.statvfs(root)
                assert full and fs.f_bavail == 0, "kernel ENOSPC not established"
                print("kernel_ENOSPC", full, "available_bytes", fs.f_bavail * fs.f_frsize, flush=True)
                assert send(receiver, pending_id, pending, key=OTHER) == (503, [], b"")
                assert store.count() == 1
                assert send(receiver, first_id, first) == (204, [first_id], b"")
                assert store.count() == 1
                print("full_refusal_and_prior_receipt_PASS", flush=True)
            finally:
                filler.unlink(missing_ok=True)
            assert send(receiver, pending_id, pending, key=OTHER) == (204, [pending_id], b"")
            assert send(receiver, pending_id, pending, key=OTHER) == (204, [pending_id], b"")
            assert store.count() == 2
            assert store.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            print("retry_and_integrity_PASS", flush=True)
        with IdentityStoreFixture(directory) as reopened, ReceiverPrototype(reopened, (OLD, OTHER)) as receiver:
            assert reopened.count() == 2
            assert send(receiver, first_id, first) == (204, [first_id], b"")
            assert send(receiver, pending_id, pending, key=OTHER) == (204, [pending_id], b"")
            assert reopened.count() == 2
            print("reopen_PASS", flush=True)


if __name__ == "__main__":
    main()
