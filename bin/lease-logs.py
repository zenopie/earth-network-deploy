#!/usr/bin/env python3
#
# Read container logs and kubernetes events for the lease. The thing akash/README.md
# said was impossible ("the Console API has no logs endpoint") — it does not, but the
# PROVIDER does, and Console will mint the credential for it.
#
#   bin/lease-logs.py                       last 100 lines, every container
#   bin/lease-logs.py --service node        just the chain node
#   bin/lease-logs.py --tail 400            more history
#   bin/lease-logs.py --follow              stream until interrupted
#   bin/lease-logs.py --events              kubernetes events (BackOff, OOMKilled, Pulled…)
#
# Three things make this work, each learned by failing:
#
#   1. Auth is a JWT, not the API key. `POST /v1/create-jwt-token` with the API key
#      returns a token the provider accepts as `Authorization: Bearer`. The deployment
#      owner is a Console MANAGED WALLET, so we hold no key and cannot sign one
#      ourselves — Console signs it server side. Scope it to what you need; the token
#      is short lived (ttl seconds) and grants exactly the listed operations.
#
#   2. `logs` and `kubeevents` are WEBSOCKET endpoints. A plain GET returns
#      `400 Bad Request` with no explanation, which reads like a bad query string and
#      is not one. Only `status` is ordinary REST.
#
#   3. Nothing on this machine speaks websocket — no websocat, no wscat, no python
#      `websockets`, and node 18 has no global WebSocket. Hence the hand-rolled client
#      in _akash.py: TLS, an Upgrade handshake, and a frame reader. Server frames are
#      unmasked, which is the only reason it stays this short.
#
# TLS IS VERIFIED (final audit BD-10). The bearer token is itself the secret: a
# `shell` token execs into the validator (consensus key) and the backend (hot wallet).
# So before the token is sent the provider must prove who it is, one of two ways:
#   1. a certificate that verifies against the system CAs for the provider's hostname
#      (the ADX providers used here serve Let's Encrypt certificates), or
#   2. the exact certificate the provider registered on chain (Akash's cert module,
#      read from AKASH_LCD over verified HTTPS), for a provider with a self-signed one.
# Anything else aborts before the Authorization header leaves this machine. Tokens are
# minted short (TTL_SECONDS; longer only for --follow) and scoped to the operations
# each tool needs.
#
# The `services=` query parameter is accepted and IGNORED by the provider; filtering
# happens here instead. Containers are named `node-0`, `edge-<hash>`, `relayer-<hash>`, `cloudflared-<hash>`,
# so `--service node` matches on prefix. Expect ~100 lines per container however large
# --tail is, and only the CURRENT container instance: a crash-looping container loses
# its previous run's output, so pull early.

import argparse
import json

from _akash import TTL_SECONDS, load_env, mint_token, provider_host, ws_stream


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", help="container name prefix, e.g. node / edge / relayer / cloudflared")
    ap.add_argument("--tail", type=int, default=100)
    ap.add_argument("--follow", action="store_true")
    ap.add_argument("--dseq", help="lease to target; defaults to DSEQ in .env")
    ap.add_argument("--events", action="store_true", help="kubernetes events instead of logs")
    args = ap.parse_args()

    required = ("AKASH_API_KEY",) if args.dseq else ("AKASH_API_KEY", "DSEQ")
    env = load_env(required=required)
    dseq = args.dseq or env["DSEQ"]
    kind = "kubeevents" if args.events else "logs"
    # --follow keeps the stream open; the token is presented once, at the handshake.
    token = mint_token(
        env["AKASH_API_KEY"],
        ["status", "logs", "events"],
        ttl=1800 if args.follow else TTL_SECONDS,
    )
    host, port, provider = provider_host(env["AKASH_API_KEY"], dseq)

    follow = "true" if args.follow else "false"
    path = f"/lease/{dseq}/1/1/{kind}?follow={follow}"
    if not args.events:
        path += f"&tail={args.tail}"

    def emit(text):
        # One websocket frame can carry several newline-separated JSON objects.
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                print(line)
                continue
            if args.events:
                obj = msg.get("object", {})
                print(
                    f"{msg.get('type'):8} {msg.get('reason'):18} "
                    f"{obj.get('name','')}  {msg.get('note','')}"
                )
                continue
            name = msg.get("name", "")
            if args.service and not name.startswith(args.service):
                continue
            print(f"{name}  {msg.get('message','')}")

    ws_stream(host, port, path, token, emit, provider)


if __name__ == "__main__":
    main()
