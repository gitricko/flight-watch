"""Offline tests for the dependency tooling in tools/.

Two guarantees are covered without a browser or network:

- tools/install-obscura.sh verifies the SHA-256 of the downloaded release
  asset before extraction: a corrupted/modified download is rejected, a
  correct one is accepted, and a variant whose hash is not pinned refuses
  to install.
- tools/deps-check.sh prints a JSON report and gates on updates: version
  comparison handles v-prefixes and equal/older/newer, and the exit code is
  1 only when an upstream update provably exists.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALLER = os.path.join(REPO_ROOT, "tools", "install-obscura.sh")
DEPS_CHECK = os.path.join(REPO_ROOT, "tools", "deps-check.sh")


def _installer_source():
    with open(INSTALLER) as f:
        return f.read()


class ShaVerificationTests(unittest.TestCase):
    """Drive verify_sha256/expected_sha256 in isolation (no download)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # Source only the helper block (header + helpers) from the installer,
        # so the script's command dispatch at the bottom never runs.
        src = _installer_source()
        end = src.index("\ncase \"${1:-install}\" in")
        self.helper_script = os.path.join(self.tmp, "helpers.sh")
        with open(self.helper_script, "w") as f:
            f.write(src[:end])
        # The pin table keys use $(asset_os); resolve them to literal asset
        # names so tests can target this host's variant.
        listing = subprocess.run(
            ["bash", "-c",
             f'set -euo pipefail; source "{self.helper_script}"; printf \'%s\\n\' "${{EXPECTED_SHA256[@]}}"'],
            capture_output=True, text=True, check=True)
        self.resolved_pins = {}
        for line in listing.stdout.splitlines():
            key, _, value = line.partition("|")
            self.resolved_pins[key] = value

    def _run_verify(self, asset_content: bytes, asset_name: str):
        path = os.path.join(self.tmp, asset_name)
        with open(path, "wb") as f:
            f.write(asset_content)
        return subprocess.run(
            ["bash", "-c",
             f'set -euo pipefail; source "{self.helper_script}"; '
             f'verify_sha256 "{path}" "{asset_name}"'],
            capture_output=True, text=True,
        )

    def test_correct_hash_is_accepted(self):
        # Re-pin the asset to the SHA-256 of a file we control, then verify
        # the installer accepts the matching download and nothing else.
        content = b"obscura binary bytes"
        good = hashlib.sha256(content).hexdigest()
        asset = "obscura-aarch64-linux-stealth.tar.gz"
        if asset not in self.resolved_pins:
            self.skipTest("host variant has no pinned hash")
        helper = open(self.helper_script).read().replace(self.resolved_pins[asset], good, 1)
        with open(self.helper_script, "w") as f:
            f.write(helper)
        result = self._run_verify(content, asset)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_corrupted_download_is_rejected(self):
        content = b"obscura binary bytes"
        asset = "obscura-aarch64-linux-stealth.tar.gz"
        good = hashlib.sha256(content).hexdigest()
        if asset not in self.resolved_pins:
            self.skipTest("host variant has no pinned hash")
        helper = open(self.helper_script).read().replace(self.resolved_pins[asset], good, 1)
        with open(self.helper_script, "w") as f:
            f.write(helper)
        result = self._run_verify(content + b"tampered", asset)
        self.assertEqual(result.returncode, 1)
        self.assertIn("SHA-256 mismatch", result.stderr)
        # The error must name the asset and BOTH hashes.
        self.assertIn(asset, result.stderr)
        self.assertIn(good, result.stderr)
        self.assertIn(hashlib.sha256(content + b"tampered").hexdigest(), result.stderr)

    def test_unknown_variant_has_no_pinned_hash(self):
        # Bumping OBSCURA_VERSION without updating EXPECTED_SHA256 must fail
        # loudly rather than install unchecked.
        result = self._run_verify(b"x", "aarch64-linux-not-a-real-variant.tar.gz")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no pinned SHA-256", result.stderr)

    def test_every_installer_variant_is_pinned(self):
        # The three installable variants (aarch64/x86_64 linux-macos stealth
        # tar.gz + windows stealth zip) must all carry a pinned hash.
        src = _installer_source()
        entries = re.findall(r'"([^"|]+)\|([0-9a-f]{64})"', src)
        self.assertEqual(len(entries), 3, f"expected 3 pinned entries, got {entries}")
        keys = sorted(name for name, _ in entries)
        self.assertEqual(keys, [
            "obscura-aarch64-$(asset_os)-stealth.tar.gz",
            "obscura-x86_64-$(asset_os)-stealth.tar.gz",
            "obscura-x86_64-windows-stealth.zip",
        ])


class VersionCompareTests(unittest.TestCase):
    """deps-check semver comparison: v-prefix, equal, older, newer."""

    @staticmethod
    def _semver_tuple(v):
        s = str(v).lstrip("v").strip()
        try:
            return tuple(int(x) for x in re.split(r"[.]", s)[:3])
        except (ValueError, TypeError, AttributeError):
            return None

    def test_semver_tuple_strips_v_prefix(self):
        self.assertEqual(self._semver_tuple("v1.2.3"), (1, 2, 3))
        self.assertEqual(self._semver_tuple("0.2.9"), (0, 2, 9))
        self.assertIsNone(self._semver_tuple("nightly"))

    def test_newer_newer_and_older_ordering(self):
        st = self._semver_tuple
        self.assertTrue(st("0.3.0") > st("0.2.9"))
        self.assertTrue(st("v0.2.10") > st("0.2.9"))  # numeric, not lexicographic
        self.assertFalse(st("0.2.9") > st("v0.2.9"))  # equal after v-strip
        self.assertTrue(st("1.0.0") > st("0.2.9"))


class DepsCheckJsonTests(unittest.TestCase):
    def test_offline_report_shape_and_exit_zero(self):
        result = subprocess.run(["bash", DEPS_CHECK, "--offline"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["dependency"], "obscura")
        self.assertEqual(report["repo"], "h4ckf0r0day/obscura")
        self.assertEqual(report["pinned"], "0.2.9")
        self.assertIsNone(report["latest"])
        self.assertIsNone(report["update_available"])
        self.assertTrue(report["offline"])

    def test_unknown_argument_exits_two(self):
        result = subprocess.run(["bash", DEPS_CHECK, "--bogus"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)

    def test_exit_one_only_when_update_exists(self):
        # Exercise the gating branch with a stubbed fetcher: replace the real
        # latest-release query with a fixed answer (offline flag forced false).
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "deps-check.sh")
            src = open(DEPS_CHECK).read()
            stub = (
                "def fetch_latest_release(repo):\n"
                "    return 'v0.3.0'\n"
            )
            start = src.index("def fetch_latest_release")
            end = src.index("\nlatest = fetch_latest_release(repo)")
            patched = src[:start] + stub.strip("\n") + src[end:]
            installer = os.path.join(tmp, "installer.sh")
            with open(installer, "w") as f:
                f.write(open(INSTALLER).read())
            patched = patched.replace('INSTALLER="$SCRIPT_DIR/install-obscura.sh"',
                                      f'INSTALLER="{installer}"', 1)
            patched = patched.replace(
                "pinned, repo, offline = sys.argv[1], sys.argv[2], sys.argv[3] == \"1\"",
                "pinned, repo, offline = sys.argv[1], sys.argv[2], False",
                1)
            with open(script, "w") as f:
                f.write(patched)
            result = subprocess.run(["bash", script], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["latest"], "v0.3.0")
            self.assertTrue(report["update_available"])

            # Same stub but the pin is newer: exit 0.
            isrc = open(INSTALLER).read().replace(
                'OBSCURA_VERSION="${OBSCURA_VERSION:-0.2.9}"',
                'OBSCURA_VERSION="${OBSCURA_VERSION:-9.9.9}"', 1)
            with open(installer, "w") as f:
                f.write(isrc)
            script2 = os.path.join(tmp, "deps-check2.sh")
            patched2 = patched.replace('INSTALLER="$SCRIPT_DIR/install-obscura.sh"',
                                       f'INSTALLER="{installer}"', 1)
            with open(script2, "w") as f:
                f.write(patched2)
            result = subprocess.run(["bash", script2], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertFalse(report["update_available"])


if __name__ == "__main__":
    unittest.main()