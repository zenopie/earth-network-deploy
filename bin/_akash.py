#!/usr/bin/env python3
"""Shared Akash Console / provider helpers for bin/ tools."""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import ssl
import struct
import sys
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONSOLE = "https://console-api.akash.network"
# Akash mainnet LCD, for the provider's on-chain certificates (fallback 2 in connect).
AKASH_LCD = os.environ.get("AKASH_LCD", "https://api.akashnet.net")
# The token is checked at the websocket handshake; a one-shot read needs seconds.
TTL_SECONDS = 300

# Matches KEY=<value> including multi-word mnemonics and CHAIN_EDGE_TOKEN,
# stopping at JSON string boundaries, escaped newlines/quotes, or raw newlines.
_SECRET_RE = re.compile(
    r'([A-Z0-9_]*(?:TUNNEL_TOKEN|MNEMONIC|PRIV_VALIDATOR_KEY_B64|NODE_KEY_B64|'
    r'API_KEY|CHAIN_EDGE_TOKEN|PRIVATE_KEY|SECRET)[A-Z0-9_]*=)(?:\\[^nr"]|[^"\\\r\n])*'
)


def load_env(repo=HERE, required=()):
    """Read KEY=VALUE pairs from <repo>/.env without executing it as shell."""
    path = os.path.join(repo, ".env")
    if not os.path.exists(path):
        sys.exit(f"no {path} — it holds the secrets injected into the submitted SDL")
    env = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[len("export "):].strip()
            v = v.strip()
            # Strip matching outer quotes the way `source .env` would, without
            # executing shell expansions or mangling inner quotes.
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            env[k] = v
    for key in required:
        if not env.get(key):
            sys.exit(f"{key} is not set in {path}")
    return env


def _strip_secret_fields(obj):
    if isinstance(obj, dict):
        return {
            k: "<redacted>" if k in ("manifest", "sdl") else _strip_secret_fields(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_strip_secret_fields(v) for v in obj]
    return obj


def redact(raw, limit=None):
    """Redact manifest/sdl payloads and secret env values from an API response."""
    text = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = None
    if isinstance(parsed, (dict, list)):
        text = json.dumps(_strip_secret_fields(parsed))
    text = _SECRET_RE.sub(r"\1<redacted>", text)
    if limit is not None:
        return text[:limit]
    return text


def dig(obj, key):
    """Find the first value for `key` anywhere in a nested JSON object/list."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = dig(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = dig(v, key)
            if r is not None:
                return r
    return None


def api(url, key, body=None, method=None, timeout=30):
    """Call the Akash Console API and decode its JSON response."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method or ("POST" if data is not None else "GET"),
    )
    req.add_header("x-api-key", key)
    # Cloudflare fronts console-api and 403s the default `Python-urllib/3.x` agent.
    # Nothing about the request is wrong; it never reaches the API.
    req.add_header("user-agent", "curl/8.7.1")
    if data is not None:
        req.add_header("content-type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def mint_token(key, scope, ttl=TTL_SECONDS):
    body = {"data": {"ttl": ttl, "leases": {"access": "scoped", "scope": scope}}}
    return api(f"{CONSOLE}/v1/create-jwt-token", key, body)["data"]["token"]


def provider_host(key, dseq):
    """The lease says which provider ADDRESS holds it; the provider record says where.

    Returns (host, port, provider address); the address is what the on-chain
    certificate lookup in connect() needs."""
    dep = api(f"{CONSOLE}/v1/deployments/{dseq}", key)["data"]
    addr = dep["leases"][0]["id"]["provider"]
    host = api(f"{CONSOLE}/v1/providers/{addr}", key)
    host = host.get("data", host)["hostUri"]
    h, p = host.replace("https://", "").split(":")
    return h, p, addr


def onchain_certs(provider):
    """DER bytes of every VALID certificate the provider registered on chain."""
    ders, key = set(), ""
    while True:
        url = (
            f"{AKASH_LCD}/akash/cert/v1/certificates/list?filter.owner={provider}"
            f"&filter.state=valid&pagination.limit=100"
        )
        if key:
            url += "&pagination.key=" + urllib.parse.quote(key)
        req = urllib.request.Request(url, headers={"user-agent": "curl/8.7.1"})
        with urllib.request.urlopen(req, timeout=30) as resp:  # verified TLS
            page = json.load(resp)
        for c in page.get("certificates", []):
            pem = base64.b64decode(c["certificate"]["cert"]).decode()
            ders.add(ssl.PEM_cert_to_DER_cert(pem))
        key = (page.get("pagination") or {}).get("next_key") or ""
        if not key:
            return ders


def connect(host, port, provider, timeout=60):
    """A TLS socket to the provider whose identity is verified."""
    try:
        ctx = ssl.create_default_context()
        return ctx.wrap_socket(
            socket.create_connection((host, int(port)), timeout=timeout),
            server_hostname=host,
        )
    except ssl.SSLCertVerificationError as e:
        why = e.verify_message
    # Not publicly verifiable: accept only the provider's own on-chain certificate.
    ctx = ssl._create_unverified_context()
    sock = ctx.wrap_socket(
        socket.create_connection((host, int(port)), timeout=timeout),
        server_hostname=host,
    )
    der = sock.getpeercert(binary_form=True)
    if provider and der in onchain_certs(provider):
        return sock
    sock.close()
    sys.exit(
        f"refusing {host}:{port}: its certificate does not verify ({why}) and is "
        f"not one {provider} registered on chain. No token was sent."
    )


def _ws_pong_frame(payload: bytes, mask: bytes | None = None) -> bytes:
    """Build a client-masked RFC 6455 Pong frame echoing the Ping payload."""
    if len(payload) > 125:
        payload = payload[:125]
    m = mask if mask is not None else os.urandom(4)
    masked = bytes(b ^ m[i & 3] for i, b in enumerate(payload))
    return bytes((0x8A, 0x80 | len(payload))) + m + masked


def _ws_pump(recv_fn, send_fn, initial_data: bytes, on_line):
    """Read RFC 6455 frames until Close (opcode 8), reassembling fragments and echoing Pings."""
    data = initial_data
    frag_buf = None

    def need(n):
        nonlocal data
        while len(data) < n:
            chunk = recv_fn(65536)
            if not chunk:
                raise EOFError
            data += chunk
        out, data = data[:n], data[n:]
        return out

    while True:
        hdr = need(2)
        fin = (hdr[0] & 0x80) != 0
        opcode, length = hdr[0] & 0x0F, hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", need(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", need(8))[0]
        payload = need(length) if length else b""
        if opcode in (1, 2):
            if fin:
                frag_buf = None
                on_line(payload.decode("utf-8", "replace"))
            else:
                frag_buf = bytearray(payload)
        elif opcode == 0:
            if frag_buf is None:
                frag_buf = bytearray(payload)
            else:
                frag_buf.extend(payload)
            if fin:
                msg = bytes(frag_buf).decode("utf-8", "replace")
                frag_buf = None
                on_line(msg)
        elif opcode == 8:  # close
            break
        elif opcode == 9:  # ping -> pong echoing payload, masked as clients must
            send_fn(_ws_pong_frame(payload))


def ws_stream(host, port, path, token, on_line, provider="", timeout=60, raise_on_error=False):
    """Minimal RFC 6455 client: handshake, then read frames until the server closes."""
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
        f"Authorization: Bearer {token}\r\n\r\n"
    )
    sock = connect(host, port, provider, timeout=min(timeout, 60))
    sock.settimeout(timeout)
    sock.sendall(req.encode())

    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            sock.close()
            sys.exit("provider closed the connection during the handshake")
        buf += chunk
    head, data = buf.split(b"\r\n\r\n", 1)
    if b" 101" not in head.split(b"\r\n")[0]:
        sock.close()
        sys.exit(head.split(b"\r\n")[0].decode() + "\n" + data[:400].decode("utf-8", "replace"))

    try:
        _ws_pump(sock.recv, sock.sendall, data, on_line)
    except (EOFError, socket.timeout):
        if raise_on_error:
            raise
    except KeyboardInterrupt:
        if raise_on_error:
            raise
    finally:
        sock.close()


def _cli():
    if len(sys.argv) < 2:
        sys.exit("usage: _akash.py <get-env KEY | redact [FILE] [LIMIT]>")
    cmd = sys.argv[1]
    if cmd == "get-env":
        if len(sys.argv) != 3:
            sys.exit("usage: _akash.py get-env KEY")
        env = load_env()
        sys.stdout.write(env.get(sys.argv[2], ""))
    elif cmd == "redact":
        path = sys.argv[2] if len(sys.argv) >= 3 else "-"
        limit = int(sys.argv[3]) if len(sys.argv) >= 4 else None
        raw = sys.stdin.read() if path == "-" else open(path).read()
        sys.stdout.write(redact(raw, limit=limit))
    else:
        sys.exit(f"unknown subcommand: {cmd}")


if __name__ == "__main__":
    _cli()
