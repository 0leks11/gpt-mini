#!/usr/bin/env python3
"""Verify an explicitly selected, isolated candidate directory on the host."""

import hashlib
import json
import os
import stat
import sys

from check_candidate_manifest import MAX_INPUT_BYTES, evaluate_manifest, unique_object

MAX_TOTAL_BYTES = 128 * 1024 * 1024
CHUNK_BYTES = 64 * 1024


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def verify_one(dir_fd, row):
    name = row["id"]
    before = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != row["size_bytes"]:
        raise ValueError("unexpected file")
    # O_NONBLOCK prevents hanging on a FIFO substituted between stat and open.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if fingerprint(os.fstat(fd)) != fingerprint(before):
            raise ValueError("file changed")
        digest = hashlib.sha256()
        remaining = row["size_bytes"]
        while remaining:
            block = os.read(fd, min(CHUNK_BYTES, remaining))
            if not block:
                raise ValueError("file truncated")
            digest.update(block)
            remaining -= len(block)
        if os.read(fd, 1) or digest.hexdigest() != row["sha256"]:
            raise ValueError("file does not match manifest")
        if fingerprint(os.fstat(fd)) != fingerprint(before):
            raise ValueError("file changed")
        if fingerprint(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)) != fingerprint(before):
            raise ValueError("file replaced")
        return fingerprint(before)
    finally:
        os.close(fd)


def verify_candidate(data, directory):
    result = evaluate_manifest(data)
    if result["artifact_bytes"] > MAX_TOTAL_BYTES:
        raise ValueError("candidate exceeds verifier bound")
    # Normalize trailing separators and "." so the final component is checked
    # by O_NOFOLLOW. Reject ".." rather than changing its meaning across symlinks.
    if not directory or ".." in directory.split(os.sep):
        raise ValueError("invalid directory path")
    directory = os.path.normpath(directory)
    # The directory path comes from the caller, never from input JSON.
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        expected = {row["id"] for row in data["artifacts"]}
        if set(os.listdir(dir_fd)) != expected:
            raise ValueError("unexpected directory contents")
        checked = {row["id"]: verify_one(dir_fd, row) for row in data["artifacts"]}
        if set(os.listdir(dir_fd)) != expected:
            raise ValueError("directory changed")
        for name, original in checked.items():
            if fingerprint(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)) != original:
                raise ValueError("file changed")
        return dict(result, files_verified=True)
    finally:
        os.close(dir_fd)


def main():
    try:
        if len(sys.argv) != 2:
            raise ValueError("directory required")
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("oversize")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        result = verify_candidate(data, sys.argv[1])
        output = json.dumps(result, separators=(",", ":"))
    except (OSError, ValueError, UnicodeError, RecursionError, OverflowError):
        print("Candidate file verification failed", file=sys.stderr)
        return 2
    print(output)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
