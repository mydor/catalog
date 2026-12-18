#!/usr/bin/env python

import argparse
import logging
import os
import pickle
import random
import socket
import time
import warnings
from collections.abc import Callable, Mapping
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
logging.basicConfig(
    level=logging.INFO,
    force=True,
)
warnings.filterwarnings(
    "ignore",
    category=UserWarning,
    module="openpyxl",
)

EXCEL_FILE: str | Path | None = os.getenv("EXCEL_FILE")
PICKLE_DIR = Path("cache")
CHUNK_SIZE = 500
MAX_DB_ATTEMPTS = 4
RETRY_BASE_SECONDS = 0.5

Base = None
AppUser = None
db_session = None


class ImportBatchProtocol(Protocol):
    """Protocol for the reflected ``staging.import_batch`` ORM row."""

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
    """Get the ORM class for a reflected ``schema.table`` name.

    Args:
        schema_table: A table name, optionally qualified by its schema.

    Returns:
        The reflected SQLAlchemy ORM class for the requested table.

    Raises:
        RuntimeError: If database reflection has not completed.
        AttributeError: If the requested table was not reflected.
    """
    db_connect()
    if Base is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    # Automap does not include schema names in generated class names, so
    # translate schema.table to the schema_table name assigned in db_connect.
    if "." in schema_table:
        schema_table = schema_table.replace(".", "_", 1)
    return getattr(Base.classes, schema_table)


def db_connect() -> None:
    """Connect to PostgreSQL and reflect all database schemas.

    The reflected ORM classes are used by the ETL functions to query and write
    existing tables. Repeated calls reuse the initialized session.

    Returns:
        ``None`` after the engine, reflected ORM, and session are initialized.
    """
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
        db_url,
        pool_size=20,
        max_overflow=20,
        echo=False,
        isolation_level="READ COMMITTED",
    )
    inspector = sqlalchemy.inspect(engine)

    # Register the PostgreSQL vector type before reflecting vector columns.
    pg.base.ischema_names["vector"] = Vector
    metadata = sqlalchemy.MetaData()

    # Reflect the actual tables rather than defining a parallel schema in code.
    for schema in inspector.get_schema_names():
        metadata.reflect(
            bind=engine,
            schema=schema,
        )

    Base = sqlalchemy.ext.automap.automap_base(metadata=metadata)

    # Include the schema in generated names so tables with identical names in
    # different schemas remain addressable through Base.classes.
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
    func: None = None,
    *,
    level: int = logging.DEBUG,
) -> Callable[[Callable[P, R]], Callable[P, R]]: ...


def logit[**P, R](
    func: Callable[P, R] | None = None,
    *,
    level: int = logging.DEBUG,
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    """Log a decorated function's arguments and return value.

    Args:
        func: Function to wrap. Omit it when configuring the decorator.
        level: Logging level used for the call details.

    Returns:
        The wrapped function, or a decorator when ``func`` is omitted.
    """

    def decorator(fn: Callable[P, R]) -> Callable[P, R]:
        @wraps(fn)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            result = fn(*args, **kwargs)
            if logger.isEnabledFor(level):
                signature = ", ".join(
                    [repr(arg) for arg in args]
                    + [f"{key}={value!r}" for key, value in kwargs.items()]
                )
                logger.log(
                    level,
                    "Calling %s(%s) => %r",
                    fn.__name__,
                    signature,
                    result,
                )
            return result

        return wrapper

    return decorator(func) if func is not None else decorator


def etl_job(
    sheet_name: str,
    batch_id: int,
):
    """Get the worksheet job for a batch, creating it when it does not exist.

    Args:
        sheet_name: Name of the workbook worksheet being processed.
        batch_id: ID of the import batch that owns the job.

    Returns:
        The existing or newly created ETL job ORM row.

    Raises:
        RuntimeError: If the database session is unavailable.
    """
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    orm = get_orm("staging.etl_job")
    statement = (
        sqlalchemy.select(orm)
        .where(orm.import_batch_id == batch_id)
        .where(orm.job_name == sheet_name)
        .where(orm.phase == "stage")
    )
    job = db_session.scalars(statement).first()
    if job is None:
        job = orm(
            import_batch_id=batch_id,
            job_name=sheet_name,
            phase="stage",
            started_at=None,
            completed_at=None,
            status="pending",
            rows_processed=0,
            rows_loaded=0,
            rows_failed=0,
        )

        db_session.add(job)
        db_session.flush()

        job_id = job.etl_job_id
        job_status = job.status

        db_session.commit()
        logger.info(
            "Created ETL job id %s for %s with status %s",
            job_id,
            sheet_name,
            job_status,
        )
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
    ``batch_id`` is the only way to resume a batch; its source path and SHA-256
    must match. ``sheet_name`` is retained for call compatibility and is not
    part of the batch key.

    Args:
        workbook: Workbook whose source identity and content are recorded.
        sheet_name: Retained for compatibility; it does not identify a batch.
        user_id: User recorded as the owner of a newly created batch.
        batch_id: Existing batch ID to resume, or ``None`` to create a batch.

    Returns:
        The newly created or validated import batch.

    Raises:
        RuntimeError: If the database session is unavailable.
        ValueError: If a requested batch is missing, completed, or belongs to
            a different workbook path or content hash.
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

        previous_status = batch.status
        batch.source_host = source_host
        batch.source_ip = source_ip
        batch.status = "running"

        resumed_batch_id = batch.import_batch_id
        resumed_status = batch.status
        db_session.commit()

        if previous_status != resumed_status:
            logger.info(
                "Import batch %s status changed: %s -> %s",
                resumed_batch_id,
                previous_status,
                resumed_status,
            )

        else:
            logger.info(
                "Resuming import batch %s with status %s",
                resumed_batch_id,
                resumed_status,
            )

        return batch

    batch = orm(
        user_id=user_id,
        source_host=source_host,
        source_ip=source_ip,
        source_filename=source_uri,
        source_sha256=workbook.sha256,
        import_started_at=sqlalchemy.func.now(),
        import_completed_at=None,
        status="running",
    )

    db_session.add(batch)
    db_session.flush()

    created_batch_id = batch.import_batch_id
    created_status = batch.status
    db_session.commit()

    logger.info(
        "Created import batch id %s with status %s",
        created_batch_id,
        created_status,
    )

    return batch


def _find_completed_batch_for_sha(
    workbook: workbook_module.Workbook,
) -> ImportBatchProtocol | None:
    """Return a completed batch for this workbook content, if one exists."""
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    orm = get_orm("staging.import_batch")
    statement = (
        sqlalchemy.select(orm)
        .where(orm.source_sha256 == workbook.sha256)
        .where(orm.status == "completed")
    )
    return db_session.scalars(statement).first()


def build_raw_record(
    row_data: dict[str, object],
    row_index: object,
) -> dict[str, object]:
    """Build the JSONB source record, applying underscore-prefixed overrides.

    A helper column such as ``_authors`` replaces the value for ``authors`` in
    the raw record and is omitted itself. The row index is included as ``idx``.

    Args:
        row_data: Values from a single prepared worksheet row.
        row_index: Stable source identifier from the DataFrame index.

    Returns:
        A copy of the row values with overrides applied and ``idx`` added.
    """
    raw_record = row_data.copy()
    raw_record["idx"] = row_index

    for column in tuple(raw_record):
        if column.startswith("_"):
            raw_record[column[1:]] = raw_record.pop(column)

    return raw_record


def _is_transient_database_error(error: DBAPIError) -> bool:
    """Return whether a database error is eligible for retry.

    Connection failures, deadlocks, and serialization failures can be
    transient. Other database errors are returned to the caller immediately.
    """
    if error.connection_invalidated:
        return True

    original = getattr(error, "orig", None)
    code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)

    return bool(code and (code.startswith("08") or code in {"40001", "40P01"}))


def _execute_chunk_with_retry(
    records,
    orm,
    table,
    batch_id,
    job,
) -> tuple[int, int]:
    """Insert one chunk with retry-safe conflict checks and job accounting.

    Inserts and job counters share a transaction. Rows already present with
    identical raw content are treated as previously completed work; a row with
    different content is reported as a conflict rather than overwritten.

    Args:
        records: Staging records for this chunk.
        orm: Reflected staging-table ORM class.
        table: SQLAlchemy table metadata for the staging table.
        batch_id: Import batch owning the records.
        job: Worksheet job to update, or ``None`` to omit job accounting.

    Returns:
        A pair containing rows examined and rows newly inserted.

    Raises:
        RuntimeError: If the database session is unavailable.
        ValueError: If a source row conflicts with existing different content.
        DBAPIError: If a non-transient error occurs or retries are exhausted.
    """
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    row_keys = [record["source_row_number"] for record in records]

    for attempt in range(1, MAX_DB_ATTEMPTS + 1):
        try:
            statement = (
                pg.insert(orm)
                .values(records)
                .on_conflict_do_nothing(
                    index_elements=[
                        table.c.import_batch_id,
                        table.c.source_row_number,
                    ]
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
                record["source_row_number"]
                for record in records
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
                "retrying in %.2fs",
                attempt,
                MAX_DB_ATTEMPTS,
                delay,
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
    worksheet_rows_examined: int | None = None,
) -> tuple[int, int]:
    """Store staging rows in bounded, retryable chunks.

    The DataFrame index is the workbook's stable '#' identifier, not its physical
    worksheet row. Identifiers must be present and unique. Returns examined/inserted.

    Args:
        df: Prepared worksheet rows with stable source identifiers as the index.
        orm: Reflected ORM class for the destination staging table.
        batch_id: Import batch ID associated with the rows.
        job: Worksheet job whose counters should be updated, or ``None``.
        chunk_size: Maximum number of records committed in one transaction.
        worksheet_rows_examined: Full worksheet row count for completion
            logging; defaults to the number of rows passed for staging.

    Returns:
        A pair of ``(rows_examined, rows_inserted)`` totals.

    Raises:
        RuntimeError: If the database session is unavailable.
        ValueError: If chunk_size is invalid, identifiers are missing or
            duplicated, or a row identifier cannot be converted to an integer.
        DBAPIError: If a database operation fails after the configured retries.
    """
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")

    # Stable, unique source identifiers make chunk retries and conflict checks
    # deterministic across repeated imports of the same workbook.
    if df.index.hasnans or not df.index.is_unique:
        raise ValueError("Every source '#' identifier must be present and unique")

    df = df.astype(object).where(pd.notnull(df), None)
    columns = [column.key for column in sqlalchemy.inspect(orm).column_attrs]
    table = sqlalchemy.inspect(orm).local_table
    logger.info(
        "Staging %s rows in %s.%s",
        len(df),
        table.schema,
        table.description,
        # Technically table.name works but with pylance warnings.
        # At runtime table is a Table object that hash .name, but Table
        # subclasses FromClause and is defined as a FromClause at inspection, which has no .name attribute,
        # so pylance complains. Use table.description instead.
    )

    # Build records before inserting so invalid source identifiers fail before
    # any chunk has been committed.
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
        # Each chunk has its own transaction so transient failures can retry
        # without replaying rows already committed by earlier chunks.
        chunk = all_records[offset : offset + chunk_size]
        chunk_examined, chunk_inserted = _execute_chunk_with_retry(
            chunk,
            orm,
            table,
            batch_id,
            job,
        )

        examined += chunk_examined
        inserted += chunk_inserted

    logger.info(
        "Staging complete: examined=%s inserted=%s",
        (
            examined
            if worksheet_rows_examined is None
            else worksheet_rows_examined
        ),
        inserted,
    )

    return examined, inserted


def _load_previous_updated_on(
    sheet_name: str,
    source_uri: str,
) -> dict[int, object]:
    """Get the newest successfully imported Updated value for each source row."""
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    staging_table = sqlalchemy.inspect(
        get_orm(f"staging.stg_{sheet_name.lower()}")
    ).local_table
    batch_table = sqlalchemy.inspect(get_orm("staging.import_batch")).local_table
    if "updated_on" not in staging_table.c:
        raise ValueError(
            f"Staging table {staging_table.description} has no updated_on column"
        )

    statement = (
        sqlalchemy.select(
            staging_table.c.source_row_number,
            staging_table.c.updated_on,
        )
        .select_from(
            staging_table.join(
                batch_table,
                staging_table.c.import_batch_id == batch_table.c.import_batch_id,
            )
        )
        .where(batch_table.c.source_filename == source_uri)
        .where(batch_table.c.status == "completed")
        .order_by(
            batch_table.c.import_completed_at.desc(),
            batch_table.c.import_batch_id.desc(),
        )
    )
    previous_updates: dict[int, object] = {}
    for row in db_session.execute(statement):
        source_row_number = int(row._mapping["source_row_number"])
        previous_updates.setdefault(source_row_number, row._mapping["updated_on"])
    return previous_updates


def _filter_new_or_updated_rows(
    df: pd.DataFrame,
    previous_updates: Mapping[int, object],
) -> pd.DataFrame:
    """Keep new source rows and rows whose Excel Updated value has changed."""
    if "updated_on" not in df.columns:
        raise ValueError("Prepared worksheet has no Updated column")
    if not previous_updates:
        return df
    if df.index.hasnans or not df.index.is_unique:
        raise ValueError("Every source '#' identifier must be present and unique")

    changed_indices = []
    for row_index, updated_on in zip(df.index, df["updated_on"], strict=True):
        try:
            source_row_number = int(row_index)
        except (TypeError, ValueError) as error:
            raise ValueError(f"Invalid source '#' identifier {row_index!r}") from error

        if source_row_number not in previous_updates:
            changed_indices.append(row_index)
            continue

        previous_updated_on = previous_updates[source_row_number]
        if updated_on != previous_updated_on:
            changed_indices.append(row_index)

    return df.loc[changed_indices]


def load_sheet(
    workbook: workbook_module.Workbook,
    sheet_name: str,
    *,
    batch_id: int | None = None,
) -> None:
    """Prepare, stage, and track one workbook worksheet.

    Args:
        workbook: Workbook containing the sheet and its source metadata.
        sheet_name: Name of the worksheet to prepare and insert.
        batch_id: Batch to resume or continue; ``None`` creates a new batch.

    Rows with a new source ``#`` or a changed ``Updated`` value are staged;
    rows removed from the workbook are left untouched. If called without a
    batch ID for a completed workbook hash, the worksheet is skipped.

    Raises:
        KeyError: If the sheet has no preparation specification.
        ValueError: If the batch cannot be resumed or row identifiers are
            invalid.
        RuntimeError: If the database session or batch is unavailable.

    If preparation or staging fails, the worksheet job is marked failed when
    possible and the original exception is re-raised.
    """
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    if batch_id is None:
        completed_batch = _find_completed_batch_for_sha(workbook)
        if completed_batch is not None:
            logger.info(
                "Workbook SHA-256 already imported in completed batch %s; skipping",
                completed_batch.import_batch_id,
            )
            return

    df = prepare_sheet(workbook, sheet_name, pickle_dir=PICKLE_DIR)
    worksheet_rows_examined = len(df)
    source_uri = workbook.path.resolve(strict=True).as_uri()
    previous_updates = _load_previous_updated_on(sheet_name, source_uri)
    df = _filter_new_or_updated_rows(df, previous_updates)

    # Create or resume the workbook batch, then get this sheet's job record.
    batch = staging_batch(
        workbook=workbook,
        sheet_name=sheet_name,
        user_id=1,
        batch_id=batch_id,
    )
    job = etl_job(sheet_name, batch.import_batch_id)
    batch_id_value = batch.import_batch_id
    job_id = job.etl_job_id

    if job.status == "completed":
        logger.info(
            "Skipping completed worksheet job %s",
            sheet_name,
        )
        return

    # Mark the job running before loading; final status is recorded after the
    # staging operation completes or its exception is handled below.
    previous_job_status = job.status
    previous_rows_failed = int(job.rows_failed or 0)
    job.status = "running"
    running_status = job.status
    job.started_at = sqlalchemy.func.now()
    job.completed_at = None
    db_session.commit()
    committed_job_status = running_status

    if previous_job_status != running_status:
        logger.info(
            "ETL job %s (batch %s, sheet %s) status changed: %s -> %s",
            job_id,
            batch_id_value,
            sheet_name,
            previous_job_status,
            running_status,
        )

    try:
        store_staging(
            df=df,
            orm=get_orm(f"staging.stg_{sheet_name.lower()}"),
            batch_id=batch_id_value,
            job=job,
            worksheet_rows_examined=worksheet_rows_examined,
        )

        previous_job_status = committed_job_status
        job.status = "completed"
        completed_status = job.status
        job.completed_at = sqlalchemy.func.now()
        db_session.commit()
        committed_job_status = completed_status

        if previous_job_status != completed_status:
            logger.info(
                "ETL job %s (batch %s, sheet %s) status changed: %s -> %s",
                job_id,
                batch_id_value,
                sheet_name,
                previous_job_status,
                completed_status,
            )

    except Exception:
        previous_job_status = committed_job_status
        db_session.rollback()

        job.status = "failed"
        failed_status = job.status
        job.completed_at = sqlalchemy.func.now()
        job.rows_failed = previous_rows_failed + 1
        db_session.commit()

        if previous_job_status != failed_status:
            logger.error(
                "ETL job %s (batch %s, sheet %s) status changed: %s -> %s",
                job_id,
                batch_id_value,
                sheet_name,
                previous_job_status,
                failed_status,
            )
        raise


def get_primary_fqdn() -> str:
    """Get the host FQDN used to identify the import source.

    Returns:
        Fully qualified domain name for this host.
    """
    return socket.getfqdn(get_primary_ip())


def get_primary_ip() -> str:
    """Get the local outbound interface address without requiring reachability.

    Returns:
        The selected local IP address, or loopback if no route is available.
    """
    sock = socket.socket(
        socket.AF_INET,
        socket.SOCK_DGRAM,
    )

    try:
        sock.connect(("10.254.254.254", 1))
        ip = sock.getsockname()[0]

    except OSError:
        ip = "127.0.0.1"

    finally:
        sock.close()

    return ip


def run_import(
    workbook: workbook_module.Workbook,
    resume_batch_id: int | None = None,
) -> None:
    """Run changed worksheet rows in a new or explicitly resumed batch.

    Args:
        workbook: Source workbook to import.
        resume_batch_id: Existing batch ID to resume, or ``None`` to create one.

    An already completed workbook SHA-256 is a no-op unless a batch is
    explicitly resumed. If a worksheet fails, the batch is marked failed and
    the original exception is re-raised.
    """
    db_connect()
    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    if resume_batch_id is None:
        completed_batch = _find_completed_batch_for_sha(workbook)
        if completed_batch is not None:
            logger.info(
                "Workbook SHA-256 already imported in completed batch %s; skipping",
                completed_batch.import_batch_id,
            )
            return

    # TODO: Consider passing user_id as an argument or reading from the environment.
    user_id = 1

    batch = staging_batch(
        workbook=workbook,
        sheet_name=None,
        user_id=user_id,
        batch_id=resume_batch_id,
    )
    batch_id_value = batch.import_batch_id
    previous_batch_status = "running"

    try:
        for sheet_name in ("Books", "Games", "Movies", "Music"):
            load_sheet(
                workbook,
                sheet_name,
                batch_id=batch_id_value,
            )

        batch.status = "completed"
        completed_status = batch.status
        batch.import_completed_at = sqlalchemy.func.now()
        db_session.commit()

        if previous_batch_status != completed_status:
            logger.info(
                "Import batch %s status changed: %s -> %s",
                batch_id_value,
                previous_batch_status,
                completed_status,
            )

    except Exception:
        db_session.rollback()
        batch.status = "failed"
        failed_status = batch.status
        batch.import_completed_at = sqlalchemy.func.now()
        db_session.commit()
        if previous_batch_status != failed_status:
            logger.error(
                "Import batch %s status changed: %s -> %s",
                batch_id_value,
                previous_batch_status,
                failed_status,
            )
        raise


def build_parser() -> argparse.ArgumentParser:
    """Create the command-line parser for etl options."""
    parser = argparse.ArgumentParser(
        description="Import the catalog workbook into staging."
    )
    parser.add_argument(
        "--resume-batch-id",
        type=int,
        help="Resume this batch only if workbook path and SHA-256 still match.",
    )
    parser.add_argument(
        "excel_file",
        metavar="excel-file",
        nargs="?",
        help="The excel file to parse",
    )

    return parser


def main():
    """Parse import options, read the workbook, and run the ETL."""

    global EXCEL_FILE

    args = build_parser().parse_args()

    excel_file = args.excel_file if args.excel_file is not None else EXCEL_FILE
    if excel_file is None:
        raise RuntimeError("EXCEL_FILE environment variable not set")

    EXCEL_FILE = Path(excel_file)
    if not EXCEL_FILE.is_file():
        raise FileNotFoundError(f"Excel file not found: {EXCEL_FILE}")

    # Set pandas display options, useful when I debug
    pd.set_option("display.max_rows", None)
    pd.set_option("display.max_columns", None)
    pd.set_option("display.max_colwidth", None)

    workbook = workbook_module.Workbook.read(EXCEL_FILE)
    PICKLE_DIR.mkdir(parents=True, exist_ok=True)

    with open(PICKLE_DIR / "workbook.pkl", "wb") as output:
        pickle.dump(workbook, output)

    run_import(
        workbook,
        resume_batch_id=args.resume_batch_id,
    )


if __name__ == "__main__":
    main()
