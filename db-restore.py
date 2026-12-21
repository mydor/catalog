#!/usr/bin/env python3
"""Restore a numbered PostgreSQL backup using ``psql``."""

from __future__ import annotations

import argparse
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

LOGGER = logging.getLogger(__name__)
IDENTIFIER_RE = re.compile(r'(?:"(?:[^"]|"")*"|[^\s;]+)')
DROP_DATABASE_RE = re.compile(
    rf"(?m)^(?P<prefix>DROP DATABASE(?:\s+IF EXISTS)?\s+)"
    rf"(?P<name>{IDENTIFIER_RE.pattern})"
    r"(?P<suffix>(?:\s+WITH\s*\(\s*FORCE\s*\))?\s*;)"
)
CREATE_DATABASE_RE = re.compile(
    rf"(?m)^(?P<prefix>CREATE DATABASE\s+)"
    rf"(?P<name>{IDENTIFIER_RE.pattern})"
    r"(?P<suffix>[^;\r\n]*;)"
)
CONNECT_DATABASE_RE = re.compile(
    rf"(?m)^(?P<prefix>\\connect\s+)(?P<name>{IDENTIFIER_RE.pattern})"
    r"(?P<suffix>\s*(?:#.*)?)$"
)


def build_parser() -> argparse.ArgumentParser:
    """Create the command-line parser for restore options."""
    parser = argparse.ArgumentParser(
        description="Restore numbered PostgreSQL backup files from ./database."
    )
    parser.add_argument(
        "-d",
        default="./backup",
        dest="backup_dir",
        help="directory containing backup files (default: ./backup)",
    )
    parser.add_argument(
        "-n",
        "--database-name",
        dest="database_name",
        help="target database name (defaults to DB_NAME)",
    )
    parser.add_argument(
        "-f",
        dest="force",
        action="store_true",
        help="force-drop the target database, terminating existing connections",
    )

    return parser


def _connection_args(env: Mapping[str, str]) -> list[str]:
    """Build psql connection arguments from the project database environment."""
    args = ["-U", env.get("DB_USER", ""), "-h", env.get("DB_HOST", "")]

    if env.get("DB_PORT"):
        args.extend(["-p", env["DB_PORT"]])

    return args


def _quoted_identifier(identifier: str) -> str:
    """Return a database name formatted as a safe PostgreSQL identifier."""
    if re.fullmatch(r"[a-z_][a-z0-9_$]*", identifier):
        return identifier

    return '"' + identifier.replace('"', '""') + '"'


def _replace_database_name(
    contents: str,
    database_name: str,
    *,
    force: bool,
) -> str:
    """Rewrite DROP, CREATE, and psql connect statements in a globals dump."""
    quoted_name = _quoted_identifier(database_name)
    drop_count = 0

    def replace_drop(match: re.Match[str]) -> str:
        """Replace one DROP DATABASE statement and optionally force it."""
        nonlocal drop_count
        drop_count += 1
        suffix = match.group("suffix")

        if force:
            suffix = re.sub(
                r"\s+WITH\s*\(\s*FORCE\s*\)(?=\s*;)",
                "",
                suffix,
                flags=re.IGNORECASE,
            )
            suffix = re.sub(r"\s*;$", " WITH (FORCE);", suffix)

        return f"{match.group('prefix')}{quoted_name}{suffix}"

    #
    rewritten = DROP_DATABASE_RE.sub(replace_drop, contents)
    create_matches = len(CREATE_DATABASE_RE.findall(rewritten))
    connect_matches = len(CONNECT_DATABASE_RE.findall(rewritten))

    if drop_count != 1 or create_matches != 1 or connect_matches != 1:
        raise ValueError(
            "Database globals SQL must contain exactly one DROP DATABASE, "
            "CREATE DATABASE, and \\connect statement"
        )

    rewritten = CREATE_DATABASE_RE.sub(
        lambda match: (f"{match.group('prefix')}{quoted_name}{match.group('suffix')}"),
        rewritten,
    )

    rewritten = CONNECT_DATABASE_RE.sub(
        lambda match: (f"{match.group('prefix')}{quoted_name}{match.group('suffix')}"),
        rewritten,
    )

    return rewritten


def _path_order(path: Path, backup_dir: Path) -> tuple[tuple[int, int, str], ...]:
    """Return the numeric ordering key for a backup path."""
    parts = path.relative_to(backup_dir).parts
    # ('01_pre-data', '06_ai.sql')
    # ('01_pre-data', '15_storage.sql')
    # ('02_data', '15_storage.sql')

    order: list[tuple[int, int, str]] = []

    for part in parts:
        match = re.match(r"(\d+)_", part)

        if match is None:
            order.append((1, 0, part))

        else:
            order.append((0, int(match.group(1)), part))

    # ((0, 1, '01_pre-data'), (0, 6, '06_ai.sql'))
    # ((0, 1, '01_pre-data'), (0, 15, '15_storage.sql'))
    # ((0, 2, '02_data'), (0, 15, '15_storage.sql'))

    return tuple(order)


def _backup_files(backup_dir: Path) -> list[Path]:
    """Find SQL backup files ordered by numbered directory and file prefixes."""
    if not backup_dir.is_dir():
        raise FileNotFoundError(f"Backup directory not found: {backup_dir}")

    files = sorted(
        (path for path in backup_dir.rglob("*.sql") if path.is_file()),
        key=lambda path: _path_order(path, backup_dir),
    )

    if not files:
        raise FileNotFoundError(f"No SQL backup files found in {backup_dir}")

    return files


def restore_backup(
    backup_dir: str | Path = "./backup",
    *,
    database_name: str | None = None,
    force: bool = False,
    env: Mapping[str, str] | None = None,
) -> None:
    """Replay all numbered SQL files in a backup directory.

    Args:
        backup_dir: Directory containing numbered backup files.
        database_name: Optional target database name; defaults to ``DB_NAME``.
        force: Add ``WITH (FORCE)`` to the database drop statement.
        env: Connection environment; defaults to :data:`os.environ`.

    Raises:
        FileNotFoundError: If the backup directory or globals dump is missing.
        ValueError: If the target name or globals SQL is invalid.
        subprocess.CalledProcessError: If any ``psql`` invocation fails.
        OSError: If a backup file cannot be read or a temporary file cannot be written.
    """
    connection_env = os.environ if env is None else env
    target_database = (
        database_name if database_name is not None else connection_env.get("DB_NAME")
    )

    if not target_database:
        raise ValueError("Provide -d or set DB_NAME in the environment")

    backup_path = Path(backup_dir)
    files = _backup_files(backup_path)

    globals_files = [
        path for path in files if path.name.endswith("_database_globals.sql")
    ]

    if len(globals_files) != 1:
        raise ValueError(
            "Backup directory must contain exactly one *_database_globals.sql file"
        )

    globals_file = globals_files[0]

    process_env = os.environ.copy()
    process_env.update(connection_env)
    if "DB_PASS" in connection_env:
        process_env["PGPASSWORD"] = connection_env["DB_PASS"]

    LOGGER.info("Target database: %s", target_database)

    with tempfile.TemporaryDirectory(prefix="db-restore-") as temp_dir:
        restore_globals_file = globals_file

        if database_name is not None or force:
            contents = globals_file.read_text(encoding="utf-8")

            rewritten = _replace_database_name(
                contents,
                target_database,
                force=force,
            )

            restore_globals_file = Path(temp_dir) / globals_file.name

            with restore_globals_file.open(
                "w",
                encoding="utf-8",
                newline="",
            ) as output_file:
                output_file.write(rewritten)

        for backup_file in files:
            LOGGER.info("Restoring file: %s", backup_file)
            psql_database = (
                "postgres" if backup_file == globals_file else target_database
            )

            restore_file = (
                restore_globals_file if backup_file == globals_file else backup_file
            )

            subprocess.run(
                [
                    "psql",
                    *_connection_args(connection_env),
                    "-d",
                    psql_database,
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-q",
                    "-o", "/dev/null",
                    "-f",
                    str(restore_file),
                ],
                check=True,
                env=process_env,
            )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the restore command and return a process status."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        restore_backup(
            args.backup_dir,
            database_name=args.database_name,
            force=args.force,
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        LOGGER.error("Restore failed: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
