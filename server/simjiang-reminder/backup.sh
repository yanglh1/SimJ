#!/usr/bin/env bash
set -eu

BASE="${SIMJ_BASE:-/opt/simjiang-reminder}"
DB="$BASE/data.db"
BACKUP_DIR="${SIMJ_BACKUP_DIR:-$BASE/backups}"
KEEP="${SIMJ_BACKUP_KEEP:-30}"

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

backup_database() {
    local source="$1"
    local target="$2"
    python3 - "$source" "$target" <<'PY'
import sqlite3
import sys

source, target = sys.argv[1:]
src = sqlite3.connect(source)
dst = sqlite3.connect(target)
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
    chmod 600 "$target"
}

if [ -f "$DB" ]; then
    stamp="$(date +%Y%m%d_%H%M%S)"
    backup_database "$DB" "$BACKUP_DIR/data.db.$stamp"
fi

if [ ! -f "$DB" ]; then
    latest="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'data.db.*' -printf '%T@ %p\n' 2>/dev/null | sort -nr | awk 'NR == 1 {sub(/^[^ ]+ /, ""); print}')"
    if [ -n "$latest" ] && [ -f "$latest" ]; then
        backup_database "$latest" "$DB"
    fi
fi

case "$KEEP" in
    ''|*[!0-9]*) KEEP=30 ;;
esac
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'data.db.*' -printf '%T@ %p\n' 2>/dev/null \
    | sort -nr | awk -v keep="$KEEP" 'NR > keep {sub(/^[^ ]+ /, ""); print}' \
    | while IFS= read -r old; do [ -z "$old" ] || rm -f -- "$old"; done