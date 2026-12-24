#!/usr/bin/env bash
#
# Consistent, zero-downtime archive snapshot of the earth-4 PUBLIC FULL NODE
# (FULLNODE_DSEQ in .env) uploaded to Google Drive via rclone.
#
#   bin/backup-fullnode.sh                  snapshot -> verify -> upload to gdrive:earth-4-backups/
#   bin/backup-fullnode.sh --local-only     snapshot -> verify locally, skip upload (for testing)
#   bin/backup-fullnode.sh --out-dir DIR    also keep snapshots in DIR and prune to --keep
#   bin/backup-fullnode.sh --keep 14        keep latest 14 snapshots (default: 7)
#   bin/backup-fullnode.sh --timeout 600    websocket read timeout in seconds (default: 600)
#
# Safety invariants:
#   - Refuses to target DSEQ (the validator); requires FULLNODE_DSEQ != DSEQ.
#   - Inside the container, refuses to run unless REQUIRE_NO_CONSENSUS_KEY=1.
#   - Never includes priv_validator_key.json or priv_validator_state.json.
#   - Freezes earthd via SIGSTOP for <1s only while hard-linking immutable SSTs
#     and copying mutable LevelDB WAL/MANIFEST files, with an automatic 30s
#     SIGCONT watchdog and EXIT/HUP/INT/TERM/PIPE traps to guarantee SIGCONT
#     even on error or disconnect.
set -euo pipefail

ORIG_ARGS=("$@")
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE="${RCLONE_REMOTE:-gdrive:earth-4-backups}"
KEEP=7
LOCAL_ONLY=0
OUT_DIR=""
TIMEOUT=600

# Pick a Python 3 interpreter with TLS 1.3 support: macOS /usr/bin/python3 links
# LibreSSL 2.8.3 (no TLS 1.3), which fails Akash provider TLS handshakes with
# TLSV1_ALERT_PROTOCOL_VERSION when invoked under LaunchAgent's minimal PATH.
if [ -z "${PYTHON:-}" ]; then
  for cand in python3 python3.13 python3.12 python3.11 python3.10 \
              /opt/homebrew/bin/python3 /opt/homebrew/bin/python3.13 \
              /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11; do
    if command -v "$cand" >/dev/null 2>&1 \
       && "$cand" -c 'import ssl, sys; sys.exit(0 if getattr(ssl, "HAS_TLSv1_3", False) else 1)' 2>/dev/null; then
      PYTHON="$(command -v "$cand")"
      break
    fi
  done
  PYTHON="${PYTHON:-python3}"
fi

while [ $# -gt 0 ]; do
  case "$1" in
    --local-only) LOCAL_ONLY=1; shift ;;
    --keep) KEEP="${2:?--keep needs an integer}"; shift 2 ;;
    --remote) REMOTE="${2:?--remote needs rclone remote:path}"; shift 2 ;;
    --out-dir) OUT_DIR="${2:?--out-dir needs a directory path}"; shift 2 ;;
    --timeout) TIMEOUT="${2:?--timeout needs seconds}"; shift 2 ;;
    -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

FULLNODE_DSEQ="$("$PYTHON" "$HERE/bin/_akash.py" get-env FULLNODE_DSEQ)"
VALIDATOR_DSEQ="$("$PYTHON" "$HERE/bin/_akash.py" get-env DSEQ)"
[ -n "$FULLNODE_DSEQ" ] || { echo "FATAL: FULLNODE_DSEQ is not set in .env" >&2; exit 1; }
[[ "$FULLNODE_DSEQ" =~ ^[1-9][0-9]*$ ]] || {
  echo "FATAL: FULLNODE_DSEQ must be a canonical positive integer (got '$FULLNODE_DSEQ')" >&2
  exit 1
}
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
  | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["result"]["sync_info"]["latest_block_height"])' 2>/dev/null || echo "0")"
[[ "$HEIGHT" =~ ^[0-9]+$ ]] || HEIGHT=0
HEIGHT_PAD="$(printf '%012d' "$((10#$HEIGHT))")"
NAME="earth-4-${STAMP}-h${HEIGHT_PAD}.tar.zst"

LOCAL_LOCK="${BACKUP_LOCAL_LOCK:-/tmp/earth-4-backup.lock}"
if [ "${_EARTH_BACKUP_LOCKED:-0}" != "1" ]; then
  exec "$PYTHON" -c '
import fcntl, os, sys
lock_path, script, *argv = sys.argv[1:]
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.stderr.write(f"FATAL: another backup-fullnode.sh is already running ({lock_path})\n")
    sys.exit(1)
os.set_inheritable(fd, True)
os.environ["_EARTH_BACKUP_LOCKED"] = "1"
os.execv("/bin/bash", ["bash", script, *argv])
' "$LOCAL_LOCK" "${BASH_SOURCE[0]}" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
OUT="$WORK/$NAME"

# Print filenames to prune (oldest first) by parsed (timestamp, int_height),
# supporting both new (earth-4-STAMP-h000000000123.tar.zst) and legacy
# (earth-4-h123-STAMP.tar.zst) naming so pruning stays monotonic across every
# power-of-10 height boundary.
select_prune_targets() {
  "${PYTHON:-python3}" -c '
import re, sys

keep = int(sys.argv[1])
new_re = re.compile(r"^earth-4-(\d{8}T\d{6}Z)-h(\d+)\.tar\.zst$")
old_re = re.compile(r"^earth-4-h(\d+)-(\d{8}T\d{6}Z)\.tar\.zst$")

def sort_key(name):
    m = new_re.match(name)
    if m:
        return (m.group(1), int(m.group(2)), name)
    m = old_re.match(name)
    if m:
        return (m.group(2), int(m.group(1)), name)
    return None

matched = []
for line in sys.stdin:
    f = line.strip()
    if not f:
        continue
    k = sort_key(f)
    if k is not None:
        matched.append((k, f))

matched.sort(key=lambda x: x[0])
for _, f in (matched[:-keep] if keep > 0 and len(matched) > keep else []):
    print(f)
' "$KEEP"
}

echo "[backup] snapshotting public full node DSEQ=$FULLNODE_DSEQ (height=$HEIGHT)..."

# Remote command (executed under bash -euo pipefail):
#  1. Enforce REQUIRE_NO_CONSENSUS_KEY=1 so this never touches a validator.
#  2. Acquire atomic remote lockdir /data/.backup.lock (with stale-PID check).
#  3. Require exactly one earthd PID, arm a 30s SIGCONT watchdog +
#     EXIT/HUP/INT/TERM/PIPE traps, then SIGSTOP earthd.
#  4. Copy config (genesis.json, app.toml, config.toml), upgrade-info.json,
#     cosmovisor/ metadata, hardlink core LevelDB stores (excluding regenerable
#     in-progress data/snapshots/ chunks) and /data/wasm (excluding
#     host-CPU-specific wasm cache & locks), drop LOCK files, replace mutable
#     LevelDB files (LOG, LOG.*, CURRENT*, MANIFEST-*, *.log, *.db) with real
#     copies without swallowing errors, strip any priv_validator_* files.
#  5. Immediately BEFORE SIGCONT, verify BOTH that the 30s watchdog is still
#     alive (not exited/zombie) AND earthd is still in state T (stopped); abort
#     non-zero if not so a torn snapshot is never archived or uploaded.
#  6. Immediately SIGCONT earthd, stop the watchdog, stream tar | gzip -1 |
#     base64 to stdout, then clean up /data/.backup-snap and /data/.backup.lock.
REMOTE_CMD='
[ "${REQUIRE_NO_CONSENSUS_KEY:-0}" = "1" ] || { echo "REFUSED: not a keyless full node" >&2; exit 9; }
LOCK=/data/.backup.lock
SNAP=/data/.backup-snap
LOCK_HELD=0
PID=""
WDOG=""
cleanup() {
  if [ -n "${WDOG:-}" ]; then
    kill "$WDOG" 2>/dev/null || true
    wait "$WDOG" 2>/dev/null || true
    WDOG=""
  fi
  if [ -n "${PID:-}" ]; then
    kill -CONT "$PID" 2>/dev/null || true
    PID=""
  fi
  if [ "$LOCK_HELD" = "1" ]; then
    rm -rf "$SNAP"
  fi
}
on_signal() {
  trap - EXIT HUP INT TERM PIPE
  cleanup
  exit 1
}
trap cleanup EXIT
trap on_signal HUP INT TERM PIPE

exec 9>"$LOCK"
flock -n 9 || { echo "FATAL: another remote backup is active ($LOCK)" >&2; exit 11; }
LOCK_HELD=1

PIDS=($(pidof earthd || true))
if [ "${#PIDS[@]}" -ne 1 ] || [[ ! "${PIDS[0]}" =~ ^[0-9]+$ ]]; then
  echo "FATAL: expected exactly 1 earthd PID, got ${#PIDS[@]} (${PIDS[*]:-none})" >&2
  exit 10
fi
PID="${PIDS[0]}"

rm -rf "$SNAP"
mkdir -p "$SNAP/config" "$SNAP/data"

(
  sleep 30 &
  sp=$!
  trap "kill $sp 2>/dev/null || true; exit 0" TERM INT
  wait "$sp" 2>/dev/null || exit 0
  kill -CONT "$PID" 2>/dev/null || true
) </dev/null >/dev/null 2>&1 &
WDOG=$!
kill -STOP "$PID"

for cfg in genesis.json app.toml config.toml; do
  cp -a "/data/config/$cfg" "$SNAP/config/$cfg"
done
if [ -f /data/data/upgrade-info.json ]; then
  cp -a /data/data/upgrade-info.json "$SNAP/data/upgrade-info.json"
fi
if [ -d /data/cosmovisor ]; then
  cp -al /data/cosmovisor "$SNAP/cosmovisor"
fi
# Exclude data/snapshots/ (regenerable state-sync chunks that may be mid-write).
for db in application.db blockstore.db evidence.db state.db tx_index.db; do
  [ -e "/data/data/$db" ] || continue
  cp -al "/data/data/$db" "$SNAP/data/$db"
  find "$SNAP/data/$db" -type f -name "LOCK" -delete
  # Replace mutable LevelDB/WAL files with real copies so writes after SIGCONT do not mutate our snapshot.
  find "$SNAP/data/$db" -type f \( -name "LOG" -o -name "LOG.*" -o -name "CURRENT*" -o -name "MANIFEST-*" -o -name "*.log" -o -name "*.db" \) > "$SNAP/.mutable"
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    rel="${f#$SNAP/data/}"
    rm -f "$f"
    cp -a "/data/data/$rel" "$f"
  done < "$SNAP/.mutable"
  rm -f "$SNAP/.mutable"
done
if [ -d /data/wasm ]; then
  cp -al /data/wasm "$SNAP/wasm"
  rm -rf "$SNAP/wasm/cache" "$SNAP/wasm/wasm/cache" "$SNAP/wasm/exclusive.lock"
  find "$SNAP/wasm" -type f -name "LOCK" -delete
fi
rm -f "$SNAP/data/priv_validator_state.json" "$SNAP/config/priv_validator_key.json"

# Abort if the 30s watchdog already fired or earthd resumed before copy finished (torn snapshot guard).
WDOG_STATE="$(awk "{print \$3}" "/proc/$WDOG/stat" 2>/dev/null || true)"
if ! kill -0 "$WDOG" 2>/dev/null || [ -z "$WDOG_STATE" ] || [ "$WDOG_STATE" = "Z" ]; then
  echo "FATAL: SIGCONT watchdog already exited during snapshot copy; refusing torn snapshot" >&2
  exit 12
fi
PROC_STATE="$(awk "{print \$3}" "/proc/$PID/stat" 2>/dev/null || true)"
if [ "$PROC_STATE" != "T" ]; then
  echo "FATAL: earthd PID $PID is in state '\''$PROC_STATE'\'' (expected '\''T'\'' stopped); refusing torn snapshot" >&2
  exit 13
fi

kill -CONT "$PID"
PID=""
kill "$WDOG" 2>/dev/null || true
wait "$WDOG" 2>/dev/null || true
WDOG=""

ITEMS="config data"
[ -d "$SNAP/wasm" ] && ITEMS="$ITEMS wasm"
[ -d "$SNAP/cosmovisor" ] && ITEMS="$ITEMS cosmovisor"
tar -C "$SNAP" -cf - $ITEMS | gzip -1 | base64
'

"$PYTHON" "$HERE/bin/lease-shell.py" --dseq "$FULLNODE_DSEQ" --service node --timeout "$TIMEOUT" -- bash -euo pipefail -c "$REMOTE_CMD" \
  | base64 -d \
  | gzip -dc \
  | zstd -T0 -3 -q -o "$OUT"

# Verify archive integrity and required contents before uploading.
zstd -t -q "$OUT"
LIST="$WORK/list.txt"
zstd -dc "$OUT" | tar -tf - > "$LIST"
grep -q "^config/genesis\.json$" "$LIST" || { echo "FATAL: backup missing config/genesis.json" >&2; exit 1; }
grep -q "^config/app\.toml$" "$LIST" || { echo "FATAL: backup missing config/app.toml" >&2; exit 1; }
grep -q "^config/config\.toml$" "$LIST" || { echo "FATAL: backup missing config/config.toml" >&2; exit 1; }
grep -q "^data/application\.db/" "$LIST" || { echo "FATAL: backup missing data/application.db" >&2; exit 1; }
grep -q "^data/blockstore\.db/" "$LIST" || { echo "FATAL: backup missing data/blockstore.db" >&2; exit 1; }
grep -q "^data/state\.db/" "$LIST" || { echo "FATAL: backup missing data/state.db" >&2; exit 1; }
if grep -q "priv_validator_" "$LIST"; then
  echo "FATAL: backup unexpectedly contains priv_validator_* file" >&2
  exit 1
fi
if grep -Eq "(^|/)LOCK$" "$LIST"; then
  echo "FATAL: backup unexpectedly contains LevelDB LOCK file" >&2
  exit 1
fi
if grep -Eq "^wasm/(wasm/)?cache/" "$LIST"; then
  echo "FATAL: backup unexpectedly contains host-specific wasm cache" >&2
  exit 1
fi
if grep -Eq "^data/snapshots/" "$LIST"; then
  echo "FATAL: backup unexpectedly contains data/snapshots/" >&2
  exit 1
fi

SIZE="$(ls -lh "$OUT" | awk '{print $5}')"
echo "[backup] verified $NAME ($SIZE, $(wc -l < "$LIST" | tr -d ' ') entries)"

if [ -n "$OUT_DIR" ]; then
  mkdir -p "$OUT_DIR"
  cp "$OUT" "$OUT_DIR/$NAME"
  OLD_LOCAL="$(find "$OUT_DIR" -maxdepth 1 -type f -name 'earth-4-*.tar.zst' -exec basename {} \; | select_prune_targets)"
  if [ -n "$OLD_LOCAL" ]; then
    echo "$OLD_LOCAL" | while IFS= read -r old; do
      [ -n "$old" ] || continue
      echo "[backup] pruning old local snapshot $old"
      rm -f "$OUT_DIR/$old"
    done
  fi
fi

if [ "$LOCAL_ONLY" = 1 ]; then
  echo "[backup] --local-only set; skipping upload"
  exit 0
fi

echo "[backup] uploading to $REMOTE/$NAME ..."
rclone copyto --stats 30s --stats-one-line "$OUT" "$REMOTE/$NAME"

# Prune old snapshots, keeping the newest $KEEP files matching earth-4-*.tar.zst.
OLD_FILES="$(rclone lsf "$REMOTE" --files-only --include "earth-4-*.tar.zst" | select_prune_targets)"
if [ -n "$OLD_FILES" ]; then
  echo "$OLD_FILES" | while IFS= read -r old; do
    [ -n "$old" ] || continue
    echo "[backup] pruning old snapshot $old"
    rclone deletefile "$REMOTE/$old"
  done
fi

echo "[backup] done: $REMOTE/$NAME ($SIZE)"
