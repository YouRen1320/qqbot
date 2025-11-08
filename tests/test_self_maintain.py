"""Transactional and path-safety checks for the opt-in self-maintenance feature."""

import asyncio
import json

from qqbot_app.plugin import self_maintain


def _configure_paths(monkeypatch, tmp_path):
    plugin_dir = tmp_path / "src" / "qqbot_app" / "plugin"
    plugin_dir.mkdir(parents=True)
    backup_dir = tmp_path / "data" / "maintain_backups"
    monkeypatch.setattr(self_maintain, "APP_ROOT", tmp_path)
    monkeypatch.setattr(self_maintain, "PLUGIN_DIR", plugin_dir)
    monkeypatch.setattr(self_maintain, "BACKUP_DIR", backup_dir)
    monkeypatch.setattr(self_maintain, "PENDING_FLAG", tmp_path / "data" / ".maintain_pending")
    monkeypatch.setattr(self_maintain, "APPLY_LOG_FLAG", tmp_path / "data" / ".maintain_apply_log")
    return plugin_dir, backup_dir


async def test_apply_and_rollback_preserve_exact_file_mapping(monkeypatch, tmp_path):
    plugin_dir, backup_dir = _configure_paths(monkeypatch, tmp_path)
    existing = plugin_dir / "existing.py"
    existing.write_text("VALUE = 'old'\n", encoding="utf-8")

    async def fake_log(**_kwargs):
        return None

    monkeypatch.setattr(self_maintain.db, "maintain_log", fake_log)
    plan = {
        "summary": "transaction test",
        "risk": "low",
        "files": [
            {
                "path": "src/qqbot_app/plugin/new_file.py",
                "new_content": "VALUE = 'new'\n",
            },
            {
                "path": "src/qqbot_app/plugin/existing.py",
                "new_content": "VALUE = 'changed'\n",
            },
        ],
    }

    ok, _ = self_maintain.apply_fix(plan, hint="test")
    await asyncio.sleep(0)
    assert ok is True
    assert (plugin_dir / "new_file.py").is_file()
    assert existing.read_text(encoding="utf-8") == "VALUE = 'changed'\n"

    manifest_path = next(backup_dir.glob("batch-*.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"] == [
        "src/qqbot_app/plugin/new_file.py",
        "src/qqbot_app/plugin/existing.py",
    ]
    assert manifest["backups"][0] is None
    assert isinstance(manifest["backups"][1], str)

    rolled_back, _ = self_maintain.rollback_latest()
    await asyncio.sleep(0)
    assert rolled_back is True
    assert not (plugin_dir / "new_file.py").exists()
    assert existing.read_text(encoding="utf-8") == "VALUE = 'old'\n"
    assert not self_maintain.PENDING_FLAG.exists()
    assert not self_maintain.APPLY_LOG_FLAG.exists()


def test_plan_rejects_non_object_and_symlink_escape(monkeypatch, tmp_path):
    plugin_dir, _ = _configure_paths(monkeypatch, tmp_path)
    assert self_maintain.validate_plan({"files": ["not-an-object"]})[0] is False

    outside = tmp_path / "outside"
    outside.mkdir()
    (plugin_dir / "escape.py").symlink_to(outside / "payload.py")
    plan = {
        "files": [
            {
                "path": "src/qqbot_app/plugin/escape.py",
                "new_content": "VALUE = 1\n",
            }
        ]
    }
    ok, reason = self_maintain.validate_plan(plan)
    assert ok is False
    assert "越出 plugin 目录" in reason


def test_allowlist_matches_documented_single_level_paths():
    assert self_maintain._is_allowed_path("src/qqbot_app/plugin/example.py")[0] is True
    assert self_maintain._is_allowed_path("src/qqbot_app/plugin/data/example.json")[0] is True
    assert self_maintain._is_allowed_path("src/qqbot_app/plugin/nested/example.py")[0] is False
    assert self_maintain._is_allowed_path("src/qqbot_app/plugin/data/nested/example.json")[0] is False
    assert self_maintain._is_allowed_path("data/example.json")[0] is False


def test_plan_rejects_duplicate_targets_and_invalid_json():
    duplicate = {
        "files": [
            {"path": "src/qqbot_app/plugin/example.py", "new_content": "VALUE = 1\n"},
            {"path": "src/qqbot_app/plugin/example.py", "new_content": "VALUE = 2\n"},
        ]
    }
    invalid_json = {
        "files": [{"path": "src/qqbot_app/plugin/data/example.json", "new_content": "{not-json}"}]
    }

    assert "重复路径" in self_maintain.validate_plan(duplicate)[1]
    assert "JSON 语法错误" in self_maintain.validate_plan(invalid_json)[1]
