import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

import etl
from workbook import Workbook


def test_load_sheet_logs_worksheet_job_status_transitions(
    monkeypatch,
    caplog,
):
    workbook = Workbook(path=Path(__file__), sheets={}, sha256="test-sha")
    batch = SimpleNamespace(import_batch_id=31)
    job = SimpleNamespace(
        etl_job_id=8,
        status="failed",
        rows_failed=0,
    )
    session = Mock()
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(
        etl,
        "prepare_sheet",
        Mock(return_value=pd.DataFrame({"updated_on": []})),
    )
    monkeypatch.setattr(etl, "_find_completed_batch_for_sha", Mock(return_value=None))
    monkeypatch.setattr(etl, "_load_previous_updated_on", Mock(return_value={}))
    monkeypatch.setattr(etl, "staging_batch", Mock(return_value=batch))
    monkeypatch.setattr(etl, "etl_job", Mock(return_value=job))
    monkeypatch.setattr(etl, "get_orm", Mock(return_value=object()))
    monkeypatch.setattr(etl, "store_staging", Mock())

    with caplog.at_level(logging.INFO, logger=etl.logger.name):
        etl.load_sheet(workbook, "Books")

    assert "ETL job 8 (batch 31, sheet Books) status changed: failed -> running" in (
        caplog.text
    )
    assert "ETL job 8 (batch 31, sheet Books) status changed: running -> completed" in (
        caplog.text
    )
    assert job.status == "completed"


@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_transition"),
    [
        (None, "completed", "running -> completed"),
        (ValueError("test failure"), "failed", "running -> failed"),
    ],
)
def test_run_import_logs_batch_status_transition(
    monkeypatch,
    caplog,
    failure,
    expected_status: str,
    expected_transition: str,
):
    workbook = Workbook(path=Path("unused.xlsx"), sheets={}, sha256="test-sha")
    batch = SimpleNamespace(
        import_batch_id=42,
        status="running",
        import_completed_at=None,
    )
    session = Mock()
    load_sheet = Mock(side_effect=failure)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "staging_batch", Mock(return_value=batch))
    monkeypatch.setattr(etl, "load_sheet", load_sheet)
    monkeypatch.setattr(etl, "_find_completed_batch_for_sha", Mock(return_value=None))

    with caplog.at_level(logging.INFO, logger=etl.logger.name):
        if failure is None:
            etl.run_import(workbook)
        else:
            with pytest.raises(ValueError, match="test failure"):
                etl.run_import(workbook)

    assert f"Import batch 42 status changed: {expected_transition}" in caplog.text
    assert batch.status == expected_status
    if failure is None:
        assert load_sheet.call_count == 4
        session.commit.assert_called_once()
    else:
        load_sheet.assert_called_once()
        session.rollback.assert_called_once()
        session.commit.assert_called_once()
