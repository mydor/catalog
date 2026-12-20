"""Opt-in integration tests; set TEST_DATABASE_URL to a dedicated test database.

Each test creates and drops a uniquely named schema, leaving other schemas
untouched.
"""

import logging
import os
import uuid
from types import SimpleNamespace

import pandas as pd
import pytest
import sqlalchemy
from sqlalchemy.dialects.postgresql import JSONB

import etl
from workbook import Workbook

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Set TEST_DATABASE_URL to run PostgreSQL integration tests",
)


@pytest.fixture
def postgres_etl(monkeypatch):
    if not TEST_DATABASE_URL:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")

    engine = sqlalchemy.create_engine(TEST_DATABASE_URL)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.skip("TEST_DATABASE_URL must point to PostgreSQL")

    schema = f"etl_test_{uuid.uuid4().hex}"
    session = None
    schema_created = False

    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        schema_created = True

        Base = sqlalchemy.orm.declarative_base() # pyright: ignore[reportAttributeAccessIssue]  # fmt: skip

        class ImportBatchORM(Base):
            __tablename__ = "import_batch"
            __table_args__ = {"schema": schema}

            import_batch_id = sqlalchemy.Column(
                sqlalchemy.Integer,
                primary_key=True,
                autoincrement=True,
            )
            user_id = sqlalchemy.Column(sqlalchemy.Integer, nullable=False)
            source_host = sqlalchemy.Column(sqlalchemy.String, nullable=False)
            source_ip = sqlalchemy.Column(sqlalchemy.String, nullable=False)
            source_filename = sqlalchemy.Column(sqlalchemy.String, nullable=False)
            source_sha256 = sqlalchemy.Column(sqlalchemy.String, nullable=False)
            import_started_at = sqlalchemy.Column(
                sqlalchemy.DateTime(timezone=True),
                nullable=False,
            )
            import_completed_at = sqlalchemy.Column(
                sqlalchemy.DateTime(timezone=True),
                nullable=True,
            )
            status = sqlalchemy.Column(sqlalchemy.String, nullable=False)

        class EtlJobORM(Base):
            __tablename__ = "etl_job"
            __table_args__ = {"schema": schema}

            etl_job_id = sqlalchemy.Column(
                sqlalchemy.Integer,
                primary_key=True,
                autoincrement=True,
            )
            import_batch_id = sqlalchemy.Column(sqlalchemy.Integer, nullable=False)
            job_name = sqlalchemy.Column(sqlalchemy.String, nullable=False)
            phase = sqlalchemy.Column(sqlalchemy.String, nullable=True)
            started_at = sqlalchemy.Column(
                sqlalchemy.DateTime(timezone=True),
                nullable=True,
            )
            completed_at = sqlalchemy.Column(
                sqlalchemy.DateTime(timezone=True),
                nullable=True,
            )
            status = sqlalchemy.Column(sqlalchemy.String, nullable=False)
            rows_processed = sqlalchemy.Column(sqlalchemy.Integer, nullable=False)
            rows_loaded = sqlalchemy.Column(sqlalchemy.Integer, nullable=False)
            rows_failed = sqlalchemy.Column(sqlalchemy.Integer, nullable=False)

        class StagingBooksORM(Base):
            __tablename__ = "stg_books"
            __table_args__ = (
                sqlalchemy.UniqueConstraint(
                    "import_batch_id",
                    "source_row_number",
                ),
                {"schema": schema},
            )

            staging_id = sqlalchemy.Column(
                sqlalchemy.Integer,
                primary_key=True,
                autoincrement=True,
            )
            title = sqlalchemy.Column(sqlalchemy.String, nullable=True)
            authors = sqlalchemy.Column(sqlalchemy.String, nullable=True)
            rating = sqlalchemy.Column(sqlalchemy.String, nullable=True)
            import_batch_id = sqlalchemy.Column(sqlalchemy.Integer, nullable=False)
            source_row_number = sqlalchemy.Column(sqlalchemy.Integer, nullable=False)
            raw_record = sqlalchemy.Column(JSONB, nullable=False)

        Base.metadata.create_all(engine)
        session_factory = sqlalchemy.orm.sessionmaker(bind=engine) # pyright: ignore[reportAttributeAccessIssue]  # fmt: skip
        session = session_factory()
        models = SimpleNamespace(
            import_batch=ImportBatchORM,
            etl_job=EtlJobORM,
            staging_books=StagingBooksORM,
        )
        monkeypatch.setattr(
            etl,
            "Base",
            SimpleNamespace(
                classes=SimpleNamespace(
                    staging_import_batch=ImportBatchORM,
                    staging_etl_job=EtlJobORM,
                    staging_stg_books=StagingBooksORM,
                )
            ),
        )
        monkeypatch.setattr(etl, "db_session", session)
        monkeypatch.setattr(etl, "db_connect", lambda: None)
        monkeypatch.setattr(etl, "get_primary_fqdn", lambda: "etl.example.test")
        monkeypatch.setattr(etl, "get_primary_ip", lambda: "192.0.2.9")

        yield SimpleNamespace(engine=engine, session=session, models=models)
    finally:
        if session is not None:
            session.close()
        if schema_created:
            with engine.begin() as connection:
                connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        engine.dispose()


def test_postgres_persists_staging_rows_and_raw_jsonb(postgres_etl):
    df = pd.DataFrame(
        {
            "title": ["Dune"],
            "authors": ['"Frank Herbert"'],
            "_authors": [["Frank Herbert"]],
            "rating": [float("nan")],
        },
        index=pd.Index([7], name="#"),
    )

    assert etl.store_staging(
        df,
        orm=postgres_etl.models.staging_books,
        batch_id=18,
    ) == (1, 1)

    assert etl.store_staging(
        df,
        orm=postgres_etl.models.staging_books,
        batch_id=18,
    ) == (1, 0)

    row = postgres_etl.session.scalar(
        sqlalchemy.select(postgres_etl.models.staging_books)
    )
    assert row.title == "Dune"
    assert row.authors == '"Frank Herbert"'
    assert row.rating is None
    assert row.import_batch_id == 18
    assert row.source_row_number == 7
    assert row.raw_record == {
        "title": "Dune",
        "authors": ["Frank Herbert"],
        "rating": None,
        "idx": 7,
    }


def test_postgres_persists_batches_and_jobs(postgres_etl, tmp_path, caplog):
    source = tmp_path / "catalog.xlsx"
    source.touch()
    workbook = Workbook(path=source, sheets={}, sha256="test-sha256")

    batch = etl.staging_batch(workbook, "Books", user_id=4)
    assert batch is not None
    assert batch.import_batch_id is not None
    assert batch.source_filename == source.resolve().as_uri()
    assert batch.source_sha256 == "test-sha256"

    reloaded_batch = etl.staging_batch(
        workbook,
        "Books",
        user_id=4,
        batch_id=batch.import_batch_id,
    )
    assert reloaded_batch is not None
    assert reloaded_batch.import_batch_id == batch.import_batch_id

    with caplog.at_level(logging.INFO, logger=etl.logger.name):
        job = etl.etl_job("Books", batch_id=batch.import_batch_id)
    reloaded_job = etl.etl_job("Books", batch_id=batch.import_batch_id)

    assert job.etl_job_id is not None # pyright: ignore[reportAttributeAccessIssue]  # fmt: skip
    assert reloaded_job.etl_job_id == job.etl_job_id # pyright: ignore[reportAttributeAccessIssue]  # fmt: skip
    assert job.status == "pending" # pyright: ignore[reportAttributeAccessIssue]  # fmt: skip
    assert job.rows_processed == job.rows_loaded == job.rows_failed == 0 # pyright: ignore[reportAttributeAccessIssue]  # fmt: skip
    assert "Created ETL job id" in caplog.text
