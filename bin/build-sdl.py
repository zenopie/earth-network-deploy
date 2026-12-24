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
import os
import re
import sys

from _akash import load_env

EDGE_IMAGE_REPO = "ghcr.io/zenopie/earth-network-edge"
EDGE_PLACEHOLDER = "sha256:" + "0" * 64
NODE_IMAGE_REPO = "ghcr.io/zenopie/earth-network-node"
CHAIN_IMAGE_REPO = "ghcr.io/zenopie/earth-network-chain"
PLACEHOLDER = "sha256:" + "0" * 64
BACKEND_USER = "earth-backend"

# A cloudflared that cannot authenticate is the point, not an oversight: the
# sync node must NOT attach a replica to the live tunnel, or Cloudflare
# load-balances real traffic onto a node that is still catching up.
TUNNEL_PLACEHOLDER = "PLACEHOLDER-not-a-token-set-at-tunnel-swap"

IBC_PACKET_TYPES = {
    "send_packet",
    "recv_packet",
    "write_acknowledgement",
    "acknowledge_packet",
    "timeout_packet",
}
IBC_PACKET_KEYS = {
    "packet_sequence",
    "packet_src_channel",
    "packet_dst_channel",
    "packet_src_port",
    "packet_dst_port",
}
EDGE_ENV = {
    "EDGE_RPC_UPSTREAM",
    "EDGE_LCD_UPSTREAM",
    "EDGE_RPC_LISTEN",
    "EDGE_LCD_LISTEN",
    "EDGE_MAX_CONNS",
    "GOMAXPROCS",
    "GOMEMLIMIT",
    "EDGE_BACKEND_AUTH_SHA256",
}
CF_LEVEL_FLAGS = ("--loglevel", "--transport-loglevel", "--proto-loglevel")
CF_FILE_FLAGS = ("--logfile", "--log-directory", "--trace-output", "--config")
CF_FORBIDDEN_ENV = (
    "TUNNEL_LOGLEVEL",
    "TUNNEL_TRANSPORT_LOGLEVEL",
    "TUNNEL_PROTO_LOGLEVEL",
    "TUNNEL_LOGFILE",
    "TUNNEL_LOGDIRECTORY",
    "TUNNEL_TRACE_OUTPUT",
    "TUNNEL_METRICS",
)


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")                       # this repo
    ap.add_argument("out")                        # where to write the submitted copy
    ap.add_argument("digest", nargs="?")          # ghcr.io/zenopie/earth-network-chain@sha256:...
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
                         "placeholder. The validator (akash/deploy.yaml) adds "
                         "--validator-key and --node-key (never --tunnel); the public "
                         "fullnode (akash/fullnode.yaml) adds --tunnel.")
    return ap.parse_args()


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


def envmap(svcs, name):
    if name not in svcs:
        return {}
    return dict(e.split("=", 1) for e in (svcs[name].get("env") or []))


def expose_map(svcs, name):
    return {e["port"]: e.get("to") or [] for e in (svcs[name].get("expose") or [])}


def verify_base_pin(repo, s, digest):
    """Check node/base.pin, the SDL's `# FROM` comments, and the release digest."""
    base_pin = open(os.path.join(repo, "node/base.pin")).read().strip()
    assert re.fullmatch(re.escape(CHAIN_IMAGE_REPO) + r"@sha256:[0-9a-f]{64}", base_pin), (
        "node/base.pin is not %s@sha256:<64 hex>: %r" % (CHAIN_IMAGE_REPO, base_pin))
    node_lines = re.findall(r'(?m)^\s*image:\s*(\S+)[ \t]*(?:#\s*FROM\s+(\S+))?[ \t]*$', s)
    node_lines = [(i, f) for i, f in node_lines if i.startswith(NODE_IMAGE_REPO + "@")]
    assert len(node_lines) == 2, (
        "expected the node and relayer %s image lines, found %d"
        % (NODE_IMAGE_REPO, len(node_lines))
    )
    for i, f in node_lines:
        assert f == base_pin, (
            "node image %s… was built FROM %r, node/base.pin is %s…: rebuild it (bin/build-node.sh --pin)"
            % (i[:60], f, base_pin[:60]))
    if digest:
        dm = re.fullmatch(r"(ghcr\.io/[a-z0-9._/-]+)@sha256:[0-9a-f]{64}", digest)
        assert dm, "digest %r is not ghcr.io/<repo>@sha256:<64 hex>" % digest
        assert dm.group(1) == CHAIN_IMAGE_REPO, (
            "the release digest must name %s (the chain release), not %s"
            % (CHAIN_IMAGE_REPO, dm.group(1)))
        assert digest == base_pin, (
            "chain release %s… is not node/base.pin %s…: the committed node image is built on "
            "another release. bin/build-node.sh --base <tag>, commit, --pin, commit (RELAUNCH.md 1.5)"
            % (digest[:60], base_pin[:60]))
        print("release:      %s… is node/base.pin and the node image's FROM" % digest.split("@")[-1][:19])
    return base_pin


def inject_secrets(s, env, args):
    """Textually inject secrets and guards into the SDL without YAML round-tripping."""
    fullnode = args.fullnode
    want_valkey = args.validator_key
    want_tunnel = args.tunnel
    want_nodekey = args.node_key
    want_relayer = args.relayer

    # A --fullnode SDL without --validator-key must refuse any consensus key on disk.
    if fullnode and not want_valkey:
        guard_anchor = "      - DEV_INIT=0\n"
        assert s.count(guard_anchor) == 1, "DEV_INIT anchor moved"
        s = s.replace(guard_anchor, guard_anchor + "      - REQUIRE_NO_CONSENSUS_KEY=1\n")

    # Consensus key (and optional node key) from .env.
    if fullnode and want_valkey:
        key_anchor = "      - DEV_INIT=0\n"
        assert s.count(key_anchor) == 1, "DEV_INIT anchor moved"
        assert env.get("PRIV_VALIDATOR_KEY_B64"), "no PRIV_VALIDATOR_KEY_B64 in .env to promote with"
        s = s.replace(
            key_anchor,
            key_anchor + f"      - PRIV_VALIDATOR_KEY_B64={env['PRIV_VALIDATOR_KEY_B64']}\n",
        )
        if want_nodekey:
            assert env.get("NODE_KEY_B64"), "no NODE_KEY_B64 in .env for --node-key"
            s = s.replace(
                key_anchor,
                key_anchor + f"      - NODE_KEY_B64={env['NODE_KEY_B64']}\n",
            )

    # cloudflared: tunnel token (or placeholder) replaces the empty env list.
    anchor = "    env: []\n"
    assert s.count(anchor) == 1, "cloudflared env anchor moved"
    use_placeholder = fullnode and not want_tunnel
    s = s.replace(
        anchor,
        "    env:\n      - TUNNEL_TOKEN=%s\n"
        % (TUNNEL_PLACEHOLDER if use_placeholder else env["TUNNEL_TOKEN"]),
    )

    # relayer: opt-in RELAYER_MNEMONIC (BD-9).
    anchor = "      - LINK_ON_START="
    if want_relayer:
        assert anchor in s, "--relayer: no LINK_ON_START line to anchor RELAYER_MNEMONIC on"
        assert env.get("RELAYER_MNEMONIC"), "--relayer: no RELAYER_MNEMONIC in .env"
        line = s[s.index(anchor):]
        line = line[:line.index("\n") + 1]
        s = s.replace(line, line + f"      - RELAYER_MNEMONIC={env['RELAYER_MNEMONIC']}\n")

    # edge: backend credential hash (R5-E-7).
    anchor = "      - EDGE_LCD_LISTEN=:1317\n"
    assert s.count(anchor) == 1, "edge EDGE_LCD_LISTEN anchor moved"
    tok = env.get("CHAIN_EDGE_TOKEN", "")
    if tok:
        assert re.fullmatch(r"[A-Za-z0-9_-]{32,128}", tok), (
            "CHAIN_EDGE_TOKEN must be 32-128 characters of [A-Za-z0-9_-] (as the backend requires)")
        hdr = "Basic " + base64.b64encode(("%s:%s" % (BACKEND_USER, tok)).encode()).decode()
        s = s.replace(
            anchor,
            anchor + "      - EDGE_BACKEND_AUTH_SHA256=%s\n" % hashlib.sha256(hdr.encode()).hexdigest(),
        )
    else:
        assert not want_tunnel, (
            "--tunnel with no CHAIN_EDGE_TOKEN in .env: the public edge would reserve "
            "nothing for the backend (R5-E-7). Put the backend's CHAIN_EDGE_TOKEN in .env.")

    return s


def verify_node(svcs, n, r, args, repo, launch, base_pin, digest):
    """Verify node and relayer invariants, keys, full-history settings, and images."""
    expected_chain_id = launch["chain_id"]
    expected_consensus_pubkey = launch["consensus_pubkey"]
    expected_consensus_raw = ed25519_pub(expected_consensus_pubkey, "launch.json consensus_pubkey")
    used_consensus_raw = {
        ed25519_pub(k, "launch.json used_consensus_keys")
        for k in launch["used_consensus_keys"]
    }

    fullnode = args.fullnode
    want_valkey = args.validator_key
    want_nodekey = args.node_key
    want_relayer = args.relayer
    no_statesync = args.no_statesync

    if fullnode:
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
            assert "priv_key" in pvk and "address" in pvk and "pub_key" in pvk, (
                "PRIV_VALIDATOR_KEY_B64 is not a priv_validator_key.json")
            pub = pvk["pub_key"].get("value", "")
            raw = ed25519_pub(pub, "PRIV_VALIDATOR_KEY_B64 pub_key")
            assert raw not in used_consensus_raw, (
                "PRIV_VALIDATOR_KEY_B64 is a consensus key that signed an earlier "
                "chain under this chain id (%s…). It must never sign again under this chain id." % pub[:8])
            assert raw == expected_consensus_raw, (
                "PRIV_VALIDATOR_KEY_B64 pubkey %s… is not the launch gentx's %s…"
                % (pub[:8], expected_consensus_pubkey[:8]))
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
                assert gjson["chain_id"] == expected_chain_id, (
                    "--genesis is chain %s, launch.json says %s" % (gjson["chain_id"], expected_chain_id))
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
            assert not n.get("STATESYNC_RPC_SERVERS"), (
                "--no-statesync with STATESYNC_RPC_SERVERS set: state sync would "
                "jump this node to a trusted height and it would never hold the "
                "early blocks that are the whole point of replaying.")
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

    assert "CHAIN_ID" not in n, (
        "node env sets CHAIN_ID: the node reads its chain id from the image's "
        "genesis (launch.json chain_id is %s)" % expected_chain_id)
    assert "RESET_ON_GENESIS_MISMATCH" not in n, (
        "RESET_ON_GENESIS_MISMATCH is set: on the chain's only node it can destroy all "
        "chain state on one image bump. Remove it (final audit BD-1).")
    assert n.get("EARTHD_MEMPOOL_MAX_TXS") == "-1", (
        "EARTHD_MEMPOOL_MAX_TXS must be -1: the priority and sender-nonce mempools "
        "reject zero-signer txs, i.e. every claim, vote and private transfer")
    assert "uanml" not in n.get("MIN_GAS_PRICES", ""), (
        "ANML is shielded-only and refused as a fee; MIN_GAS_PRICES is uerth only")

    for k, want in (
        ("EARTHD_PRUNING", "nothing"),
        ("EARTHD_MIN_RETAIN_BLOCKS", "0"),
        ("EARTHD_STORAGE_DISCARD_ABCI_RESPONSES", "false"),
        ("EARTHD_TX_INDEX_INDEXER", "kv"),
        ("UNSAFE_SKIP_BACKUP", "true"),
    ):
        assert n.get(k) == want, f"the full-history node needs {k}={want}, has {n.get(k)!r}"

    qgl = n.get("EARTHD_QUERY_GAS_LIMIT", "0")
    assert qgl.isdigit() and int(qgl) > 0, "EARTHD_QUERY_GAS_LIMIT must be set and > 0 (0 is unbounded)"
    for k, cap in (
        ("EARTHD_RPC_MAX_OPEN_CONNECTIONS", 200),
        ("EARTHD_API_MAX_OPEN_CONNECTIONS", 400),
    ):
        v = n.get(k, "")
        assert v.isdigit() and 0 < int(v) <= cap, f"{k} must be set to 1..{cap}, has {v!r}"

    ie = n.get("EARTHD_INDEX_EVENTS", "").split()
    assert ie, "EARTHD_INDEX_EVENTS must be set (empty indexes every event attribute, addresses included)"
    for k in ie:
        typ, _, attr = k.partition(".")
        assert typ in IBC_PACKET_TYPES and attr in IBC_PACKET_KEYS, (
            "EARTHD_INDEX_EVENTS entry %r: only IBC packet keys are indexed (an address key "
            "makes every tx of that address one unbounded search)" % k)

    sgl = n.get("EARTHD_WASM_SIMULATION_GAS_LIMIT", "")
    assert sgl.isdigit() and 0 < int(sgl) <= 20_000_000, (
        "EARTHD_WASM_SIMULATION_GAS_LIMIT must be set to 1..20M (the chain default is 10M), has %r" % sgl)
    assert n.get("EARTHD_RPC_MAX_SUBSCRIPTION_CLIENTS") == "0", (
        "EARTHD_RPC_MAX_SUBSCRIPTION_CLIENTS must be 0 (akash/README.md, \"Public RPC and LCD\")")
    assert n.get("EARTHD_RPC_UNSAFE") == "false", "EARTHD_RPC_UNSAFE must be false"
    assert not n.get("STATESYNC_RPC_SERVERS"), (
        "STATESYNC_RPC_SERVERS set: state sync floors the node at its trust height "
        "and the indexer would have a permanent hole below it")

    if r and r.get("ENABLED") == "true":
        rm = r.get("RELAYER_MNEMONIC", "")
        assert len(rm.split()) in (12, 24), "relayer enabled but its mnemonic is missing/malformed"
        assert not any(ch in rm for ch in "\"'"), "relayer mnemonic carries quote characters"
        for k in ("COUNTERPARTY_CHAIN_ID", "COUNTERPARTY_RPC", "COUNTERPARTY_PREFIX"):
            assert r.get(k), f"relayer enabled but {k} is unset"

    ll = n.get("EARTHD_LOG_LEVEL", "")
    assert ll, "EARTHD_LOG_LEVEL unset: pin it (NO_LOGS.md)"
    assert not any(w in ll for w in ("debug", "trace")), "EARTHD_LOG_LEVEL=%s logs client requests" % ll
    assert "rpc-server:error" in ll, "EARTHD_LOG_LEVEL must hold rpc-server at error (websocket remote addresses)"

    img = svcs["node"]["image"]
    if "relayer" in svcs:
        assert img == svcs["relayer"]["image"], "node and relayer images differ"
    nm = re.fullmatch(re.escape(NODE_IMAGE_REPO) + r"@(sha256:[0-9a-f]{64})", img)
    assert nm, (
        "node image must be %s@sha256:<64 hex> (this repository's node image, by digest), has %r"
        % (NODE_IMAGE_REPO, img)
    )
    if nm.group(1) == PLACEHOLDER or base_pin.endswith(PLACEHOLDER):
        assert not digest, (
            "node image or node/base.pin is the placeholder: bin/build-node.sh --base <tag>, then --pin, "
            "and commit (RELAUNCH.md 1.5)")
        print("WARNING: node image is the placeholder; a build for a release refuses it (RELAUNCH.md 1.5)")
    assert not svcs["node"].get("command") and not svcs["node"].get("args"), (
        "node must not override the image's command")
    if "relayer" in svcs:
        assert svcs["relayer"].get("command") == ["/usr/local/bin/relayer.sh"] and not svcs["relayer"].get("args"), (
            "relayer command must be /usr/local/bin/relayer.sh, has %r" % svcs["relayer"].get("command"))


def verify_cloudflared(svcs, c, want_tunnel):
    """Verify cloudflared tunnel token, digest pin, loopback metrics, and NO_LOGS flags."""
    if want_tunnel:
        assert c.get("TUNNEL_TOKEN", "").startswith("eyJ"), "--tunnel injected no real token"
    else:
        assert c.get("TUNNEL_TOKEN") == TUNNEL_PLACEHOLDER, (
            "--fullnode must not carry the live tunnel token: a second replica on "
            "that tunnel splits real traffic onto a node that is still syncing")

    cf = svcs["cloudflared"]
    assert "@sha256:" in cf["image"], "cloudflared image %s is not pinned by digest" % cf["image"]
    cmd = cf.get("command") or []
    for i, arg in enumerate(cmd):
        if arg == "--metrics" or arg.startswith("--metrics="):
            addr = arg.split("=", 1)[1] if "=" in arg else (cmd[i + 1] if i + 1 < len(cmd) else "")
            assert addr.startswith("127.0.0.1:") or addr.startswith("localhost:"), (
                "cloudflared --metrics %s is not loopback: it serves pprof and /config" % addr)

    for i, arg in enumerate(cmd):
        if arg in CF_LEVEL_FLAGS or arg.startswith(tuple(f + "=" for f in CF_LEVEL_FLAGS)):
            lvl = arg.split("=", 1)[1] if "=" in arg else (cmd[i + 1] if i + 1 < len(cmd) else "")
            assert lvl not in ("debug", "trace"), "cloudflared %s %s logs client requests" % (arg, lvl)
        assert not (arg in CF_FILE_FLAGS or arg.startswith(tuple(f + "=" for f in CF_FILE_FLAGS))), (
            "cloudflared %s writes logs, traces or settings to or from disk (NO_LOGS.md)" % arg)
    for k in sorted(c):
        assert k not in CF_FORBIDDEN_ENV, (
            "cloudflared env %s is refused: set it in command, where it is checked" % k)


def verify_edge(d, svcs, e, digest):
    """Verify earth-edge exposure chain, image digest, env allowlist, and memory budget."""
    ne, ee = expose_map(svcs, "node"), expose_map(svcs, "edge")
    for port in (26657, 1317):
        assert ne.get(port) == [{"service": "edge"}], (
            "node port %d must be published to service edge only (the filter), has %r"
            % (port, ne.get(port)))
        assert ee.get(port) == [{"service": "cloudflared"}], (
            "edge port %d must be published to service cloudflared only, has %r"
            % (port, ee.get(port)))
    assert set(ee) == {26657, 1317}, "edge publishes only 26657 and 1317, has %r" % sorted(ee)

    ed = svcs["edge"]
    em = re.fullmatch(re.escape(EDGE_IMAGE_REPO) + r"@(sha256:[0-9a-f]{64})", ed["image"])
    assert em, (
        "edge image must be %s@sha256:<64 hex> (pinned by digest, not a tag), has %r"
        % (EDGE_IMAGE_REPO, ed["image"])
    )
    if em.group(1) == EDGE_PLACEHOLDER:
        assert not digest, (
            "edge image is the placeholder digest: run bin/build-edge.sh --pin and commit (RELAUNCH.md 1.4)")
        print("WARNING: edge image is the placeholder; a build with a node digest refuses it (RELAUNCH.md 1.4)")
    assert not ed.get("command") and not ed.get("args"), (
        "edge must not override the image's command or args (it runs /earth-edge as uid 65532), has %r"
        % {k: ed[k] for k in ("command", "args") if ed.get(k)})
    assert e.get("EDGE_RPC_UPSTREAM") == "http://node:26657" and e.get("EDGE_LCD_UPSTREAM") == "http://node:1317", (
        "edge upstreams must be the node: %r" % {k: v for k, v in e.items() if k.endswith("UPSTREAM")})
    assert set(e) <= EDGE_ENV, "edge carries env it has no use for: %r" % sorted(set(e) - EDGE_ENV)
    assert e.get("GOMAXPROCS") and e.get("GOMEMLIMIT"), "edge needs GOMAXPROCS and GOMEMLIMIT (bounded runtime)"
    if "EDGE_BACKEND_AUTH_SHA256" in e:
        assert re.fullmatch(r"[0-9a-f]{64}", e["EDGE_BACKEND_AUTH_SHA256"]), (
            "EDGE_BACKEND_AUTH_SHA256 is not a sha256")
    emem = d["profiles"]["compute"]["edge"]["resources"]["memory"]["size"]
    assert emem == "192Mi" and e["GOMEMLIMIT"] == "160MiB", (
        "edge memory %r / GOMEMLIMIT %r: the body budget (64 MiB) is sized against 192Mi/160MiB"
        % (emem, e["GOMEMLIMIT"]))


def print_summary(svcs, n, e, r, args, expected_chain_id, base_pin, out, sdl_len):
    img = svcs["node"]["image"]
    ed = svcs["edge"]
    print("services:   ", ", ".join(sorted(svcs)))
    print("node image: ", img, " FROM", base_pin)
    print("edge image: ", ed["image"])
    print("edge:        rpc/lcd -> %s, %s  GOMAXPROCS=%s GOMEMLIMIT=%s backend reserve=%s" % (
        e["EDGE_RPC_UPSTREAM"], e["EDGE_LCD_UPSTREAM"], e["GOMAXPROCS"], e["GOMEMLIMIT"],
        "yes" if e.get("EDGE_BACKEND_AUTH_SHA256") else "NO"))
    print("index:        events=%d IBC packet keys, simulation_gas_limit=%s" % (
        len(n["EARTHD_INDEX_EVENTS"].split()), n["EARTHD_WASM_SIMULATION_GAS_LIMIT"]))
    print("DEV_INIT:   ", n["DEV_INIT"], " CHAIN_ID:", expected_chain_id, " MIN_GAS:", n.get("MIN_GAS_PRICES"),
          " mempool.max-txs:", n.get("EARTHD_MEMPOOL_MAX_TXS"))
    print("limits:       query_gas=%s rpc_conns=%s rpc_subs=%s api_conns=%s rpc_unsafe=%s" % (
        n["EARTHD_QUERY_GAS_LIMIT"], n["EARTHD_RPC_MAX_OPEN_CONNECTIONS"],
        n["EARTHD_RPC_MAX_SUBSCRIPTION_CLIENTS"], n["EARTHD_API_MAX_OPEN_CONNECTIONS"],
        n["EARTHD_RPC_UNSAFE"]))
    print("history:      pruning=%s discard_abci_responses=%s tx_index=%s skip_backup=%s" % (
        n["EARTHD_PRUNING"], n["EARTHD_STORAGE_DISCARD_ABCI_RESPONSES"],
        n["EARTHD_TX_INDEX_INDEXER"], n["UNSAFE_SKIP_BACKUP"]))
    if n.get("NODE_KEY_B64"):
        nk = json.loads(base64.b64decode(n["NODE_KEY_B64"]))
        pub = base64.b64decode(nk["priv_key"]["value"])[32:]
        print("node id:      %s (from NODE_KEY_B64)" % hashlib.sha256(pub).hexdigest()[:40])
    if args.validator_key:
        kd = json.loads(base64.b64decode(n["PRIV_VALIDATOR_KEY_B64"]))
        print("consensus:   %s pubkey %s (from PRIV_VALIDATOR_KEY_B64)"
              % (kd["address"], kd["pub_key"].get("value")))
        print("external:    %s" % n.get("EXTERNAL_ADDRESS", "UNSET - peers cannot dial this node"))
    print("MODE:        --fullnode%s%s%s" % (
        " +NO-STATESYNC" if args.no_statesync else "",
        " +VALIDATOR-KEY" if args.validator_key else " — no consensus key",
        " +TUNNEL" if args.tunnel else " — tunnel placeholder"))
    print("no statesync: resumes its volume, or starts from block 1 if empty"
          " — cosmovisor=%s" % n.get("USE_COSMOVISOR", "false"))
    print("peers:       %s" % (n["PERSISTENT_PEERS"] or "(none — solo node)"))
    if r:
        print("relayer:     ENABLED=%s%s" % (
            r["ENABLED"],
            "  -> " + r.get("COUNTERPARTY_CHAIN_ID", "") + "  link=" + r.get("LINK_ON_START", "false")
            if r["ENABLED"] == "true" else ""))
    else:
        print("relayer:     (none in this SDL)")
    print("wrote", out, "(%d bytes)" % sdl_len)


def main():
    args = parse_args()
    assert not args.genesis or args.validator_key, "--genesis only applies with --validator-key"
    assert not args.node_key or (args.fullnode and args.validator_key), (
        "--node-key only applies with --fullnode --validator-key")
    if not args.fullnode:
        sys.exit("build-sdl.py: pass --fullnode (validator: "
                 "--fullnode --no-statesync --validator-key --node-key; "
                 "public fullnode: --fullnode --no-statesync --tunnel; "
                 "see RELAUNCH.md, section 3)")
    assert not args.no_statesync or args.fullnode, "--no-statesync only applies on top of --fullnode"
    assert not (args.validator_key or args.tunnel) or args.fullnode, (
        "--validator-key and --tunnel only apply on top of --fullnode")
    if args.validator_key and args.tunnel:
        sys.exit(
            "REFUSED: --validator-key cannot be combined with --tunnel. "
            "The validator must not attach to the public Cloudflare tunnel; "
            "pass --tunnel only on the keyless public fullnode."
        )

    repo_real = os.path.realpath(args.repo)
    sdl_full = args.sdl if os.path.isabs(args.sdl) else os.path.join(args.repo, args.sdl)
    sdl_norm = os.path.relpath(os.path.realpath(sdl_full), repo_real)
    if sdl_norm == "akash/deploy.yaml":
        if args.tunnel:
            sys.exit("REFUSED: akash/deploy.yaml (validator) forbids --tunnel")
        if not args.validator_key:
            sys.exit("REFUSED: akash/deploy.yaml (validator) requires --validator-key")
    elif sdl_norm == "akash/fullnode.yaml":
        if args.validator_key:
            sys.exit("REFUSED: akash/fullnode.yaml (public fullnode) forbids --validator-key")
        if args.node_key:
            sys.exit("REFUSED: akash/fullnode.yaml (public fullnode) forbids --node-key")

    launch = json.load(open(os.path.join(args.repo, "launch/launch.json")))
    env = load_env(args.repo)
    s = open(sdl_full).read()

    base_pin = verify_base_pin(args.repo, s, args.digest)
    s = inject_secrets(s, env, args)
    with open(args.out, "w") as fh:
        fh.write(s)

    import yaml
    d = yaml.safe_load(s)
    assert d["version"] == "2.0", f'version became {d["version"]!r}'
    svcs = d["services"]
    assert set(svcs) == {"node", "edge", "relayer", "cloudflared"}, sorted(svcs)
    for svc in svcs:
        for k, v in envmap(svcs, svc).items():
            assert not ("<" in v and ">" in v), f"{svc}: {k}={v} is an unfilled placeholder"

    n, c, r, e = envmap(svcs, "node"), envmap(svcs, "cloudflared"), envmap(svcs, "relayer"), envmap(svcs, "edge")
    verify_node(svcs, n, r, args, args.repo, launch, base_pin, args.digest)
    verify_cloudflared(svcs, c, args.tunnel)
    verify_edge(d, svcs, e, args.digest)
    print_summary(svcs, n, e, r, args, launch["chain_id"], base_pin, args.out, len(s))


if __name__ == "__main__":
    main()
