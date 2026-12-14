import hashlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pandas as pd


@dataclass(frozen=True, eq=False)
class Workbook:
    """
    Represents an Excel workbook loaded from a file, including its path, all sheets as DataFrames, and the file's SHA-256 hash.

    Attributes:
        path (Path): The path to the Excel file.
        sheets (dict[str, pd.DataFrame]): A dictionary mapping sheet names to their DataFrames.
        sha256 (str): The SHA-256 hash of the file contents.
    """

    path: Path
    sheets: dict[str, pd.DataFrame]
    sha256: str

    @classmethod
    def read(cls, path: str | Path) -> "Workbook":
        """
        Reads an Excel workbook from the given file path and returns a Workbook instance.

        Args:
            path (str | Path): The path to the Excel file to read.

        Returns:
            Workbook: An instance of Workbook containing the file path, a dictionary of sheet names to DataFrames, and the file's SHA-256 hash.
        """
        path = Path(path)
        contents = path.read_bytes()
        sheets = pd.read_excel(
            BytesIO(contents),
            sheet_name=None,
            header=None,
            index_col=None,
            dtype=str,
        )
        return cls(
            path=path,
            sheets=sheets,
            sha256=hashlib.sha256(contents).hexdigest(),
        )

    def sheet(self, sheet_name: str) -> pd.DataFrame:
        """
        Returns the DataFrame corresponding to the specified sheet name.

        Args:
            sheet_name (str): The name of the sheet to retrieve.

        Returns:
            pd.DataFrame: The DataFrame containing the data from the specified sheet.
        """
        return self.sheets[sheet_name]

    def source_uri(self, sheet_name: str) -> str:
        """
        Returns the URI for the specified sheet within the workbook.

        Args:
            sheet_name (str): The name of the sheet for which to create a URI.

        Returns:
            str: The URI for the specified sheet.
        """
        return f"{self.path.resolve(strict=True).as_uri()}#{sheet_name}"
