import importlib.util
import logging
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

MODULE_PATH = Path(__file__).parents[1] / "db-restore.py"
SPEC = importlib.util.spec_from_file_location("db_restore", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
db_restore = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(db_restore)

CONNECTION_ENV = {
    "DB_USER": "restore_user",
    "DB_HOST": "db.example.test",
    "DB_PASS": "secret",
    "DB_NAME": "catalog",
}


def _make_backup(backup_dir: Path) -> Path:
    """Create a small numbered backup tree for restore tests."""
    globals_file = backup_dir / "00_database_globals.sql"
    globals_file.parent.mkdir(parents=True, exist_ok=True)
    globals_file.write_text(
        "DROP DATABASE IF EXISTS source_db;\n"
        "CREATE DATABASE source_db WITH TEMPLATE = template0;\n"
        "\\connect source_db\n",
        encoding="utf-8",
    )
    (backup_dir / "01_pre-data").mkdir()
    (backup_dir / "01_pre-data" / "10_later.sql").write_text(
        "-- later\n",
        encoding="utf-8",
    )
    (backup_dir / "01_pre-data" / "02_earlier.sql").write_text(
        "-- earlier\n",
        encoding="utf-8",
    )
    (backup_dir / "02_data").mkdir()
    (backup_dir / "02_data" / "01_data.sql").write_text(
        "-- data\n",
        encoding="utf-8",
    )
    return globals_file


def test_parser_accepts_backup_directory_database_name_and_force_options():
    args = db_restore.build_parser().parse_args(
        ["-d", "/tmp/catalog-backup", "-n", "new_catalog", "-f"]
    )

    assert args.backup_dir == "/tmp/catalog-backup"
    assert args.database_name == "new_catalog"
    assert args.force is True


def test_globals_rewrite_matches_current_clean_backup_format():
    globals_file = Path(__file__).parents[1] / "backup" / "00_database_globals.sql"

    rewritten = db_restore._replace_database_name(
        globals_file.read_text(encoding="utf-8"),
        "new_catalog",
        force=True,
    )

    assert "DROP DATABASE IF EXISTS new_catalog WITH (FORCE);" in rewritten
    assert "CREATE DATABASE new_catalog WITH TEMPLATE" in rewritten
    assert "\\connect new_catalog" in rewritten


def test_main_passes_selected_backup_and_database_to_restore(monkeypatch, tmp_path):
    restore = Mock()
    monkeypatch.setattr(db_restore, "restore_backup", restore)

    assert (
        db_restore.main(["-d", str(tmp_path), "--database-name", "new_catalog", "-f"])
        == 0
    )

    restore.assert_called_once_with(
        str(tmp_path),
        database_name="new_catalog",
        force=True,
    )


def test_restore_rewrites_globals_in_temporary_file_and_orders_files(
    monkeypatch,
    tmp_path,
    caplog,
):
    caplog.set_level(logging.INFO)
    globals_file = _make_backup(tmp_path)
    globals_contents_seen_by_psql: list[str] = []

    def fake_run(command, **kwargs):
        if Path(command[-1]).name == globals_file.name:
            globals_contents_seen_by_psql.append(
                Path(command[-1]).read_text(encoding="utf-8")
            )

    run = Mock(side_effect=fake_run)
    monkeypatch.setattr(db_restore.subprocess, "run", run)

    db_restore.restore_backup(
        tmp_path,
        database_name="new_catalog",
        force=True,
        env=CONNECTION_ENV,
    )

    commands = [entry.args[0] for entry in run.call_args_list]
    restored_files = [Path(command[-1]).name for command in commands]
    assert restored_files == [
        "00_database_globals.sql",
        "02_earlier.sql",
        "10_later.sql",
        "01_data.sql",
    ]
    assert [command[command.index("-d") + 1] for command in commands] == [
        "postgres",
        "new_catalog",
        "new_catalog",
        "new_catalog",
    ]
    for command in commands:
        assert command[command.index("-v") + 1] == "ON_ERROR_STOP=1"
    for entry in run.call_args_list:
        assert entry.kwargs["check"] is True
        assert entry.kwargs["env"]["PGPASSWORD"] == "secret"

    globals_contents = globals_contents_seen_by_psql[0]
    assert "DROP DATABASE IF EXISTS new_catalog WITH (FORCE);" in globals_contents
    assert "CREATE DATABASE new_catalog WITH TEMPLATE" in globals_contents
    assert "\\connect new_catalog" in globals_contents
    assert globals_file.read_text(encoding="utf-8") == (
        "DROP DATABASE IF EXISTS source_db;\n"
        "CREATE DATABASE source_db WITH TEMPLATE = template0;\n"
        "\\connect source_db\n"
    )
    assert "Target database: new_catalog" in caplog.text
    assert "Restoring file:" in caplog.text


def test_restore_uses_environment_database_and_original_globals_file(
    monkeypatch,
    tmp_path,
):
    globals_file = _make_backup(tmp_path)
    run = Mock()
    monkeypatch.setattr(db_restore.subprocess, "run", run)

    db_restore.restore_backup(tmp_path, env=CONNECTION_ENV)

    commands = [entry.args[0] for entry in run.call_args_list]
    assert commands[0][commands[0].index("-d") + 1] == "postgres"
    assert commands[0][-1] == str(globals_file)
    assert "source_db" in globals_file.read_text(encoding="utf-8")


def test_restore_stops_after_psql_error(monkeypatch, tmp_path):
    _make_backup(tmp_path)
    run = Mock(side_effect=[None, subprocess.CalledProcessError(1, ["psql"])])
    monkeypatch.setattr(db_restore.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError):
        db_restore.restore_backup(tmp_path, env=CONNECTION_ENV)

    assert run.call_count == 2


def test_restore_requires_database_name_and_globals_file(tmp_path):
    with pytest.raises(ValueError, match="Provide -d or set DB_NAME"):
        db_restore.restore_backup(tmp_path, env={"DB_USER": "user"})

    _make_backup(tmp_path)
    (tmp_path / "00_database_globals.sql").unlink()
    with pytest.raises(ValueError, match="exactly one"):
        db_restore.restore_backup(tmp_path, env=CONNECTION_ENV)
