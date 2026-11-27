#!/usr/bin/env bash
#
# Send transparent ERTH from the validator operator account to the backend's
# gas-grant wallet (RELAUNCH.md section 6.4), without the operator mnemonic
# ever leaving this process.
#
#   bin/fund-gas-wallet.sh <amount ERTH> [--to earth1...] [--dry-run] [--yes]
#
#   <amount ERTH>  whole or decimal ERTH, e.g. 500 or 12.5 (1 ERTH = 1e6 uerth)
#   --to ADDR      the wallet to fund. Default: the one the backend reports at
#                  https://api.erth.network/health (its gas-grant wallet)
#   --dry-run      build and sign only; nothing is broadcast
#   --yes          do not ask before broadcasting
#
# The mnemonic: only the VALIDATOR_MNEMONIC line of this repo's .env is read
# (the file is never sourced). It is piped on stdin into a throwaway test
# keyring in a mode-700 temp directory, which is deleted on exit, however the
# script ends. It is never a command-line argument (visible in ps), never in
# the environment of a child process, and never printed. The key is checked
# to be launch/launch.json's operator before anything is signed.
#
# earthd is built from the chain checkout next to this repo (EARTH_CHAIN_SRC,
# default ../earth-network-chain), or taken from EARTHD if set. The chain id
# is launch/launch.json's.
set -euo pipefail
set +x
ulimit -c 0

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RPC="${EARTH_RPC:-https://rpc.erth.network:443}"
LCD="${EARTH_LCD:-https://lcd.erth.network}"
API="${EARTH_API:-https://api.erth.network}"
GAS_PRICES="0.005uerth"
# An explicit limit: the public RPC's edge does not serve Simulate (it holds
# the node's ABCI mutex). A bank send uses ~80k.
GAS=200000

die() { echo "fund-gas-wallet: $*" >&2; exit 1; }
say() { echo "  $*" >&2; }

AMOUNT="" TO="" DRY=0 YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --to) TO="${2:?--to needs an address}"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --yes) YES=1; shift ;;
    -h|--help) sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) die "unknown flag $1" ;;
    *) [ -z "$AMOUNT" ] || die "one amount only"; AMOUNT="$1"; shift ;;
  esac
done
[ -n "$AMOUNT" ] || die "usage: bin/fund-gas-wallet.sh <amount ERTH> [--to earth1...] [--dry-run] [--yes]"
UERTH="$(python3 -c '
import sys
from decimal import Decimal, InvalidOperation
try:
    d = Decimal(sys.argv[1])
except InvalidOperation:
    sys.exit("not a number")
u = d * 1000000
if u <= 0 or u != u.to_integral_value():
    sys.exit("must be positive, at most 6 decimals")
print(int(u))' "$AMOUNT")" || die "amount $AMOUNT: not a positive ERTH amount with at most 6 decimals"

launch() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$HERE/launch/launch.json" "$1"; }
CHAIN_ID="$(launch chain_id)"
OPERATOR="$(launch operator)"

if [ -z "$TO" ]; then
  TO="$(curl -fsS -m 15 "$API/health" | python3 -c 'import json,sys; print(json.load(sys.stdin)["wallet"])')" \
    || die "could not read the gas wallet from $API/health; pass --to"
fi
[[ "$TO" =~ ^earth1[02-9ac-hj-np-z]{38}$ ]] || die "--to $TO is not an earth1 account address"
[ "$TO" != "$OPERATOR" ] || die "--to is the operator itself"

WORK="$(mktemp -d)"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT
trap 'exit 130' INT TERM

if [ -n "${EARTHD:-}" ]; then
  BIN="$EARTHD"
else
  SRC="${EARTH_CHAIN_SRC:-$HERE/../earth-network-chain}"
  [ -d "$SRC" ] || die "no chain checkout at $SRC (set EARTH_CHAIN_SRC or EARTHD)"
  say "building earthd from $SRC"
  go -C "$SRC" build -o "$WORK/earthd" ./cmd/earthd || die "earthd build failed"
  BIN="$WORK/earthd"
fi
H="$WORK/home"
q() { "$BIN" --home "$H" "$@"; }

# ── the operator key: one line of .env, stdin only ──────────────────────────
python3 - "$HERE/.env" <<'PY' | q keys add operator --recover --keyring-backend test >/dev/null 2>&1 \
  || die "VALIDATOR_MNEMONIC is missing from .env or does not import"
import sys, shlex
for line in open(sys.argv[1]):
    line = line.strip()
    if line.startswith('export '):
        line = line[len('export '):].lstrip()
    if line.startswith('VALIDATOR_MNEMONIC='):
        v = line[len('VALIDATOR_MNEMONIC='):]
        quoted = v[:1] in (chr(34), chr(39))
        print(' '.join(shlex.split(v)) if quoted else v.split('#')[0].strip())
        break
else:
    sys.exit(1)
PY
FROM="$(q keys show operator -a --keyring-backend test)"
[ "$FROM" = "$OPERATOR" ] || die "the .env mnemonic is $FROM, not the launch operator $OPERATOR"

# Balances from the LCD: the RPC's edge serves only the abci_query paths
# earthd tx needs (the signer's account).
balance() {
  curl -fsS -m 15 "$LCD/cosmos/bank/v1beta1/balances/$1/by_denom?denom=uerth" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["balance"]["amount"])'
}
HAVE="$(balance "$FROM")" || die "could not read the operator's balance from $LCD"
BEFORE="$(balance "$TO")" || BEFORE=0
say "chain     $CHAIN_ID via $RPC"
say "from      $FROM (operator)  $(python3 -c "print(int('$HAVE')/1e6)") ERTH"
say "to        $TO  $(python3 -c "print(int('$BEFORE')/1e6)") ERTH"
say "amount    $AMOUNT ERTH ($UERTH uerth)"
# Leave room for the fee: 1 ERTH covers any bank send at $GAS_PRICES.
[ "$((HAVE - UERTH))" -ge 1000000 ] || die "the operator holds $HAVE uerth: not enough for $UERTH plus the fee"

q tx bank send "$FROM" "$TO" "${UERTH}uerth" --chain-id "$CHAIN_ID" \
  --gas "$GAS" --gas-prices "$GAS_PRICES" --generate-only > "$WORK/unsigned.json" \
  || die "could not build the tx"
q tx sign "$WORK/unsigned.json" --from operator --keyring-backend test \
  --chain-id "$CHAIN_ID" --node "$RPC" --output-document "$WORK/signed.json" >/dev/null 2>"$WORK/sign.log" \
  || die "could not sign: $(tail -1 "$WORK/sign.log")"
say "signed (gas $GAS, fee $((GAS / 200)) uerth)"

if [ "$DRY" = 1 ]; then
  say "dry run: nothing broadcast"
  exit 0
fi

if [ "$YES" != 1 ]; then
  printf '  broadcast? [y/N] ' >&2
  read -r reply
  case "$reply" in y|Y|yes) ;; *) die "not sent" ;; esac
fi

out="$(q tx broadcast "$WORK/signed.json" --node "$RPC" -o json 2>&1)" || die "broadcast failed: $out"
TX="$(echo "$out" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read().strip().splitlines()[-1]); print(d["txhash"]) if d.get("code",0)==0 else sys.exit("CheckTx code %s: %s" % (d.get("code"), d.get("raw_log")))')" \
  || die "refused at broadcast: $out"
say "broadcast $TX; waiting for the block"

# Code 0 at broadcast only means the mempool took it: the block's result decides.
for _ in $(seq 1 30); do
  sleep 2
  res="$(curl -fsS -m 15 "$LCD/cosmos/tx/v1beta1/txs/$TX" 2>/dev/null)" || continue
  code="$(echo "$res" | python3 -c 'import json,sys; d=json.load(sys.stdin)["tx_response"]; print(d.get("code",0), d.get("height"))')"
  set -- $code
  [ "$1" = 0 ] || die "tx $TX failed in block $2 with code $1"
  AFTER="$(balance "$TO")"
  say "included in block $2, code 0"
  say "$TO now holds $(python3 -c "print(int('$AFTER')/1e6)") ERTH"
  curl -fsS -m 15 "$API/health" 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  backend /health: grants_remaining", d.get("grants_remaining"))' >&2 || true
  exit 0
done
die "tx $TX not found after 60 s; check it: $LCD/cosmos/tx/v1beta1/txs/$TX"
