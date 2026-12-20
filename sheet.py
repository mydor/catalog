"""Load and transform catalog workbook sheets into staging-ready DataFrames."""

import csv
import io
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeAlias

import pandas as pd

from workbook import Workbook

IN2MM_FACTOR = Decimal("25.4")
OZ2G_FACTOR = Decimal("28.349523125")

Transform: TypeAlias = Callable[..., Any]
ColumnMapping: TypeAlias = str | Sequence[str | Transform]
ColumnMap: TypeAlias = Mapping[str, ColumnMapping]
DataFrameTransform: TypeAlias = Callable[[pd.DataFrame], pd.DataFrame]


@dataclass(frozen=True)
class SheetSpec:
    """Describe the input cleanup and column mapping for one workbook sheet."""

    nan_col_check: str
    column_mapping: ColumnMap
    transform: DataFrameTransform | None = None


def inch_to_mm(length: Decimal) -> Decimal:
    """Convert a length in inches to millimeters."""
    return length * IN2MM_FACTOR


def mm_to_inch(length: Decimal) -> Decimal:
    """Convert a length in millimeters to inches."""
    return length / IN2MM_FACTOR


def oz_to_g(weight: Decimal) -> Decimal:
    """Convert a weight in ounces to grams."""
    return weight * OZ2G_FACTOR


def g_to_oz(weight: Decimal) -> Decimal:
    """Convert a weight in grams to ounces."""
    return weight / OZ2G_FACTOR


def find_header_row(df: pd.DataFrame, idx_col_name: str = "#") -> int:
    """Find the row whose first cell contains the workbook's header marker.

    Args:
        df: Raw sheet data without a header row.
        idx_col_name: Marker expected in the first column of the header row.

    Returns:
        The zero-based row position of the header.

    Raises:
        ValueError: If the marker does not occur in the first column.
    """
    matches = df.iloc[:, 0].eq(idx_col_name)
    if not matches.any():
        raise ValueError(
            f"Header marker {idx_col_name!r} not found in the first column"
        )

    return int(matches[matches].index[0])


def normalize_headers(headers: Sequence[str]) -> list[str]:
    """Normalize workbook headers for use as DataFrame column names.

    Spaces become underscores, ``_#`` becomes ``_Num``, trailing periods are
    removed, and blank headers immediately following ``Author`` become
    additional ``Author`` columns.
    """
    normalized: list[str] = []
    has_author = False

    for header in headers:
        if has_author:
            if header == "":
                header = "Author"

            else:
                has_author = False

        elif header == "Author":
            has_author = True

        header = header.replace(" ", "_").replace("_#", "_Num")
        while header.endswith("."):
            header = header[:-1]

        normalized.append(header)

    return normalized


def get_real_dataframe(
    df: pd.DataFrame,
    idx_col_name: str = "#",
    nan_col_check: str = "Title",
) -> pd.DataFrame:
    """Clean raw sheet data and return a normalized, indexed DataFrame.

    The header row is found using ``idx_col_name``. Empty-header columns and
    rows missing ``nan_col_check`` are dropped, then remaining nulls are
    represented by empty strings.

    Args:
        df: Raw sheet data without parsed headers.
        idx_col_name: Name and value of the first column's header marker.
        nan_col_check: Column used to identify empty data rows.

    Returns:
        A cleaned DataFrame indexed by ``idx_col_name``.
    """
    header_row = find_header_row(df, idx_col_name)
    headers = df.iloc[header_row].fillna("").astype(str).tolist()
    headers = normalize_headers(headers)

    cleaned = pd.DataFrame(df.iloc[header_row + 1 :].values, columns=headers)
    cleaned = cleaned.loc[:, ~cleaned.columns.str.strip().isin([""])]
    cleaned = cleaned.dropna(subset=[nan_col_check])
    cleaned = cleaned.set_index(idx_col_name)

    return cleaned.fillna("").astype(str)


def load_sheet(
    workbook: Workbook | None,
    sheet_name: str,
    nan_col_check: str,
    idx_col_name: str = "#",
    *,
    pickle_dir: str | Path = "cache",
) -> pd.DataFrame:
    """Load, clean, and cache one workbook sheet.

    If ``workbook`` is ``None``, raw data is loaded from the corresponding
    cached pickle instead.

    Args:
        workbook: Source workbook, or ``None`` to load cached raw data.
        sheet_name: Name of the sheet to load.
        nan_col_check: Column used to identify empty data rows.
        idx_col_name: Header marker and resulting DataFrame index name.
        pickle_dir: Directory for the raw and cleaned DataFrame pickles.

    Returns:
        The cleaned sheet DataFrame.

    Raises:
        TypeError: If the workbook sheet is not a pandas DataFrame.
    """
    cache_dir = Path(pickle_dir)
    raw_file = cache_dir / f"{sheet_name}-raw.pkl"

    print("-" * 50)
    print(f"Loading {sheet_name}")
    if workbook is not None:
        sheet_df = workbook.sheet(sheet_name)
        if not isinstance(sheet_df, pd.DataFrame):
            raise TypeError(f"Workbook sheet {sheet_name!r} is not a pandas DataFrame")

        print(f"Saving RAW data to {raw_file}")
        sheet_df.to_pickle(raw_file)

    else:
        print(f"Loading RAW data from {raw_file}")
        sheet_df = pd.read_pickle(raw_file)

    cleaned = get_real_dataframe(
        sheet_df,
        idx_col_name=idx_col_name,
        nan_col_check=nan_col_check,
    )
    cleaned_file = cache_dir / f"{sheet_name}.pkl"
    print(f'Saving "cleaned" data to {cleaned_file}')
    cleaned.to_pickle(cleaned_file)

    return cleaned


def apply_pipeline(value: Any, functions: Sequence[Transform] | None) -> Any:
    """Apply transforms in order, preserving blank or missing values."""
    if pd.isna(value) or str(value).strip() == "" or functions is None:
        return value

    for function in functions:
        value = function(value)

    return value


def map_columns(
    df: pd.DataFrame,
    mapping: ColumnMap | None = None,
) -> pd.DataFrame:
    """Rename source columns and apply any configured value transforms.

    A mapping value may be a destination column name or a sequence beginning
    with the destination name followed by transforms to apply to its values.

    Args:
        df: The DataFrame to update.
        mapping: Source-column mappings and optional transform pipelines.

    Returns:
        A DataFrame with renamed and transformed columns.

    Raises:
        TypeError: If a transform sequence is empty or does not begin with a
            destination column name.
    """
    if mapping is None:
        return df

    transforms: dict[str, list[Transform]] = {}
    column_names: dict[str, str] = {}

    for source_name, destination in mapping.items():
        if isinstance(destination, str):
            column_names[source_name] = destination
            continue

        if not destination or not isinstance(destination[0], str):
            raise TypeError(
                f"Mapping for {source_name!r} must start with a column name"
            )

        destination_name = destination[0]
        column_names[source_name] = destination_name
        transforms[destination_name] = [
            function for function in destination[1:] if callable(function)
        ]

    mapped = df.rename(columns=column_names)
    for column, functions in transforms.items():
        if column not in mapped.columns:
            print(f"WARNING: {column!r} not found in df.columns!")
            continue

        mapped[column] = mapped[column].apply(
            apply_pipeline,
            functions=functions,
        )

    return mapped


def _unique_values(values: Sequence[Any]) -> list[str]:
    """Return unique, cleaned value strings in their original order."""
    cleaned_values = (
        str(value).strip().replace("\r", "").replace("\n", "")
        for value in values
        if pd.notna(value)
    )

    # Note: Using dict.fromkeys (python 3.7+) to preserve order while removing duplicates
    return list(dict.fromkeys(value for value in cleaned_values if value))


def _to_csv_line(values: Sequence[str]) -> str:
    """Serialize a multivalue list as a CSV line, quoting their string values."""
    if not values:
        return ""
    buffer = io.StringIO()
    writer = csv.writer(
        buffer,
        lineterminator="",
        quoting=csv.QUOTE_NONNUMERIC,
    )
    writer.writerow(values)

    return buffer.getvalue().strip()


def _prepare_media_format(df: pd.DataFrame) -> pd.DataFrame:
    """Split media types on '/' and unique values"""
    media_columns = df.filter(regex=r"^Media$")
    if media_columns.shape[1]:
        media = media_columns["Media"].str.split("/").map(_unique_values)

    else:
        media = pd.Series(
            [[] for _ in range(len(df))],
            index=df.index,
            dtype=object,
        )

    prepared = df.copy()
    prepared["_media"] = media
    prepared["Media"] = media.map(_to_csv_line)

    return prepared


def _prepare_book_authors(df: pd.DataFrame) -> pd.DataFrame:
    """Combine duplicate Author columns into raw-list and CSV columns."""
    author_columns = df.filter(regex=r"^Author$")
    if author_columns.shape[1]:
        authors = author_columns.apply(
            lambda row: _unique_values(row.tolist()),
            axis=1,
        )

    else:
        authors = pd.Series(
            [[] for _ in range(len(df))],
            index=df.index,
            dtype=object,
        )

    prepared = df.copy()
    prepared["_authors"] = authors
    prepared["Authors"] = authors.map(_to_csv_line)

    return prepared.drop(columns=author_columns.columns)


SHEET_SPECS: Mapping[str, SheetSpec] = {
    "Books": SheetSpec(
        nan_col_check="Title",
        column_mapping={
            "Title": "title",
            "Series": "series",
            "Edition": "edition",
            "Year": "publication_year",
            "Length": "page_count",
            "Barcode": "barcode",
            "ISBN": "isbn",
            "Type": "format",
            "Publisher": "publisher",
            "Authors": "authors",
            "w": ("width_mm", Decimal, inch_to_mm, round, str),
            "h": ("height_mm", Decimal, inch_to_mm, round, str),
            "d": ("depth_mm", Decimal, inch_to_mm, round, str),
            "Weight_g": ("weight_g", Decimal, round, str),
            "Added": "added_on",
            "Updated": "updated_on",
        },
        transform=_prepare_book_authors,
    ),
    "Games": SheetSpec(
        nan_col_check="Title",
        column_mapping={
            "Type": "game_type",
            "Title": "title",
            "Sort_Title": "sort_title",
            "Part_Num": "part_number",
            "Publisher": "publisher",
            "Series": "series",
            "Players": "players",
            "Barcode": "barcode",
            "ISBN": "isbn",
            "Serial_Num": "serial_number",
            "Edition": "edition",
            "Box": "box",
            "Rating": "age_rating",
            "Min": "minimum_time",
            "Max": "maximum_time",
            "W": ("width_mm", Decimal, inch_to_mm, round, str),
            "H": ("height_mm", Decimal, inch_to_mm, round, str),
            "D": ("depth_mm", Decimal, inch_to_mm, round, str),
            "Weight_g": ("weight_g", Decimal, round, str),
            "Added": "added_on",
            "Updated": "updated_on",
        },
    ),
    "Movies": SheetSpec(
        nan_col_check="Title",
        column_mapping={
            "Media": "media_format",
            "_media": "_media_format",
            "Title": "title",
            "Sort_Title": "sort_title",
            "Rating": "age_rating",
            "Barcode": "barcode",
            "ISBN": "isbn",
            "Time": "runtime_minutes",
            "Year": "release_year",
            "Discs": "discs",
            "Format": "screen_format",
            "Edition": "edition",
            "Private": "private",
            "Box": "box",
            "Added": "added_on",
            "Updated": "updated_on",
        },
        transform=_prepare_media_format,
    ),
    "Music": SheetSpec(
        nan_col_check="Album",
        column_mapping={
            "Media": "media_format",
            "_media": "_media_format",
            "Artist": "artist",
            "Album": "album_title",
            "Year": "release_year",
            "Edition": "edition",
            "Discs": "discs",
            "Barcode": "barcode",
            "Box": "box",
            "Added": "added_on",
            "Updated": "updated_on",
        },
        transform=_prepare_media_format,
    ),
}


def prepare_sheet(
    workbook: Workbook,
    sheet_name: str,
    *,
    pickle_dir: str | Path = "cache",
) -> pd.DataFrame:
    """Load and transform a supported workbook sheet for staging.

    Args:
        workbook: The workbook containing the raw sheet.
        sheet_name: One of the sheet names configured in ``SHEET_SPECS``.
        pickle_dir: Directory used by :func:`load_sheet` for cached data.

    Returns:
        A cleaned DataFrame with staging column names and values.

    Raises:
        KeyError: If ``sheet_name`` has no configured sheet specification.
        ValueError: If the raw sheet does not contain its header marker.
        TypeError: If the selected workbook sheet is not a DataFrame.
    """
    try:
        spec = SHEET_SPECS[sheet_name]
    except KeyError:
        raise KeyError(f"Unknown workbook sheet {sheet_name!r}") from None

    df = load_sheet(
        workbook=workbook,
        sheet_name=sheet_name,
        nan_col_check=spec.nan_col_check,
        pickle_dir=pickle_dir,
    )

    if spec.transform is not None:
        df = spec.transform(df)

    df = map_columns(df, spec.column_mapping)

    return df
