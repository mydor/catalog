from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from sheet import (
    find_header_row,
    g_to_oz,
    get_real_dataframe,
    inch_to_mm,
    load_sheet,
    map_columns,
    mm_to_inch,
    normalize_headers,
    oz_to_g,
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


def test_map_columns_returns_original_dataframe_when_mapping_is_none():
    raw = pd.DataFrame({"Title": ["Dune"]})

    assert map_columns(raw) is raw


def test_map_columns_warns_when_transform_destination_is_missing(capsys):
    raw = pd.DataFrame({"Title": ["Dune"]})

    result = map_columns(raw, {"Missing": ("new_column", str)})

    assert result.columns.tolist() == ["Title"]
    assert "WARNING: 'new_column' not found in df.columns!" in capsys.readouterr().out


def test_load_sheet_reads_raw_cache_when_workbook_is_none(tmp_path):
    raw = pd.DataFrame([["#", "Title"], ["1", "Dune"]])
    raw.to_pickle(tmp_path / "Cached-raw.pkl")

    result = load_sheet(None, "Cached", "Title", pickle_dir=tmp_path)

    assert result.loc["1", "Title"] == "Dune"
    assert (tmp_path / "Cached.pkl").is_file()


def test_load_sheet_rejects_non_dataframe_workbook_sheet(tmp_path, monkeypatch):
    workbook = Workbook(path=tmp_path / "catalog.xlsx", sheets={}, sha256="digest")
    monkeypatch.setattr(Workbook, "sheet", lambda self, sheet_name: None)

    with pytest.raises(TypeError, match="is not a pandas DataFrame"):
        load_sheet(workbook, "Invalid", "Title", pickle_dir=tmp_path)


def test_inch_to_mm() -> None:
    assert inch_to_mm(Decimal("1")) == Decimal("25.4")


def test_mm_to_inch() -> None:
    assert mm_to_inch(Decimal("25.4")) == Decimal("1")


def test_oz_to_g() -> None:
    assert oz_to_g(Decimal("1")) == Decimal("28.349523125")


def test_g_to_oz() -> None:
    assert g_to_oz(Decimal("28.349523125")) == Decimal("1")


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


def test_prepare_books_without_author_columns_returns_empty_authors(tmp_path):
    raw = pd.DataFrame([["#", "Title"], ["1", "Dune"]])
    workbook = Workbook(
        path=tmp_path / "catalog.xlsx",
        sheets={"Books": raw},
        sha256="digest",
    )

    result = prepare_sheet(workbook, "Books", pickle_dir=tmp_path)

    assert result.loc["1", "_authors"] == []
    assert result.loc["1", "authors"] == ""


def test_prepare_non_book_sheet_without_custom_transform(tmp_path):
    raw = pd.DataFrame([["#", "Title"], ["1", "Chess"]])
    workbook = Workbook(
        path=tmp_path / "catalog.xlsx",
        sheets={"Games": raw},
        sha256="digest",
    )

    result = prepare_sheet(workbook, "Games", pickle_dir=tmp_path)

    assert result.loc["1", "title"] == "Chess"


@pytest.mark.parametrize(
    ("sheet_name", "identity_header", "identity", "media_column", "list_column"),
    [
        ("Movies", "Title", "A Film", "media_format", "_media_format"),
        ("Music", "Album", "An Album", "media_format", "_media_format"),
    ],
)
@pytest.mark.parametrize(
    ("media_value", "expected_formats"),
    [
        ("", []),
        ("DVD", ["DVD"]),
        ("DVD/BLURAY", ["DVD", "BLURAY"]),
    ],
)
def test_prepare_sheets_parse_media_lists(
    tmp_path,
    sheet_name,
    identity_header,
    identity,
    media_column,
    list_column,
    media_value,
    expected_formats,
):
    raw = pd.DataFrame(
        [
            ["#", identity_header, "Media"],
            ["1", identity, media_value],
        ]
    )
    workbook = Workbook(
        path=tmp_path / f"{sheet_name.lower()}.xlsx",
        sheets={sheet_name: raw},
        sha256="digest",
    )

    result = prepare_sheet(workbook, sheet_name, pickle_dir=tmp_path)

    assert result.loc["1", list_column] == expected_formats
    assert result.loc["1", media_column] == (
        "" if not expected_formats else ",".join(f'"{item}"' for item in expected_formats)
    )


def test_prepare_sheet_rejects_unknown_sheet(tmp_path):
    workbook = Workbook(path=Path("unused.xlsx"), sheets={}, sha256="digest")

    with pytest.raises(KeyError, match="Unknown workbook sheet 'Unknown'"):
        prepare_sheet(workbook, "Unknown", pickle_dir=tmp_path)
