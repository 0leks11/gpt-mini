import json
import pathlib
import subprocess
import sys
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts/check_candidate_manifest.py"


def artifact(name, size=10, role="runtime"):
    return {"id": name, "role": role, "size_bytes": size, "sha256": "a" * 64}


def fixture(**overrides):
    return dict(
        dict(available_bytes=40, rollback_extra_bytes=3, growth_bytes=2,
             reserve_bytes=8, metadata_bytes=1, delivery_overhead_bytes=6,
             artifacts=[artifact("runtime", 12), artifact("helper", 8, "helper")]),
        **overrides,
    )


class CandidateManifestCLI(unittest.TestCase):
    def invoke(self, value):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        return subprocess.run([sys.executable, str(SCRIPT)], input=raw,
                              capture_output=True, timeout=3)

    def reject(self, value):
        result = self.invoke(value)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Invalid candidate manifest input\n")

    def test_exact_boundary_and_digest_copies_counted_separately(self):
        result = self.invoke(fixture())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout),
                         dict(passed=True, required_bytes=40, available_bytes=40,
                              remaining_bytes=0, artifact_count=2, artifact_bytes=20,
                              staging_bytes=26))

    def test_insufficient_and_overhead(self):
        result = self.invoke(fixture(delivery_overhead_bytes=7))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["remaining_bytes"], -1)

    def test_duplicate_id_rejected(self):
        self.reject(fixture(artifacts=[artifact("runtime"), artifact("runtime")]))

    def test_path_or_role_is_not_a_logical_artifact(self):
        for row in [artifact("../secret"), artifact("config", role="credentials"),
                    artifact("/etc/secret"), artifact("tool", role=[])]:
            with self.subTest(row=row):
                self.reject(fixture(artifacts=[row]))

    def test_invalid_size_digest_or_fields(self):
        for row in [artifact("runtime", size=True), artifact("runtime", size=0),
                    artifact("runtime", size=-1), dict(artifact("runtime"), sha256="bad"),
                    dict(artifact("runtime"), unknown=1)]:
            with self.subTest(row=row):
                self.reject(fixture(artifacts=[row]))

    def test_missing_and_unknown_budget_fields(self):
        self.reject({k: v for k, v in fixture().items() if k != "reserve_bytes"})
        self.reject(fixture(staging_bytes=0))
        self.reject(fixture(rollback_extra_bytes=-1))
        self.reject(fixture(delivery_overhead_bytes=True))

    def test_empty_or_excess_count(self):
        self.reject(fixture(artifacts=[]))
        self.reject(fixture(artifacts=[artifact(f"runtime{i}") for i in range(257)]))

    def test_duplicate_json_keys(self):
        data = json.dumps(fixture()).replace('"size_bytes": 12',
                                             '"size_bytes": 12, "size_bytes": 1')
        self.reject(data.encode())

    def test_malformed_oversized_and_invalid_utf8(self):
        for value in (b"{", b"\xff", b" " * (64 * 1024 + 1)):
            with self.subTest(value=value[:8]):
                self.reject(value)

    def test_integer_exactness(self):
        result = self.invoke(fixture(artifacts=[artifact("runtime", size=10**25)],
                                     available_bytes=10**25+20))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["remaining_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
