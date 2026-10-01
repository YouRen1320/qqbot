"""Exercise the host backup script against temporary SQLite state, including WAL."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backup.sh"
BASH = shutil.which("bash")


@pytest.fixture
def backup_environment(tmp_path):
    root = tmp_path / "bot"
    (root / "data").mkdir(parents=True)
    backup_root = tmp_path / "backups"
    environment = {"PATH": os.environ.get("PATH", os.defpath)}
    environment.update(
        QQBOT_ROOT=str(root),
        QQBOT_BACKUP_ROOT=str(backup_root),
        QQBOT_BACKUP_LOG=str(tmp_path / "backup.log"),
        QQBOT_BACKUP_RETENTION_DAYS="14",
        QQBOT_BACKUP_SECRETS="0",
    )
    return root, backup_root, environment


@pytest.fixture
def sqlite_cli():
    if not shutil.which("sqlite3"):
        pytest.skip("Integration check requires the host sqlite3 CLI")


def create_state(path: Path, value: str, *, wal: bool = False) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("CREATE TABLE state (value TEXT NOT NULL)")
    connection.execute("INSERT INTO state VALUES (?)", (value,))
    connection.commit()
    return connection


def run_backup(environment):
    assert BASH is not None
    return subprocess.run(
        [BASH, str(SCRIPT)], env=environment, capture_output=True, text=True, timeout=15,
    )


def backup_directory(backup_root: Path) -> Path:
    directories = list(backup_root.iterdir())
    assert len(directories) == 1
    return directories[0]


def read_state(path: Path) -> str:
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
        return connection.execute("SELECT value FROM state").fetchone()[0]
    finally:
        connection.close()


def commands_without_sqlite(tmp_path: Path) -> str:
    command_directory = tmp_path / "host-commands"
    command_directory.mkdir()
    for name in ("date", "mkdir", "chmod", "cp", "find", "rm", "du", "awk"):
        location = shutil.which(name)
        assert location is not None
        (command_directory / name).symlink_to(location)
    return str(command_directory)


def test_checkpoint_snapshot_includes_committed_wal_and_is_private(backup_environment, sqlite_cli):
    root, backup_root, environment = backup_environment
    create_state(root / "data" / "qqbot.db", "primary").close()
    checkpoint = root / "data" / "knowledge-checkpoints.db"
    connection = create_state(checkpoint, "committed checkpoint", wal=True)
    try:
        assert Path(f"{checkpoint}-wal").stat().st_size > 0
        result = run_backup(environment)
        assert result.returncode == 0, result.stderr
        destination = backup_directory(backup_root)
        assert read_state(destination / "knowledge-checkpoints.db") == "committed checkpoint"
        assert read_state(destination / "qqbot.db") == "primary"
        assert {item.name for item in destination.iterdir()} == {"qqbot.db", "knowledge-checkpoints.db"}
        for directory in (backup_root, destination):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        for snapshot in destination.iterdir():
            assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    finally:
        connection.close()


def test_custom_checkpoint_path_handles_spaces_and_quotes(backup_environment, tmp_path, sqlite_cli):
    root, _, environment = backup_environment
    checkpoint = tmp_path / "custom checkpoint's" / 'task "state".db'
    backup_root = tmp_path / 'private "backups"'
    environment["QQBOT_CHECKPOINT_DB_PATH"] = str(checkpoint)
    environment["QQBOT_BACKUP_ROOT"] = str(backup_root)
    create_state(checkpoint, "custom").close()
    result = run_backup(environment)
    assert result.returncode == 0, result.stderr
    destination = backup_directory(backup_root)
    assert read_state(destination / "knowledge-checkpoints.db") == "custom"
    assert not (root / "data" / "knowledge-checkpoints.db").exists()


def test_absent_checkpoint_does_not_create_source_or_snapshot(backup_environment, sqlite_cli):
    root, backup_root, environment = backup_environment
    create_state(root / "data" / "qqbot.db", "primary").close()
    result = run_backup(environment)
    assert result.returncode == 0, result.stderr
    assert {item.name for item in backup_directory(backup_root).iterdir()} == {"qqbot.db"}
    assert not (root / "data" / "knowledge-checkpoints.db").exists()


def test_primary_raw_fallback_remains_when_sqlite_is_unavailable(backup_environment, tmp_path):
    root, backup_root, environment = backup_environment
    primary = root / "data" / "qqbot.db"
    create_state(primary, "primary").close()
    environment["PATH"] = commands_without_sqlite(tmp_path)
    result = run_backup(environment)
    assert result.returncode == 0, result.stderr
    destination = backup_directory(backup_root)
    assert {item.name for item in destination.iterdir()} == {"qqbot.db.raw"}
    assert (destination / "qqbot.db.raw").read_bytes() == primary.read_bytes()
    assert stat.S_IMODE((destination / "qqbot.db.raw").stat().st_mode) == 0o600


def test_existing_checkpoint_without_sqlite_fails_instead_of_raw_copy(backup_environment, tmp_path):
    root, backup_root, environment = backup_environment
    create_state(root / "data" / "qqbot.db", "primary").close()
    checkpoint = root / "data" / "knowledge-checkpoints.db"
    create_state(checkpoint, "checkpoint").close()
    original = checkpoint.read_bytes()
    environment["PATH"] = commands_without_sqlite(tmp_path)
    result = run_backup(environment)
    assert result.returncode != 0
    assert "requires sqlite3" in result.stderr
    assert {item.name for item in backup_directory(backup_root).iterdir()} == {"qqbot.db.raw"}
    assert checkpoint.read_bytes() == original


def test_checkpoint_failure_keeps_previous_snapshot_and_removes_partial_file(
    backup_environment, sqlite_cli,
):
    root, backup_root, environment = backup_environment
    checkpoint = root / "data" / "knowledge-checkpoints.db"
    create_state(checkpoint, "previous good snapshot").close()
    first = run_backup(environment)
    assert first.returncode == 0, first.stderr
    destination = backup_directory(backup_root)
    snapshot = destination / "knowledge-checkpoints.db"
    previous = snapshot.read_bytes()
    checkpoint.write_bytes(b"not a SQLite database")
    result = run_backup(environment)
    assert result.returncode != 0
    assert "Checkpoint backup failed" in result.stderr
    assert snapshot.read_bytes() == previous
    assert read_state(snapshot) == "previous good snapshot"
    assert {item.name for item in destination.iterdir()} == {"knowledge-checkpoints.db"}
    # The failed run must not append a second misleading success record.
    assert Path(environment["QQBOT_BACKUP_LOG"]).read_text().count("backup OK") == 1


def test_relative_checkpoint_override_is_rejected_before_creating_backup(backup_environment):
    _, backup_root, environment = backup_environment
    environment["QQBOT_CHECKPOINT_DB_PATH"] = "relative-checkpoints.db"
    result = run_backup(environment)
    assert result.returncode == 2
    assert "absolute host path" in result.stderr
    assert not backup_root.exists()


@pytest.mark.parametrize("include_secrets", [False, True])
def test_existing_secret_backup_opt_in_is_preserved(backup_environment, include_secrets):
    root, backup_root, environment = backup_environment
    (root / ".env").write_text("SYNTHETIC_SETTING=example\n")
    (root / "data" / "cookies.txt").write_text("synthetic fixture\n")
    environment["QQBOT_BACKUP_SECRETS"] = "1" if include_secrets else "0"
    result = run_backup(environment)
    assert result.returncode == 0, result.stderr
    destination = backup_directory(backup_root)
    expected = {".env", "cookies.txt"} if include_secrets else set()
    assert {item.name for item in destination.iterdir()} == expected
    for private_file in destination.iterdir():
        assert stat.S_IMODE(private_file.stat().st_mode) == 0o600
