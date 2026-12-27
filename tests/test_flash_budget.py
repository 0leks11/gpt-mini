import json
import pathlib
import subprocess
import sys
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts/check_flash_budget.py"

BASE = dict(
    available_bytes=29,
    staging_bytes=7,
    rollback_extra_bytes=0,
    growth_bytes=4,
    reserve_bytes=16,
    metadata_bytes=2,
)


class FlashBudgetCLI(unittest.TestCase):
    def run_budget(self, data):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        return subprocess.run([sys.executable, str(SCRIPT)], input=data,
                              capture_output=True, timeout=3)

    def assert_result(self, available, required, **overrides):
        data = dict(BASE, available_bytes=available, **overrides)
        result = self.run_budget(data)
        self.assertEqual(result.returncode, 0 if available >= required else 1)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(json.loads(result.stdout), {
            "passed": available >= required,
            "required_bytes": required,
            "available_bytes": available,
            "remaining_bytes": available - required,
        })

    def assert_invalid(self, data):
        result = self.run_budget(data)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Invalid flash budget input\n")

    def test_exact_boundary(self):
        self.assert_result(29, 29)

    def test_one_byte_short(self):
        self.assert_result(28, 29)

    def test_extra_rollback_and_surplus(self):
        self.assert_result(35, 34, rollback_extra_bytes=5)

    def test_historical_example_rejected(self):
        mib = 1024 ** 2
        self.assert_result(round(26.07 * mib), round(7.05 * mib) + 22 * mib,
                           staging_bytes=round(7.05 * mib), growth_bytes=4*mib,
                           reserve_bytes=16*mib, metadata_bytes=2*mib)

    def test_missing_field(self):
        self.assert_invalid({k: v for k, v in BASE.items() if k != "reserve_bytes"})

    def test_unknown_field(self):
        self.assert_invalid(dict(BASE, unexpected=1))

    def test_negative_bool_float_string(self):
        for value in (-1, True, 2.5, "7", None):
            with self.subTest(value=value):
                self.assert_invalid(dict(BASE, staging_bytes=value))

    def test_duplicate(self):
        self.assert_invalid(json.dumps(BASE).replace('"staging_bytes": 7',
                            '"staging_bytes": 7, "staging_bytes": 0').encode())

    def test_malformed_or_nonobject(self):
        for data in (b"", b"{", b"[]", b"null", b"\xff", b"["*2000+b"]"*2000):
            with self.subTest(data=data[:20]):
                self.assert_invalid(data)

    def test_oversized(self):
        self.assert_invalid(b" " * (16*1024+1))

    def test_valid_at_max_length(self):
        data = json.dumps(BASE).encode()
        result = self.run_budget(data + b" "*(16*1024-len(data)))
        self.assertEqual(result.returncode, 0)

    def test_large_integer_no_float_rounding(self):
        self.assert_result(10**25, 10**25+1, staging_bytes=10**25-21)
