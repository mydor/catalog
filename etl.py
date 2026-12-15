#!/usr/bin/env python

import argparse
import logging
import os
import pickle
import random
import socket
import time
import warnings
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Protocol, overload

import pandas as pd
import sqlalchemy
import sqlalchemy.dialects.postgresql as pg
import sqlalchemy.ext.automap
import sqlalchemy.orm
from pgvector.sqlalchemy import Vector
from sqlalchemy.exc import DBAPIError

import workbook as workbook_module
from sheet import prepare_sheet

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, force=True)
warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

EXCEL_FILE = os.getenv("EXCEL_FILE", default="/mnt/drobo/Public/Books.xlsm")
PICKLE_DIR = Path("cache")
CHUNK_SIZE = 500
MAX_DB_ATTEMPTS = 4
RETRY_BASE_SECONDS = 0.5

Base = None
AppUser = None
db_session = None


class ImportBatchProtocol(Protocol):
    import_batch_id: int
    user_id: int
    source_host: str
    source_ip: str
    source_filename: str
    source_sha256: str
    import_started_at: object
    import_completed_at: object | None
    status: str


def get_orm(schema_table):
    """Resolve a reflected SQLAlchemy ORM class from a schema.table name."""
    db_connect()
    if Base is None:
        raise RuntimeError("Database not connected, call db_connect() first")
    if "." in schema_table:
        schema_table = schema_table.replace(".", "_", 1)
    return getattr(Base.classes, schema_table)


def db_connect() -> None:
    """Connect to PostgreSQL and reflect the current database schema."""
    global Base, AppUser, db_session
    if db_session is not None:
        return

    print("Connecting to database...")
    db_url = sqlalchemy.URL.create(
        "postgresql+psycopg",
        username=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASS", ""),
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "5432")),
        database=os.getenv("DB_NAME", "catalog"),
    )
    engine = sqlalchemy.create_engine(
        db_url, pool_size=20, max_overflow=20, echo=False,
        isolation_level="READ COMMITTED",
    )
    inspector = sqlalchemy.inspect(engine)
    pg.base.ischema_names["vector"] = Vector
    metadata = sqlalchemy.MetaData()
    for schema in inspector.get_schema_names():
        metadata.reflect(bind=engine, schema=schema)

    Base = sqlalchemy.ext.automap.automap_base(metadata=metadata)
    Base.prepare(
        classname_for_table=lambda base, tablename, table: (
            f"{table.schema}_{tablename}" if table.schema else tablename
        )
    )
    db_session = sqlalchemy.orm.sessionmaker(bind=engine)()
    AppUser = get_orm("users.app_user")


@overload
def logit[**P, R](func: Callable[P, R]) -> Callable[P, R]: ...


@overload
def logit[**P, R](
    func: None = None, *, level: int = logging.DEBUG
) -> Callable[[Callable[P, R]], Callable[P, R]]: ...


def logit[**P, R](
    func: Callable[P, R] | None = None, *, level: int = logging.DEBUG
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    """Log a decorated function's arguments and result at the selected level."""
    def decorator(fn: Callable[P, R]) -> Callable[P, R]:
        @wraps(fn)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            result = fn(*args, **kwargs)
            if logger.isEnabledFor(level):
                signature = ", ".join(
                    [repr(arg) for arg in args]
                    + [f"{key}={value!r}" for key, value in kwargs.items()]
                )
                logger.log(level, "Calling %s(%s) => %r", fn.__name__, signature, result)
            return result
        return wrapper
    return decorator(func) if func is not None else decorator


def etl_job(sheet_name: str, batch_id: int):
    """Return the worksheet job for a batch, creating it if absent."""
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")
    orm = get_orm("staging.etl_job")
    statement = (
        sqlalchemy.select(orm)
        .where(orm.import_batch_id == batch_id)
        .where(orm.job_name == sheet_name)
    )
    job = db_session.scalars(statement).first()
    if job is None:
        job = orm(
            import_batch_id=batch_id, job_name=sheet_name, started_at=None,
            completed_at=None, status="pending", rows_processed=0,
            rows_loaded=0, rows_failed=0,
        )
        db_session.add(job)
        db_session.commit()
        logger.info("Created ETL job id %s for %s", job.etl_job_id, sheet_name)
    return job


def staging_batch(
    workbook: workbook_module.Workbook,
    sheet_name: str | None,
    user_id: int,
    *,
    batch_id: int | None = None,
) -> ImportBatchProtocol:
    """Create a new workbook batch or explicitly resume and validate an existing one.

    A batch represents the workbook, not an individual worksheet. Supplying
    batch_id is the only way to resume a batch; its source path and SHA-256 must match.
    sheet_name is retained for call compatibility and is not part of the batch key.
    """
    del sheet_name
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")
    orm = get_orm("staging.import_batch")
    source_uri = workbook.path.resolve(strict=True).as_uri()
    source_host = get_primary_fqdn()
    source_ip = get_primary_ip()

    if batch_id is not None:
        batch = db_session.scalars(
            sqlalchemy.select(orm).where(orm.import_batch_id == batch_id)
        ).first()
        if batch is None:
            raise ValueError(f"Import batch {batch_id} does not exist")
        if batch.source_sha256 != workbook.sha256:
            raise ValueError(
                f"Workbook SHA-256 does not match import batch {batch_id}; "
                "refusing to resume with different content"
            )
        if batch.source_filename != source_uri:
            raise ValueError(
                f"Workbook path does not match import batch {batch_id}; "
                "refusing to resume a different source"
            )
        if batch.status in {"completed", "completed_with_errors"}:
            raise ValueError(f"Import batch {batch_id} is already {batch.status}")
        batch.source_host = source_host
        batch.source_ip = source_ip
        batch.status = "running"
        db_session.commit()
        return batch

    batch = orm(
        user_id=user_id, source_host=source_host, source_ip=source_ip,
        source_filename=source_uri, source_sha256=workbook.sha256,
        import_started_at=sqlalchemy.func.now(), import_completed_at=None,
        status="running",
    )
    db_session.add(batch)
    db_session.commit()
    logger.info("Created import batch id %s", batch.import_batch_id)
    return batch


def build_raw_record(
    row_data: dict[str, object], row_index: object
) -> dict[str, object]:
    """Build the JSONB source record, applying underscore-prefixed raw overrides."""
    raw_record = row_data.copy()
    raw_record["idx"] = row_index
    for column in tuple(raw_record):
        if column.startswith("_"):
            raw_record[column[1:]] = raw_record.pop(column)
    return raw_record


def _is_transient_database_error(error: DBAPIError) -> bool:
    """Retry only connection failures, deadlocks, and serialization failures."""
    if error.connection_invalidated:
        return True
    original = getattr(error, "orig", None)
    code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return bool(code and (code.startswith("08") or code in {"40001", "40P01"}))


def _execute_chunk_with_retry(records, orm, table, batch_id, job) -> tuple[int, int]:
    """Insert a chunk idempotently and update counters in the same transaction."""
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")
    row_keys = [record["source_row_number"] for record in records]

    for attempt in range(1, MAX_DB_ATTEMPTS + 1):
        try:
            statement = (
                pg.insert(orm).values(records)
                .on_conflict_do_nothing(
                    index_elements=[table.c.import_batch_id, table.c.source_row_number]
                )
                .returning(*table.primary_key.columns)
            )
            inserted = len(db_session.execute(statement).all())
            existing_result = db_session.execute(
                sqlalchemy.select(table).where(
                    table.c.import_batch_id == batch_id,
                    table.c.source_row_number.in_(row_keys),
                )
            )
            existing = {
                row._mapping["source_row_number"]: row._mapping["raw_record"]
                for row in existing_result
            }
            conflicts = [
                record["source_row_number"] for record in records
                if record["source_row_number"] in existing
                and existing[record["source_row_number"]] != record["raw_record"]
            ]
            if conflicts:
                raise ValueError(
                    "Staging conflict: existing rows have different content for "
                    f"batch {batch_id}, source # values {conflicts[:10]}"
                )

            if job is not None:
                job.rows_processed = int(job.rows_processed or 0) + len(records)
                job.rows_loaded = int(job.rows_loaded or 0) + inserted
            db_session.commit()
            return len(records), inserted
        except ValueError:
            db_session.rollback()
            raise
        except DBAPIError as error:
            db_session.rollback()
            if not _is_transient_database_error(error) or attempt == MAX_DB_ATTEMPTS:
                raise
            delay = RETRY_BASE_SECONDS * (2 ** (attempt - 1))
            delay += random.uniform(0, delay * 0.2)
            logger.warning(
                "Transient database error during staging chunk (attempt %s/%s); "
                "retrying in %.2fs", attempt, MAX_DB_ATTEMPTS, delay,
            )
            time.sleep(delay)
    raise RuntimeError("Unreachable retry loop")


def store_staging(
    df: pd.DataFrame,
    orm: sqlalchemy.orm.decl_api.DeclarativeMeta,
    batch_id: int,
    *,
    job=None,
    chunk_size: int = CHUNK_SIZE,
) -> tuple[int, int]:
    """Store staging rows in bounded, retryable chunks.

    The DataFrame index is the workbook's stable '#' identifier, not its physical
    worksheet row. Identifiers must be present and unique. Returns examined/inserted.
    """
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    if df.index.hasnans or not df.index.is_unique:
        raise ValueError("Every source '#' identifier must be present and unique")

    df = df.astype(object).where(pd.notnull(df), None)
    columns = [column.key for column in sqlalchemy.inspect(orm).column_attrs]
    table = sqlalchemy.inspect(orm).local_table
    logger.info("Staging %s rows in %s.%s", len(df), table.schema, table.name)

    all_records = []
    for row in df.itertuples(index=True, name=None):
        row_index = row[0]
        try:
            source_number = int(row_index)
        except (TypeError, ValueError) as error:
            raise ValueError(f"Invalid source '#' identifier {row_index!r}") from error
        row_data = dict(zip(df.columns, row[1:], strict=True))
        record = {column: row_data[column] for column in columns if column in row_data}
        record.update(
            import_batch_id=batch_id,
            source_row_number=source_number,
            raw_record=build_raw_record(row_data, row_index),
        )
        all_records.append(record)

    examined = inserted = 0
    for offset in range(0, len(all_records), chunk_size):
        chunk = all_records[offset:offset + chunk_size]
        chunk_examined, chunk_inserted = _execute_chunk_with_retry(
            chunk, orm, table, batch_id, job
        )
        examined += chunk_examined
        inserted += chunk_inserted
    logger.info("Staging complete: examined=%s inserted=%s", examined, inserted)
    return examined, inserted


def load_sheet(
    workbook: workbook_module.Workbook,
    sheet_name: str,
    *,
    batch_id: int | None = None,
) -> None:
    """Prepare, stage, and track one worksheet."""
    df = prepare_sheet(workbook, sheet_name, pickle_dir=PICKLE_DIR)
    batch = staging_batch(
        workbook=workbook, sheet_name=sheet_name, user_id=1, batch_id=batch_id
    )
    job = etl_job(sheet_name, batch.import_batch_id)
    if job.status == "completed":
        logger.info("Skipping completed worksheet job %s", sheet_name)
        return

    job.status = "running"
    job.started_at = sqlalchemy.func.now()
    job.completed_at = None
    db_session.commit()
    try:
        store_staging(
            df=df, orm=get_orm(f"staging.stg_{sheet_name.lower()}"),
            batch_id=batch.import_batch_id, job=job,
        )
        job.status = "completed"
        job.completed_at = sqlalchemy.func.now()
        db_session.commit()
    except Exception:
        db_session.rollback()
        job.status = "failed"
        job.completed_at = sqlalchemy.func.now()
        job.rows_failed = int(job.rows_failed or 0) + 1
        db_session.commit()
        raise


@lru_cache(maxsize=5)
def get_primary_fqdn() -> str:
    """Get the FQDN of the host running the import."""
    return socket.getfqdn(get_primary_ip())


@lru_cache(maxsize=5)
def get_primary_ip() -> str:
    """Get the local outbound interface address without requiring reachability."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.254.254.254", 1))
        ip = sock.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        sock.close()
    return ip


def run_import(workbook: workbook_module.Workbook, resume_batch_id: int | None = None):
    """Run all worksheet jobs in one new or explicitly resumed batch."""
    batch = staging_batch(
        workbook=workbook, sheet_name=None, user_id=1, batch_id=resume_batch_id
    )
    try:
        for sheet_name in ("Books", "Games", "Movies", "Music"):
            load_sheet(workbook, sheet_name, batch_id=batch.import_batch_id)
        batch.status = "completed"
        batch.import_completed_at = sqlalchemy.func.now()
        db_session.commit()
    except Exception:
        db_session.rollback()
        batch.status = "failed"
        batch.import_completed_at = sqlalchemy.func.now()
        db_session.commit()
        raise


def main():
    parser = argparse.ArgumentParser(
        description="Import the catalog workbook into staging."
    )
    parser.add_argument(
        "--resume-batch-id", type=int,
        help="Resume this batch only if workbook path and SHA-256 still match.",
    )
    args = parser.parse_args()
    pd.set_option("display.max_rows", None)
    pd.set_option("display.max_columns", None)
    pd.set_option("display.max_colwidth", None)
    workbook = workbook_module.Workbook.read(EXCEL_FILE)
    PICKLE_DIR.mkdir(parents=True, exist_ok=True)
    with open(PICKLE_DIR / "workbook.pkl", "wb") as output:
        pickle.dump(workbook, output)
    run_import(workbook, resume_batch_id=args.resume_batch_id)


if __name__ == "__main__":
    main()
