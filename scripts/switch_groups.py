#!/usr/bin/env python3
"""Plan or apply a guarded ENABLED_GROUPS switch with automatic rollback."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


class GroupSwitchError(RuntimeError):
    pass


def parse_groups(raw: str) -> tuple[int, ...]:
    try:
        groups = tuple(sorted({int(value.strip()) for value in raw.split(",") if value.strip()}))
    except ValueError as exc:
        raise GroupSwitchError("群号必须是用逗号分隔的正整数") from exc
    if not groups or any(group_id <= 0 for group_id in groups):
        raise GroupSwitchError("至少需要一个正整数群号")
    return groups


def read_env(path: Path) -> tuple[list[str], dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    values: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return lines, values


def render_groups(lines: list[str], groups: tuple[int, ...]) -> str:
    replacement = "ENABLED_GROUPS=" + ",".join(str(group_id) for group_id in groups)
    rendered: list[str] = []
    replaced = False
    for line in lines:
        if line.split("=", 1)[0].strip() == "ENABLED_GROUPS" and not line.lstrip().startswith("#"):
            if replaced:
                continue
            rendered.append(replacement)
            replaced = True
        else:
            rendered.append(line)
    if not replaced:
        rendered.extend(("", replacement))
    return "\n".join(rendered) + "\n"


def atomic_write(path: Path, content: str) -> None:
    temporary = path.with_suffix(path.suffix + ".group-switch.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.chmod(temporary, path.stat().st_mode & 0o777)
    temporary.replace(path)


def run(root: Path, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=root,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def load_fresh_health(root: Path, *, max_age: int = 90) -> dict:
    path = root / "data" / "runtime_health.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise GroupSwitchError(f"运行健康状态不可用: {type(exc).__name__}") from exc
    age = time.time() - float(state.get("updated_at", 0))
    if age > max_age:
        raise GroupSwitchError(f"运行健康状态已过期（{age:.0f} 秒）")
    if state.get("onebot_connected") is not True or state.get("qq_api_ok") is not True:
        raise GroupSwitchError("QQ/OneBot 当前不健康，拒绝切群")
    return state


def validate_membership(state: dict, groups: tuple[int, ...]) -> None:
    joined = {int(group_id) for group_id in state.get("joined_groups", [])}
    missing = set(groups) - joined
    if missing:
        raise GroupSwitchError(f"机器人尚未加入目标群: {sorted(missing)}")


def backup_database(source: Path, destination: Path) -> None:
    connection = sqlite3.connect(source)
    target = sqlite3.connect(destination)
    try:
        connection.backup(target)
    finally:
        target.close()
        connection.close()
    check = sqlite3.connect(f"file:{destination}?mode=ro", uri=True)
    try:
        result = check.execute("PRAGMA quick_check").fetchone()
    finally:
        check.close()
    if not result or result[0] != "ok":
        raise GroupSwitchError("数据库备份完整性检查失败")


def cancel_old_jobs(db_path: Path, groups: tuple[int, ...]) -> list[tuple[int, int, str]]:
    connection = sqlite3.connect(db_path)
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='community_jobs'"
        ).fetchone()
        if table is None:
            return []
        placeholders = ",".join("?" for _ in groups)
        rows = connection.execute(
            f"SELECT id, group_id, job_type FROM community_jobs "
            f"WHERE status IN ('pending','running') AND group_id NOT IN ({placeholders}) "
            "ORDER BY id",
            groups,
        ).fetchall()
        now = time.time()
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            f"UPDATE community_jobs SET status='cancelled', lease_owner='', lease_until=NULL, "
            f"last_error='group_removed_from_enabled_groups', updated_at=? "
            f"WHERE status IN ('pending','running') AND group_id NOT IN ({placeholders})",
            (now, *groups),
        )
        connection.commit()
        return [(int(row[0]), int(row[1]), str(row[2])) for row in rows]
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def restore_database(source: Path, destination: Path, failed_dir: Path) -> None:
    failed_dir.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        current = Path(f"{destination}{suffix}")
        if current.exists():
            current.replace(failed_dir / current.name)
    shutil.copy2(source, destination)


def wait_for_rollout(root: Path, groups: tuple[int, ...], *, timeout: int) -> None:
    deadline = time.time() + timeout
    expected = set(groups)
    while time.time() < deadline:
        inspect = run(
            root,
            "docker",
            "inspect",
            "--format",
            "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
            "qqbot-bot-1",
            timeout=20,
        )
        if inspect.returncode == 0 and inspect.stdout.strip() == "healthy":
            try:
                state = load_fresh_health(root)
            except GroupSwitchError:
                time.sleep(2)
                continue
            if set(int(value) for value in state.get("effective_groups", [])) == expected:
                return
        time.sleep(2)
    raise GroupSwitchError("新群配置未在限定时间内通过深度健康检查")


def apply_switch(root: Path, groups: tuple[int, ...], *, timeout: int) -> int:
    env_path = root / ".env"
    db_path = root / "data" / "qqbot.db"
    if not env_path.is_file() or not db_path.is_file():
        raise GroupSwitchError("缺少 .env 或 data/qqbot.db")
    state = load_fresh_health(root)
    validate_membership(state, groups)
    lines, values = read_env(env_path)
    old_groups = parse_groups(values.get("ENABLED_GROUPS", ""))
    if old_groups == groups:
        print("目标群与当前配置一致，无需切换")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = root / "data" / "feature-backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    env_backup = backup_dir / f"{stamp}-before-group-switch.env"
    db_backup = backup_dir / f"{stamp}-before-group-switch.db"
    shutil.copy2(env_path, env_backup)
    backup_database(db_path, db_backup)

    stopped = run(root, "docker", "compose", "stop", "bot", timeout=60)
    if stopped.returncode != 0:
        raise GroupSwitchError("停止机器人失败: " + (stopped.stderr or stopped.stdout)[-500:])

    try:
        cancelled = cancel_old_jobs(db_path, groups)
        atomic_write(env_path, render_groups(lines, groups))
        validation = run(root, "docker", "compose", "config", "--quiet", timeout=60)
        if validation.returncode != 0:
            raise GroupSwitchError("Compose 配置校验失败")
        rollout = run(
            root,
            "docker",
            "compose",
            "up",
            "-d",
            "--force-recreate",
            "bot",
            timeout=180,
        )
        if rollout.returncode != 0:
            raise GroupSwitchError("机器人启动失败: " + (rollout.stderr or rollout.stdout)[-500:])
        wait_for_rollout(root, groups, timeout=timeout)
    except Exception as exc:
        run(root, "docker", "compose", "stop", "bot", timeout=60)
        shutil.copy2(env_backup, env_path)
        failed_dir = backup_dir / f"{stamp}-failed-group-switch-db"
        restore_database(db_backup, db_path, failed_dir)
        run(
            root,
            "docker",
            "compose",
            "up",
            "-d",
            "--force-recreate",
            "bot",
            timeout=180,
        )
        raise GroupSwitchError(f"切群失败，旧配置和数据库已恢复: {exc}") from exc

    print("群切换成功: " + ",".join(str(group_id) for group_id in groups))
    print(f"取消旧群活动任务: {len(cancelled)}")
    print(f"环境备份: {env_backup}")
    print(f"数据库备份: {db_backup}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "apply"))
    parser.add_argument("groups", help="逗号分隔的目标群号")
    parser.add_argument("--root", type=Path, default=Path("/opt/qqbot"))
    parser.add_argument("--timeout", type=int, default=150)
    args = parser.parse_args()
    root = args.root.resolve()
    groups = parse_groups(args.groups)
    state = load_fresh_health(root)
    validate_membership(state, groups)
    _, values = read_env(root / ".env")
    current = parse_groups(values.get("ENABLED_GROUPS", ""))
    print(f"当前群: {','.join(map(str, current))}")
    print(f"目标群: {','.join(map(str, groups))}")
    print("目标群成员关系: 已验证")
    if args.action == "plan":
        return 0
    return apply_switch(root, groups, timeout=max(30, args.timeout))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (GroupSwitchError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
