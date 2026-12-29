"""Opt-in macOS disposable disk-image ENOSPC and remount persistence probe.

Never run against a real receiver or device. No existing device is formatted,
no existing filesystem is filled, only a newly-created 16 MiB HFS+ image.
"""
import errno
import os
import plistlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

from test_operational_receiver_prototype import (
    IdentityStoreFixture, OLD, OTHER, ReceiverPrototype, batch, send,
)

IMAGE_BYTES = 16 * 1024 * 1024


def main():
    if sys.platform != "darwin" or not shutil.which("hdiutil"):
        raise RuntimeError("macOS hdiutil required")
    root = Path(tempfile.mkdtemp(prefix="gpt-mini-disk-probe-", dir="/tmp")).resolve()
    image = root / "isolated.dmg"
    mount = root / "mount"
    mount.mkdir()

    def attach():
        result = subprocess.run(["hdiutil", "attach", "-nobrowse", "-mountpoint", str(mount),
                                 "-plist", str(image)], check=True, capture_output=True, timeout=30)
        entities = plistlib.loads(result.stdout)["system-entities"]
        assert any(x.get("mount-point") and Path(x["mount-point"]).resolve() == mount for x in entities)
        assert os.path.ismount(mount) and mount.stat().st_dev != root.stat().st_dev
        fs = os.statvfs(mount)
        capacity = fs.f_blocks * fs.f_frsize
        assert 0 < capacity <= IMAGE_BYTES
        print("isolated mounted image capacity", capacity, flush=True)

    def detach():
        # This unique mountpoint belongs only to this newly-created image.
        subprocess.run(["hdiutil", "detach", str(mount)], check=True,
                       stdout=subprocess.DEVNULL, timeout=30)
        assert not os.path.ismount(mount)

    try:
        subprocess.run(["hdiutil", "create", "-size", "16m", "-fs", "HFS+",
                        "-volname", "GPTMini-test-isolated", str(image)],
                       check=True, capture_output=True, timeout=30)
        assert image.is_file() and not image.is_symlink() and image.stat().st_size == IMAGE_BYTES
        attach()
        directory = mount / "synthetic"
        directory.mkdir(mode=0o700)
        first_id, pending_id = str(uuid.uuid4()), str(uuid.uuid4())
        first = batch(first_id, "voice_ready")
        pending = batch(pending_id, *("alarm_scheduler_unavailable",) * 32)
        with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD, OTHER)) as receiver:
            assert send(receiver, first_id, first) == (204, [first_id], b"")
            filler = mount / "synthetic-fill.bin"
            full = False
            try:
                # Bounded writes on that verified isolated mount only.
                with filler.open("xb", buffering=0) as stream:
                    for _ in range(IMAGE_BYTES // 4096 + 2):
                        try:
                            stream.write(os.urandom(4096))
                        except OSError as error:
                            if error.errno != errno.ENOSPC:
                                raise
                            full = True
                            break
                fs = os.statvfs(mount)
                assert full and fs.f_bavail == 0
                print("kernel_ENOSPC", full, "available_bytes", fs.f_bavail * fs.f_frsize, flush=True)
                assert send(receiver, pending_id, pending, key=OTHER) == (503, [], b"")
                assert store.count() == 1
                assert send(receiver, first_id, first) == (204, [first_id], b"")
            finally:
                filler.unlink(missing_ok=True)
            assert send(receiver, pending_id, pending, key=OTHER) == (204, [pending_id], b"")
            assert send(receiver, pending_id, pending, key=OTHER) == (204, [pending_id], b"")
            assert store.count() == 2
            assert store.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            print("full_retry_integrity_PASS", flush=True)
        detach()
        attach()
        with IdentityStoreFixture(directory) as store, ReceiverPrototype(store, (OLD, OTHER)) as receiver:
            assert store.count() == 2
            assert store.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert send(receiver, first_id, first) == (204, [first_id], b"")
            assert send(receiver, pending_id, pending, key=OTHER) == (204, [pending_id], b"")
            assert store.count() == 2
            print("image_detach_reattach_persistence_PASS", flush=True)
        detach()
    finally:
        if os.path.ismount(mount):
            # Never force-detach and never delete a mounted directory.
            try:
                detach()
            except (OSError, subprocess.SubprocessError, AssertionError):
                print("test image still mounted; retain directory for cleanup", root)
        if not os.path.ismount(mount):
            shutil.rmtree(root)
            print("private image directory removed", flush=True)


if __name__ == "__main__":
    main()
