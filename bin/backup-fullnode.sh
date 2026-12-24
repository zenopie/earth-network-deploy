#!/usr/bin/env bash
#
# Consistent, zero-downtime archive snapshot of the earth-4 PUBLIC FULL NODE
# (FULLNODE_DSEQ in .env) uploaded to Google Drive via rclone.
#
#   bin/backup-fullnode.sh                  snapshot -> verify -> upload to gdrive:earth-4-backups/
#   bin/backup-fullnode.sh --local-only     snapshot -> verify locally, skip upload (for testing)
#   bin/backup-fullnode.sh --keep 14        keep latest 14 snapshots on Drive (default: 7)
#
# Safety invariants:
#   - Refuses to target DSEQ (the validator); requires FULLNODE_DSEQ != DSEQ.
#   - Inside the container, refuses to run unless REQUIRE_NO_CONSENSUS_KEY=1.
#   - Never includes priv_validator_key.json or priv_validator_state.json.
#   - Freezes earthd via SIGSTOP for <1s only while hard-linking immutable SSTs
#     and copying mutable LevelDB WAL/MANIFEST files, with an EXIT trap to
#     guarantee SIGCONT even on error.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE="${RCLONE_REMOTE:-gdrive:earth-4-backups}"
KEEP=7
LOCAL_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --local-only) LOCAL_ONLY=1; shift ;;
    --keep) KEEP="${2:?--keep needs an integer}"; shift 2 ;;
    --remote) REMOTE="${2:?--remote needs rclone remote:path}"; shift 2 ;;
    -h|--help) sed -n '2,18p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

FULLNODE_DSEQ="$(python3 "$HERE/bin/_akash.py" get-env FULLNODE_DSEQ)"
VALIDATOR_DSEQ="$(python3 "$HERE/bin/_akash.py" get-env DSEQ)"
[ -n "$FULLNODE_DSEQ" ] || { echo "FATAL: FULLNODE_DSEQ is not set in .env" >&2; exit 1; }
[ "$FULLNODE_DSEQ" != "$VALIDATOR_DSEQ" ] || {
  echo "FATAL: FULLNODE_DSEQ equals DSEQ ($VALIDATOR_DSEQ); refusing to snapshot the validator" >&2
  exit 1
}

if [ "$LOCAL_ONLY" = 0 ]; then
  command -v rclone >/dev/null 2>&1 || { echo "FATAL: rclone not installed (brew install rclone)" >&2; exit 1; }
  RNAME="${REMOTE%%:*}:"
  rclone listremotes | grep -qx "$RNAME" || {
    echo "FATAL: rclone remote $RNAME not configured. Run: rclone config create ${RNAME%:} drive" >&2
    exit 1
  }
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
HEIGHT="$(curl -fsS --max-time 8 https://rpc.erth.network/status 2>/dev/null \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["sync_info"]["latest_block_height"])' 2>/dev/null || echo "0")"
NAME="earth-4-h${HEIGHT}-${STAMP}.tar.zst"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
OUT="$WORK/$NAME"

echo "[backup] snapshotting public full node DSEQ=$FULLNODE_DSEQ (height=$HEIGHT)..."

# Remote command:
#  1. Enforce REQUIRE_NO_CONSENSUS_KEY=1 so this never touches a validator.
#  2. SIGSTOP earthd, hardlink /data/data & /data/wasm, replace mutable LevelDB
#     files (CURRENT, LOCK, MANIFEST*, *.log) with real copies, strip any
#     priv_validator_* files, then immediately SIGCONT earthd.
#  3. Stream tar | gzip -1 | base64 to stdout, then clean up /data/.backup-snap.
REMOTE_CMD='set -eu
[ "${REQUIRE_NO_CONSENSUS_KEY:-0}" = "1" ] || { echo "REFUSED: not a keyless full node" >&2; exit 9; }
SNAP=/data/.backup-snap
PID="$(pidof earthd || true)"
cleanup() {
  [ -n "${PID:-}" ] && kill -CONT $PID 2>/dev/null || true
  rm -rf "$SNAP"
}
trap cleanup EXIT
rm -rf "$SNAP"
mkdir -p "$SNAP/config" "$SNAP/data"
[ -n "$PID" ] && kill -STOP $PID
cp -a /data/config/genesis.json "$SNAP/config/genesis.json"
for db in application.db blockstore.db evidence.db state.db tx_index.db snapshots; do
  [ -e "/data/data/$db" ] || continue
  cp -al "/data/data/$db" "$SNAP/data/$db"
  # Replace mutable LevelDB/WAL files with real copies so writes after SIGCONT do not mutate our snapshot.
  find "$SNAP/data/$db" -type f \( -name "CURRENT" -o -name "LOCK" -o -name "MANIFEST-*" -o -name "*.log" -o -name "*.db" \) | while read -r f; do
    rel="${f#$SNAP/data/}"
    rm -f "$f"
    cp -a "/data/data/$rel" "$f" 2>/dev/null || true
  done
done
if [ -d /data/wasm ]; then
  cp -al /data/wasm "$SNAP/wasm"
fi
rm -f "$SNAP/data/priv_validator_state.json" "$SNAP/config/priv_validator_key.json"
[ -n "$PID" ] && kill -CONT $PID
PID=""
tar -C "$SNAP" -cf - config data $([ -d "$SNAP/wasm" ] && echo wasm) | gzip -1 | base64
'

python3 "$HERE/bin/lease-shell.py" --dseq "$FULLNODE_DSEQ" --service node -- sh -c "$REMOTE_CMD" \
  | base64 -d \
  | gzip -dc \
  | zstd -T0 -3 -q -o "$OUT"

# Verify archive integrity and required contents before uploading.
zstd -t -q "$OUT"
LIST="$WORK/list.txt"
zstd -dc "$OUT" | tar -tf - > "$LIST"
grep -q "^config/genesis.json$" "$LIST" || { echo "FATAL: backup missing config/genesis.json" >&2; exit 1; }
grep -q "^data/blockstore.db/" "$LIST" || { echo "FATAL: backup missing data/blockstore.db" >&2; exit 1; }
if grep -q "priv_validator_" "$LIST"; then
  echo "FATAL: backup unexpectedly contains priv_validator_* file" >&2
  exit 1
fi

SIZE="$(ls -lh "$OUT" | awk '{print $5}')"
echo "[backup] verified $NAME ($SIZE, $(wc -l < "$LIST" | tr -d ' ') entries)"

if [ "$LOCAL_ONLY" = 1 ]; then
  echo "[backup] --local-only set; skipping upload"
  exit 0
fi

echo "[backup] uploading to $REMOTE/$NAME ..."
rclone copyto --progress --stats-one-line "$OUT" "$REMOTE/$NAME"

# Prune old snapshots, keeping the newest $KEEP files matching earth-4-*.tar.zst.
OLD_FILES="$(rclone lsf "$REMOTE" --files-only --include "earth-4-*.tar.zst" | python3 -c '
import sys
keep = int(sys.argv[1])
files = sorted(l.strip() for l in sys.stdin if l.strip())
for f in files[:-keep] if len(files) > keep else []:
    print(f)
' "$KEEP")"
if [ -n "$OLD_FILES" ]; then
  echo "$OLD_FILES" | while read -r old; do
    [ -n "$old" ] || continue
    echo "[backup] pruning old snapshot $old"
    rclone deletefile "$REMOTE/$old"
  done
fi

echo "[backup] done: $REMOTE/$NAME ($SIZE)"
