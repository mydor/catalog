#!/bin/env python

import csv
import io
import json
import logging
import numpy as np
import os
import pandas as pd
import socket
import sqlalchemy
import sys
import warnings

from collections.abc import Callable
from decimal import Decimal
from functools import wraps, lru_cache, cache
from hashlib import sha256 as hashfunc
from pgvector.sqlalchemy import Vector
from pprint import pprint
from sqlalchemy.dialects.postgresql.base import ischema_names
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.automap import automap_base
from sqlalchemy import create_engine, ForeignKey, String, Integer, BigInteger, MetaData, select, inspect, func, URL
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship
from typing import Any, overload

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

def get_orm(schema_table):
    """Get the ORM for a schema.table name"""

    return getattr(Base.classes, schema_table)

def db_connect() -> None:
    """Connect to the database"""

    global Base
    global AppUser
    global db_session

    db_url = URL.create(
            'postgresql+psycopg',
            os.getenv('DB_USER', 'postgres'),
            os.getenv('DB_PASS', ''),
            os.getenv('DB_HOST', '127.0.0.1'),
            os.getenv('DB_PORT', '5432'),
            os.getenv('DB_NAME', 'catalog'),
            )

    engine = create_engine(
            db_url,
            pool_size=20,
            max_overflow=20,
            echo=False,
            isolation_level='REPEATABLE READ',
            )

    inspector = inspect(engine)

    ischema_names['vector'] = Vector

    # Load ORM from the actual schema/tables
    metadata = MetaData()

    for s in inspector.get_schema_names():
        metadata.reflect(bind=engine, schema=s)

    Base = automap_base(metadata=metadata)

    Base.prepare(
            classname_for_table=(
                    lambda base, tablename, table:
                    f"{table.schema}.{tablename}"
                    if table.schema
                    else tablename
                    )
            )

    AppUser = get_orm('users.app_user')

    db_session = Session(engine)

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
        workbook: dict[str, pd.DataFrame] = None,
        sheet: str = None,
        nan_col_check: str = None,
        idx_col_name: str = '#',
        ) -> pd.DataFrame:
    """Load the excel sheet as a pd.DataFrame

    Given the pd.read_excel, get a specific sheet

    Args:
        workbook: A dict of the excel workbook from pd.read_excel
        sheet: The sheet name to load
        nan_col_check: The column to check for empty rows
        idx_col_name: The column name of the index column

    Returns:
        A pd.DataFrame of the specified excel sheet
    """
    print('-'*50)
    print(f"Loading {sheet}")

    raw_file = f'{PICKLE_DIR}{sheet}-raw.pkl'
    if workbook is not None:
        df = workbook[sheet]
        print(f'Saving RAW to {raw_file}')
        df.to_pickle(raw_file)
    else:
        ### TODO:
        ### if os.path.getmtime(excel) > os.path.getmtime(raw_file):
        ###     load excel
        ### else
        ###     load raw pickle file
        print(f'Loading RAW from {raw_file}')
        df = pd.read_pickle(raw_file)

    df = get_real_dataframe(
            df,
            idx_col_name=idx_col_name,
            nan_col_check=nan_col_check,
            )


    cleaned_file = f'{PICKLE_DIR}{sheet}.pkl'
    print(f'Saving "cleaned" data to {cleaned_file}')
    df.to_pickle(cleaned_file)

    return df

@lru_cache(maxsize=128)
def staging_batch(
        sheet: str,
        user: int,
        ) -> sqlalchemy.ext.automap.AutomapBase:
    """Get the staging batch key from the database

    Args:
        sheet: Sheet name of the excel workbook we are processing
        user: User id number

    Returns:
        sqlalchemy automap of the table row for our batch
    """

    uri = f'file://{EXCEL_FILE}#{sheet}'

    import_batch = get_orm('staging.import_batch')

    statement = select(import_batch).where(import_batch.source_filename == uri)

    source_host = get_primary_fqdn()
    source_ip = get_primary_ip()

    batch = db_session.scalars(statement).first()
    if batch is None:
        batch = import_batch(
                user_id = user,
                source_host = source_host,
                source_ip = source_ip,
                source_filename = uri,
                import_started_at = func.now()
            )
        db_session.add(batch)
        print('Add batch')
        db_session.commit()

    else:
        batch.source_host = source_host
        batch.source_ip = source_ip
        batch.import_started_at = func.now()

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
        sheet: str = None,
        user: int = None,
        orm: sqlalchemy.orm.decl_api.DeclarativeMeta = None,
        ) -> None:
    """Store the pd.DataFrame to the staging table

    Iterate over the DataFrame and store the rows to the correct staging table

    Args:
        df: The pd.DataFrame of the media table
        sheet: The excel sheet name
        user: The user id for this data
        orm: The sqlalchemy.orm to use for the table

    """

    batch = staging_batch(sheet=sheet, user=user)

    df = df.astype(object).where(pd.notnull(df), None)

    columns = [col.key for col in inspect(orm).column_attrs]
    for idx, row in df.iterrows():
        record = {}

        for column in columns:
            if column not in row:
                continue
            record[column] = getattr(row, column, 'N/A')

        record.update({
                'import_batch_id': batch.import_batch_id,
                'source_row_number': row.name,
                'raw_record': row_to_dict(row)
                })

        insert_stmt = insert(orm).values(record)
        insert_stmt = insert_stmt.on_conflict_do_nothing()

        db_session.execute(insert_stmt)

    db_session.commit()

def apply_pipeline(
        x: str,
        functions: [list | tuple],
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

def map_columns(
        df: pd.DataFrame,
        mapping: dict[str | list | tuple] = None
        ) -> pd.DataFrame:
    """Map excel columns to staging columns

    Maps the excel column names to the staging column names, and transforms
    data as needed

    Args:
        df: The pd.DataFrame if the excel sheet to work on
        mapping: Dict of old names to new names, and any transform functions needed

    Returns:
        Updated pd.DataFrame
    """

    # mapping = {
    #   old_column1: new_column1,
    #   old_column2: (new_column2, inch_to_mm[, ...])
    # }
    #
    # first will just rename old_column1 to new_column1
    # second will rename old_column2 to new_column2 AND apply the listed functions to the values
    xform = {}

    # First handle the column renames
    # And store a list of columns to apply functions to
    for old_name, new_name in mapping.items():
        if isinstance(new_name, tuple):
            xform.update({new_name[0]: list(new_name[1:])})
            new_name = new_name[0]

        df = df.rename(columns={old_name: new_name})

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
        workbook: dict[str, pd.DataFrame] =None,
        sheet: str = 'Books',
        ) -> pd.DataFrame:
    """Load books data from excel

    Args:
        workbook: Dict of the excel workbook
        sheet: The sheet name we want to load

    Returns:
        The pd.DataFrame of the books
    """

    idx_col_name = '#'
    nan_col_check = 'Title'

    df = load_sheet(
            workbook=workbook,
            sheet=sheet,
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

    df['_authors'] = (
            df.filter(regex = '^Author$')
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

    df['Authors'] = df['_authors'].map(to_csv_line)

    # Drop the singular Author columns, since we have our list now in Authors
    df = df.drop(columns=['Author'])

    df = map_columns(df, mapping=mapping)

    store_staging(df, sheet=sheet, user=1, orm=get_orm('staging.stg_books'))

    return df

@logit(level=logging.DEBUG)
def load_games(
        workbook: dict[str, pd.DataFrame] = None,
        sheet: str = 'Games',
        ) -> pd.DataFrame:
    """Load games data from excel

    Args:
        workbook: Dict of the excel workbook
        sheet: The sheet name we want to load

    Returns:
        The pd.DataFrame of the games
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
            sheet=sheet,
            nan_col_check=nan_col_check,
            idx_col_name=idx_col_name,
            )

    df = map_columns(df, mapping=mapping)
    store_staging(df, sheet=sheet, user=1, orm=get_orm('staging.stg_games'))

    return df

@logit(level=logging.DEBUG)
def load_movies(
        workbook: dict[str, pd.DataFrame] = None,
        sheet: str = 'Movies',
        ) -> pd.DataFrame:
    """Load movies data from excel

    Args:
        workbook: Dict of the excel workbook
        sheet: The sheet name we want to load

    Returns:
        The pd.DataFrame of the movies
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

    df = load_sheet(
            workbook=workbook,
            sheet=sheet,
            nan_col_check=nan_col_check,
            idx_col_name=idx_col_name,
            )
    df = map_columns(df, mapping=mapping)

    store_staging(df, sheet=sheet, user=1, orm=get_orm('staging.stg_movies'))

    return df

@logit(level=logging.DEBUG)
def load_music(
        workbook: dict[str, pd.DataFrame] = None,
        sheet: str = 'Music',
        ) -> pd.DataFrame:
    """Load music data from excel

    Args:
        workbook: Dict of the excel workbook
        sheet: The sheet name we want to load

    Returns:
        The pd.DataFrame of the music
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

    df = load_sheet(
            workbook=workbook,
            sheet=sheet,
            nan_col_check=nan_col_check,
            idx_col_name=idx_col_name,
            )
    df = map_columns(df, mapping=mapping)

    store_staging(df, sheet=sheet, user=1, orm=get_orm('staging.stg_music'))

    return df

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

    wb = None
    wb = pd.read_excel(EXCEL_FILE, sheet_name=None, header=None, index_col=None, dtype=str)

    db_connect()

    load_books(wb)
    load_games(wb)
    load_movies(wb)
    load_music(wb)

if __name__ == '__main__':
    main()

