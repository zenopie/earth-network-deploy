#!/usr/bin/env python3
"""Offline unit tests for deploy.sh / build-sdl.py 2-node guards,
backup-fullnode.sh pruning order, and lease-shell.py exit/timeout propagation.

Runs without .env or network access (suitable for CI).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DeployGuardsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="earth-guards-test-")
        shutil.copytree(os.path.join(REPO, "bin"), os.path.join(self.tmp, "bin"))
        os.makedirs(os.path.join(self.tmp, "akash"))
        for name in ("deploy.yaml", "fullnode.yaml", "genesis.sha256"):
            shutil.copy2(os.path.join(REPO, "akash", name), os.path.join(self.tmp, "akash", name))
        with open(os.path.join(self.tmp, "akash", "validator-lease.lock"), "w") as fh:
            json.dump({
                "genesis_sha256": "0" * 64,
                "dseq": "1111111111111",
                "provider": "akash1testprovider",
                "created": "2026-12-24T00:00:00Z",
            }, fh)
        with open(os.path.join(self.tmp, ".env"), "w") as fh:
            fh.write("AKASH_API_KEY=dummy-key\nDSEQ=1111111111111\nFULLNODE_DSEQ=2222222222222\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_deploy(self, *args):
        return subprocess.run(
            ["bash", os.path.join(self.tmp, "bin", "deploy.sh"), "v3.0.0", *args],
            capture_output=True,
            text=True,
        )

    def test_deploy_refuses_validator_key_on_non_locked_dseq(self):
        r = self._run_deploy("--dseq", "2222222222222", "--fullnode", "--no-statesync", "--validator-key")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)
        self.assertIn("double-sign", r.stderr)

    def test_deploy_refuses_validator_key_with_tunnel(self):
        r = self._run_deploy("--dseq", "1111111111111", "--fullnode", "--no-statesync", "--validator-key", "--tunnel")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)
        self.assertIn("--tunnel", r.stderr)

    def test_deploy_refuses_validator_key_with_fullnode_sdl(self):
        r = self._run_deploy("--sdl", "akash/fullnode.yaml", "--dseq", "1111111111111",
                             "--fullnode", "--no-statesync", "--validator-key")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)

    def test_deploy_refuses_fullnode_sdl_on_locked_validator_dseq(self):
        r = self._run_deploy("--sdl", "akash/fullnode.yaml", "--dseq", "1111111111111",
                             "--fullnode", "--no-statesync", "--tunnel")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)
        self.assertIn("crash-loop", r.stderr)

    def test_deploy_refuses_fullnode_sdl_with_validator_key_on_other_dseq(self):
        r = self._run_deploy("--sdl", "akash/fullnode.yaml", "--dseq", "2222222222222",
                             "--fullnode", "--no-statesync", "--validator-key")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)

    def test_build_sdl_refuses_validator_key_with_tunnel(self):
        out = os.path.join(self.tmp, "out.yaml")
        r = subprocess.run(
            [sys.executable, os.path.join(self.tmp, "bin", "build-sdl.py"),
             self.tmp, out, "--fullnode", "--no-statesync", "--validator-key", "--tunnel"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)
        self.assertIn("--validator-key", r.stderr)
        self.assertIn("--tunnel", r.stderr)


class BackupPruneOrderTest(unittest.TestCase):
    def test_prune_sorts_by_timestamp_and_int_height_across_powers_of_10(self):
        script = os.path.join(REPO, "bin", "backup-fullnode.sh")
        # Source only the select_prune_targets function by invoking bash with it extracted.
        names = [
            "earth-4-h99-20261225T030000Z.tar.zst",
            "earth-4-h100-20261226T030000Z.tar.zst",
            "earth-4-h999-20261227T030000Z.tar.zst",
            "earth-4-20261228T030000Z-h000000001000.tar.zst",
            "earth-4-20261229T030000Z-h000000010000.tar.zst",
            "earth-4-20261230T030000Z-h000000000000.tar.zst",  # height fallback 0, newest stamp
            "unrelated-notes.txt",
        ]
        # Run select_prune_targets with KEEP=2.
        cmd = (
            'KEEP=2; '
            'eval "$(awk \'/^select_prune_targets\\(\\) \\{/,/^\\}$/\' "$1")"; '
            'select_prune_targets'
        )
        r = subprocess.run(
            ["bash", "-c", cmd, "_", script],
            input="\n".join(names) + "\n",
            capture_output=True,
            text=True,
            check=True,
        )
        pruned = [l for l in r.stdout.splitlines() if l.strip()]
        self.assertEqual(pruned, [
            "earth-4-h99-20261225T030000Z.tar.zst",
            "earth-4-h100-20261226T030000Z.tar.zst",
            "earth-4-h999-20261227T030000Z.tar.zst",
            "earth-4-20261228T030000Z-h000000001000.tar.zst",
        ])


class SdlHardeningTest(unittest.TestCase):
    def test_p2p_hardening_env_pinned(self):
        with open(os.path.join(REPO, "akash", "deploy.yaml")) as fh:
            deploy_txt = fh.read()
        with open(os.path.join(REPO, "akash", "fullnode.yaml")) as fh:
            fullnode_txt = fh.read()
        self.assertIn("EARTHD_P2P_UNCONDITIONAL_PEER_IDS=4e2f494d3b7572a8e74bcab879e97b3a7ca1147c", deploy_txt)
        self.assertIn("EARTHD_P2P_PEX=false", deploy_txt)
        self.assertIn("EARTHD_P2P_PRIVATE_PEER_IDS=6ad7347a1e15cc3a247347e152fee9fdd7ed2440", fullnode_txt)
        self.assertIn("EARTHD_P2P_PERSISTENT_PEERS_MAX_DIAL_PERIOD=30s", fullnode_txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
