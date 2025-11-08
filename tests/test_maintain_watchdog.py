"""Host watchdog rollback behavior for aligned existing and newly-created files."""

import json
import os
import subprocess
import time
from pathlib import Path


def test_watchdog_restores_existing_and_removes_new_file(tmp_path):
    root = tmp_path / "repo"
    plugin = root / "src" / "qqbot_app" / "plugin"
    backups = root / "data" / "maintain_backups"
    plugin.mkdir(parents=True)
    backups.mkdir(parents=True)

    existing = plugin / "existing.py"
    created = plugin / "created.py"
    existing.write_text("VALUE = 'changed'\n", encoding="utf-8")
    created.write_text("VALUE = 'new'\n", encoding="utf-8")
    (backups / "existing.bak").write_text("VALUE = 'old'\n", encoding="utf-8")

    apply_log = root / "data" / ".maintain_apply_log"
    apply_log.write_text(
        json.dumps(
            {
                "files": [
                    "src/qqbot_app/plugin/existing.py",
                    "src/qqbot_app/plugin/created.py",
                ],
                "backups": ["existing.bak", None],
            }
        ),
        encoding="utf-8",
    )
    old = time.time() - 120
    os.utime(apply_log, (old, old))

    script = Path(__file__).parents[1] / "scripts" / "maintain_watchdog.sh"
    env = os.environ.copy()
    env.update(
        {
            "FEATURE_SELF_MAINTAIN": "true",
            "QQBOT_ROOT": str(root),
            "QQBOT_MAINTAIN_LOG": str(tmp_path / "watchdog.log"),
            "QQBOT_COMPOSE_SERVICE": "bot",
        }
    )
    result = subprocess.run(
        ["bash", str(script)],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert existing.read_text(encoding="utf-8") == "VALUE = 'old'\n"
    assert not created.exists()
    assert not apply_log.exists()
    assert list((root / "data").glob(".maintain_apply_log.auto_reverted.*"))
