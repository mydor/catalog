import hashlib
from dataclasses import FrozenInstanceError
from io import BytesIO
from pathlib import Path

import pandas as pd
import pytest

import workbook as workbook_module
from workbook import Workbook


# Tests for the Workbook class and its methods
def test_read_loads_sheets_and_captures_source_hash(tmp_path):
    # Arrange: create inputs
    source = tmp_path / "catalog.xlsx"
    expected_sheet = pd.DataFrame(
        [["#", "Title"], ["1", "Dune"]],
    )
    expected_sheet.to_excel(source, header=False, index=False)
    original_bytes = source.read_bytes()

    # Act: execute the code
    workbook = Workbook.read(source)

    # Assert: verify the result
    assert workbook.path == source
    assert workbook.sha256 == hashlib.sha256(original_bytes).hexdigest()
    pd.testing.assert_frame_equal(workbook.sheet("Sheet1"), expected_sheet)

    # Act: modify the source file after reading
    source.write_bytes(b"replacement content")

    # Assert: verify that the workbook's hash and sheet data remain unchanged
    assert workbook.sha256 == hashlib.sha256(original_bytes).hexdigest()
    pd.testing.assert_frame_equal(workbook.sheet("Sheet1"), expected_sheet)


# Test that the Workbook.read method hashes the same bytes passed to pandas.read_excel
def test_read_hashes_the_same_bytes_passed_to_pandas(tmp_path, monkeypatch):
    # Arrange: create inputs
    source = tmp_path / "catalog.xlsx"
    original_bytes = b"original workbook bytes"
    source.write_bytes(original_bytes)
    expected_sheets = {"Books": pd.DataFrame({"Title": ["Dune"]})}
    received_options = {}

    # Define a fake read_excel function to capture the arguments passed to it
    def fake_read_excel(file_like, **kwargs):
        # Assert: verify that the file-like object is a BytesIO and contains the original bytes
        assert isinstance(file_like, BytesIO)
        assert file_like.getvalue() == original_bytes
        received_options.update(kwargs)
        source.write_bytes(b"changed during parsing")
        return expected_sheets

    # Use monkeypatch to replace pandas.read_excel with the fake function
    monkeypatch.setattr(workbook_module.pd, "read_excel", fake_read_excel)

    # Act: execute the code
    workbook = Workbook.read(source)

    # Assert: verify the result
    assert workbook.path == source
    assert workbook.sha256 == hashlib.sha256(original_bytes).hexdigest()
    assert workbook.sheet("Books") is expected_sheets["Books"]
    assert received_options == {
        "sheet_name": None,
        "header": None,
        "index_col": None,
        "dtype": str,
    }


# Test that Workbook.read raises a FileNotFoundError for a missing file
def test_read_raises_for_missing_file(tmp_path):
    # Arrange: define a path to a non-existent file
    with pytest.raises(FileNotFoundError):
        Workbook.read(tmp_path / "missing.xlsx")


# Test that Workbook.read propagates exceptions raised by pandas.read_excel
def test_read_propagates_excel_parser_errors(tmp_path, monkeypatch):
    # Arrange: create an invalid Excel file
    source = tmp_path / "invalid.xlsx"
    source.write_bytes(b"not an Excel file")

    # Define a function that raises a ValueError to simulate a parsing error
    def fail_to_parse(*args, **kwargs):
        raise ValueError("invalid workbook")

    # Use monkeypatch to replace pandas.read_excel with the function that raises an error
    monkeypatch.setattr(workbook_module.pd, "read_excel", fail_to_parse)

    # Act & Assert: verify that reading the invalid file raises a ValueError with the expected message
    with pytest.raises(ValueError, match="invalid workbook"):
        Workbook.read(source)


# Test that Workbook.sheet raises a KeyError for an unknown sheet name
def test_sheet_raises_key_error_for_unknown_sheet():
    # Arrange: create a Workbook instance with no sheets
    workbook = Workbook(path=Path("unused.xlsx"), sheets={}, sha256="digest")

    # Act & Assert: verify that requesting an unknown sheet raises a KeyError with the expected message
    with pytest.raises(KeyError, match="Unknown"):
        workbook.sheet("Unknown")


# Test that Workbook.source_uri returns the correct URI for a valid sheet name
def test_source_uri_uses_resolved_path_and_sheet_name(tmp_path):
    # Arrange: create a Workbook instance with a valid source file
    source = tmp_path / "catalog.xlsx"
    source.touch()
    workbook = Workbook(path=source, sheets={}, sha256="digest")

    # Act & Assert: verify that the source_uri method returns the expected URI for the "Books" sheet
    assert workbook.source_uri("Books") == f"{source.resolve().as_uri()}#Books"


# Test that Workbook.source_uri raises a FileNotFoundError for a missing source file
def test_source_uri_raises_for_missing_source_file(tmp_path):
    # Arrange: create a Workbook instance with a non-existent source file
    workbook = Workbook(
        path=tmp_path / "missing.xlsx",
        sheets={},
        sha256="digest",
    )

    # Act & Assert: verify that calling source_uri raises a FileNotFoundError
    with pytest.raises(FileNotFoundError):
        workbook.source_uri("Books")


# Test that the Workbook class is immutable and raises FrozenInstanceError when attempting to modify attributes
def test_workbook_metadata_is_immutable():
    # Arrange: create a Workbook instance
    workbook = Workbook(path=Path("unused.xlsx"), sheets={}, sha256="digest")

    # Act & Assert: verify that attempting to modify the sha256 attribute raises a FrozenInstanceError
    with pytest.raises(FrozenInstanceError):
        workbook.sha256 = "changed"  # pyright: ignore[reportAttributeAccessIssue]

    # Act & Assert: verify that attempting to modify the path attribute raises a FrozenInstanceError
    with pytest.raises(FrozenInstanceError):
        workbook.path = None  # pyright: ignore[reportAttributeAccessIssue]


# Test that the Workbook class is hashable and can be used as a key in dictionaries or sets
def test_workbook_is_hashable_for_cached_call_arguments():
    # Arrange: create a Workbook instance
    workbook = Workbook(path=Path("unused.xlsx"), sheets={}, sha256="digest")

    # Act & Assert: verify that the hash of the workbook instance is an integer
    assert isinstance(hash(workbook), int)
