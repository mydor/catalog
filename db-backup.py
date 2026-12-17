#!/usr/bin/env python3
"""Create a PostgreSQL backup, optionally excluding non-reference table data."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import TextIO

SECTIONS = ("pre-data", "data")
POST_DATA_CATEGORIES = (
    "keys-indexes",
    "foreign-keys",
    "remaining-post-data",
)
KEEP_DATA_FOR_TABLE = frozenset(
    {
        "assets.media_asset_type",
        "authority.role",
        "catalog.age_rating",
        "catalog.identifier_type",
        "catalog.media_format",
        "catalog.release_type",
        "catalog.screen_format",
        "catalog.work_relationship_type",
        "catalog.work_type",
        "inventory.item_condition",
        "storage.location_type",
    }
)

SCHEMA_QUERY = (
    "SELECT schema_name FROM information_schema.schemata "
    "WHERE schema_name NOT IN "
    "('information_schema', 'pg_catalog', 'pg_toast') "
    "AND schema_name NOT LIKE 'pg_temp_%';"
)

COPY_START_RE = re.compile(r"^COPY\s+([^\s]+)\s+\(([^,)]+).*[ \t]+FROM[ \t]+.*;$")
COPY_END_RE = re.compile(r"^\\\.$")
SETVAL_RE = re.compile(
    r"^SELECT pg_catalog\.setval\('([^']+)',[ \t]*([0-9]+),[ \t]*([^)]+)\);$"
)
POST_DATA_OBJECT_RE = re.compile(
    # Technically '^--$\n^-- Name: ...$\n^--$
    # which was far easier in PERL.  The logic for this is in _run_post_data_dump
    r"^-- Name: .*; Type: (?P<type>[^;]+); Schema:"
)
POST_DATA_FOOTER_RE = re.compile(r"^-- PostgreSQL database dump complete$")
KEY_CONSTRAINT_RE = re.compile(r"\b(?:PRIMARY\s+KEY|UNIQUE)\b", re.IGNORECASE)


def build_parser() -> argparse.ArgumentParser:
    """Create the command-line parser for backup options."""
    parser = argparse.ArgumentParser(
        description="Back up PostgreSQL roles, database globals, and schemas."
    )
    parser.add_argument(
        "-v",
        action="store_true",
        dest="verbose",
        help="enable verbose logging",
    )
    parser.add_argument(
        "-c",
        action="store_true",
        dest="clean_backup",
        help="exclude non-reference data from the data dumps",
    )
    parser.add_argument(
        "-d",
        default="./backup",
        dest="output_dir",
        help="directory to write backup files (default: ./backup)",
    )
    return parser


def _db_connection_args(env: Mapping[str, str]) -> list[str]:
    """Return the common libpq host and user arguments."""
    return [
        "-U",
        env.get("DB_USER", ""),
        "-h",
        env.get("DB_HOST", ""),
    ]


def discover_schemas(env: Mapping[str, str]) -> list[str]:
    """Query PostgreSQL for sorted, user-defined schemas except ``public``."""
    result = subprocess.run(
        [
            "psql",
            *_db_connection_args(env),
            "-d",
            env.get("DB_NAME", ""),
            "-Atc",
            SCHEMA_QUERY,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return sorted(
        schema for schema in result.stdout.splitlines() if schema and schema != "public"
    )


def filter_dump_lines(
    lines: Iterable[str],
    *,
    section: str,
    clean_backup: bool,
) -> Iterable[str]:
    """Filter data COPY blocks and reset sequences for a clean backup.

    All input is preserved unless this is the ``data`` section of a clean
    backup. In that case, only tables in :data:`KEEP_DATA_FOR_TABLE` retain
    their COPY data, and sequence values for other tables are reset.

    Raises:
        ValueError if it can't get the table name from the dump line
    """
    if not clean_backup or section != "data":
        yield from lines
        return

    in_data_block = False
    current_table: str | None = None
    sequence_tables: dict[str, str] = {}

    for line in lines:
        content = line.rstrip("\r\n")

        if in_data_block:
            if COPY_END_RE.match(content):
                in_data_block = False
                current_table = None
            elif current_table not in KEEP_DATA_FOR_TABLE:
                continue

        copy_match = COPY_START_RE.match(content)
        if copy_match:
            in_data_block = True
            current_table = copy_match.group(1)
            id_field = copy_match.group(2)
            if current_table is None:
                raise ValueError(
                    f"current_table is None, regex failed on line\n\t{content!r}"
                )
            sequence_tables[f"{current_table}_{id_field}_seq"] = current_table

        setval_match = SETVAL_RE.match(content)
        if setval_match:
            sequence_name, sequence_value, is_called = setval_match.groups()
            table = sequence_tables.get(sequence_name)
            if (
                table not in KEEP_DATA_FOR_TABLE
                and int(sequence_value) > 1
                and is_called == "true"
            ):
                content = f"SELECT pg_catalog.setval('{sequence_name}', 1, false);"
                line = content + ("\r\n" if line.endswith("\r\n") else "\n")

        yield line


def _run_file_dump(command: Sequence[str]) -> None:
    """Run a dump command that writes its output using PostgreSQL's ``-f``."""
    subprocess.run(command, check=True)


def _remove_existing_backup(directory: Path, verbose: bool = False) -> None:
    """Delete SQL files throughout the dedicated backup output directory."""

    for item in sorted(directory.iterdir()):
        # Remove all subdirectories
        if item.is_dir() and re.match(r"^\d+_.+$", item.name):
            if verbose:
                print(f"Removing backup directory {item.name}")

            shutil.rmtree(item)

        # And, remove top level .sql files
        elif item.is_file() and re.match(r"^\d+_.+?\.sql", item.name):
            if verbose:
                print(f"Removing backup file {item.name}")

            item.unlink()

    # Remove all .sql files
    for path in directory.rglob("*.sql"):
        if path.is_file():
            path.unlink()


def _run_schema_dump(
    command: Sequence[str],
    output_path: Path,
    *,
    section: str,
    clean_backup: bool,
) -> tuple[int, int]:
    """Stream one schema dump to disk and return its line and byte counts."""
    line_count = 0
    byte_count = 0

    with (
        tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as error_output,
        output_path.open("w", encoding="utf-8", newline="") as backup_output,
    ):
        with subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=error_output,
            text=True,
            encoding="utf-8",
        ) as process:
            if process.stdout is None:
                raise RuntimeError("pg_dump stdout pipe was not created")

            for line in filter_dump_lines(
                process.stdout,
                section=section,
                clean_backup=clean_backup,
            ):
                backup_output.write(line)
                line_count += 1
                byte_count += len(line.encode("utf-8"))

            return_code = process.wait()

        if return_code:
            error_output.seek(0)
            raise subprocess.CalledProcessError(
                return_code,
                command,
                stderr=error_output.read(),
            )

    return line_count, byte_count


def _post_data_category(block: Sequence[str]) -> str:
    """Choose the output category for one pg_dump post-data object.

    An object is marked by the following header and includes all statements
    untile the next object header
    --
    -- Name: .*; Type: .*; Schema: .*; Owner: .*$
    --
    statements
    ...
    """
    header = POST_DATA_OBJECT_RE.match(block[1])
    if header is None:
        return "remaining-post-data"

    object_type = header.group("type")
    if object_type == "FK CONSTRAINT":
        return "foreign-keys"
    if object_type == "INDEX":
        return "keys-indexes"
    if object_type == "CONSTRAINT" and KEY_CONSTRAINT_RE.search("".join(block)):
        return "keys-indexes"
    return "remaining-post-data"


def _run_post_data_dump(
    command: Sequence[str],
    output_paths: Mapping[str, Path],
) -> tuple[int, int]:
    """Split streamed post-data output into standalone files by object type."""

    line_count = 0
    byte_count = 0

    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as error_output:
        with ExitStack() as stack:
            outputs: dict[str, TextIO] = {
                category: stack.enter_context(
                    path.open("w", encoding="utf-8", newline="")
                )
                for category, path in output_paths.items()
            }

            header_lines: list[str] = []
            object_lines: list[str] = []
            pending_lines: list[str] = []
            footer_lines: list[str] = []

            header_written = False
            reading_footer = False

            def write_header() -> None:
                nonlocal header_written
                if not header_written:
                    for output in outputs.values():
                        output.writelines(header_lines)

                    header_lines.clear()
                    header_written = True

            def write_object() -> None:
                if object_lines:
                    write_header()
                    outputs[_post_data_category(object_lines)].writelines(object_lines)
                    object_lines.clear()

            def keep_pending_line() -> None:
                line = pending_lines.pop(0)
                if object_lines:
                    object_lines.append(line)

                else:
                    header_lines.append(line)

            def consume_pending_lines() -> None:
                while pending_lines:
                    first = pending_lines[0].rstrip("\r\n")

                    second = (
                        pending_lines[1].rstrip("\r\n")
                        if len(pending_lines) > 1
                        else None
                    )

                    third = (
                        pending_lines[2].rstrip("\r\n")
                        if len(pending_lines) > 2
                        else None
                    )

                    is_block_header = (
                        first == "--"
                        and second is not None
                        and POST_DATA_OBJECT_RE.match(second) is not None
                        and third == "--"
                    )

                    if is_block_header:
                        write_object()
                        write_header()
                        object_lines.extend(pending_lines[:3])
                        del pending_lines[:3]

                    elif first == "--" and (
                        len(pending_lines) == 1
                        or (
                            second is not None
                            and POST_DATA_OBJECT_RE.match(second) is not None
                            and len(pending_lines) == 2
                        )
                    ):
                        return

                    else:
                        keep_pending_line()

            with subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=error_output,
                text=True,
                encoding="utf-8",
            ) as process:
                if process.stdout is None:
                    raise RuntimeError("pg_dump stdout pipe was not created")

                for line in process.stdout:
                    line_count += 1
                    byte_count += len(line.encode("utf-8"))
                    content = line.rstrip("\r\n")

                    if reading_footer:
                        footer_lines.append(line)

                    elif POST_DATA_FOOTER_RE.match(content):
                        footer_separator = "--\n"

                        if pending_lines and pending_lines[-1].rstrip("\r\n") == "--":
                            footer_separator = pending_lines.pop()

                        while pending_lines:
                            keep_pending_line()

                        write_object()
                        reading_footer = True
                        footer_lines.append(footer_separator)
                        footer_lines.append(line)

                    else:
                        pending_lines.append(line)
                        consume_pending_lines()

                return_code = process.wait()

            while pending_lines:
                keep_pending_line()

            write_object()
            if not header_written:
                for output in outputs.values():
                    output.writelines(header_lines)

            for output in outputs.values():
                output.writelines(footer_lines)

        if return_code:
            error_output.seek(0)
            raise subprocess.CalledProcessError(
                return_code,
                command,
                stderr=error_output.read(),
            )

    return line_count, byte_count


def create_backup(
    output_dir: str | Path = "./backup",
    *,
    clean_backup: bool = False,
    verbose: bool = False,
    env: Mapping[str, str] | None = None,
) -> None:
    """Create role, database-global, and per-schema PostgreSQL dump files.

    Args:
        output_dir: Directory that will contain the backup and section folders.
        clean_backup: Keep only reference table data and reset other sequences.
        verbose: Print schema and progress information.
        env: Connection environment; defaults to :data:`os.environ`.

    Raises:
        subprocess.CalledProcessError: If schema discovery or a dump command
            fails.
        OSError: If PostgreSQL tools or output files cannot be accessed.
    """
    connection_env = os.environ if env is None else env
    destination = Path(output_dir)
    schemas = discover_schemas(connection_env)

    if not destination.exists():
        destination.mkdir(parents=True, exist_ok=True)

        if verbose:
            print(f"mkdir: created directory '{destination}'")

    _remove_existing_backup(destination, verbose=verbose)

    index = 0

    def next_index() -> int:
        nonlocal index
        index += 1
        return index

    database_path = destination / f"{index:02d}_database_globals.sql"
    if verbose:
        print(f"DB '{connection_env.get('DB_NAME', '')}'")

    excluded_schema_args = [
        argument for schema in schemas for argument in ("-N", schema)
    ]
    _run_file_dump(
        [
            "pg_dump",
            *_db_connection_args(connection_env),
            "-d",
            connection_env.get("DB_NAME", ""),
            "-C",
            "-c",
            "-s",
            "-O",
            "-x",
            "--if-exists",
            *excluded_schema_args,
            "--restrict-key=DisableCodeExecution",
            "-f",
            str(database_path),
        ]
    )
    next_index()

    # Now handle the messy post-data machinations, splitting the post-data schema dumps
    # into indexes (primary keys, unique keys, and indexes),
    # and foreign keys,
    # and anything else not PK, UK, Indexes, or FK
    section_dirs: dict[str, Path] = {}
    for section in SECTIONS:
        section_dir = destination / f"{index:02d}_{section}"
        section_dir.mkdir(parents=True, exist_ok=True)
        section_dirs[section] = section_dir
        next_index()

    post_data_dirs: dict[str, Path] = {}
    for category in POST_DATA_CATEGORIES:
        category_dir = destination / f"{index:02d}_{category}"
        category_dir.mkdir(parents=True, exist_ok=True)
        post_data_dirs[category] = category_dir
        next_index()

    for schema in schemas:
        if verbose:
            print(f"SCHEMA {schema:>15} > ", end="", flush=True)

        total_lines = 0
        total_bytes = 0
        for section in SECTIONS:
            output_path = section_dirs[section] / f"{index:02d}_{schema}.sql"
            command = [
                "pg_dump",
                *_db_connection_args(connection_env),
                "-d",
                connection_env.get("DB_NAME", ""),
                "-n",
                schema,
                "--restrict-key=DisableCodeExecution",
                f"--section={section}",
                "-O",
                "-x",
            ]
            lines, byte_count = _run_schema_dump(
                command,
                output_path,
                section=section,
                clean_backup=clean_backup,
            )
            total_lines += lines
            total_bytes += byte_count

        output_paths = {
            category: directory / f"{index:02d}_{schema}.sql"
            for category, directory in post_data_dirs.items()
        }

        post_data_command = [
            "pg_dump",
            *_db_connection_args(connection_env),
            "-d",
            connection_env.get("DB_NAME", ""),
            "-n",
            schema,
            "--restrict-key=DisableCodeExecution",
            "--section=post-data",
            "-O",
            "-x",
        ]

        lines, byte_count = _run_post_data_dump(post_data_command, output_paths)
        total_lines += lines
        total_bytes += byte_count

        if verbose:
            print(f"{total_lines:6d} lines {total_bytes:7d} bytes")
        next_index()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse command-line options, run the backup, and return a status code."""
    args = build_parser().parse_args(argv)
    try:
        create_backup(
            args.output_dir,
            clean_backup=args.clean_backup,
            verbose=args.verbose,
        )
    except KeyboardInterrupt:
        print("\n\n Ctrl+C detected. Aborting script...", file=sys.stderr)
        return 130
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
