#!/usr/bin/env python3
"""Offline S0 flash budget gate; reads exact byte counts from JSON stdin."""

import json
import sys

MAX_INPUT_BYTES = 16 * 1024
COST_FIELDS = (
    "staging_bytes",
    "rollback_extra_bytes",
    "growth_bytes",
    "reserve_bytes",
    "metadata_bytes",
)
FIELDS = frozenset(("available_bytes", *COST_FIELDS))


def evaluate_budget(data):
    """Reject ambiguous inputs and calculate the signed surplus in bytes."""
    if not isinstance(data, dict) or data.keys() != FIELDS:
        raise ValueError("invalid budget")
    if any(type(value) is not int or value < 0 for value in data.values()):
        raise ValueError("invalid budget")
    required = sum(data[key] for key in COST_FIELDS)
    available = data["available_bytes"]
    return {
        "passed": available >= required,
        "required_bytes": required,
        "available_bytes": available,
        "remaining_bytes": available - required,
    }


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("invalid budget")
        result[key] = value
    return result


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("invalid budget")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        result = evaluate_budget(data)
        # Serialize within the guarded boundary (including Python's int limits).
        output = json.dumps(result, separators=(",", ":"))
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        print("Invalid flash budget input", file=sys.stderr)
        return 2
    print(output)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
