#!/usr/bin/env bash
# Self-maintain watchdog —— 每分钟 cron 跑一次。
#
# 职责:
#   - 看 data/.maintain_apply_log: 这是 bot 内部 apply_fix 写的 "我刚应用了修改, 麻烦 host 监控我"
#   - bot 在 PEND_TS 之后成功 reconnect (data/.bot_alive 被 on_bot_connect hook touch) → git add + commit + push, 清 flag
#   - bot 在 90s 内没 reconnect → 自动还原 .bak 文件 + 重启 + 标记 .auto_reverted
#
# 健康哨兵方式 (替换原 docker logs grep):
#   bot 在 on_bot_connect hook 中 touch /app/data/.bot_alive
#   watchdog 看 .bot_alive 的 mtime 是否 > PEND_TS, 是 → bot 起来了
#   原 grep "OneBot V11.*connected" 在 cron 环境下不稳 (--since 时区 + docker logs race),
#   旧的日志匹配方式可能把成功 apply 误判为失败并触发不必要的回滚。
#
# This script is experimental and does nothing unless FEATURE_SELF_MAINTAIN=true.
# Automatic Git commits and pushes require separate explicit opt-in flags.
set -uo pipefail

FEATURE_SELF_MAINTAIN="${FEATURE_SELF_MAINTAIN:-false}"
[ "$FEATURE_SELF_MAINTAIN" = "true" ] || [ "$FEATURE_SELF_MAINTAIN" = "1" ] || exit 0

ROOT="${QQBOT_ROOT:-/opt/qqbot}"
case "$ROOT" in
    /*) ;;
    *) echo "QQBOT_ROOT must be an absolute path" >&2; exit 2 ;;
esac
if [ "${ROOT%/}" = "" ]; then
    echo "Refusing unsafe QQBOT_ROOT=$ROOT" >&2
    exit 2
fi
APPLY_LOG="$ROOT/data/.maintain_apply_log"
BACKUP_DIR="$ROOT/data/maintain_backups"
ALIVE_FILE="$ROOT/data/.bot_alive"
LOG="${QQBOT_MAINTAIN_LOG:-/var/log/qqbot-maintain-watchdog.log}"
AUTO_COMMIT="${QQBOT_MAINTAIN_AUTO_COMMIT:-0}"
AUTO_PUSH="${QQBOT_MAINTAIN_AUTO_PUSH:-0}"
COMPOSE_SERVICE="${QQBOT_COMPOSE_SERVICE:-bot}"

[ -f "$APPLY_LOG" ] || exit 0

mtime() {
    stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null
}

NOW=$(date +%s)
PEND_TS=$(mtime "$APPLY_LOG") || exit 1
AGE=$((NOW - PEND_TS))

# < 60s 给重启时间
[ $AGE -lt 60 ] && exit 0

cd "$ROOT" 2>/dev/null || { echo "$(date) FAIL: $ROOT 不存在" >> "$LOG"; exit 1; }

# 检查 bot 在 PEND_TS 之后是否 reconnect 成功:
# .bot_alive 文件 mtime > PEND_TS 即说明 on_bot_connect 跑过, bot 起来了
RECONNECTED=0
if [ -f "$ALIVE_FILE" ]; then
    ALIVE_TS=$(mtime "$ALIVE_FILE") || ALIVE_TS=0
    [ $ALIVE_TS -gt $PEND_TS ] && RECONNECTED=1
fi

if [ $RECONNECTED -eq 1 ]; then
    # Reconnected: optionally commit only the allowlisted files recorded by apply_fix.
    HINT=$(APPLY_PATH="$APPLY_LOG" python3 -c 'import json, os; d=json.load(open(os.environ["APPLY_PATH"])); print(d.get("hint", "")[:80].replace(chr(10), " "))' 2>/dev/null || echo "ai-maintain")
    SUMMARY=$(APPLY_PATH="$APPLY_LOG" python3 -c 'import json, os; d=json.load(open(os.environ["APPLY_PATH"])); print((d.get("summary", "") or "")[:120].replace(chr(10), " "))' 2>/dev/null || echo "")

    if [ "$AUTO_COMMIT" = "1" ]; then
        FILES=$(APPLY_PATH="$APPLY_LOG" python3 -c 'import json, os; d=json.load(open(os.environ["APPLY_PATH"])); print("\n".join(d.get("files", [])))' 2>/dev/null || true)
        while IFS= read -r file; do
            case "$file" in
                /*|../*|*/../*|*/..)
                    echo "$(date) refused path traversal in staged path: $file" >> "$LOG"
                    ;;
                src/qqbot_app/plugin/*.py)
                    relative_name=${file#src/qqbot_app/plugin/}
                    case "$relative_name" in
                        */*) echo "$(date) refused nested Python path: $file" >> "$LOG" ;;
                        *) git add -- "$file" 2>>"$LOG" ;;
                    esac
                    ;;
                src/qqbot_app/plugin/data/*.json)
                    relative_name=${file#src/qqbot_app/plugin/data/}
                    case "$relative_name" in
                        */*) echo "$(date) refused nested JSON path: $file" >> "$LOG" ;;
                        *) git add -- "$file" 2>>"$LOG" ;;
                    esac
                    ;;
                "") ;;
                *) echo "$(date) refused to stage unexpected path: $file" >> "$LOG" ;;
            esac
        done <<< "$FILES"
        if ! git diff --cached --quiet 2>/dev/null; then
            if git commit -m "[ai-maintain] $SUMMARY -- $HINT" --quiet 2>>"$LOG"; then
                echo "$(date) committed: $SUMMARY" >> "$LOG"
                if [ "$AUTO_PUSH" = "1" ]; then
                    git push --quiet 2>>"$LOG" && echo "  pushed" >> "$LOG" || echo "  push failed" >> "$LOG"
                fi
            fi
        fi
    else
        echo "$(date) reconnected; auto-commit disabled" >> "$LOG"
    fi
    mv "$APPLY_LOG" "${APPLY_LOG}.done.$(date +%Y%m%d_%H%M%S)"
    exit 0
fi

# 60-90s 之间, 还在 grace period
[ $AGE -lt 90 ] && exit 0

# 90s+ 没回 → 自动 revert
echo "$(date) AUTO-REVERT triggered (age=${AGE}s, bot 未 reconnect)" >> $LOG

if ! APPLY_PATH="$APPLY_LOG" ROOT_PATH="$ROOT" BACKUP_PATH="$BACKUP_DIR" python3 <<'PY' >>"$LOG" 2>&1
import json
import os
import shutil
import sys
from pathlib import Path, PurePosixPath

apply_path = Path(os.environ["APPLY_PATH"])
root = Path(os.environ["ROOT_PATH"]).resolve()
backup_root = Path(os.environ["BACKUP_PATH"]).resolve()
plugin_root = (root / "src" / "qqbot_app" / "plugin").resolve()

try:
    info = json.loads(apply_path.read_text(encoding="utf-8"))
except Exception as exc:
    print(f"  pending read failed: {exc}")
    sys.exit(1)

files = info.get("files", [])
backups = info.get("backups", [])
if not isinstance(files, list) or not isinstance(backups, list) or len(files) != len(backups):
    print("  invalid rollback metadata: files/backups must be aligned lists")
    sys.exit(1)

restored = []
for relative, backup_name in zip(files, backups):
    candidate = PurePosixPath(str(relative).replace("\\", "/"))
    direct_python = (
        len(candidate.parts) == 4
        and candidate.parts[:3] == ("src", "qqbot_app", "plugin")
        and candidate.suffix == ".py"
    )
    direct_json = (
        len(candidate.parts) == 5
        and candidate.parts[:4] == ("src", "qqbot_app", "plugin", "data")
        and candidate.suffix == ".json"
    )
    allowed = not candidate.is_absolute() and ".." not in candidate.parts and (
        direct_python or direct_json
    )
    if not allowed:
        print(f"  refused unsafe target: {relative}")
        sys.exit(1)

    target = (root / candidate.as_posix()).resolve()
    try:
        target.relative_to(plugin_root)
    except ValueError:
        print(f"  refused target outside plugin root: {relative}")
        sys.exit(1)

    if backup_name is None:
        target.unlink(missing_ok=True)
        print(f"  removed newly created file {relative}")
    else:
        backup = (backup_root / str(backup_name)).resolve()
        try:
            backup.relative_to(backup_root)
        except ValueError:
            print(f"  refused backup outside backup root: {backup_name}")
            sys.exit(1)
        if not backup.is_file():
            print(f"  BAK MISSING: {backup}")
            sys.exit(1)
        shutil.copy2(backup, target)
        print(f"  restored {relative} <- {backup_name}")
    restored.append(relative)

print(f"  total restored: {len(restored)} / {len(files)}")
PY
then
    echo "$(date) AUTO-REVERT failed; pending flag retained for manual recovery" >> "$LOG"
    exit 1
fi

mv "$APPLY_LOG" "${APPLY_LOG}.auto_reverted.$(date +%Y%m%d_%H%M%S)"

# 顺便清掉 bot 的 .maintain_pending(它已经 reverted, 不该再 PM "上线"了)
PEND_BOT="$ROOT/data/.maintain_pending"
[ -f "$PEND_BOT" ] && mv "$PEND_BOT" "${PEND_BOT}.auto_reverted.$(date +%Y%m%d_%H%M%S)"

# 重启配置的 Compose 服务（默认与 compose.yaml 的 bot 一致）
docker compose restart "$COMPOSE_SERVICE" >>$LOG 2>&1
echo "$(date) restart after auto-revert done" >> $LOG
