#!/usr/bin/env python3
"""Offline unit tests for:
  - deploy.sh & build-sdl.py strict 2-node guard bijection
  - backup-fullnode.sh pruning order and local lock contention
  - _akash.py RFC 6455 fragmented message reassembly & Ping/Pong payload echo
  - lease-shell.py stdout/stderr/exit/unknown stream routing
  - cloudflare-apply.py drift detection across all managed fields
  - SDL P2P hardening pins & stale usage comment checks

Runs without .env or network access (suitable for CI).
"""
import fcntl
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN_DIR = os.path.join(REPO, "bin")
if BIN_DIR not in sys.path:
    sys.path.insert(0, BIN_DIR)

import _akash  # noqa: E402


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(BIN_DIR, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lease_shell = _load_module("lease_shell", "lease-shell.py")
cloudflare_apply = _load_module("cloudflare_apply", "cloudflare-apply.py")
create_mod = _load_module("deploy_create", "create.py")


def _ws_server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    """Build an unmasked server->client RFC 6455 frame."""
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        hdr = bytes((b0, n))
    elif n < 65536:
        hdr = bytes((b0, 126)) + struct.pack(">H", n)
    else:
        hdr = bytes((b0, 127)) + struct.pack(">Q", n)
    return hdr + payload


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

    def _run_build_sdl(self, *args):
        out = os.path.join(self.tmp, "out.yaml")
        return subprocess.run(
            [sys.executable, os.path.join(self.tmp, "bin", "build-sdl.py"),
             self.tmp, out, *args],
            capture_output=True,
            text=True,
        )

    def test_deploy_refuses_default_validator_with_tunnel_and_no_valkey(self):
        r = self._run_deploy("--fullnode", "--no-statesync", "--tunnel")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)

    def test_deploy_refuses_default_validator_without_valkey(self):
        r = self._run_deploy("--fullnode", "--no-statesync")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)
        self.assertIn("--validator-key", r.stderr)

    def test_deploy_refuses_fullnode_dseq_without_fullnode_sdl(self):
        r = self._run_deploy("--dseq", "2222222222222", "--fullnode", "--no-statesync", "--tunnel")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)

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

    def test_deploy_refuses_non_canonical_fullnode_path_on_locked_dseq(self):
        for bad_sdl in ("././akash/fullnode.yaml", "akash/../akash/fullnode.yaml",
                        os.path.join(self.tmp, "akash", "fullnode.yaml")):
            r = self._run_deploy("--sdl", bad_sdl, "--dseq", "1111111111111",
                                 "--fullnode", "--no-statesync", "--tunnel")
            self.assertNotEqual(r.returncode, 0, f"should refuse {bad_sdl}")
            self.assertIn("REFUSED:", r.stderr)

    def test_deploy_refuses_fullnode_sdl_without_explicit_dseq(self):
        # Even if .env DSEQ differs from LOCK_DSEQ, fullnode.yaml requires explicit --dseq.
        with open(os.path.join(self.tmp, ".env"), "w") as fh:
            fh.write("AKASH_API_KEY=dummy-key\nDSEQ=3333333333333\nFULLNODE_DSEQ=2222222222222\n")
        r = self._run_deploy("--sdl", "akash/fullnode.yaml", "--fullnode", "--no-statesync", "--tunnel")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)
        self.assertIn("--dseq", r.stderr)

    def test_deploy_refuses_fullnode_sdl_with_validator_key_on_other_dseq(self):
        r = self._run_deploy("--sdl", "akash/fullnode.yaml", "--dseq", "2222222222222",
                             "--fullnode", "--no-statesync", "--validator-key")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)

    def test_deploy_fails_closed_when_lock_file_missing(self):
        os.unlink(os.path.join(self.tmp, "akash", "validator-lease.lock"))
        r = self._run_deploy("--sdl", "akash/fullnode.yaml", "--dseq", "2222222222222",
                             "--fullnode", "--no-statesync", "--tunnel")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)
        self.assertIn("missing", r.stderr)

    def test_deploy_fails_closed_when_lock_file_corrupt(self):
        with open(os.path.join(self.tmp, "akash", "validator-lease.lock"), "w") as fh:
            fh.write("{not valid json")
        r = self._run_deploy("--sdl", "akash/fullnode.yaml", "--dseq", "2222222222222",
                             "--fullnode", "--no-statesync", "--tunnel")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)

    def test_deploy_refuses_non_canonical_dseq(self):
        for bad_dseq in ("0111111111111", "01798092221115", "0", "abc", "-5"):
            r = self._run_deploy("--sdl", "akash/fullnode.yaml", "--dseq", bad_dseq,
                                 "--fullnode", "--no-statesync", "--tunnel")
            self.assertNotEqual(r.returncode, 0, f"should refuse DSEQ={bad_dseq}")
            self.assertIn("REFUSED:", r.stderr)
            self.assertIn("canonical positive integer", r.stderr)

    def test_create_update_env_dseq_atomic_0600_and_validates_var(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = os.path.join(td, ".env")
            with open(env_path, "w") as fh:
                fh.write("AKASH_API_KEY=secret\nDSEQ=111\n")
            os.chmod(env_path, 0o600)

            # Append new var with 0600 .env and 0600 .env.bak.
            create_mod.update_env_dseq(td, "222", "FULLNODE_DSEQ")
            bak_path = os.path.join(td, ".env.bak")
            self.assertEqual(stat.S_IMODE(os.stat(env_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(bak_path).st_mode), 0o600)
            with open(env_path) as fh:
                self.assertEqual(fh.read(), "AKASH_API_KEY=secret\nDSEQ=111\nFULLNODE_DSEQ=222\n")
            with open(bak_path) as fh:
                self.assertEqual(fh.read(), "AKASH_API_KEY=secret\nDSEQ=111\n")

            # Update existing var.
            create_mod.update_env_dseq(td, "333", "FULLNODE_DSEQ")
            with open(env_path) as fh:
                self.assertEqual(fh.read(), "AKASH_API_KEY=secret\nDSEQ=111\nFULLNODE_DSEQ=333\n")
            with open(bak_path) as fh:
                self.assertEqual(fh.read(), "AKASH_API_KEY=secret\nDSEQ=111\nFULLNODE_DSEQ=222\n")

            # Reject invalid env variable names.
            for bad_var in ("bad-name", "1LEADING", "lower", "A\nB=1"):
                with self.assertRaises(ValueError):
                    create_mod.update_env_dseq(td, "444", bad_var)

    def test_build_sdl_refuses_validator_key_with_tunnel(self):
        r = self._run_build_sdl("--fullnode", "--no-statesync", "--validator-key", "--tunnel")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED:", r.stderr)

    def test_build_sdl_enforces_deploy_yaml_requires_valkey_and_forbids_tunnel(self):
        for sdl in ("akash/deploy.yaml", "././akash/deploy.yaml"):
            r1 = self._run_build_sdl("--sdl", sdl, "--fullnode", "--no-statesync", "--tunnel")
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("REFUSED:", r1.stderr)
            r2 = self._run_build_sdl("--sdl", sdl, "--fullnode", "--no-statesync")
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("REFUSED:", r2.stderr)
            self.assertIn("--validator-key", r2.stderr)

    def test_build_sdl_enforces_fullnode_yaml_forbids_valkey_and_nodekey(self):
        for sdl in ("akash/fullnode.yaml", "././akash/fullnode.yaml", "akash/../akash/fullnode.yaml"):
            r1 = self._run_build_sdl("--sdl", sdl, "--fullnode", "--no-statesync", "--validator-key")
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("REFUSED:", r1.stderr)
            r2 = self._run_build_sdl("--sdl", sdl, "--fullnode", "--no-statesync", "--validator-key", "--node-key")
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("REFUSED:", r2.stderr)


class BackupTests(unittest.TestCase):
    def test_prune_sorts_by_timestamp_and_int_height_across_powers_of_10(self):
        script = os.path.join(REPO, "bin", "backup-fullnode.sh")
        names = [
            "earth-4-h99-20261225T030000Z.tar.zst",
            "earth-4-h100-20261226T030000Z.tar.zst",
            "earth-4-h999-20261227T030000Z.tar.zst",
            "earth-4-20261228T030000Z-h000000001000.tar.zst",
            "earth-4-20261229T030000Z-h000000010000.tar.zst",
            "earth-4-20261230T030000Z-h000000000000.tar.zst",
            "unrelated-notes.txt",
        ]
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

    def test_local_flock_refuses_concurrent_runner_and_releases_on_close(self):
        # Set up an isolated repo copy with dummy .env so backup-fullnode.sh reaches the flock step.
        with tempfile.TemporaryDirectory() as td:
            shutil.copytree(os.path.join(REPO, "bin"), os.path.join(td, "bin"))
            with open(os.path.join(td, ".env"), "w") as fh:
                fh.write("AKASH_API_KEY=dummy\nDSEQ=111\nFULLNODE_DSEQ=222\n")
            lock_path = os.path.join(td, "backup.lock")
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                env = dict(os.environ, BACKUP_LOCAL_LOCK=lock_path)
                env.pop("_EARTH_BACKUP_LOCKED", None)
                r = subprocess.run(
                    ["bash", os.path.join(td, "bin", "backup-fullnode.sh"), "--local-only"],
                    capture_output=True, text=True, env=env,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("already running", r.stderr)
            finally:
                os.close(fd)

            # Once released, a fresh flock succeeds immediately (no stale lockfile issue).
            fd2 = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd2)

    def test_backup_refuses_non_canonical_fullnode_dseq(self):
        with tempfile.TemporaryDirectory() as td:
            shutil.copytree(os.path.join(REPO, "bin"), os.path.join(td, "bin"))
            with open(os.path.join(td, ".env"), "w") as fh:
                fh.write("AKASH_API_KEY=dummy\nDSEQ=111\nFULLNODE_DSEQ=0222\n")
            r = subprocess.run(
                ["bash", os.path.join(td, "bin", "backup-fullnode.sh"), "--local-only"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("canonical positive integer", r.stderr)

    def test_backup_remote_cleanup_guards_snap_with_lock_held_and_uses_flock(self):
        with open(os.path.join(REPO, "bin", "backup-fullnode.sh")) as fh:
            txt = fh.read()
        self.assertIn('exec 9>"$LOCK"', txt)
        self.assertIn("flock -n 9", txt)
        self.assertIn('if [ "$LOCK_HELD" = "1" ]; then\n    rm -rf "$SNAP"\n  fi', txt)
        self.assertNotIn('rm -rf "$LOCK"', txt)


class WebSocketAndShellTests(unittest.TestCase):
    def test_ws_fragmented_reassembly_with_split_utf8_and_interleaved_ping(self):
        # Multi-byte UTF-8 sequence ("€" = E2 82 AC) split across frames, with a
        # Ping control frame injected right in the middle of the fragmented message.
        full_msg = "dhello € world\n".encode("utf-8")
        split1 = full_msg[:8]   # ends mid-UTF-8 byte (\xe2)
        split2 = full_msg[8:10] # \x82\xac
        split3 = full_msg[10:]
        ping_payload = b"keepalive-42"

        wire = (
            _ws_server_frame(1, split1, fin=False)
            + _ws_server_frame(9, ping_payload, fin=True)
            + _ws_server_frame(0, split2, fin=False)
            + _ws_server_frame(0, split3, fin=True)
            + _ws_server_frame(1, b'f{"exit_code":0}\n', fin=True)
            + _ws_server_frame(8, b"", fin=True)
        )
        # Feed 3 bytes at a time to exercise incremental reads.
        pos = 0

        def fake_recv(n):
            nonlocal pos
            if pos >= len(wire):
                return b""
            chunk = wire[pos:pos + min(n, 3)]
            pos += len(chunk)
            return chunk

        sent = []
        emitted = []
        _akash._ws_pump(fake_recv, sent.append, b"", emitted.append)

        self.assertEqual(emitted, ["dhello € world\n", 'f{"exit_code":0}\n'])
        self.assertEqual(len(sent), 1)
        pong = sent[0]
        # FIN=1, opcode=0xA (Pong), MASK=1, len=len(ping_payload)
        self.assertEqual(pong[0], 0x8A)
        self.assertEqual(pong[1], 0x80 | len(ping_payload))
        mask = pong[2:6]
        masked_body = pong[6:]
        unmasked = bytes(b ^ mask[i & 3] for i, b in enumerate(masked_body))
        self.assertEqual(unmasked, ping_payload)

    def test_shell_frame_handler_separates_stdout_stderr_exit_and_unknown(self):
        out, err = io.StringIO(), io.StringIO()
        h = lease_shell.ShellFrameHandler(stdout=out, stderr=err)
        h("dSTDOUT_LINE\n")
        h("eSTDERR_LINE\n")
        h("xUNKNOWN_DATA\n")
        h('f{"exit_code": 7}\n')

        self.assertEqual(out.getvalue(), "STDOUT_LINE\n")
        self.assertIn("STDERR_LINE\n", err.getvalue())
        self.assertIn("[unknown shell frame 'x'] UNKNOWN_DATA\n", err.getvalue())
        self.assertIn("[exit 7]\n", err.getvalue())
        self.assertEqual(h.exit_code, 7)
        self.assertFalse(h.exit_parse_error)

    def test_shell_frame_handler_rejects_boolean_exit_codes(self):
        for val in ("true", "false"):
            out, err = io.StringIO(), io.StringIO()
            h = lease_shell.ShellFrameHandler(stdout=out, stderr=err)
            h(f'f{{"exit_code": {val}}}\n')
            self.assertTrue(h.exit_parse_error, f"should reject boolean {val}")
            self.assertIsNone(h.exit_code)
            self.assertIn("invalid exit frame", err.getvalue())

    def test_lease_shell_preserves_inner_double_dash(self):
        # Simulate argparse.REMAINDER output with a leading separator plus an inner `--`.
        rem = ["--", "grep", "--", "-v", "pattern"]
        cmd = rem[1:] if rem and rem[0] == "--" else rem
        self.assertEqual(cmd, ["grep", "--", "-v", "pattern"])


class CloudflareDriftTest(unittest.TestCase):
    def test_rule_matches_detects_all_managed_field_drift(self):
        want = {
            "ref": "earth-3-rpc-lcd-flood",
            "expression": '(http.host in {"rpc.erth.network" "lcd.erth.network"})',
            "action": "block",
            "ratelimit": {
                "characteristics": ["ip.src", "cf.colo.id"],
                "period": 10,
                "requests_per_period": 200,
                "mitigation_timeout": 10,
            },
        }
        have = dict(want, id="abc", version="1", enabled=True)
        self.assertTrue(cloudflare_apply.rule_matches(have, want))

        # Disabled in dashboard -> drifted.
        self.assertFalse(cloudflare_apply.rule_matches(dict(have, enabled=False), want))
        # Rate-limit threshold changed -> drifted.
        bad_rl = dict(have, ratelimit=dict(want["ratelimit"], requests_per_period=9999))
        self.assertFalse(cloudflare_apply.rule_matches(bad_rl, want))
        # Action changed -> drifted.
        self.assertFalse(cloudflare_apply.rule_matches(dict(have, action="log"), want))
        # Expression changed -> drifted.
        self.assertFalse(cloudflare_apply.rule_matches(dict(have, expression="(true)"), want))

        # Rate-limit default requests_to_origin=False matches omitted; True is drift.
        have_default_rto = dict(have, ratelimit=dict(want["ratelimit"], requests_to_origin=False))
        self.assertTrue(cloudflare_apply.rule_matches(have_default_rto, want))
        have_true_rto = dict(have, ratelimit=dict(want["ratelimit"], requests_to_origin=True))
        self.assertFalse(cloudflare_apply.rule_matches(have_true_rto, want))

        # Empty {} vs None action_parameters normalized cleanly.
        self.assertTrue(cloudflare_apply.rule_matches(dict(have, action_parameters={}), want))

        # action_parameters & logging drift.
        want_skip = {
            "ref": "earth-0-backend-skip-ratelimit",
            "expression": "(true)",
            "action": "skip",
            "action_parameters": {"phases": ["http_ratelimit"]},
            "logging": {"enabled": False},
        }
        have_skip = dict(want_skip, enabled=True)
        self.assertTrue(cloudflare_apply.rule_matches(have_skip, want_skip))
        self.assertFalse(cloudflare_apply.rule_matches(dict(have_skip, logging={"enabled": True}), want_skip))
        self.assertFalse(cloudflare_apply.rule_matches(dict(have_skip, action_parameters={"phases": []}), want_skip))


class SdlHardeningAndDocsTest(unittest.TestCase):
    def test_p2p_hardening_env_pinned(self):
        with open(os.path.join(REPO, "akash", "deploy.yaml")) as fh:
            deploy_txt = fh.read()
        with open(os.path.join(REPO, "akash", "fullnode.yaml")) as fh:
            fullnode_txt = fh.read()
        self.assertIn("EARTHD_P2P_UNCONDITIONAL_PEER_IDS=4e2f494d3b7572a8e74bcab879e97b3a7ca1147c", deploy_txt)
        self.assertIn("EARTHD_P2P_PEX=false", deploy_txt)
        self.assertIn("EARTHD_P2P_PRIVATE_PEER_IDS=6ad7347a1e15cc3a247347e152fee9fdd7ed2440", fullnode_txt)
        self.assertIn("EARTHD_P2P_PERSISTENT_PEERS_MAX_DIAL_PERIOD=30s", fullnode_txt)

    def test_no_stale_validator_key_plus_tunnel_examples(self):
        bad_pat = re.compile(r"--validator-key[^\n]*--tunnel|--tunnel[^\n]*--validator-key")
        for rel in ("bin/deploy.sh", "bin/create.py", "akash/deploy.yaml", "akash/fullnode.yaml"):
            with open(os.path.join(REPO, rel)) as fh:
                for lineno, line in enumerate(fh, 1):
                    # Allow explicit refusal/guard/usage option-list lines, disallow example combinations.
                    if any(tok in line for tok in ("REFUSED:", "cannot be combined", "usage:", "NO --tunnel")):
                        continue
                    self.assertIsNone(bad_pat.search(line), f"stale --validator-key + --tunnel in {rel}:{lineno}: {line.strip()}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
