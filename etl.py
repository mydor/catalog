#!/usr/bin/env python

import csv
import io
import logging
import os
import pandas as pd
import pickle
import socket
import sqlalchemy
import sqlalchemy.dialects.postgresql as pg
import sqlalchemy.ext.automap
import sqlalchemy.orm
import sqlalchemy.sql.functions
import warnings

from collections.abc import Callable, Mapping
from decimal import Decimal
from functools import wraps, lru_cache
from pgvector.sqlalchemy import Vector
from pprint import pprint
from typing import Any, overload, Protocol

import workbook as workbook_module


logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, force=True)

warnings.filterwarnings('ignore', category=UserWarning, module='openpyxl')

EXCEL_FILE    = os.getenv('EXCEL_FILE', default='/mnt/drobo/Public/Books.xlsm')
PICKLE_DIR    = 'cache/'

# Using Decimal to avoid floating point issues
IN2MM_FACTOR  = Decimal('25.4')
OZ2G_FACTOR   = Decimal('28.349523125')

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
        raise RuntimeError('Database not connected, call db_connect() first')

    # We allow schema.table names to be passed in,
    #   but automap doesn't handle them, so we replace the first '.' with '_'
    #   to get schema_table to match the automap class name
    if '.' in schema_table:
        schema_table = schema_table.replace('.', '_', 1)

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
            'postgresql+psycopg',
            os.getenv('DB_USER', 'postgres'),
            os.getenv('DB_PASS', ''),
            os.getenv('DB_HOST', '127.0.0.1'),
            int(os.getenv('DB_PORT', '5432')),
            os.getenv('DB_NAME', 'catalog'),
            )

    engine = sqlalchemy.create_engine(
            db_url,
            pool_size=20,
            max_overflow=20,
            echo=False,
            isolation_level='REPEATABLE READ',
            )

    inspector = sqlalchemy.inspect(engine)

    pg.base.ischema_names['vector'] = Vector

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
                    lambda base, tablename, table:
                    f"{table.schema}_{tablename}"
                    if table.schema
                    else tablename
                    )
            )

    db_session = sqlalchemy.orm.sessionmaker(bind=engine)()

    AppUser = get_orm('users.app_user')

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

@lru_cache(maxsize=128)
@logit(level=logging.DEBUG)
def inch_to_mm(length: Decimal) -> Decimal:
    """Convert inches to mm

    Convert a length from inches to mm

    Args:
        length: Length in inches as a Decimal object

    Returns:
        A Decimal object of the length in mm
    """
    return length * IN2MM_FACTOR

@lru_cache(maxsize=128)
@logit(level=logging.DEBUG)
def mm_to_inch(length: Decimal) -> Decimal:
    """Convert mm to inches

    Convert a length from mm to inches

    Args:
        length: Length in mm as a Decimal object

    Returns:
        A Decimal object of the length in inches
    """
    return length / IN2MM_FACTOR

@lru_cache(maxsize=128)
@logit(level=logging.DEBUG)
def oz_to_g(weight: Decimal) -> Decimal:
    """Convert ounces to grams

    Convert a weight from ounces to grams

    Args:
        weight: Weight in ounces as a Decimal object

    Returns:
        A Decimal object of the weight in grams
    """
    return  weight * OZ2G_FACTOR

@lru_cache(maxsize=128)
@logit(level=logging.DEBUG)
def g_to_oz(weight: Decimal) -> Decimal:
    """Convert grams to ounces

    Convert a weight from grams to ounces

    Args:
        weight: Weight in grams as a Decimal object

    Returns:
        A Decimal object of the weight in ounces
    """
    return  weight / OZ2G_FACTOR

def find_header_row(
        df: pd.DataFrame,
        idx_col_name: str = '#',
        ) -> int:
    """Find the header row

    Find the header row in the pd.DataFrame given the header to search for

    Args:
        df: The pd.DataFrame to search
        idx_col_name: The name of the first Column

    Returns:
        The row number the header was found on

    Raises:
        ValueError if idx_col_name is not found in the first column
    """
    matches = df.iloc[:, 0].eq(idx_col_name)

    if not matches.any():
        raise ValueError(
                f"Header marker {idx_col_name!r} not found "
                'in the first column'
                )

    return int(matches[matches].index[0])

def normalize_headers(headers: list) -> list:
    """Normalize headers

    Normalize headers by replacing spaces with _, "_#" with "_Num", removing trailing "."
    Also changes blank Author headers to actually have Author

    Args:
        headers: List of header names

    Returns:
        List of sanitized header names
    """

    new_headers = []
    has_author = False

    for idx, header in enumerate(headers):
        # Make sure the blank author headings say Author
        if has_author:
            if header == '':
                header = 'Author'

            else:
                has_author = False

        elif header == 'Author':
            has_author = True


        # Replace spaces in header name with _
        header = header.replace(' ', '_')

        # Replace _# in header with _Num, since # causes pandas problems
        header = header.replace('_#', '_Num')

        # Remove trailing "."
        while header.endswith('.'):
            header = header[:-1]

        new_headers.append(header)

    return new_headers

def get_real_dataframe(
        df: pd.DataFrame,
        idx_col_name: str = '#',
        nan_col_check: str = 'Title',
        ) -> pd.DataFrame:
    """Basic cleanup of excel sheet pd.DataFrame

    Performs some basic DataFrame cleanup, removing blank rows, fixing column headers,
    dropping columns without headers, setting the DataFrame index column, and
    converting NaN values to blanks

    Args:
        df: The pd.DataFrame to operate on
        idx_col_name: The column name to make the DataFrame index column
        nan_col_check: The column name to check for blank rows

    Returns:
        A normalized pd.DataFrame
    """
    # Find and set the column headers
    header_row = find_header_row(df, idx_col_name)

    headers = df.iloc[header_row].fillna('').astype(str).tolist()

    # Standardize header names
    headers = normalize_headers(headers)

    # Set the headers in the dataframe
    df = pd.DataFrame(df.iloc[header_row+1:].values, columns=headers)

    # Drop columns without headers
    df = df.loc[:, ~df.columns.str.strip().isin([''])]

    # Drop any empty rows
    df = df.dropna(subset=[nan_col_check])

    # Set the dataframe index column
    df = df.set_index(idx_col_name)

    # Convert NaN to blanks
    df = df.fillna('').astype(str)

    return df

def load_sheet(
        workbook: workbook_module.Workbook,
        sheet_name: str,
        nan_col_check: str,
        idx_col_name: str = '#',
        ) -> pd.DataFrame:
    """Load the excel sheet as a pd.DataFrame

    Given the Workbook, get a specific sheet

    Args:
        workbook: The workbook object we are processing
        sheet_name: The sheet name to load
        nan_col_check: The column to check for empty rows
        idx_col_name: The column name of the index column

    Returns:
        A pd.DataFrame of the specified excel sheet

    Raises:
        TypeError: If the specified sheet is not a pd.DataFrame
    """
    print('-'*50)
    print(f"Loading {sheet_name}")

    raw_file = f'{PICKLE_DIR}{sheet_name}-raw.pkl'
    if workbook is not None:
        sheet_df = workbook.sheet(sheet_name)
        if not isinstance(sheet_df, pd.DataFrame):
            raise TypeError(f'Workbook sheet {sheet_name!r} is not a pandas DataFrame')

        print(f'Saving RAW to {raw_file}')
        sheet_df.to_pickle(raw_file)
    else:
        ### TODO:
        ### if os.path.getmtime(excel) > os.path.getmtime(raw_file):
        ###     load excel
        ### else
        ###     load raw pickle file
        print(f'Loading RAW from {raw_file}')
        sheet_df = pd.read_pickle(raw_file)

    sheet_df = get_real_dataframe(
            sheet_df,
            idx_col_name=idx_col_name,
            nan_col_check=nan_col_check,
            )


    cleaned_file = f'{PICKLE_DIR}{sheet_name}.pkl'
    print(f'Saving "cleaned" data to {cleaned_file}')
    sheet_df.to_pickle(cleaned_file)

    return sheet_df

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
        raise RuntimeError('Database not connected, call db_connect() first')

    orm = get_orm('staging.etl_job')
    statement = (sqlalchemy.select(orm)
                 .where(orm.import_batch_id == batch_id)
                 .where(orm.job_name == sheet_name)
                 )

    job = db_session.scalars(statement).first()
    if job is None:
        job = orm(
                import_batch_id = batch_id,
                job_name = sheet_name,
                started_at = sqlalchemy.func.now(),
                status = 'pending',
                rows_processed = 0,
                rows_loaded = 0,
                rows_failed = 0,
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
        raise RuntimeError('Database not connected, call db_connect() first')

    orm = get_orm('staging.import_batch')
    
    uri = workbook.source_uri(sheet_name)

    statement = sqlalchemy.select(orm).where(orm.source_filename == uri)

    source_host = get_primary_fqdn()
    source_ip = get_primary_ip()

    print(f"File hash: {workbook.sha256}")
    batch = db_session.scalars(statement).first()
    if batch is None:
        batch = orm(
                user_id = user_id,
                source_host = source_host,
                source_ip = source_ip,
                source_filename = uri,
                source_sha256 = workbook.sha256,
                import_started_at = sqlalchemy.func.now()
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

def row_to_dict(row: pd.Series) -> dict:
    """Convert a row of data to a dict

    Args:
        row: A pd.Series of row data

    Returns:
        A key:value dictionary
    """
    raw = row.copy()
    raw['idx'] = raw.name

    # Any column that starts with _ is to be used as the actual raw data for the column
    # e.g. _Authors (list) will be used instead of Authors (csv serialized)
    drop = []
    for column in raw.index:
        if not column.startswith('_'):
            continue

        raw[column[1:]] = raw[column]
        drop.append(column)

    if drop:
        raw = raw.drop(index=drop)

    return raw.to_dict()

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
        raise RuntimeError('Database not connected, call db_connect() first')

    df = df.astype(object).where(pd.notnull(df), None)

    columns = [col.key for col in sqlalchemy.inspect(orm).column_attrs]
    for idx, row in df.iterrows():
        record = {}

        for column in columns:
            if column not in row:
                continue
            record[column] = row[column]

        record.update({
                'import_batch_id': batch_id,
                'source_row_number': row.name,
                'raw_record': row_to_dict(row)
                })

        insert_stmt = pg.insert(orm).values(record)
        insert_stmt = insert_stmt.on_conflict_do_nothing()

        db_session.execute(insert_stmt)

    db_session.commit()

def apply_pipeline(
        x: str,
        functions: list | tuple,
        ) -> str:
    """Apply a series of functions to the data

    Args:
        x: The string to apply functions to
        functions: A list, or tuple, of functions to apply in order

    Returns:
        The resulting string after all functions have been applied
    """

    # Just return the starting value if value is NA, blank, or no functions provided
    if pd.isna(x) or str(x).strip() == '' or functions is None:
        return x

    for f in functions:
        x = f(x)

    return x

xform_map_type = tuple[str, Callable[..., Any], *tuple[Callable[..., Any], ...]] | list[str | Callable[..., Any]]
def map_columns(
        df: pd.DataFrame,
        mapping: Mapping[str, str | xform_map_type] | None = None,
        ) -> pd.DataFrame:
    """Map excel columns to staging columns

    Maps the excel column names to the staging column names, and transforms
    data as needed

    Args:
        df: The pd.DataFrame if the excel sheet to work on
        mapping: Dict of old names to new names, and any transform functions needed

    Returns:
        Updated pd.DataFrame

    Raises:
        TypeError: If the mapping is not a dict,
                or if the mapping values are not a string
                or a tuple/list with a string as the first element
    """

    if mapping is None:
        return df

    # mapping = {
    #   old_column1: new_column1,
    #   old_column2: (new_column2, inch_to_mm[, ...])
    # }
    #
    # first will just rename old_column1 to new_column1
    # second will rename old_column2 to new_column2 AND apply the listed functions to the values
    xform: dict[str, list[Callable]] = {}
    col_map: dict[str, str] = {}

    # First handle the column renames
    # And store a list of columns to apply functions to
    for old_name, new_name in mapping.items():
        if isinstance(new_name, (tuple, list)):
            if not isinstance(new_name[0], str):
                raise TypeError(
                        f"Mapping for {old_name!r} must have a string as the first element"
                        )

            xform.update({new_name[0]: [f for f in new_name[1:] if callable(f)]})
            new_name = new_name[0]

        col_map.update({old_name: new_name})

    df = df.rename(columns=col_map)

    # Apply the functions to the columns
    for column, functions in xform.items():
        if column not in df.columns:
            print(f"WARNING: '{column}' not found in df.columns!")
            continue

        df[column] = df[column].apply(
                apply_pipeline,
                functions=functions
                )

    return df

@logit(level=logging.DEBUG)
def load_books(
        workbook: workbook_module.Workbook,
        sheet_name: str = 'Books',
        ) -> pd.DataFrame:
    """Load books data from excel

    Args:
        workbook: The workbook object we are processing
        sheet_name: The sheet name we want to load

    Returns:
        The pd.DataFrame of the books

    Raises:
        TypeError: If the specified sheet is not a pd.DataFrame
        RuntimeError: If the database session is not connected
    """

    idx_col_name = '#'
    nan_col_check = 'Title'

    sheet_df = load_sheet(
            workbook=workbook,
            sheet_name=sheet_name,
            nan_col_check=nan_col_check,
            idx_col_name=idx_col_name,
            )

    mapping = {
            'Title': 'title',
            'Series': 'series',
            'Edition': 'edition',
            'Year': 'publication_year',
            'Length': 'page_count',
            'Barcode': 'barcode',
            'ISBN': 'isbn',
            'Type': 'format',
            'Publisher': 'publisher',
            'Authors': 'authors',
            'w': ('width_mm', Decimal, inch_to_mm, round, str),
            'h': ('height_mm', Decimal, inch_to_mm, round, str),
            'd': ('depth_mm', Decimal, inch_to_mm, round, str),
            'Weight_g': ('weight_g', Decimal, round, str),
            'Added': 'added_on',
            'Updated': 'updated_on',
        }

    def to_csv_line(values: list[str]) -> str:
        if not values:
            return ''

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator='', quoting=csv.QUOTE_NONNUMERIC)
        writer.writerow(values)
        return buf.getvalue().strip()

    sheet_df['_authors'] = (
            sheet_df.filter(regex = '^Author$')
            .apply(
                lambda row: list(
                        dict.fromkeys(
                            str(author)
                                .strip()
                                .replace('\r', '')
                                .replace('\n', '')
                            for author in row
                            if pd.notna(author)
                                and str(author).strip() != ''
                            )
                    ),
                axis=1,
                )
        )

    sheet_df['Authors'] = sheet_df['_authors'].map(to_csv_line)

    # Drop all columns named 'Author', since we have our list now in Authors
    sheet_df = sheet_df.drop(columns=sheet_df.filter(regex='^Author$').columns)

    sheet_df = map_columns(sheet_df, mapping=mapping)

    user_id = 1
    batch = staging_batch(workbook=workbook, sheet_name=sheet_name, user_id=user_id)
    if batch is None:
        raise RuntimeError(f"Failed to get staging batch for {sheet_name}")

    store_staging(
            sheet_df,
            orm=get_orm('staging.stg_books'),
            batch_id=batch.import_batch_id,
            )

    return sheet_df

@logit(level=logging.DEBUG)
def load_games(
        workbook: workbook_module.Workbook,
        sheet_name: str = 'Games',
        ) -> pd.DataFrame:
    """Load games data from excel

    Args:
        workbook: The workbook object we are processing
        sheet_name: The sheet name we want to load

    Returns:
        The pd.DataFrame of the games

    Raises:
        TypeError: If the specified sheet is not a pd.DataFrame
        RuntimeError: If the database session is not connected
    """

    idx_col_name = '#'
    nan_col_check = 'Title'

    mapping = {
            'Type': 'game_type',
            'Title': 'title',
            'Sort_Title': 'sort_title',
            'Part_Num': 'part_number',
            'Publisher': 'publisher',
            'Series': 'series',
            'Players': 'players',
            'Barcode': 'barcode',
            'ISBN': 'isbn',
            'Serial_Num': 'serial_number',
            'Edition': 'edition',
            'Box': 'box',
            'Rating': 'age_rating',
            'Min': 'minimum_time',
            'Max': 'maximum_time',
            'W': ('width_mm', Decimal, inch_to_mm, round, str),
            'H': ('height_mm', Decimal, inch_to_mm, round, str),
            'D': ('depth_mm', Decimal, inch_to_mm, round, str),
            'Weight_g': ('weight_g', Decimal, round, str),
            'Added': 'added_on',
            'Updated': 'updated_on',
        }

    df = load_sheet(
            workbook=workbook,
            sheet_name=sheet_name,
            nan_col_check=nan_col_check,
            idx_col_name=idx_col_name,
            )
    df = map_columns(df, mapping=mapping)

    user_id = 1
    batch = staging_batch(workbook=workbook, sheet_name=sheet_name, user_id=user_id)
    if batch is None:
        raise RuntimeError(f"Failed to get staging batch for {sheet_name}")

    store_staging(
            df,
            orm=get_orm('staging.stg_games'),
            batch_id=batch.import_batch_id,
            )

    return df

@logit(level=logging.DEBUG)
def load_movies(
        workbook: workbook_module.Workbook,
        sheet_name: str = 'Movies',
        ) -> pd.DataFrame:
    """Load movies data from excel

    Args:
        workbook: The workbook object we are processing
        sheet_name: The sheet name we want to load

    Returns:
        The pd.DataFrame of the movies

    Raises:
        TypeError: If the specified sheet is not a pd.DataFrame
        RuntimeError: If the database session is not connected
    """

    idx_col_name = '#'
    nan_col_check = 'Title'

    mapping = {
            'Media': 'media_format',
            'Title': 'title',
            'Sort_Title': 'sort_title',
            'Rating': 'age_rating',
            'Barcode': 'barcode',
            'ISBN': 'isbn',
            'Time': 'runtime_minutes',
            'Year': 'release_year',
            'Discs': 'discs',
            'Format': 'screen_format',
            'Edition': 'edition',
            'Private': 'private',
            'Box': 'box',
            'Added': 'added_on',
            'Updated': 'updated_on',
        }

    sheet_df = load_sheet(
            workbook=workbook,
            sheet_name=sheet_name,
            nan_col_check=nan_col_check,
            idx_col_name=idx_col_name,
            )
    sheet_df = map_columns(sheet_df, mapping=mapping)

    user_id = 1
    batch = staging_batch(workbook=workbook, sheet_name=sheet_name, user_id=user_id)
    if batch is None:
        raise RuntimeError(f"Failed to get staging batch for {sheet_name}")

    store_staging(
            sheet_df,
            orm=get_orm('staging.stg_movies'),
            batch_id=batch.import_batch_id,
            )

    return sheet_df

@logit(level=logging.DEBUG)
def load_music(
        workbook: workbook_module.Workbook,
        sheet_name: str = 'Music',
        ) -> pd.DataFrame:
    """Load music data from excel

    Args:
        workbook: The workbook object we are processing
        sheet_name: The sheet name we want to load

    Returns:
        The pd.DataFrame of the music

    Raises:
        TypeError: If the specified sheet is not a pd.DataFrame
        RuntimeError: If the database session is not connected
    """

    idx_col_name = '#'
    nan_col_check = 'Album'

    mapping = {
            'Media': 'media_type',
            'Artist': 'artist',
            'Album': 'album_title',
            'Year': 'release_year',
            'Edition': 'edition',
            'Discs': 'discs',
            'Barcode': 'barcode',
            'Box': 'box',
            'Added': 'added_on',
            'Updated': 'updated_on',
        }

    sheet_df = load_sheet(
            workbook=workbook,
            sheet_name=sheet_name,
            nan_col_check=nan_col_check,
            idx_col_name=idx_col_name,
            )
    sheet_df = map_columns(sheet_df, mapping=mapping)

    user_id = 1
    batch = staging_batch(workbook=workbook, sheet_name=sheet_name, user_id=user_id)
    if batch is None:
        raise RuntimeError(f"Failed to get staging batch for {sheet_name}")

    store_staging(
            sheet_df,
            orm=get_orm('staging.stg_music'),
            batch_id=batch.import_batch_id,
            )

    return sheet_df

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
        s.connect(('10.254.254.254', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def main():
    pd.set_option('display.max_rows', None)
    pd.set_option('display.max_columns', None)
    pd.set_option('display.max_colwidth', None)

    wb: workbook_module.Workbook = workbook_module.Workbook.read(EXCEL_FILE)
    
    with open(f'{PICKLE_DIR}workbook.pkl', 'wb') as f:
        pickle.dump(wb, f)
    
    load_books(wb)
    load_games(wb)
    load_movies(wb)
    load_music(wb)

if __name__ == '__main__':
    main()
