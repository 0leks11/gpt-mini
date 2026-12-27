import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts/verify_candidate_files.py"


class VerifyCandidateFiles(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name) / "candidate"
        self.root.mkdir()
        self.content = b"synthetic fixture"
        self.path = self.root / "runtime"
        self.path.write_bytes(self.content)
        self.manifest = {
            "available_bytes": 100, "rollback_extra_bytes": 5,
            "growth_bytes": 2, "reserve_bytes": 12, "metadata_bytes": 1,
            "delivery_overhead_bytes": 2,
            "artifacts": [{"id": "runtime", "role": "runtime",
                           "size_bytes": len(self.content),
                           "sha256": hashlib.sha256(self.content).hexdigest()}],
        }

    def invoke(self, directory=None, raw=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(directory or self.root)],
            input=json.dumps(self.manifest).encode() if raw is None else raw,
            capture_output=True, timeout=4,
        )

    def reject(self, directory=None, raw=None):
        result = self.invoke(directory, raw)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Candidate file verification failed\n")

    def test_files_and_budget_match(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0)
        output = json.loads(result.stdout)
        self.assertTrue(output["files_verified"])
        self.assertEqual(output["artifact_bytes"], len(self.content))
        self.assertEqual(output["remaining_bytes"], 100 - len(self.content) - 22)

    def test_verified_but_budget_insufficient(self):
        self.manifest["available_bytes"] = 1
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertTrue(json.loads(result.stdout)["files_verified"])
        self.assertFalse(json.loads(result.stdout)["passed"])

    def test_same_size_wrong_digest(self):
        self.path.write_bytes(b"x" * len(self.content))
        self.reject()

    def test_size_mismatch(self):
        self.path.write_bytes(self.content + b"x")
        self.reject()

    def test_missing_file(self):
        self.path.unlink()
        self.reject()

    def test_unlisted_file(self):
        (self.root / "unlisted").write_bytes(b"synthetic")
        self.reject()

    def test_symlink_file(self):
        self.path.unlink()
        outside = self.root.parent / "outside"
        outside.write_bytes(self.content)
        self.path.symlink_to(outside)
        self.reject()

    def test_hardlink_file(self):
        os.link(self.path, self.root.parent / "outside")
        self.reject()

    def test_fifo_rejected(self):
        self.path.unlink()
        os.mkfifo(self.path)
        self.reject()

    def test_symlink_directory(self):
        link = self.root.parent / "linked"
        link.symlink_to(self.root, target_is_directory=True)
        self.reject(link)

    def test_directory_symlink_with_trailing_separator_or_dot(self):
        link = self.root.parent / "linked"
        link.symlink_to(self.root, target_is_directory=True)
        for suffix in ("/", "/.", "/./"):
            with self.subTest(suffix=suffix):
                self.reject(str(link) + suffix)

    def test_real_directory_trailing_separator_or_dot(self):
        for suffix in ("/", "/.", "/./"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.invoke(str(self.root) + suffix).returncode, 0)

    def test_parent_component_rejected(self):
        self.reject(str(self.root.parent) + "/../" + self.root.parent.name + "/candidate")

    def test_invalid_manifest_before_open(self):
        self.manifest["artifacts"][0]["id"] = "../outside"
        self.reject()

    def test_oversize_declared_data(self):
        self.manifest["artifacts"][0]["size_bytes"] = 128 * 1024 * 1024 + 1
        self.reject()

    def test_duplicate_keys(self):
        raw = json.dumps(self.manifest).replace('"available_bytes": 100',
                            '"available_bytes": 100, "available_bytes": 200')
        self.reject(raw=raw.encode())


if __name__ == "__main__":
    unittest.main()
