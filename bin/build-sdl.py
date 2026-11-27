#!/usr/bin/env python3
"""Build the SDL that actually gets submitted: akash/deploy.yaml, checked
against the chain release being deployed, + secrets from .env.

Textual insertion, not a YAML round-trip, so the committed file's comments and
exact shape survive into what the provider receives. A round-trip would also
risk turning version: "2.0" into a float, which the SDL parser rejects.
"""
import argparse
import base64
import hashlib
import json
import os, re, sys, yaml

ap = argparse.ArgumentParser()
ap.add_argument("repo")                       # this repo
ap.add_argument("out")                        # where to write the submitted copy
ap.add_argument("digest", nargs="?")          # the chain release's image, ghcr.io/zenopie/earth-network-chain@sha256:...
ap.add_argument("--sdl", default="akash/deploy.yaml",
                help="which SDL to build, relative to the repo")
ap.add_argument("--validator-key", action="store_true",
                help="with --fullnode: inject PRIV_VALIDATOR_KEY_B64, the key "
                     "that can double-sign. MUST NOT be submitted while any other "
                     "node holding that key is running earthd.")
ap.add_argument("--tunnel", action="store_true",
                help="with --fullnode: inject the real TUNNEL_TOKEN instead of the "
                     "placeholder, so this node starts serving rpc/lcd.")
ap.add_argument("--no-statesync", action="store_true",
                help="with --fullnode: this node does not state sync. Either it "
                     "already holds the data (resuming a volume) or it replays "
                     "from block 1 with the binaries driven by hand across the "
                     "upgrade heights. Relaxes only the state-sync assertion; "
                     "every no-consensus-key guarantee still applies.")
ap.add_argument("--node-key", action="store_true",
                help="with --fullnode --validator-key: also inject NODE_KEY_B64, so "
                     "a validator on a NEW lease has the p2p id joiners were told "
                     "to dial, from its first boot. Only "
                     "with --validator-key: a second node carrying the same node "
                     "key is two peers claiming one id.")
ap.add_argument("--relayer", action="store_true",
                help="with --fullnode: inject RELAYER_MNEMONIC into the relayer "
                     "service. Opt-in: refused unless the SDL sets the relayer's "
                     "ENABLED=true, so the key never ships to a lease that does "
                     "not run it.")
ap.add_argument("--genesis",
                help="with --validator-key: a genesis.json (e.g. the launch tag's "
                     "release asset) to check the key against. It must hash to "
                     "akash/genesis.sha256 and its gentx must name this key.")
ap.add_argument("--fullnode", action="store_true",
                help="required. Keeps VALIDATOR_MNEMONIC and RELAYER_MNEMONIC out "
                     "of the SDL; with nothing else it builds a node with NO "
                     "consensus key, no NODE_KEY_B64 and a tunnel token "
                     "placeholder. The validator adds --validator-key, "
                     "--node-key and --tunnel.")
args = ap.parse_args()
repo, out, digest, fullnode = args.repo, args.out, args.digest, args.fullnode
want_valkey, want_tunnel = args.validator_key, args.tunnel
want_nodekey = args.node_key
want_relayer = args.relayer
assert not args.genesis or want_valkey, "--genesis only applies with --validator-key"
assert not want_nodekey or (fullnode and want_valkey), \
    "--node-key only applies with --fullnode --validator-key"

# launch/launch.json, the launch identities the chain repo's ceremony took
# (--launch): the consensus pubkey the launch genesis's one gentx names, which
# --validator-key requires (change it only together with a new gentx), and the
# keys that signed an earlier chain under this chain id, whose signatures at the same heights
# under the same chain id are double-sign evidence: never again.
LAUNCH = json.load(open(os.path.join(repo, "launch/launch.json")))
# The chain id: launch.json's, this repo's one copy of it. The node and the
# relayer read theirs from the image's genesis, so an SDL carries none.
EXPECTED_CHAIN_ID = LAUNCH["chain_id"]


def ed25519_pub(text, what):
    """The 32 key bytes of a base64 ed25519 pubkey, refusing any non-canonical
    spelling: keys are compared as bytes, so a padding or alphabet variant of a
    used key cannot pass as a new one (round-7 R7-C-4)."""
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception as e:
        raise AssertionError("%s is not base64: %s" % (what, e))
    assert len(raw) == 32 and base64.b64encode(raw).decode() == text, (
        "%s is not the canonical base64 of a 32-byte ed25519 key" % what)
    return raw


EXPECTED_CONSENSUS_PUBKEY = LAUNCH["consensus_pubkey"]
EXPECTED_CONSENSUS_RAW = ed25519_pub(EXPECTED_CONSENSUS_PUBKEY, "launch.json consensus_pubkey")
USED_CONSENSUS_RAW = {ed25519_pub(k, "launch.json used_consensus_keys") for k in LAUNCH["used_consensus_keys"]}
no_statesync = args.no_statesync
# earth-edge's image (edge/, bin/build-edge.sh). The SDL pins it by digest
# in the file; the all-zero digest is the placeholder before the first build.
EDGE_IMAGE_REPO = "ghcr.io/zenopie/earth-network-edge"
EDGE_PLACEHOLDER = "sha256:" + "0" * 64
# The node and relayer run this repository's node image (node/Dockerfile,
# bin/build-node.sh), built FROM the chain's generic image named in
# node/base.pin. Never the chain image itself: it has none of our entrypoint
# (no injected keys, no keyless guard, no cosmovisor, no relayer).
NODE_IMAGE_REPO = "ghcr.io/zenopie/earth-network-node"
CHAIN_IMAGE_REPO = "ghcr.io/zenopie/earth-network-chain"
PLACEHOLDER = "sha256:" + "0" * 64
# Without --fullnode this script used to inject VALIDATOR_MNEMONIC after a
# VALIDATOR_BONDED line for a DEV_INIT devnet. akash/deploy.yaml has no such line
# on purpose, so the mnemonic never reaches a lease: refuse up front.
if not fullnode:
    sys.exit("build-sdl.py: pass --fullnode (the validator is built with "
             "--fullnode --no-statesync --validator-key --node-key --tunnel; "
             "see RELAUNCH.md, section 3)")
assert not no_statesync or fullnode, \
    "--no-statesync only applies on top of --fullnode"
assert not (want_valkey or want_tunnel) or fullnode, \
    "--validator-key and --tunnel only apply on top of --fullnode"

# A cloudflared that cannot authenticate is the point, not an oversight: the
# sync node must NOT attach a replica to the live tunnel, or Cloudflare
# load-balances real traffic onto a node that is still catching up. cloudflared
# restart-loops on this, harmlessly, until the real token is put in by an
# in-place env PUT at swap time.
TUNNEL_PLACEHOLDER = "PLACEHOLDER-not-a-token-set-at-tunnel-swap"

env = {}
for line in open(os.path.join(repo, ".env")):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        v = v.strip()
        # Strip surrounding quotes the way `source .env` would. Without this the
        # quotes travel into the SDL as part of the value, and the container gets
        # a mnemonic that starts with a double quote -- which BIP39 rejects with
        # "invalid mnemonic", killing DEV_INIT at key recovery.
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        env[k.strip()] = v

s = open(os.path.join(repo, args.sdl)).read()

# The node image is committed in the file (bin/build-node.sh --pin), each line
# with the chain image it was built FROM as a comment. The digest given here is
# the chain release being deployed (bin/deploy.sh and bin/create.sh resolve the
# tag): it must be node/base.pin and the FROM of both lines, so what is
# deployed is the node image built on that release, not one built on another.
base_pin = open(os.path.join(repo, "node/base.pin")).read().strip()
assert re.fullmatch(re.escape(CHAIN_IMAGE_REPO) + r"@sha256:[0-9a-f]{64}", base_pin), (
    "node/base.pin is not %s@sha256:<64 hex>: %r" % (CHAIN_IMAGE_REPO, base_pin))
node_lines = re.findall(r'(?m)^\s*image:\s*(\S+)[ \t]*(?:#\s*FROM\s+(\S+))?[ \t]*$', s)
node_lines = [(i, f) for i, f in node_lines if i.startswith(NODE_IMAGE_REPO + "@")]
assert len(node_lines) == 2, "expected the node and relayer %s image lines, found %d" % (NODE_IMAGE_REPO, len(node_lines))
for i, f in node_lines:
    assert f == base_pin, (
        "node image %s… was built FROM %r, node/base.pin is %s…: rebuild it (bin/build-node.sh --pin)"
        % (i[:60], f, base_pin[:60]))
if digest:
    dm = re.fullmatch(r"(ghcr\.io/[a-z0-9._/-]+)@sha256:[0-9a-f]{64}", digest)
    assert dm, "digest %r is not ghcr.io/<repo>@sha256:<64 hex>" % digest
    assert dm.group(1) == CHAIN_IMAGE_REPO, (
        "the release digest must name %s (the chain release), not %s" % (CHAIN_IMAGE_REPO, dm.group(1)))
    assert digest == base_pin, (
        "chain release %s… is not node/base.pin %s…: the committed node image is built on "
        "another release. bin/build-node.sh --base <tag>, commit, --pin, commit (RELAUNCH.md 1.5)"
        % (digest[:60], base_pin[:60]))
    print("release:      %s… is node/base.pin and the node image's FROM" % digest.split("@")[-1][:19])

# A --fullnode SDL without --validator-key describes a node that must not be
# able to sign. Saying so in the SDL is not enough: the entrypoint only ever
# OVERWRITES priv_validator_key.json, so a volume that was once a validator
# still has one and CometBFT will sign from it. That produced a 69-block fork on
# 2026-09-01. REQUIRE_NO_CONSENSUS_KEY=1 makes the container refuse to start if
# such a file is present, turning a silent fork into a loud halt.
if fullnode and not want_valkey:
    guard_anchor = "      - DEV_INIT=0\n"
    assert s.count(guard_anchor) == 1, "DEV_INIT anchor moved"
    s = s.replace(guard_anchor, guard_anchor + "      - REQUIRE_NO_CONSENSUS_KEY=1\n")

# The consensus key the genesis gentx names (and, with --node-key, the node key
# that fixes the peer id). Base64 in .env, passed through verbatim -- the
# entrypoint decodes them; raw JSON here would be a YAML flow mapping. DEV_INIT=0
# creates no account, so the mnemonic stays out. PRIV_VALIDATOR_KEY_B64 can
# double-sign: a validator with real stake should move to PRIV_VALIDATOR_LADDR
# and a remote signer (akash/REMOTE_SIGNER.md).
if fullnode and want_valkey:
    key_anchor = "      - DEV_INIT=0\n"
    assert s.count(key_anchor) == 1, "DEV_INIT anchor moved"
    assert env.get("PRIV_VALIDATOR_KEY_B64"), "no PRIV_VALIDATOR_KEY_B64 in .env to promote with"
    s = s.replace(key_anchor,
                  key_anchor + f"      - PRIV_VALIDATOR_KEY_B64={env['PRIV_VALIDATOR_KEY_B64']}\n")
    if want_nodekey:
        assert env.get("NODE_KEY_B64"), "no NODE_KEY_B64 in .env for --node-key"
        s = s.replace(key_anchor,
                      key_anchor + f"      - NODE_KEY_B64={env['NODE_KEY_B64']}\n")

# cloudflared: the tunnel token replaces the empty env list
anchor = "    env: []\n"
assert s.count(anchor) == 1, "cloudflared env anchor moved"
use_placeholder = fullnode and not want_tunnel
s = s.replace(anchor, "    env:\n      - TUNNEL_TOKEN=%s\n"
              % (TUNNEL_PLACEHOLDER if use_placeholder else env["TUNNEL_TOKEN"]))

# relayer: its key, only with --relayer (BD-9). Injected the same way and for
# the same reason as the other two — it reaches the provider either way, what
# this avoids is it reaching a public repository. Opt-in, and only when the
# relayer is switched on (checked below): the key pays gas and holds nothing
# else, but "low value" is not a reason to spread it.
anchor = "      - LINK_ON_START="
if want_relayer:
    assert anchor in s, "--relayer: no LINK_ON_START line to anchor RELAYER_MNEMONIC on"
    assert env.get("RELAYER_MNEMONIC"), "--relayer: no RELAYER_MNEMONIC in .env"
    line = s[s.index(anchor):]
    line = line[:line.index("\n") + 1]
    s = s.replace(line, line + f"      - RELAYER_MNEMONIC={env['RELAYER_MNEMONIC']}\n")

# edge: the backend's credential, as a hash (R5-E-7). The backend sends
# `Authorization: Basic base64("earth-backend:" + CHAIN_EDGE_TOKEN)` to
# rpc/lcd (backend services/edge.py); earth-edge gives a request whose header
# hashes to this the slots reserved for the backend. Only the hash reaches the
# provider. Required for the public node (--tunnel): without it the backend
# shares every slot with anonymous traffic.
BACKEND_USER = "earth-backend"
anchor = "      - EDGE_LCD_LISTEN=:1317\n"
assert s.count(anchor) == 1, "edge EDGE_LCD_LISTEN anchor moved"
tok = env.get("CHAIN_EDGE_TOKEN", "")
if tok:
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,128}", tok), (
        "CHAIN_EDGE_TOKEN must be 32-128 characters of [A-Za-z0-9_-] (as the backend requires)")
    hdr = "Basic " + base64.b64encode(("%s:%s" % (BACKEND_USER, tok)).encode()).decode()
    s = s.replace(anchor, anchor + "      - EDGE_BACKEND_AUTH_SHA256=%s\n"
                  % hashlib.sha256(hdr.encode()).hexdigest())
else:
    assert not want_tunnel, (
        "--tunnel with no CHAIN_EDGE_TOKEN in .env: the public edge would reserve "
        "nothing for the backend (R5-E-7). Put the backend's CHAIN_EDGE_TOKEN in .env.")

open(out, "w").write(s)

# Verify what we built rather than trusting the string edits.
d = yaml.safe_load(s)
assert d["version"] == "2.0", f'version became {d["version"]!r}'
svcs = d["services"]
assert set(svcs) == {"node", "edge", "relayer", "cloudflared"}, sorted(svcs)

def envmap(name):
    if name not in svcs:
        return {}
    return dict(e.split("=", 1) for e in (svcs[name].get("env") or []))

n, c, r = envmap("node"), envmap("cloudflared"), envmap("relayer")
# A fresh volume has to end up with a validator signing blocks, and there are
# exactly two ways for that to happen. DEV_INIT=1 builds a throwaway chain and
# makes its own. DEV_INIT=0 joins the image's genesis, which only produces
# blocks if that genesis already names a validator AND this node holds the
# matching consensus key. Asserting DEV_INIT=1 outright was right while the
# release genesis had no gentx; now it would forbid the correct configuration.
if fullnode:
    # The inverse of the check below, and the reason --fullnode exists. A second
    # node that came up holding the live validator's consensus key would sign at
    # heights the first node is also signing: equivocation, on a chain where one
    # validator holds all the voting power.
    for var in ("VALIDATOR_MNEMONIC",) + (() if want_nodekey else ("NODE_KEY_B64",)):
        assert var not in n, (
            f"--fullnode built an SDL carrying {var}. This node must hold no "
            "signing identity; refusing to submit one that does.")
    if want_valkey:
        assert n.get("PRIV_VALIDATOR_KEY_B64"), "--validator-key injected nothing"
        try:
            pvk = json.loads(base64.b64decode(n["PRIV_VALIDATOR_KEY_B64"]))
        except Exception as e:
            raise AssertionError("PRIV_VALIDATOR_KEY_B64 is not base64 of JSON: %s" % e)
        assert "priv_key" in pvk and "address" in pvk and "pub_key" in pvk, \
            "PRIV_VALIDATOR_KEY_B64 is not a priv_validator_key.json"
        # BD-11: the key must be the one the genesis names, and never one that
        # signed an earlier chain under this chain id. A swapped .env otherwise brings up a
        # validator with no power, or re-signs old heights with the old key.
        pub = pvk["pub_key"].get("value", "")
        raw = ed25519_pub(pub, "PRIV_VALIDATOR_KEY_B64 pub_key")
        assert raw not in USED_CONSENSUS_RAW, (
            "PRIV_VALIDATOR_KEY_B64 is a consensus key that signed an earlier "
            "chain under this chain id (%s…). It must never sign again under this chain id." % pub[:8])
        assert raw == EXPECTED_CONSENSUS_RAW, (
            "PRIV_VALIDATOR_KEY_B64 pubkey %s… is not the launch gentx's %s…"
            % (pub[:8], EXPECTED_CONSENSUS_PUBKEY[:8]))
        addr = hashlib.sha256(raw).hexdigest()[:40].upper()
        assert pvk["address"].upper() == addr, (
            "priv_validator_key.json address %s does not derive from its pubkey "
            "(%s): the file was edited" % (pvk["address"], addr))
        if args.genesis:
            graw = open(args.genesis, "rb").read()
            pin = open(os.path.join(repo, "akash/genesis.sha256")).read().split()[0]
            assert hashlib.sha256(graw).hexdigest() == pin, (
                "--genesis %s does not hash to akash/genesis.sha256" % args.genesis)
            gjson = json.loads(graw)
            assert gjson["chain_id"] == EXPECTED_CHAIN_ID, (
                "--genesis is chain %s, launch.json says %s" % (gjson["chain_id"], EXPECTED_CHAIN_ID))
            gtx = gjson["app_state"]["genutil"]["gen_txs"]
            gpubs = [m.get("pubkey", {}).get("key") for t in gtx for m in t["body"]["messages"]]
            assert raw in {base64.b64decode(g or "") for g in gpubs}, (
                "the pinned genesis's gentx names %s, not this key" % gpubs)
    else:
        assert "PRIV_VALIDATOR_KEY_B64" not in n, (
            "--fullnode built an SDL carrying PRIV_VALIDATOR_KEY_B64 without "
            "--validator-key. Two nodes holding this key sign the same heights, "
            "which on a one-validator chain is self-slashing equivocation.")
        assert n.get("REQUIRE_NO_CONSENSUS_KEY") == "1", (
            "keyless --fullnode SDL without REQUIRE_NO_CONSENSUS_KEY=1: the SDL "
            "carrying no key does not mean the volume carries no key")
    assert n.get("DEV_INIT") == "0", "--fullnode must join an existing chain, not init one"
    if not no_statesync:
        assert n.get("STATESYNC_RPC_SERVERS"), (
            "--fullnode with no STATESYNC_RPC_SERVERS. Pass --no-statesync: "
            "this SDL is the full-history node, which never state syncs (and "
            "the check below refuses STATESYNC_RPC_SERVERS outright).")
    else:
        # A full-history node starts its volume at block 1 (or resumes one it
        # already filled). This is the ONLY thing --no-statesync relaxes; every
        # no-signing-identity guarantee above still applies.
        assert not n.get("STATESYNC_RPC_SERVERS"), (
            "--no-statesync with STATESYNC_RPC_SERVERS set: state sync would "
            "jump this node to a trusted height and it would never hold the "
            "early blocks that are the whole point of replaying.")
    # Present, but allowed to be empty. A node that has to reach the network
    # needs peers, and forgetting them is the mistake this catches. But
    # the chain runs ONE node -- the validator, which is also the full-history
    # RPC node behind rpc/lcd.erth.network -- so there is nobody to dial, and naming a dead peer only
    # produces a reconnect error every few seconds. An explicitly empty value
    # says "deliberately alone"; a missing key still says "you forgot".
    assert "PERSISTENT_PEERS" in n, (
        "--fullnode with no PERSISTENT_PEERS key: set it, empty if this node is "
        "deliberately the only one on the network")
    if want_relayer:
        assert r.get("ENABLED") == "true", (
            "--relayer with the relayer's ENABLED not true: the key would ship to "
            "a lease that never uses it")
    else:
        assert "RELAYER_MNEMONIC" not in r, (
            "SDL carries RELAYER_MNEMONIC without --relayer; the key has no "
            "business reaching a provider that does not run the relayer")

# An SDL with a <placeholder> left in it would boot a node that dials, or
# advertises, nothing real. Fill it in or comment the line out.
for svc in svcs:
    for k, v in envmap(svc).items():
        assert not ("<" in v and ">" in v), f"{svc}: {k}={v} is an unfilled placeholder"

assert "CHAIN_ID" not in n, (
    "node env sets CHAIN_ID: the node reads its chain id from the image's "
    "genesis (launch.json chain_id is %s)" % EXPECTED_CHAIN_ID)

# BD-1: RESET_ON_GENESIS_MISMATCH=1 wipes config/ and data/ when the volume's
# genesis differs from the image's. On the only node that is the whole chain.
# Refused outright, whatever its value: a mismatch must stop the node, not
# reset it.
assert "RESET_ON_GENESIS_MISMATCH" not in n, (
    "RESET_ON_GENESIS_MISMATCH is set: on the chain's only node it can destroy all "
    "chain state on one image bump. Remove it (final audit BD-1).")

# Private (unsigned) txs need the SDK's no-op app mempool; any max-txs >= 0
# rejects them in CheckTx. Every node on this chain, every SDL.
assert n.get("EARTHD_MEMPOOL_MAX_TXS") == "-1", (
    "EARTHD_MEMPOOL_MAX_TXS must be -1: the priority and sender-nonce mempools "
    "reject zero-signer txs, i.e. every claim, vote and private transfer")
assert "uanml" not in n.get("MIN_GAS_PRICES", ""), \
    "ANML is shielded-only and refused as a fee; MIN_GAS_PRICES is uerth only"

# The one node is also the full-history node the privacy indexer reads. Its
# job includes every block and every block's results from height 1, which the
# indexer downloads in full ranges through rpc.erth.network; a gap is an index
# wallets cannot use, and it can never be refilled on this volume.
for k, want in (("EARTHD_PRUNING", "nothing"),
                ("EARTHD_MIN_RETAIN_BLOCKS", "0"),
                ("EARTHD_STORAGE_DISCARD_ABCI_RESPONSES", "false"),
                ("EARTHD_TX_INDEX_INDEXER", "kv"),
                # The data volume grows without bound; cosmovisor's pre-upgrade
                # copy of data/ is what filled the last chain's disk and halted it.
                ("UNSAFE_SKIP_BACKUP", "true")):
    assert n.get(k) == want, f"the full-history node needs {k}={want}, has {n.get(k)!r}"
# BD-6: the public RPC/LCD is served by the only signer. Bound what one burst
# of queries can take from consensus (the allowlist and per-class caps are
# the edge filter's, per-IP limits Cloudflare's).
qgl = n.get("EARTHD_QUERY_GAS_LIMIT", "0")
assert qgl.isdigit() and int(qgl) > 0, "EARTHD_QUERY_GAS_LIMIT must be set and > 0 (0 is unbounded)"
for k, cap in (("EARTHD_RPC_MAX_OPEN_CONNECTIONS", 200),
               ("EARTHD_API_MAX_OPEN_CONNECTIONS", 400)):
    v = n.get(k, "")
    assert v.isdigit() and 0 < int(v) <= cap, f"{k} must be set to 1..{cap}, has {v!r}"
# R5-E-1: no address events in the tx index. An address search is a
# whole-history scan CometBFT cannot cancel; the edge serves only tx.height=N,
# and this keeps a misrouted hostname or a direct caller from finding one.
# Empty indexes everything, so it must be set, and to IBC packet keys only
# (what an rly relayer searches by).
ie = n.get("EARTHD_INDEX_EVENTS", "").split()
assert ie, "EARTHD_INDEX_EVENTS must be set (empty indexes every event attribute, addresses included)"
IBC_PACKET_TYPES = {"send_packet", "recv_packet", "write_acknowledgement", "acknowledge_packet", "timeout_packet"}
IBC_PACKET_KEYS = {"packet_sequence", "packet_src_channel", "packet_dst_channel", "packet_src_port", "packet_dst_port"}
for k in ie:
    typ, _, attr = k.partition(".")
    assert typ in IBC_PACKET_TYPES and attr in IBC_PACKET_KEYS, (
        "EARTHD_INDEX_EVENTS entry %r: only IBC packet keys are indexed (an address key "
        "makes every tx of that address one unbounded search)" % k)
# R5-E-2: a simulate has no fee; unset, wasmd lets one burn the 100M block gas.
sgl = n.get("EARTHD_WASM_SIMULATION_GAS_LIMIT", "")
assert sgl.isdigit() and 0 < int(sgl) <= 20_000_000, (
    "EARTHD_WASM_SIMULATION_GAS_LIMIT must be set to 1..20M (the chain default is 10M), has %r" % sgl)
# R3-BD-1: no subscriptions at all. Nothing of ours subscribes, and a socket
# is how tx_search got past Cloudflare's URI checks; the edge filter refuses
# /websocket, and this is the node's own half of that.
assert n.get("EARTHD_RPC_MAX_SUBSCRIPTION_CLIENTS") == "0", (
    "EARTHD_RPC_MAX_SUBSCRIPTION_CLIENTS must be 0 (akash/README.md, \"Public RPC and LCD\")")
assert n.get("EARTHD_RPC_UNSAFE") == "false", "EARTHD_RPC_UNSAFE must be false"
assert not n.get("STATESYNC_RPC_SERVERS"), (
    "STATESYNC_RPC_SERVERS set: state sync floors the node at its trust height "
    "and the indexer would have a permanent hole below it")
if want_tunnel:
    assert c.get("TUNNEL_TOKEN", "").startswith("eyJ"), "--tunnel injected no real token"
else:
    assert c.get("TUNNEL_TOKEN") == TUNNEL_PLACEHOLDER, (
        "--fullnode must not carry the live tunnel token: a second replica on "
        "that tunnel splits real traffic onto a node that is still syncing")
if r and r.get("ENABLED") == "true":
    rm = r.get("RELAYER_MNEMONIC", "")
    assert len(rm.split()) in (12, 24), "relayer enabled but its mnemonic is missing/malformed"
    assert not any(c in rm for c in "\"'"), "relayer mnemonic carries quote characters"
    for k in ("COUNTERPARTY_CHAIN_ID", "COUNTERPARTY_RPC", "COUNTERPARTY_PREFIX"):
        assert r.get(k), f"relayer enabled but {k} is unset"

# cloudflared holds TUNNEL_TOKEN: pinned by digest, and its metrics server
# (which also serves /debug/pprof, /config and /diag/*) on loopback only (BD-4,
# the backend's audit-6 L3).
cf = svcs["cloudflared"]
assert "@sha256:" in cf["image"], "cloudflared image %s is not pinned by digest" % cf["image"]
cmd = cf.get("command") or []
for i, arg in enumerate(cmd):
    if arg == "--metrics" or arg.startswith("--metrics="):
        addr = arg.split("=", 1)[1] if "=" in arg else (cmd[i + 1] if i + 1 < len(cmd) else "")
        assert addr.startswith("127.0.0.1:") or addr.startswith("localhost:"), (
            "cloudflared --metrics %s is not loopback: it serves pprof and /config" % addr)

# NO_LOGS.md: nothing that records client requests. cloudflared at debug/trace
# logs request headers (CF-Connecting-IP); earthd at debug logs every RPC
# request and its remote address.
# Every spelling cloudflared 2026.9.3 accepts (cmd/cloudflared/cliutil/logger.go):
# --proto-loglevel is the old name of --transport-loglevel; --trace-output
# writes a runtime trace to a file; a --config file can set any of these where
# the checks below cannot see it (R3-BD-7).
LEVEL_FLAGS = ("--loglevel", "--transport-loglevel", "--proto-loglevel")
FILE_FLAGS = ("--logfile", "--log-directory", "--trace-output", "--config")
for i, arg in enumerate(cmd):
    if arg in LEVEL_FLAGS or arg.startswith(tuple(f + "=" for f in LEVEL_FLAGS)):
        lvl = arg.split("=", 1)[1] if "=" in arg else (cmd[i + 1] if i + 1 < len(cmd) else "")
        assert lvl not in ("debug", "trace"), "cloudflared %s %s logs client requests" % (arg, lvl)
    assert not (arg in FILE_FLAGS or arg.startswith(tuple(f + "=" for f in FILE_FLAGS))), (
        "cloudflared %s writes logs, traces or settings to or from disk (NO_LOGS.md)" % arg)
# cloudflared also reads each flag from a TUNNEL_* env var, which the command
# checks above never see; the command is the one place these are set.
for k in sorted(c):
    assert k not in ("TUNNEL_LOGLEVEL", "TUNNEL_TRANSPORT_LOGLEVEL", "TUNNEL_PROTO_LOGLEVEL", "TUNNEL_LOGFILE",
                     "TUNNEL_LOGDIRECTORY", "TUNNEL_TRACE_OUTPUT", "TUNNEL_METRICS"), (
        "cloudflared env %s is refused: set it in command, where it is checked" % k)
ll = n.get("EARTHD_LOG_LEVEL", "")
assert ll, "EARTHD_LOG_LEVEL unset: pin it (NO_LOGS.md)"
assert not any(w in ll for w in ("debug", "trace")), "EARTHD_LOG_LEVEL=%s logs client requests" % ll
assert "rpc-server:error" in ll, "EARTHD_LOG_LEVEL must hold rpc-server at error (websocket remote addresses)"

img = svcs["node"]["image"]
if "relayer" in svcs:
    assert img == svcs["relayer"]["image"], "node and relayer images differ"
nm = re.fullmatch(re.escape(NODE_IMAGE_REPO) + r"@(sha256:[0-9a-f]{64})", img)
assert nm, "node image must be %s@sha256:<64 hex> (this repository's node image, by digest), has %r" % (
    NODE_IMAGE_REPO, img)
# The placeholder, here and in node/base.pin, is refused in any build for a
# release (what deploy.sh and create.sh send); a dry read without a digest
# (RELAUNCH.md 2.1) only warns.
if nm.group(1) == PLACEHOLDER or base_pin.endswith(PLACEHOLDER):
    assert not digest, (
        "node image or node/base.pin is the placeholder: bin/build-node.sh --base <tag>, then --pin, "
        "and commit (RELAUNCH.md 1.5)")
    print("WARNING: node image is the placeholder; a build for a release refuses it (RELAUNCH.md 1.5)")
# What runs is the image's ENTRYPOINT (node/entrypoint.sh); the relayer's
# command is its second entry point, and nothing else.
assert not svcs["node"].get("command") and not svcs["node"].get("args"), "node must not override the image's command"
if "relayer" in svcs:
    assert svcs["relayer"].get("command") == ["/usr/local/bin/relayer.sh"] and not svcs["relayer"].get("args"), (
        "relayer command must be /usr/local/bin/relayer.sh, has %r" % svcs["relayer"].get("command"))

# The public RPC and LCD reach the node only through earth-edge, the request
# filter (akash/README.md, "Public RPC and LCD"; R4-E-1..3). Its allowlist
# is what protects the signer now; Cloudflare only rate-limits. So: the
# node's 26657 and 1317 are published to `edge` alone, `edge` to
# `cloudflared` alone, neither on a provider port, and `edge` runs its own
# image, pinned by digest, with no command override (the image's USER 65532
# and ENTRYPOINT /earth-edge; edge/Dockerfile). earth-edge's per-client
# limits also rest on this: it trusts CF-Connecting-IP because only
# cloudflared, carrying Cloudflare's requests, can reach it
# (edge/filter/client.go).
def expose_map(name):
    return {e["port"]: e.get("to") or [] for e in (svcs[name].get("expose") or [])}

ne, ee = expose_map("node"), expose_map("edge")
for port in (26657, 1317):
    assert ne.get(port) == [{"service": "edge"}], (
        "node port %d must be published to service edge only (the filter), has %r"
        % (port, ne.get(port)))
    assert ee.get(port) == [{"service": "cloudflared"}], (
        "edge port %d must be published to service cloudflared only, has %r" % (port, ee.get(port)))
assert set(ee) == {26657, 1317}, "edge publishes only 26657 and 1317, has %r" % sorted(ee)
ed = svcs["edge"]
em = re.fullmatch(re.escape(EDGE_IMAGE_REPO) + r"@(sha256:[0-9a-f]{64})", ed["image"])
assert em, "edge image must be %s@sha256:<64 hex> (pinned by digest, not a tag), has %r" % (
    EDGE_IMAGE_REPO, ed["image"])
# The placeholder is refused in any build that pins the node (what deploy.sh
# and create.sh send); a build without a digest is a dry read of the keys
# (RELAUNCH.md 2.1), whose node image is a placeholder too.
if em.group(1) == EDGE_PLACEHOLDER:
    assert not digest, (
        "edge image is the placeholder digest: run bin/build-edge.sh --pin and commit (RELAUNCH.md 1.4)")
    print("WARNING: edge image is the placeholder; a build with a node digest refuses it (RELAUNCH.md 1.4)")
# No command or args: what runs is the image's ENTRYPOINT as its USER, both
# fixed by the digest. An override could run something else, or as root.
assert not ed.get("command") and not ed.get("args"), (
    "edge must not override the image's command or args (it runs /earth-edge as uid 65532), has %r"
    % {k: ed[k] for k in ("command", "args") if ed.get(k)})
e = envmap("edge")
assert e.get("EDGE_RPC_UPSTREAM") == "http://node:26657" and e.get("EDGE_LCD_UPSTREAM") == "http://node:1317", (
    "edge upstreams must be the node: %r" % {k: v for k, v in e.items() if k.endswith("UPSTREAM")})
EDGE_ENV = {"EDGE_RPC_UPSTREAM", "EDGE_LCD_UPSTREAM", "EDGE_RPC_LISTEN", "EDGE_LCD_LISTEN",
            "EDGE_MAX_CONNS", "GOMAXPROCS", "GOMEMLIMIT", "EDGE_BACKEND_AUTH_SHA256"}
assert set(e) <= EDGE_ENV, "edge carries env it has no use for: %r" % sorted(set(e) - EDGE_ENV)
assert e.get("GOMAXPROCS") and e.get("GOMEMLIMIT"), "edge needs GOMAXPROCS and GOMEMLIMIT (bounded runtime)"
if "EDGE_BACKEND_AUTH_SHA256" in e:
    assert re.fullmatch(r"[0-9a-f]{64}", e["EDGE_BACKEND_AUTH_SHA256"]), "EDGE_BACKEND_AUTH_SHA256 is not a sha256"
# The edge's memory: its body budget is 48 + 16 MiB, under GOMEMLIMIT, under
# the profile (edge/filter/body.go). Keep the three in that order.
emem = d["profiles"]["compute"]["edge"]["resources"]["memory"]["size"]
assert emem == "192Mi" and e["GOMEMLIMIT"] == "160MiB", (
    "edge memory %r / GOMEMLIMIT %r: the body budget (64 MiB) is sized against 192Mi/160MiB" % (emem, e["GOMEMLIMIT"]))
print("services:   ", ", ".join(sorted(svcs)))
print("node image: ", img, " FROM", base_pin)
print("edge image: ", ed["image"])
print("edge:        rpc/lcd -> %s, %s  GOMAXPROCS=%s GOMEMLIMIT=%s backend reserve=%s" % (
      e["EDGE_RPC_UPSTREAM"], e["EDGE_LCD_UPSTREAM"], e["GOMAXPROCS"], e["GOMEMLIMIT"],
      "yes" if e.get("EDGE_BACKEND_AUTH_SHA256") else "NO"))
print("index:        events=%d IBC packet keys, simulation_gas_limit=%s" % (
      len(n["EARTHD_INDEX_EVENTS"].split()), n["EARTHD_WASM_SIMULATION_GAS_LIMIT"]))
print("DEV_INIT:   ", n["DEV_INIT"], " CHAIN_ID:", EXPECTED_CHAIN_ID, " MIN_GAS:", n.get("MIN_GAS_PRICES"),
      " mempool.max-txs:", n.get("EARTHD_MEMPOOL_MAX_TXS"))
print("limits:       query_gas=%s rpc_conns=%s rpc_subs=%s api_conns=%s rpc_unsafe=%s" % (
      n["EARTHD_QUERY_GAS_LIMIT"], n["EARTHD_RPC_MAX_OPEN_CONNECTIONS"],
      n["EARTHD_RPC_MAX_SUBSCRIPTION_CLIENTS"], n["EARTHD_API_MAX_OPEN_CONNECTIONS"],
      n["EARTHD_RPC_UNSAFE"]))
print("history:      pruning=%s discard_abci_responses=%s tx_index=%s skip_backup=%s" % (
      n["EARTHD_PRUNING"], n["EARTHD_STORAGE_DISCARD_ABCI_RESPONSES"],
      n["EARTHD_TX_INDEX_INDEXER"], n["UNSAFE_SKIP_BACKUP"]))
if n.get("NODE_KEY_B64"):
    # node id = hex of the first 20 bytes of sha256(ed25519 pubkey); the pubkey
    # is the last 32 bytes of priv_key.value. Printed so the id
    # joiners dial can be checked against what this lease will present.
    nk = json.loads(base64.b64decode(n["NODE_KEY_B64"]))
    pub = base64.b64decode(nk["priv_key"]["value"])[32:]
    print("node id:      %s (from NODE_KEY_B64)" % hashlib.sha256(pub).hexdigest()[:40])
if want_valkey:
    # Public halves only: the address and pubkey the genesis gentx must name.
    kd = json.loads(base64.b64decode(n["PRIV_VALIDATOR_KEY_B64"]))
    print("consensus:   %s pubkey %s (from PRIV_VALIDATOR_KEY_B64)"
          % (kd["address"], kd["pub_key"].get("value")))
    print("external:    %s" % n.get("EXTERNAL_ADDRESS", "UNSET - peers cannot dial this node"))
print("MODE:        --fullnode%s%s%s" % (
    " +NO-STATESYNC" if no_statesync else "",
    " +VALIDATOR-KEY" if want_valkey else " — no consensus key",
    " +TUNNEL" if want_tunnel else " — tunnel placeholder"))
# Which it is depends on the volume, which this script cannot see.
print("no statesync: resumes its volume, or starts from block 1 if empty"
      " — cosmovisor=%s" % n.get("USE_COSMOVISOR", "false"))
print("peers:       %s" % (n["PERSISTENT_PEERS"] or "(none — solo node)"))
if r:
    print("relayer:     ENABLED=%s%s" % (r["ENABLED"],
          "  -> " + r.get("COUNTERPARTY_CHAIN_ID", "") + "  link=" + r.get("LINK_ON_START", "false")
          if r["ENABLED"] == "true" else ""))
else:
    print("relayer:     (none in this SDL)")
print("wrote", out, "(%d bytes)" % len(s))
