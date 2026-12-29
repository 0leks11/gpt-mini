"""Opt-in host-only experiment, on two disposable Linux tmpfs mounts.

No service, account, actual device, real event, or key is used. This tests
candidate ordering and fail-closed behavior, not physical power-loss durability.
"""
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import signal
import sqlite3
import subprocess
import sys
import tempfile

CONTROL = Path("/control-fixture")
DATA = Path("/data-fixture")
MARKER = CONTROL / "state"
DB = DATA / "receipts.db"
LOCK = CONTROL / "owner.lock"


def check_mounts(empty=True):
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    for root in (CONTROL, DATA):
        assert any(m.split(" - ")[0].split()[4] == str(root)
                   and m.split(" - ")[1].split()[0] == "tmpfs" for m in mounts)
        fs = os.statvfs(root)
        assert 0 < fs.f_blocks * fs.f_frsize <= 256 * 1024
        if empty:
            assert not any(root.iterdir())
    assert CONTROL.stat().st_dev != DATA.stat().st_dev


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace_marker(state):
    fd, tmp = tempfile.mkstemp(dir=CONTROL)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(state)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, MARKER)
        sync_dir(CONTROL)
    finally:
        Path(tmp).unlink(missing_ok=True)


def receipt_digest(db):
    rows = db.execute("SELECT seq, payload FROM receipt ORDER BY seq").fetchall()
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def fill_control():
    filler = CONTROL / "synthetic-fill"
    fs = os.statvfs(CONTROL)
    with filler.open("xb", buffering=0) as out:
        for _ in range(fs.f_blocks * fs.f_frsize // 4096 + 2):
            try:
                out.write(b"x" * 4096)
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                break
        else:
            raise AssertionError("no real ENOSPC")
    assert os.statvfs(CONTROL).f_bavail == 0


def worker(mode):
    check_mounts(empty=False)
    with LOCK.open("r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if MARKER.read_bytes() != b"CLEAN":
            return 73  # Never open SQLite or auto-initialize after incident.
        try:
            replace_marker(b"RUNNING")
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
            return 74
        if mode == "crash-before-open":
            os.kill(os.getpid(), signal.SIGKILL)
        with sqlite3.connect(f"file:{DB}?mode=rw", uri=True) as db:
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("INSERT INTO receipt VALUES (2, 'synthetic accepted')")
        db.close()
        # Explicit candidate close before CLEAN, not a production durability proof.
        if mode == "crash-after-db":
            os.kill(os.getpid(), signal.SIGKILL)
        if mode == "full-before-clean":
            fill_control()
        try:
            replace_marker(b"CLEAN")
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
            return 75
        return 0


def run(mode):
    return subprocess.run([sys.executable, __file__, mode], timeout=10, check=False).returncode


def read_rows():
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as db:
        return db.execute("SELECT seq, payload FROM receipt ORDER BY seq").fetchall()


def reset_fixture():
    # Explicit operator simulation; not a restart/recovery procedure.
    for path in (DB, MARKER, CONTROL / "synthetic-fill"):
        path.unlink(missing_ok=True)
    with sqlite3.connect(DB) as db:
        db.execute("CREATE TABLE receipt(seq INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("INSERT INTO receipt VALUES(1, 'synthetic baseline')")
    db.close()
    replace_marker(b"CLEAN")


def main():
    check_mounts()
    LOCK.touch(exist_ok=False)
    initial = [(1, "synthetic baseline")]
    reset_fixture()
    assert run("crash-before-open") == -signal.SIGKILL
    assert MARKER.read_bytes() == b"RUNNING" and read_rows() == initial
    assert run("normal") == 73 and read_rows() == initial
    print("preopen kill, restart refusal PASS")
    reset_fixture()
    fill_control()
    assert run("normal") == 74 and MARKER.read_bytes() == b"CLEAN"
    assert read_rows() == initial
    (CONTROL / "synthetic-fill").unlink()
    assert run("normal") == 0 and MARKER.read_bytes() == b"CLEAN"
    assert len(read_rows()) == 2
    print("control ENOSPC before database, clean retry PASS")
    reset_fixture()
    assert run("crash-after-db") == -signal.SIGKILL
    assert len(read_rows()) == 2 and MARKER.read_bytes() == b"RUNNING"
    assert run("normal") == 73
    print("postcommit death, restart refusal PASS")
    reset_fixture()
    assert run("full-before-clean") == 75
    assert MARKER.read_bytes() == b"RUNNING" and len(read_rows()) == 2
    (CONTROL / "synthetic-fill").unlink()
    assert run("normal") == 73
    print("control ENOSPC at clean, no silent restart PASS")
    with sqlite3.connect(DB) as db:
        expected = receipt_digest(db)
        db.execute("UPDATE receipt SET payload='different synthetic receipt' WHERE seq=1")
        assert db.execute("SELECT COUNT(*), MAX(seq) FROM receipt").fetchone() == (2, 2)
        assert receipt_digest(db) != expected
    db.close()
    print("equal count/high-water, different receipt digest PASS")
    print("platform", platform.machine(), "SQLite", sqlite3.sqlite_version)


if __name__ == "__main__":
    if len(sys.argv) == 2:
        sys.exit(worker(sys.argv[1]))
    main()
