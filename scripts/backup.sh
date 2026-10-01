#!/usr/bin/env bash
# Optional host-side state backup.
# Configure QQBOT_ROOT and QQBOT_BACKUP_ROOT for your deployment.
# QQBOT_CHECKPOINT_DB_PATH overrides the host-side knowledge checkpoint path.
# Secrets and cookies are excluded unless QQBOT_BACKUP_SECRETS=1.
set -euo pipefail
umask 077

ROOT="${QQBOT_ROOT:-/opt/qqbot}"
BACKUP_ROOT="${QQBOT_BACKUP_ROOT:-/opt/qqbot-backups}"
RETENTION_DAYS="${QQBOT_BACKUP_RETENTION_DAYS:-14}"
BACKUP_SECRETS="${QQBOT_BACKUP_SECRETS:-0}"
DEST="$BACKUP_ROOT/$(date +%Y-%m-%d)"
LOG="${QQBOT_BACKUP_LOG:-/var/log/qqbot-backup.log}"
CHECKPOINT_DB="${QQBOT_CHECKPOINT_DB_PATH:-$ROOT/data/knowledge-checkpoints.db}"

case "$RETENTION_DAYS" in
  ""|*[!0-9]*) echo "QQBOT_BACKUP_RETENTION_DAYS must be a non-negative integer" >&2; exit 2 ;;
esac
case "$ROOT" in
  /*) ;;
  *) echo "QQBOT_ROOT must be an absolute path" >&2; exit 2 ;;
esac
case "$BACKUP_ROOT" in
  /*) ;;
  *) echo "QQBOT_BACKUP_ROOT must be an absolute path" >&2; exit 2 ;;
esac
case "$CHECKPOINT_DB" in
  /*) ;;
  *) echo "QQBOT_CHECKPOINT_DB_PATH must be an absolute host path" >&2; exit 2 ;;
esac
if [ -z "$BACKUP_ROOT" ] || [ "${BACKUP_ROOT%/}" = "" ]; then
  echo "Refusing unsafe QQBOT_BACKUP_ROOT=$BACKUP_ROOT" >&2
  exit 2
fi
if [ "${ROOT%/}" = "${BACKUP_ROOT%/}" ]; then
  echo "QQBOT_BACKUP_ROOT must differ from QQBOT_ROOT" >&2
  exit 2
fi

mkdir -p "$DEST"
chmod 700 "$BACKUP_ROOT" "$DEST"

# SQLite 用 .backup 拿一致快照(防 trans 中复制损坏); 失败兜底用 cp
if [ -f "$ROOT/data/qqbot.db" ]; then
    if command -v sqlite3 >/dev/null 2>&1; then
        sqlite3 "$ROOT/data/qqbot.db" ".backup $DEST/qqbot.db" 2>>"$LOG" \
          || cp "$ROOT/data/qqbot.db" "$DEST/qqbot.db.raw"
    else
        cp "$ROOT/data/qqbot.db" "$DEST/qqbot.db.raw"
    fi
fi

# Checkpoints are private task state. Never label a raw file copy as a snapshot.
# A relative, generated destination name keeps SQLite's dot-command independent
# of spaces or quotes in the configured directory; the source is opened read-only.
if [ -f "$CHECKPOINT_DB" ]; then
    if ! command -v sqlite3 >/dev/null 2>&1; then
        echo "Checkpoint backup requires sqlite3; no consistent snapshot created" >&2
        exit 1
    fi
    CHECKPOINT_SNAPSHOT=$(mktemp "$DEST/.knowledge-checkpoints.XXXXXX")
    trap 'rm -f "$CHECKPOINT_SNAPSHOT"' EXIT
    if (cd "$DEST" && sqlite3 -readonly "$CHECKPOINT_DB" ".timeout 5000" \
        ".backup ${CHECKPOINT_SNAPSHOT##*/}") 2>>"$LOG"; then
        chmod 600 "$CHECKPOINT_SNAPSHOT"
        mv "$CHECKPOINT_SNAPSHOT" "$DEST/knowledge-checkpoints.db"
        trap - EXIT
    else
        echo "Checkpoint backup failed; no consistent snapshot created (see $LOG)" >&2
        exit 1
    fi
fi

if [ "$BACKUP_SECRETS" = "1" ]; then
    [ -f "$ROOT/data/cookies.txt" ] && cp "$ROOT/data/cookies.txt" "$DEST/cookies.txt"
    [ -f "$ROOT/.env" ] && cp "$ROOT/.env" "$DEST/.env"
fi

chmod -R 600 "$DEST" 2>/dev/null || true
chmod 700 "$DEST" 2>/dev/null || true

# Only remove dated child directories inside the configured backup root.
find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '20??-??-??' -mtime "+$RETENTION_DAYS" -exec rm -rf {} \; 2>>"$LOG" || true

# 简短记账
SIZE=$(du -sh "$DEST" 2>/dev/null | awk '{print $1}')
echo "$(date '+%F %T') backup OK $DEST size=$SIZE" >> "$LOG"
