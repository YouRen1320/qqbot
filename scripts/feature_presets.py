#!/usr/bin/env python3
"""Plan and apply guarded feature presets with automatic environment rollback."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

PRESETS: dict[str, dict[str, str]] = {
    "admin-management": {
        "FEATURE_GROUP_TOOLS": "true",
        "GROUP_TOOL_ACTIONS": "mute,kick,recall,title",
        "ALLOW_MEMBER_GROUP_TOOLS": "false",
        "FEATURE_TITLE_REQUESTS": "true",
    },
    "moderation-observe": {
        "FEATURE_TEXT_MODERATION": "true",
        "MODERATION_MODE": "observe",
    },
    "moderation-enforce": {
        "FEATURE_TEXT_MODERATION": "true",
        "MODERATION_MODE": "enforce",
    },
    "image-moderation-observe": {
        "FEATURE_IMAGE_MODERATION": "true",
        "IMAGE_MODERATION_MODE": "observe",
    },
    "creator": {
        "FEATURE_IMAGE_GENERATION": "true",
        "FEATURE_VISION": "true",
        "IMAGE_GEN_DAILY_PER_GROUP": "5",
    },
    "community-safe-media": {
        "FEATURE_TEXT_MODERATION": "true",
        "MODERATION_MODE": "enforce",
        "FEATURE_IMAGE_MODERATION": "true",
        "IMAGE_MODERATION_MODE": "observe",
        "FEATURE_IMAGE_GENERATION": "true",
        "FEATURE_VISION": "true",
        "IMAGE_GEN_DAILY_PER_GROUP": "5",
    },
    "community-core": {
        "FEATURE_COMMUNITY": "true",
        "FEATURE_COMMUNITY_PRIVACY": "true",
    },
    "community-release1": {
        "FEATURE_COMMUNITY": "true",
        "FEATURE_COMMUNITY_PRIVACY": "true",
        "FEATURE_HIGHLIGHTS": "true",
        "FEATURE_GROUP_REPORTS": "true",
        "FEATURE_EVENT_CENTER": "true",
        "REPORT_AUTO_PUBLISH": "false",
        "HIGHLIGHT_MEDIA_ARCHIVE": "false",
        "HIGHLIGHT_SYNC_ESSENCE": "false",
    },
    "community-complete": {
        "FEATURE_COMMUNITY": "true",
        "FEATURE_COMMUNITY_PRIVACY": "true",
        "FEATURE_HIGHLIGHTS": "true",
        "FEATURE_GROUP_REPORTS": "true",
        "FEATURE_EVENT_CENTER": "true",
        "FEATURE_POLLS": "true",
        "FEATURE_ACHIEVEMENTS": "true",
        "FEATURE_GROUP_PET": "true",
        "FEATURE_KNOWLEDGE_BASE": "true",
        "FEATURE_TIME_CAPSULES": "true",
        "FEATURE_MINI_GAMES": "true",
        "FEATURE_MEME_WORKSHOP": "false",
        "FEATURE_VOICE_PERSONA": "false",
        "REPORT_AUTO_PUBLISH": "false",
        "HIGHLIGHT_MEDIA_ARCHIVE": "false",
        "TIME_CAPSULE_MEDIA_ARCHIVE": "false",
    },
    "video-summary": {
        "FEATURE_VIDEO": "true",
        "FEATURE_VISION": "true",
        "FILE_RELAY_BASE_URL": "http://bot:8080/file/",
    },
    "safe-chat": {
        "FEATURE_GROUP_TOOLS": "false",
        "GROUP_TOOL_ACTIONS": "",
        "ALLOW_MEMBER_GROUP_TOOLS": "false",
        "FEATURE_TEXT_MODERATION": "false",
        "MODERATION_MODE": "observe",
        "FEATURE_IMAGE_MODERATION": "false",
        "IMAGE_MODERATION_MODE": "observe",
        "FEATURE_IMAGE_GENERATION": "false",
        "IMAGE_GEN_DAILY_PER_GROUP": "0",
    },
}

VISIBLE_KEYS = tuple(sorted({key for values in PRESETS.values() for key in values}))


class ApplyError(RuntimeError):
    pass


def _read_env(path: Path) -> tuple[list[str], dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    values: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return lines, values


def _render_env(lines: list[str], updates: dict[str, str]) -> str:
    rendered: list[str] = []
    remaining = dict(updates)
    for line in lines:
        if "=" not in line or line.lstrip().startswith("#"):
            rendered.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            rendered.append(f"{key}={remaining.pop(key)}")
        else:
            rendered.append(line)
    if remaining:
        rendered.append("")
        rendered.append("# Managed feature preset values")
        rendered.extend(f"{key}={value}" for key, value in sorted(remaining.items()))
    return "\n".join(rendered) + "\n"


def _atomic_write(path: Path, content: str) -> None:
    temporary = path.with_suffix(path.suffix + ".preset.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.chmod(temporary, path.stat().st_mode & 0o777)
    temporary.replace(path)


def _run(root: Path, *args: str, timeout: int = 240) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=root,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _prerequisite_errors(preset: str, values: dict[str, str]) -> list[str]:
    errors: list[str] = []
    if not values.get("ADMIN_QQ", "").isdigit() and preset == "admin-management":
        errors.append("ADMIN_QQ 未配置为数字账号")
    if preset in {"creator", "community-safe-media"}:
        if not (values.get("IMAGE_GEN_API_KEY") or values.get("AI_PRIMARY_API_KEY")):
            errors.append("IMAGE_GEN_API_KEY 和 AI_PRIMARY_API_KEY 至少配置一个")
        if not (values.get("IMAGE_GEN_BASE_URL") or values.get("AI_PRIMARY_BASE_URL")):
            errors.append("IMAGE_GEN_BASE_URL 和 AI_PRIMARY_BASE_URL 至少配置一个")
        if not values.get("IMAGE_GEN_MODEL", "gpt-image-1").strip():
            errors.append("IMAGE_GEN_MODEL 未配置")
    if preset in {"image-moderation-observe", "community-safe-media"}:
        if not values.get("AI_IMAGE_REVIEW_MODEL", "").strip():
            errors.append("AI_IMAGE_REVIEW_MODEL 未配置")
        if not (values.get("AI_IMAGE_REVIEW_API_KEY") or values.get("AI_PRIMARY_API_KEY")):
            errors.append("AI_IMAGE_REVIEW_API_KEY 和 AI_PRIMARY_API_KEY 至少配置一个")
        if not (values.get("AI_IMAGE_REVIEW_BASE_URL") or values.get("AI_PRIMARY_BASE_URL")):
            errors.append("AI_IMAGE_REVIEW_BASE_URL 和 AI_PRIMARY_BASE_URL 至少配置一个")
    return errors


def _print_plan(preset: str, values: dict[str, str]) -> None:
    print(f"预设: {preset}")
    for key, target in PRESETS[preset].items():
        current = values.get(key, "(未设置)")
        marker = "保持" if current == target else "修改"
        print(f"  {marker} {key}: {current} -> {target}")
    errors = _prerequisite_errors(preset, values)
    if errors:
        print("前置条件未满足:")
        for error in errors:
            print(f"  - {error}")


def _container_running(root: Path) -> bool:
    result = _run(root, "docker", "compose", "ps", "-q", "bot", timeout=20)
    if result.returncode != 0 or not result.stdout.strip():
        return False
    container_id = result.stdout.strip().splitlines()[0]
    inspect = _run(
        root,
        "docker",
        "inspect",
        "--format",
        "{{.State.Status}}",
        container_id,
        timeout=20,
    )
    return inspect.returncode == 0 and inspect.stdout.strip() == "running"


def _wait_for_rollout(root: Path, preset: str, started_at: float, timeout_sec: int = 150) -> list[str]:
    deadline = time.time() + timeout_sec
    stable_since = 0.0
    capability_path = root / "data" / "management_capabilities.json"
    while time.time() < deadline:
        if _container_running(root):
            if stable_since == 0.0:
                stable_since = time.time()
            if preset != "admin-management" and time.time() - stable_since >= 8:
                return []
            if preset == "admin-management" and capability_path.exists():
                try:
                    report = json.loads(capability_path.read_text(encoding="utf-8"))
                    if float(report.get("generated_at", 0)) < started_at:
                        time.sleep(1)
                        continue
                    groups = report.get("groups") or []
                    preflight_complete = groups and all(
                        float(item.get("checked_at", 0)) >= started_at
                        and item.get("role") != "unknown"
                        for item in groups
                    )
                    if not preflight_complete:
                        time.sleep(1)
                        continue
                    if any(item.get("management_allowed") for item in groups):
                        return [
                            str(item["group_id"])
                            for item in groups
                            if not item.get("management_allowed")
                        ]
                    raise ApplyError("权限预检没有发现任何可管理群")
                except (OSError, ValueError, json.JSONDecodeError):
                    pass
        else:
            stable_since = 0.0
        time.sleep(2)
    raise ApplyError("新配置未在限定时间内稳定运行")


def _rollback(root: Path, env_path: Path, backup_path: Path) -> None:
    shutil.copy2(backup_path, env_path)
    result = _run(root, "docker", "compose", "up", "-d", "--build", "bot", timeout=600)
    if result.returncode != 0:
        raise ApplyError(
            "自动回退环境文件已恢复，但旧配置重启失败: " + (result.stderr or result.stdout)[-500:]
        )


def apply_preset(root: Path, preset: str) -> int:
    env_path = root / ".env"
    if not env_path.is_file():
        raise ApplyError(f"找不到 {env_path}")
    lines, values = _read_env(env_path)
    errors = _prerequisite_errors(preset, values)
    if errors:
        raise ApplyError("；".join(errors))

    backup_dir = root / "data" / "feature-backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"{stamp}-{preset}.env"
    shutil.copy2(env_path, backup_path)
    _atomic_write(env_path, _render_env(lines, PRESETS[preset]))

    try:
        validation = _run(root, "docker", "compose", "config", timeout=60)
        if validation.returncode != 0:
            raise ApplyError("配置校验失败: " + (validation.stderr or validation.stdout)[-500:])
        started_at = time.time()
        rollout = _run(root, "docker", "compose", "up", "-d", "--build", "bot", timeout=600)
        if rollout.returncode != 0:
            raise ApplyError("启动失败: " + (rollout.stderr or rollout.stdout)[-500:])
        unavailable_groups = _wait_for_rollout(root, preset, started_at)
    except Exception as exc:
        _rollback(root, env_path, backup_path)
        raise ApplyError(f"应用失败，已自动回退: {exc}") from exc

    print(f"已应用 {preset}；备份: {backup_path}")
    if unavailable_groups:
        print("以下群权限预检未通过，管理动作会保持锁定: " + ", ".join(unavailable_groups))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "plan", "apply"))
    parser.add_argument("preset", nargs="?", choices=tuple(PRESETS))
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    root = args.root.resolve()
    env_path = root / ".env"
    if not env_path.is_file():
        raise ApplyError(f"找不到 {env_path}")
    _, values = _read_env(env_path)

    if args.action == "status":
        for key in VISIBLE_KEYS:
            print(f"{key}={values.get(key, '(未设置)')}")
        return 0
    if not args.preset:
        parser.error("plan/apply 需要指定预设名")
    if args.action == "plan":
        _print_plan(args.preset, values)
        return 0
    return apply_preset(root, args.preset)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ApplyError, subprocess.TimeoutExpired) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
