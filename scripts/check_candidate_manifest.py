#!/usr/bin/env python3
"""Derive S0 staging bytes from supplied non-secret candidate metadata."""

import json
import re
import sys

from check_flash_budget import FIELDS, evaluate_budget, unique_object

MAX_INPUT_BYTES = 64 * 1024
MAX_ARTIFACTS = 256
MANIFEST_FIELDS = (FIELDS - {"staging_bytes"}) | {"artifacts", "delivery_overhead_bytes"}
ARTIFACT_FIELDS = {"id", "role", "size_bytes", "sha256"}
ROLES = {"runtime", "helper", "soloist", "loader", "library", "wrapper",
         "public_config_template", "kws_model"}
ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}", re.ASCII)
SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)


def evaluate_manifest(data):
    if not isinstance(data, dict) or data.keys() != MANIFEST_FIELDS:
        raise ValueError("invalid manifest")
    rows = data["artifacts"]
    overhead = data["delivery_overhead_bytes"]
    if type(overhead) is not int or overhead < 0:
        raise ValueError("invalid overhead")
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ARTIFACTS:
        raise ValueError("invalid artifacts")
    seen = set()
    byte_sum = 0
    for row in rows:
        if not isinstance(row, dict) or row.keys() != ARTIFACT_FIELDS:
            raise ValueError("invalid artifact")
        name, role, size, digest = (row[k] for k in ("id", "role", "size_bytes", "sha256"))
        if (not isinstance(name, str) or not ID.fullmatch(name) or name in seen
                or not isinstance(role, str) or role not in ROLES
                or type(size) is not int or size <= 0
                or not isinstance(digest, str) or not SHA256.fullmatch(digest)):
            raise ValueError("invalid artifact")
        seen.add(name)
        byte_sum += size
    budget = {key: data[key] for key in FIELDS - {"staging_bytes"}}
    budget["staging_bytes"] = byte_sum + overhead
    result = evaluate_budget(budget)
    return dict(result, artifact_count=len(rows), artifact_bytes=byte_sum,
                staging_bytes=budget["staging_bytes"])


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("invalid manifest")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        result = evaluate_manifest(data)
        output = json.dumps(result, separators=(",", ":"))
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        print("Invalid candidate manifest input", file=sys.stderr)
        return 2
    print(output)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
