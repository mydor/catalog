import importlib.util
import io
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


MODULE_PATH = Path(__file__).parents[1] / "db-backup.py"
SPEC = importlib.util.spec_from_file_location("db_backup", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
db_backup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(db_backup)

CONNECTION_ENV = {
    "DB_USER": "backup_user",
    "DB_HOST": "db.example.test",
    "DB_NAME": "catalog",
}


def test_parser_matches_shell_script_options():
    args = db_backup.build_parser().parse_args(
        ["-v", "-c", "-d", "/tmp/catalog-backup"]
    )

    assert args.verbose is True
    assert args.clean_backup is True
    assert args.output_dir == "/tmp/catalog-backup"


def test_discover_schemas_filters_public_and_sorts(monkeypatch):
    run = Mock(
        return_value=SimpleNamespace(
            stdout="zeta\npublic\nalpha\n"
        )
    )
    monkeypatch.setattr(db_backup.subprocess, "run", run)

    assert db_backup.discover_schemas(CONNECTION_ENV) == ["alpha", "zeta"]

    command = run.call_args.args[0]
    assert command[:7] == [
        "psql",
        "-U",
        "backup_user",
        "-h",
        "db.example.test",
        "-d",
        "catalog",
    ]
    assert command[-2:] == ["-Atc", db_backup.SCHEMA_QUERY]
    assert run.call_args.kwargs == {
        "check": True,
        "capture_output": True,
        "text": True,
    }


def test_filter_dump_lines_preserves_non_data_sections():
    lines = ["COPY staging.books (id) FROM stdin;\n", "42\n", "\\.\n"]

    assert list(
        db_backup.filter_dump_lines(
            lines,
            section="pre-data",
            clean_backup=True,
        )
    ) == lines


def test_filter_dump_lines_keeps_only_allowlisted_table_data_and_resets_sequences():
    lines = [
        "COPY staging.stg_books (stg_books_id, title) FROM stdin;\n",
        "1\tDune\n",
        "\\.\n",
        "COPY catalog.age_rating (age_rating_id, label) FROM stdin;\n",
        "1\tPG\n",
        "\\.\n",
        "SELECT pg_catalog.setval('staging.stg_books_stg_books_id_seq', 8, true);\n",
        "SELECT pg_catalog.setval('catalog.age_rating_age_rating_id_seq', 8, true);\n",
    ]

    result = list(
        db_backup.filter_dump_lines(
            lines,
            section="data",
            clean_backup=True,
        )
    )

    assert result == [
        "COPY staging.stg_books (stg_books_id, title) FROM stdin;\n",
        "\\.\n",
        "COPY catalog.age_rating (age_rating_id, label) FROM stdin;\n",
        "1\tPG\n",
        "\\.\n",
        "SELECT pg_catalog.setval('staging.stg_books_stg_books_id_seq', 1, false);\n",
        "SELECT pg_catalog.setval('catalog.age_rating_age_rating_id_seq', 8, true);\n",
    ]


def test_filter_dump_lines_preserves_sequences_that_are_not_advanced():
    lines = [
        "COPY staging.stg_books (stg_books_id, title) FROM stdin;\n",
        "\\.\n",
        "SELECT pg_catalog.setval('staging.stg_books_stg_books_id_seq', 1, false);\n",
    ]

    assert list(
        db_backup.filter_dump_lines(
            lines,
            section="data",
            clean_backup=True,
        )
    ) == lines


def test_remove_existing_sql_files_recursively_preserves_other_files(tmp_path):
    root_sql = tmp_path / "old.sql"
    nested_dir = tmp_path / "archive" / "old-run"
    nested_sql = nested_dir / "stale-schema.sql"
    other_file = nested_dir / "notes.txt"
    nested_dir.mkdir(parents=True)
    root_sql.write_text("old root dump", encoding="utf-8")
    nested_sql.write_text("old schema dump", encoding="utf-8")
    other_file.write_text("keep this", encoding="utf-8")

    db_backup._remove_existing_sql_files(tmp_path)

    assert not root_sql.exists()
    assert not nested_sql.exists()
    assert other_file.read_text(encoding="utf-8") == "keep this"


def test_create_backup_builds_expected_files_and_dump_commands(monkeypatch, tmp_path):
    commands: list[list[str]] = []
    stale_sql = tmp_path / "stale" / "old-schema.sql"
    stale_sql.parent.mkdir()
    stale_sql.write_text("previous dump", encoding="utf-8")
    keep_file = tmp_path / "stale" / "notes.txt"
    keep_file.write_text("keep this", encoding="utf-8")

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[0] == "psql":
            return SimpleNamespace(stdout="zeta\npublic\nalpha\n")

        output_file = Path(command[command.index("-f") + 1])
        output_file.write_text("-- file dump\n", encoding="utf-8")
        return SimpleNamespace(returncode=0)

    class FakePopen:
        def __init__(self, command, **kwargs):
            commands.append(command)
            self.stdout = io.StringIO(
                "COPY staging.stg_books (id, title) FROM stdin;\n"
                "1\tDune\n"
                "\\.\n"
                "SELECT pg_catalog.setval('staging.stg_books_id_seq', 4, true);\n"
            )

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self.stdout.close()

        def wait(self):
            return 0

    monkeypatch.setattr(db_backup.subprocess, "run", fake_run)
    monkeypatch.setattr(db_backup.subprocess, "Popen", FakePopen)

    db_backup.create_backup(
        tmp_path,
        clean_backup=True,
        env=CONNECTION_ENV,
    )

    assert (tmp_path / "00_roles.sql").read_text(encoding="utf-8") == "-- file dump\n"
    assert (tmp_path / "01_database_globals.sql").is_file()
    assert (tmp_path / "02_pre-data" / "05_alpha.sql").is_file()
    assert (tmp_path / "03_data" / "05_alpha.sql").read_text(
        encoding="utf-8"
    ) == (
        "COPY staging.stg_books (id, title) FROM stdin;\n"
        "\\.\n"
        "SELECT pg_catalog.setval('staging.stg_books_id_seq', 1, false);\n"
    )
    assert (tmp_path / "04_post-data" / "06_zeta.sql").is_file()
    assert not stale_sql.exists()
    assert keep_file.read_text(encoding="utf-8") == "keep this"

    roles_command = next(command for command in commands if command[0] == "pg_dumpall")
    assert "--roles-only" in roles_command
    assert "--no-role-passwords" in roles_command

    globals_command = next(
        command
        for command in commands
        if command[0] == "pg_dump" and "-C" in command
    )
    assert globals_command[globals_command.index("-N") + 1] == "alpha"
    assert globals_command.count("-N") == 2
    schema_commands = [
        command
        for command in commands
        if command[0] == "pg_dump" and "-n" in command
    ]
    assert len(schema_commands) == 6
    assert {command[command.index("-n") + 1] for command in schema_commands} == {
        "alpha",
        "zeta",
    }


def test_schema_dump_failure_raises_with_stderr(monkeypatch, tmp_path):
    class FakePopen:
        def __init__(self, command, **kwargs):
            self.stdout = io.StringIO("partial dump\n")
            self.stderr_file = kwargs["stderr"]
            self.stderr_file.write("pg_dump failed")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self.stdout.close()

        def wait(self):
            return 2

    monkeypatch.setattr(db_backup.subprocess, "Popen", FakePopen)

    with pytest.raises(subprocess.CalledProcessError) as error:
        db_backup._run_schema_dump(
            ["pg_dump", "-n", "catalog"],
            tmp_path / "failed.sql",
            section="data",
            clean_backup=False,
        )
    assert error.value.stderr == "pg_dump failed"


def test_main_reports_command_failures(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        db_backup,
        "create_backup",
        Mock(side_effect=subprocess.CalledProcessError(1, ["pg_dump"])),
    )

    result = db_backup.main(["-d", str(tmp_path)])

    assert result == 1
    assert "Error:" in capsys.readouterr().err
