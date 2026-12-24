#!/usr/bin/env python3
"""Create a NEW lease for the node, and print the DSEQ it got.

  # Validator (akash/deploy.yaml, NO --tunnel):
  VAL_FLAGS="--fullnode --no-statesync --validator-key --node-key"
  bin/create.sh <tag> $VAL_FLAGS --var DSEQ                   cheapest bid, ask first
  bin/create.sh <tag> $VAL_FLAGS --var DSEQ --provider akash1..  that provider's bid
  bin/create.sh <tag> $VAL_FLAGS --var DSEQ --yes             do not ask
  bin/create.sh <tag> $VAL_FLAGS --sdl-only                   build and validate, send nothing

  # Public fullnode (akash/fullnode.yaml, NO --validator-key):
  bin/create.sh <tag> --sdl akash/fullnode.yaml --fullnode --no-statesync --tunnel --var FULLNODE_DSEQ

With --validator-key it refuses a second validator lease for the same genesis
(akash/validator-lease.lock, the Console API). This is NOT deploy.sh: a new
lease means a NEW VOLUME starting from height 1 of the image genesis.
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error

from _akash import CONSOLE, HERE, api, dig, load_env, redact

API = f"{CONSOLE}/v1"


def die_refused(msg):
    sys.exit("REFUSED: " + msg)


def deployment_state(api_key, dseq):
    """'active', 'closed' or 'absent' per the Console API; dies if unreadable."""
    try:
        d = api(f"{API}/deployments/{dseq}", api_key, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "absent"
        die_refused(f"Console API answered {e.code} for deployment {dseq}; cannot prove it is closed")
    except Exception as e:
        die_refused(
            f"Console API unreadable for deployment {dseq} ({type(e).__name__}); "
            "cannot prove it is closed"
        )
    d = d.get("data", d)
    dep = d.get("deployment", {})
    states = [str(dep.get("state", "")).lower()] + [
        str(lease.get("state", "")).lower() for lease in (d.get("leases") or [])
    ]
    if "active" in states:
        return "active"
    if states[0] == "closed":
        return "closed"
    die_refused(f"deployment {dseq}: unrecognised state {states}; cannot prove it is closed")


def check_validator_lease_guard(repo, api_key, env_dseq, args):
    """Refuse a second validator lease for the same genesis (R2-BD-3 / R3-BD-5)."""
    lock_path = os.path.join(repo, "akash/validator-lease.lock")
    pin_path = os.path.join(repo, "akash/genesis.sha256")
    pin = open(pin_path).read().split()[0]
    lock = json.load(open(lock_path)) if os.path.exists(lock_path) else None
    rel = os.path.relpath(lock_path, repo)

    if lock is None and not args.first_validator_lease:
        die_refused(
            f"no {rel} in this checkout. Every validator lease after the first is checked against "
            "the committed lock; a clone that has not pulled it would skip that check. Pull, or, "
            "only for the first validator lease this repository ever creates, pass "
            "--first-validator-lease."
        )
    if lock is not None and args.first_validator_lease:
        die_refused(
            f"--first-validator-lease, but {rel} exists ({lock.get('dseq')}, "
            f"{lock.get('created')}): this is not the first validator lease"
        )
    if lock is not None:
        def git(*gargs):
            return subprocess.run(["git", "-C", repo, *gargs], capture_output=True, text=True)

        if git("ls-files", "--error-unmatch", rel).returncode != 0:
            die_refused(f"{rel} is not committed. Commit it: the next create may run from another clone.")
        if git("diff", "--quiet", "HEAD", "--", rel).returncode != 0:
            die_refused(f"{rel} differs from the committed copy. Commit or restore it first.")

    for dseq, what in (
        (lock and lock.get("dseq"), "the validator lease in akash/validator-lease.lock"),
        (env_dseq, ".env's DSEQ"),
    ):
        if not dseq:
            continue
        st = deployment_state(api_key, dseq)
        if st == "active":
            die_refused(
                f"{what} ({dseq}) is active. One validator, one connector per tunnel: "
                "update it in place with deploy.sh, or close it first (RELAUNCH.md section 9)."
            )
        if st == "absent":
            die_refused(
                f"the Console does not know {what} ({dseq}): AKASH_API_KEY may belong to another "
                "account, or the Console has not indexed it yet. Nothing proves it closed."
            )

    if lock and lock.get("genesis_sha256") == pin:
        replace = args.replace_validator_lease
        if not replace:
            die_refused(
                f"a validator lease ({lock.get('dseq')}, {lock.get('created')}) was already created "
                f"for genesis {pin[:12]}…. A second one replays heights 1.. with the launch key. "
                "If that lease died before genesis_time, see --replace-validator-lease in "
                "bin/create.py; otherwise this is RELAUNCH.md section 9 (a new genesis and a new "
                "key), not a create."
            )
        if replace != str(lock.get("dseq")):
            die_refused(
                f"--replace-validator-lease {replace} is not the locked lease {lock.get('dseq')}"
            )
        if deployment_state(api_key, replace) != "closed":
            die_refused(f"--replace-validator-lease {replace}: the Console must report it closed")
        if not args.genesis:
            die_refused(
                "--replace-validator-lease needs --genesis <the pinned genesis.json>: "
                "its genesis_time decides"
            )
        gt = json.load(open(args.genesis))["genesis_time"]
        m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z", gt)
        if not m:
            die_refused(f"genesis_time {gt!r} is not a UTC RFC 3339 time")
        t = datetime.datetime.fromisoformat(m.group(1)).replace(tzinfo=datetime.timezone.utc)
        left = (t - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        if left < 900:
            die_refused(
                f"genesis_time {gt} is {'past' if left < 0 else 'under 15 minutes away'}: "
                "the key may have signed. No override: RELAUNCH.md section 9."
            )
        print(
            f"replacing validator lease {replace} (closed) for genesis {pin[:12]}…; "
            f"genesis_time in {int(left)} s"
        )


def record_lock(repo, dseq, provider):
    lock_path = os.path.join(repo, "akash/validator-lease.lock")
    pin_path = os.path.join(repo, "akash/genesis.sha256")
    payload = {
        "genesis_sha256": open(pin_path).read().split()[0],
        "dseq": str(dseq),
        "provider": provider,
        "created": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(lock_path, "w") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")


def wait_for_bids(api_key, dseq):
    """Poll the Console API for bids up to 30 attempts (5s apart)."""
    sys.stdout.write("waiting for bids")
    sys.stdout.flush()
    bids = []
    for _ in range(30):
        try:
            resp = api(f"{API}/bids/{dseq}", api_key, timeout=60)
            b = resp.get("data", resp)
            if isinstance(b, list) and b:
                bids = b
                print()
                break
        except Exception:
            pass
        sys.stdout.write(".")
        sys.stdout.flush()
        time.sleep(5)
    if not bids:
        print()
        sys.exit("no bids received for deployment " + str(dseq))
    print("bids:")
    for x in bids:
        bid = x.get("bid", x)
        bid_id = bid.get("bid_id") or bid.get("id") or {}
        price = bid.get("price") or {}
        print("  %-45s %s %s" % (bid_id.get("provider"), price.get("amount"), price.get("denom")))
    return bids


def pick_provider(bids, explicit_provider):
    if explicit_provider:
        return explicit_provider

    def price(x):
        bid = x.get("bid", x)
        try:
            return float((bid.get("price") or {}).get("amount", "inf"))
        except (TypeError, ValueError):
            return float("inf")

    best = min(bids, key=price)
    bid = best.get("bid", best)
    return (bid.get("bid_id") or bid.get("id") or {}).get("provider", "")


def update_env_dseq(repo, dseq, explicit_var):
    var = explicit_var or "SYNC_DSEQ"
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", var):
        raise ValueError(f"invalid .env variable name: {var!r}")
    env_path = os.path.join(repo, ".env")
    with open(env_path) as fh:
        raw = fh.read()
    bak_path = os.path.join(repo, ".env.bak")
    bak_fd = os.open(bak_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(bak_fd, 0o600)
    with os.fdopen(bak_fd, "w") as bfh:
        bfh.write(raw)
        bfh.flush()
        os.fsync(bfh.fileno())

    s2, n = re.subn(r"^%s=.*$" % re.escape(var), "%s=%s" % (var, dseq), raw, flags=re.M)
    updated = s2 if n else raw.rstrip("\n") + "\n%s=%s\n" % (var, dseq)
    if not updated.endswith("\n"):
        updated += "\n"

    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".env.tmp.", dir=repo)
    try:
        os.fchmod(tmp_fd, 0o600)
        with os.fdopen(tmp_fd, "w") as tfh:
            tfh.write(updated)
            tfh.flush()
            os.fsync(tfh.fileno())
        os.replace(tmp_path, env_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    if explicit_var:
        print(f"{explicit_var} written to .env; DSEQ and SYNC_DSEQ left untouched")
    else:
        print("SYNC_DSEQ written to .env; DSEQ still points at the live validator")


def parse_args():
    ap = argparse.ArgumentParser(
        prog="create.sh",
        description="Create a new Akash lease for the Earth node.",
    )
    ap.add_argument("tag", help="released chain tag (resolved via bin/digest.sh)")
    ap.add_argument("--provider", default="", help="provider address to lease on")
    ap.add_argument("--deposit", type=int, default=5, help="initial deposit in AKT")
    ap.add_argument("--yes", action="store_true", help="take the lease without prompting")
    ap.add_argument("--sdl-only", action="store_true", help="build and validate SDL, send nothing")
    ap.add_argument("--sdl", default="akash/deploy.yaml", help="SDL path relative to repo")
    ap.add_argument("--fullnode", action="store_true", help="required (passed to build-sdl.py)")
    ap.add_argument("--no-statesync", action="store_true")
    ap.add_argument("--validator-key", action="store_true")
    ap.add_argument("--tunnel", action="store_true")
    ap.add_argument("--node-key", action="store_true")
    ap.add_argument("--relayer", action="store_true")
    ap.add_argument("--var", default="", dest="dseq_var", help=".env variable name to write DSEQ to")
    ap.add_argument("--genesis", default="", help="genesis.json to verify against pin and gentx")
    ap.add_argument("--replace-validator-lease", default="", metavar="DSEQ")
    ap.add_argument("--first-validator-lease", action="store_true")
    return ap.parse_args()


def main():
    args = parse_args()

    if not args.fullnode:
        sys.exit(
            "create.py: pass --fullnode (validator: "
            "--fullnode --no-statesync --validator-key --node-key; "
            "public fullnode: --sdl akash/fullnode.yaml --fullnode --no-statesync --tunnel; "
            "see RELAUNCH.md, section 3)"
        )
    if args.replace_validator_lease and not args.validator_key:
        sys.stderr.write("--replace-validator-lease only applies with --validator-key\n")
        sys.exit(2)

    build_args = ["--fullnode"]
    if args.no_statesync:
        build_args.append("--no-statesync")
    if args.validator_key:
        build_args.append("--validator-key")
    if args.tunnel:
        build_args.append("--tunnel")
    if args.node_key:
        build_args.append("--node-key")
    if args.relayer:
        build_args.append("--relayer")
    if args.genesis:
        build_args.extend(["--genesis", args.genesis])

    env = load_env(HERE, required=("AKASH_API_KEY",))
    api_key = env["AKASH_API_KEY"]

    if args.validator_key:
        check_validator_lease_guard(HERE, api_key, env.get("DSEQ", ""), args)

    with tempfile.TemporaryDirectory() as work:
        os.chmod(work, 0o700)
        sdl_path = os.path.join(work, "sdl.yaml")

        digest = subprocess.check_output(
            [os.path.join(HERE, "bin/digest.sh"), args.tag], text=True
        ).strip()
        subprocess.run(
            [sys.executable, os.path.join(HERE, "bin/build-sdl.py"), HERE, sdl_path, digest,
             "--sdl", args.sdl, *build_args],
            check=True,
        )
        sdl_text = open(sdl_path).read()
        import yaml
        node_image = yaml.safe_load(sdl_text)["services"]["node"]["image"]
        genesis_pin = open(os.path.join(HERE, "akash/genesis.sha256")).read().split()[0]
        subprocess.run(
            [sys.executable, os.path.join(HERE, "bin/check-node-image.py"),
             node_image, digest, genesis_pin],
            check=True,
        )

        if args.sdl_only:
            print("sdl built and validated; nothing submitted")
            return

        # 1. Create the deployment
        try:
            created = api(
                f"{API}/deployments",
                api_key,
                body={"data": {"sdl": sdl_text, "deposit": args.deposit}},
                timeout=300,
            )
        except urllib.error.HTTPError as e:
            sys.stderr.write(f"create failed (http {e.code})\n")
            sys.stderr.write(redact(e.read(), limit=800) + "\n")
            sys.exit(1)

        dseq = dig(created, "dseq")
        if dseq is None:
            sys.exit("no dseq in the create response")
        dseq = str(dseq)
        print(f"created deployment {dseq}")

        if args.validator_key:
            record_lock(HERE, dseq, "pending: no lease yet")

        manifest = dig(created, "manifest")
        manifest = manifest if isinstance(manifest, str) else ""

        # 2. Wait for bids and choose a provider
        bids = wait_for_bids(api_key, dseq)
        chosen = pick_provider(bids, args.provider)
        if not chosen:
            sys.exit("could not choose a provider")
        print(f"provider: {chosen}")
        print(f"check the ads-for-gas backend is NOT leased on {chosen} (see akash/README.md)")

        if not args.yes:
            reply = input("take the lease? [y/N] ").strip()
            if reply not in ("y", "Y", "yes"):
                print(
                    f"left deployment {dseq} created with no lease; "
                    "close it or run again with --provider"
                )
                sys.exit(1)

        # 3. Take the lease (top-level body, NOT wrapped in {"data": ...})
        if not manifest:
            sys.exit(
                "no manifest — it comes back from creating the deployment and cannot "
                "be rebuilt from the SDL here; close this deployment and create again"
            )
        lease_body = {
            "manifest": manifest,
            "leases": [{
                "owner": dig(created, "owner"),
                "dseq": dseq,
                "gseq": 1,
                "oseq": 1,
                "provider": chosen,
            }],
        }
        try:
            api(f"{API}/leases", api_key, body=lease_body, timeout=300)
        except urllib.error.HTTPError as e:
            sys.stderr.write(f"lease failed (http {e.code})\n")
            sys.stderr.write(redact(e.read(), limit=800) + "\n")
            sys.exit(1)

        print(f"leased {dseq} on {chosen}")

        if args.validator_key:
            record_lock(HERE, dseq, chosen)
            print("recorded akash/validator-lease.lock: commit it")

    # 4. Update .env and print next steps
    update_env_dseq(HERE, dseq, args.dseq_var)
    print(
        "\nstill to do:\n"
        "  1. point the backend's EARTH_NODE_URL at https://lcd.erth.network and redeploy it\n"
        "  2. the chain is at height 1 — Cloudflare needs no change, the tunnel token is the same\n"
        "\nnot urgent, only matters once a second node exists:\n"
        "  3. EXTERNAL_ADDRESS in akash/deploy.yaml still names the old lease's provider\n"
        "     port. Read the new one from the lease status and deploy.sh it."
    )


if __name__ == "__main__":
    main()
