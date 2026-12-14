from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from sheet import (
    find_header_row,
    get_real_dataframe,
    map_columns,
    normalize_headers,
    prepare_sheet,
)
from workbook import Workbook


def test_normalize_headers_handles_author_columns_and_punctuation():
    assert normalize_headers(["#", "Author", "", "Sort #.", "Title.."]) == [
        "#",
        "Author",
        "Author",
        "Sort_Num",
        "Title",
    ]


def test_find_header_row_returns_the_header_position():
    raw = pd.DataFrame([["Export", None], ["#", "Title"], ["1", "Dune"]])

    assert find_header_row(raw) == 1


def test_find_header_row_raises_when_marker_is_missing():
    raw = pd.DataFrame([["Export", None], ["Index", "Title"]])

    with pytest.raises(ValueError, match="Header marker '#' not found"):
        find_header_row(raw)


def test_get_real_dataframe_normalizes_header_drops_empty_rows_and_columns():
    raw = pd.DataFrame(
        [
            ["Export", None, None],
            ["#", "Title", "W"],
            ["1", "Dune", "5.5"],
            ["2", None, "8"],
        ]
    )

    result = get_real_dataframe(raw, nan_col_check="Title")

    assert result.index.name == "#"
    assert result.index.tolist() == ["1"]
    assert result.loc["1", "Title"] == "Dune"
    assert result.loc["1", "W"] == "5.5"


def test_map_columns_renames_and_applies_transform_pipeline():
    raw = pd.DataFrame({"W": ["1.5", ""]})

    result = map_columns(
        raw,
        {"W": ("width_mm", Decimal, lambda value: value * Decimal("25.4"), round, str)},
    )

    assert result.columns.tolist() == ["width_mm"]
    assert result["width_mm"].tolist() == ["38", ""]


def test_map_columns_rejects_transform_without_destination_name():
    with pytest.raises(TypeError, match="must start with a column name"):
        map_columns(pd.DataFrame({"W": ["1.5"]}), {"W": []})


def test_prepare_books_combines_author_columns_and_maps_values(tmp_path):
    raw = pd.DataFrame(
        [
            ["#", "Title", "Author", "", "", "w", "h", "d", "Weight_g"],
            [
                "1",
                "Dune",
                " Frank Herbert ",
                "F. H.\n",
                "Frank Herbert",
                "1.5",
                "2",
                "3",
                "2.3",
            ],
        ]
    )
    workbook = Workbook(
        path=tmp_path / "catalog.xlsx",
        sheets={"Books": raw},
        sha256="digest",
    )

    result = prepare_sheet(workbook, "Books", pickle_dir=tmp_path)

    assert result.index.name == "#"
    assert result.loc["1", "_authors"] == ["Frank Herbert", "F. H."]
    assert result.loc["1", "authors"] == '"Frank Herbert","F. H."'
    assert result.loc["1", "width_mm"] == "38"
    assert result.loc["1", "height_mm"] == "51"
    assert result.loc["1", "depth_mm"] == "76"
    assert result.loc["1", "weight_g"] == "2"
    assert (tmp_path / "Books-raw.pkl").is_file()
    assert (tmp_path / "Books.pkl").is_file()


def test_prepare_sheet_rejects_unknown_sheet(tmp_path):
    workbook = Workbook(path=Path("unused.xlsx"), sheets={}, sha256="digest")

    with pytest.raises(KeyError, match="Unknown workbook sheet 'Unknown'"):
        prepare_sheet(workbook, "Unknown", pickle_dir=tmp_path)
