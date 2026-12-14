#!/usr/bin/env python

import logging
import os
import pickle
import socket
import warnings
from collections.abc import Callable
from functools import lru_cache, wraps
from pathlib import Path
from pprint import pprint
from typing import Protocol, overload

import pandas as pd
import sqlalchemy
import sqlalchemy.dialects.postgresql as pg
import sqlalchemy.ext.automap
import sqlalchemy.orm
import sqlalchemy.sql.functions
from pgvector.sqlalchemy import Vector

import workbook as workbook_module
from sheet import prepare_sheet

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, force=True)

warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

EXCEL_FILE = os.getenv("EXCEL_FILE", default="/mnt/drobo/Public/Books.xlsm")
PICKLE_DIR = Path("cache")

Base = None
AppUser = None
db_session = None


class ImportBatchProtocol(Protocol):
    """Protocol for the staging.import_batch ORM"""

    import_batch_id: int
    user_id: int
    source_host: str
    source_ip: str
    source_filename: str
    source_sha256: str
    import_started_at: sqlalchemy.sql.functions.Function
    import_completed_at: sqlalchemy.sql.functions.Function | None


def get_orm(schema_table):
    """Get the ORM for a schema.table name

    Args:
        schema_table: A string in the format 'schema.table'

    Returns:
        The SQLAlchemy ORM class for the specified schema.table."""

    db_connect()

    if Base is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    # We allow schema.table names to be passed in,
    #   but automap doesn't handle them, so we replace the first '.' with '_'
    #   to get schema_table to match the automap class name
    if "." in schema_table:
        schema_table = schema_table.replace(".", "_", 1)

    return getattr(Base.classes, schema_table)


def db_connect() -> None:
    """Connect to the database"""

    global Base
    global AppUser
    global db_session

    if db_session is not None:
        return

    print("Connecting to database...")
    db_url = sqlalchemy.URL.create(
        "postgresql+psycopg",
        os.getenv("DB_USER", "postgres"),
        os.getenv("DB_PASS", ""),
        os.getenv("DB_HOST", "127.0.0.1"),
        int(os.getenv("DB_PORT", "5432")),
        os.getenv("DB_NAME", "catalog"),
    )

    engine = sqlalchemy.create_engine(
        db_url,
        pool_size=20,
        max_overflow=20,
        echo=False,
        isolation_level="REPEATABLE READ",
    )

    inspector = sqlalchemy.inspect(engine)

    pg.base.ischema_names["vector"] = Vector

    # Load ORM from the actual schema/tables
    metadata = sqlalchemy.MetaData()

    for s in inspector.get_schema_names():
        metadata.reflect(bind=engine, schema=s)

    Base = sqlalchemy.ext.automap.automap_base(metadata=metadata)

    # sqlalchemy automap doesn't handle schema.table names at all,
    #   so we need to override the classname_for_table function
    #   to include the schema name in the class name, as schema_table
    Base.prepare(
        classname_for_table=(
            lambda base, tablename, table: (
                f"{table.schema}_{tablename}" if table.schema else tablename
            )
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
    """Logging decorator

    Args:
        level: Log level (e.g., logging.INFO, logging.WARNING, logging.ERROR).

    Returns:
        The return of the decorated function return
    """

    def decorator(fn: Callable[P, R]) -> Callable[P, R]:
        @wraps(fn)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            result = fn(*args, **kwargs)

            if logger.isEnabledFor(level):
                args_repr = [repr(a) for a in args]
                kwargs_repr = [f"{k}={v!r}" for k, v in kwargs.items()]
                signature = ", ".join(args_repr + kwargs_repr)

                logger.log(level, f"Calling {fn.__name__}({signature}) => {result!r}")

            return result

        return wrapper

    if func is not None:
        return decorator(func)

    return decorator


def etl_job(
    sheet_name: str,
    batch_id: int,
) -> sqlalchemy.ext.automap.AutomapBase:
    """

    Args:
        sheet_name: WorkSheet name of the excel workbook we are processing
        batch_id: The batch_id generated for this import batch

    Returns:
        sqlalchemy automap of the table row for the etl job

    Raises:
        RuntimeError: If the database session is not connected
    """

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
            import_batch_id=batch_id,
            job_name=sheet_name,
            started_at=sqlalchemy.func.now(),
            status="pending",
            rows_processed=0,
            rows_loaded=0,
            rows_failed=0,
        )
        db_session.add(job)
        db_session.commit()

        print(f"Added ETL job id: {job.etl_job_id}")

    else:
        print(f"Loaded ETL job id: {job.etl_job_id}")

    pprint(job)
    return job


@lru_cache(maxsize=128)
def staging_batch(
    workbook: workbook_module.Workbook,
    sheet_name: str,
    user_id: int,
) -> ImportBatchProtocol | None:
    """Get the staging batch key from the database

    Args:
        workbook: The workbook object we are processing
        sheet_name: Name of the excel sheet we are processing
        user_id: The user id for this data

    Returns:
        sqlalchemy automap of the table row for our batch

    Raises:
        RuntimeError: If the database session is not connected
    """

    db_connect()

    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    orm = get_orm("staging.import_batch")

    uri = workbook.source_uri(sheet_name)

    statement = sqlalchemy.select(orm).where(orm.source_filename == uri)

    source_host = get_primary_fqdn()
    source_ip = get_primary_ip()

    print(f"File hash: {workbook.sha256}")
    batch = db_session.scalars(statement).first()
    if batch is None:
        batch = orm(
            user_id=user_id,
            source_host=source_host,
            source_ip=source_ip,
            source_filename=uri,
            source_sha256=workbook.sha256,
            import_started_at=sqlalchemy.func.now(),
        )
        db_session.add(batch)
        db_session.commit()

        print(f"Add batch id: {batch.import_batch_id}")

    else:
        batch.source_host = source_host
        batch.source_ip = source_ip
        batch.import_started_at = sqlalchemy.func.now()

        print(f"Loaded batch id: {batch.import_batch_id}")

    return batch


def build_raw_record(
    row_data: dict[str, object],
    row_index: object,
) -> dict[str, object]:
    """Build the JSONB record, applying underscore-prefixed raw overrides.

    Args:
        row_data: Values from one prepared DataFrame row.
        row_index: Source row index to include as ``idx``.

    Returns:
        A record with helper columns removed and their values applied to the
        corresponding unprefixed keys.
    """
    raw_record = row_data.copy()
    raw_record["idx"] = row_index

    for column in tuple(raw_record):
        if column.startswith("_"):
            raw_record[column[1:]] = raw_record.pop(column)

    return raw_record


def store_staging(
    df: pd.DataFrame,
    orm: sqlalchemy.orm.decl_api.DeclarativeMeta,
    batch_id: int,
) -> None:
    """Store the pd.DataFrame to the staging table

    Iterate over the DataFrame and store the rows to the correct staging table

    Args:
        df: The pd.DataFrame of the media table
        sheet: The excel sheet name
        user: The user id for this data
        orm: The sqlalchemy.orm to use for the table

    Raises:
        RuntimeError: If the database session is not connected
    """

    db_connect()

    if db_session is None:
        raise RuntimeError("Database not connected, call db_connect() first")

    # Convert all NaN values to None so that they are stored as NULL in the database
    df = df.astype(object).where(pd.notnull(df), None)

    # Get the columns from the ORM and iterate over the DataFrame rows
    columns = [col.key for col in sqlalchemy.inspect(orm).column_attrs]

    table = sqlalchemy.inspect(orm).local_table
    print(f"Storing data in {table.schema}.{table.description}: ", end="")
    total_rows = 0
    inserted_rows = 0
    for row in df.itertuples(index=True, name=None):
        row_index = row[0]
        row_data = dict(zip(df.columns, row[1:], strict=True))

        record = {column: row_data[column] for column in columns if column in row_data}
        record.update(
            {
                "import_batch_id": batch_id,
                "source_row_number": row_index,
                "raw_record": build_raw_record(row_data, row_index),
            }
        )

        insert_stmt = (
            pg.insert(orm)
            .values(record)
            .on_conflict_do_nothing()
            .returning(*table.primary_key)
        )

        total_rows += 1
        if db_session.execute(insert_stmt).first() is not None:
            inserted_rows += 1

    print(f"Total rows: {total_rows}, Inserted rows: {inserted_rows}")

    db_session.commit()


def load_sheet(
    workbook: workbook_module.Workbook,
    sheet_name: str,
):
    """Get sheet data from Workbook and store it in the staging table

    Args:
        workbook: The workbook object we are processing
        sheet_name: The sheet name we want to load

    Raises:
        KeyError: If ``sheet_name`` has no configured sheet specification.
        ValueError: If the raw sheet does not contain its header marker.
        TypeError: If the selected workbook sheet is not a DataFrame.
    """
    df = prepare_sheet(workbook, sheet_name, pickle_dir=PICKLE_DIR)

    user_id = 1
    batch = staging_batch(workbook=workbook, sheet_name=sheet_name, user_id=user_id)
    if batch is None:
        raise RuntimeError(f"Failed to get staging batch for {sheet_name}")

    store_staging(
        df=df,
        orm=get_orm(f"staging.stg_{sheet_name.lower()}"),
        batch_id=batch.import_batch_id,
    )


@lru_cache(maxsize=5)
def get_primary_fqdn() -> str:
    """Get the fqdn

    Get the fqdn to mark what host this data came from

    Returns:
        The FQDN hostname
    """

    return socket.getfqdn(get_primary_ip())


@lru_cache(maxsize=5)
def get_primary_ip() -> str:
    """Get the host IP address

    Get the host IP address to mark what host this data came from

    Returns:
        The IP address as a dotted quad string
    """

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Doesn't need to be reachable, just triggers the routing interface
        s.connect(("10.254.254.254", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def main():
    pd.set_option("display.max_rows", None)
    pd.set_option("display.max_columns", None)
    pd.set_option("display.max_colwidth", None)

    wb: workbook_module.Workbook = workbook_module.Workbook.read(EXCEL_FILE)

    with open(PICKLE_DIR / f"workbook.pkl", "wb") as f:
        pickle.dump(wb, f)

    load_sheet(wb, "Books")
    load_sheet(wb, "Games")
    load_sheet(wb, "Movies")
    load_sheet(wb, "Music")


if __name__ == "__main__":
    main()
