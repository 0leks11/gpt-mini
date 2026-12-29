"""Explicit host-only sampled SQLite sidecar allocation on a bounded tmpfs."""
import os
from pathlib import Path
import platform
import sqlite3
import tempfile
import uuid

from test_operational_receiver_prototype import (
    IdentityStoreFixture, OLD, NEXT, OTHER, ReceiverPrototype, batch, send,
)


def main():
    root = Path("/sandbox")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not any(m.split(" - ")[0].split()[4] == str(root)
               and m.split(" - ")[1].split()[0] == "tmpfs" for m in mounts):
        raise RuntimeError("dedicated tmpfs required")
    fs = os.statvfs(root)
    capacity = fs.f_blocks * fs.f_frsize
    if not 0 < capacity <= 512 * 1024 or any(root.iterdir()):
        raise RuntimeError("empty bounded 512 KiB test mount required")
    print("platform", platform.machine(), "sqlite", sqlite3.sqlite_version, "capacity", capacity)
    with tempfile.TemporaryDirectory(dir=root) as directory, IdentityStoreFixture(directory) as store:
        files = Path(directory)
        db = store.connection
        samples = []
        phase = "seed"

        def sample(label):
            observed = {x.name: (x.stat().st_size, x.stat().st_blocks * 512)
                        for x in files.iterdir() if x.is_file()}
            journal = observed.get("identity.sqlite-journal", (0, 0))
            samples.append((phase, label, sum(v[0] for v in observed.values()),
                            sum(v[1] for v in observed.values()), *journal))

        def trace(statement):
            if statement.strip().upper().startswith(("BEGIN", "COMMIT", "INSERT", "DELETE", "UPDATE")):
                sample(statement.split()[0])

        def fill(receiver, keys):
            for key in keys:
                for _ in range(4):
                    identifier = str(uuid.uuid4())
                    body = batch(identifier, *("alarm_scheduler_unavailable",) * 32)
                    assert send(receiver, identifier, body, key=key) == (204, [identifier], b"")
                    sample("after")
            assert store.count() == 8

        db.set_trace_callback(trace)
        try:
            with ReceiverPrototype(store, (OLD, NEXT, OTHER)) as receiver:
                phase = "fill"
                sample("start")
                fill(receiver, (OLD, OTHER))
                phase = "expire-body"
                store.advance(2)
                sample("after")
                assert store.count() == 8
                phase = "expire-receipt"
                store.advance(5)
                sample("after")
                assert store.count() == 0
                phase = "refill"
                fill(receiver, (NEXT, OTHER))
                assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            db.set_trace_callback(None)
        for name in ("fill", "expire-body", "expire-receipt", "refill"):
            rows = [s for s in samples if s[0] == name]
            print(name, "samples", len(rows), "logical_peak", max(s[2] for s in rows),
                  "allocated_peak", max(s[3] for s in rows),
                  "journal_logical_peak", max(s[4] for s in rows),
                  "journal_alloc_peak", max(s[5] for s in rows))
        print("db_final_bytes", store.path.stat().st_size, "total_samples", len(samples), "integrity PASS")


if __name__ == "__main__":
    main()
