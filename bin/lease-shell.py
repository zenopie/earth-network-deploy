#!/usr/bin/env python3
# Run ONE command inside a lease container and print its output.
#
#   bin/lease-shell.py --service node -- df -h /data
#
# Why this exists: lease-logs.py answered "what is the node saying", and that was
# enough until the node started degrading for a reason no log line states. Disk
# usage, file counts and directory sizes are facts only the container holds.
#
# The provider's shell endpoint is the same websocket family as logs and events
# (see lease-logs.py for the four things that route encodes), with two
# differences: the token needs the `shell` scope, and the frames are k8s exec
# streams — a leading byte says which stream the rest of the payload belongs to.
#
# UNLIKE lease-logs.py, a `shell` token can change the container. Everything here
# is read-only by intent, not by enforcement: the command is whatever you pass.
# Prefer df/du/ls/cat. The token still cannot touch the deployment itself.
import argparse
import json
import socket
import sys
import urllib.parse

from _akash import load_env, mint_token, provider_host, ws_stream


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", default="node")
    ap.add_argument("--dseq", help="lease to target; defaults to DSEQ in .env")
    ap.add_argument("--pod", type=int, default=0)
    ap.add_argument("--timeout", type=int, default=60,
                    help="websocket read timeout in seconds (default: 60)")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="command to run, after a bare --")
    args = ap.parse_args()

    cmd = [c for c in args.cmd if c != "--"]
    if not cmd:
        sys.exit("give a command, e.g.  --service node -- df -h /data")

    required = ("AKASH_API_KEY",) if args.dseq else ("AKASH_API_KEY", "DSEQ")
    env = load_env(required=required)
    dseq = args.dseq or env["DSEQ"]
    # This token can exec into the container: it lives TTL_SECONDS, and
    # ws_stream verifies the provider before sending it.
    token = mint_token(env["AKASH_API_KEY"], ["status", "logs", "events", "shell"])
    host, port, provider = provider_host(env["AKASH_API_KEY"], dseq)

    q = ["stdin=0", "tty=0", f"podIndex={args.pod}", f"service={args.service}"]
    q += [f"cmd{i}={urllib.parse.quote(c)}" for i, c in enumerate(cmd)]
    path = f"/lease/{dseq}/1/1/shell?" + "&".join(q)

    exit_code = None
    exit_parse_error = False

    def emit(frame):
        nonlocal exit_code, exit_parse_error
        # Each websocket frame is one type character followed by its payload:
        # 'd' for output, 'f' for the JSON exit status. Learned by dumping
        # frames — the k8s exec stream-id byte never reaches this layer.
        #
        # Split per frame, never on a byte inside the payload: a stray split
        # would corrupt the very thing this tool exists to read accurately.
        if not frame:
            return
        kind, body = frame[0], frame[1:]
        if kind == "f":
            try:
                parsed = json.loads(body)
                code = parsed.get("exit_code")
            except (json.JSONDecodeError, AttributeError):
                exit_parse_error = True
                sys.stderr.write(body)
                return
            if not isinstance(code, int):
                exit_parse_error = True
                sys.stderr.write(f"[invalid exit frame: {body}]\n")
                return
            exit_code = code
            if exit_code:
                sys.stderr.write(f"[exit {exit_code}]\n")
            return
        sys.stdout.write(body)
        sys.stdout.flush()

    try:
        ws_stream(host, port, path, token, emit, provider,
                  timeout=args.timeout, raise_on_error=True)
    except socket.timeout:
        sys.stderr.write(f"[lease-shell] timed out after {args.timeout}s\n")
        sys.exit(124)
    except EOFError:
        if exit_code is None:
            sys.stderr.write("[lease-shell] connection closed before remote exit status\n")
            sys.exit(1)
    except OSError as exc:
        sys.stderr.write(f"[lease-shell] connection error: {exc}\n")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)

    if exit_parse_error or exit_code is None:
        sys.stderr.write("[lease-shell] remote command did not return an exit code\n")
        sys.exit(1)
    if exit_code != 0:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
