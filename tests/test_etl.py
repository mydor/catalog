import logging
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pandas as pd
import pytest

import etl
from workbook import Workbook


class FakeColumn:
    def __init__(self, name: str):
        self.name = name

    def __eq__( # pyright: ignore[reportIncompatibleMethodOverride]  # fmt: skip
        self, value: object
    ) -> tuple[str, object]:
        return self.name, value


class FakeStatement:
    def __init__(self, orm: type):
        self.orm = orm
        self.conditions: list[tuple[str, object]] = []

    def where(self, condition: tuple[str, object]) -> "FakeStatement":
        self.conditions.append(condition)
        return self


def install_fake_select(monkeypatch: pytest.MonkeyPatch) -> list[FakeStatement]:
    statements: list[FakeStatement] = []

    def select(orm: type) -> FakeStatement:
        statement = FakeStatement(orm)
        statements.append(statement)
        return statement

    monkeypatch.setattr(etl.sqlalchemy, "select", select)
    return statements


def test_get_orm_resolves_dotted_table_name(monkeypatch):
    orm = object()
    monkeypatch.setattr(
        etl,
        "Base",
        SimpleNamespace(classes=SimpleNamespace(staging_stg_books=orm)),
    )
    db_connect = Mock()
    monkeypatch.setattr(etl, "db_connect", db_connect)

    assert etl.get_orm("staging.stg_books") is orm
    db_connect.assert_called_once_with()


def test_get_orm_requires_database_reflection(monkeypatch):
    monkeypatch.setattr(etl, "Base", None)
    monkeypatch.setattr(etl, "db_connect", lambda: None)

    with pytest.raises(RuntimeError, match="Database not connected"):
        etl.get_orm("staging.stg_books")


def test_db_connect_returns_when_session_already_exists(monkeypatch):
    monkeypatch.setattr(etl, "db_session", object())
    create_engine = Mock(side_effect=AssertionError("engine should not be recreated"))
    monkeypatch.setattr(etl.sqlalchemy, "create_engine", create_engine)

    etl.db_connect()

    create_engine.assert_not_called()


def test_db_connect_reflects_schemas_and_initializes_session(monkeypatch):
    engine = object()
    session = object()
    app_user = object()
    reflected: list[tuple[object, str]] = []
    created_engines: list[tuple[object, dict[str, object]]] = []

    class FakeMetadata:
        def reflect(self, *, bind: object, schema: str) -> None:
            reflected.append((bind, schema))

    class FakeAutomapBase:
        classes = SimpleNamespace(users_app_user=app_user)

        def prepare(self, **kwargs: object) -> None:
            self.classname_for_table = kwargs["classname_for_table"]

    automap_base = FakeAutomapBase()
    monkeypatch.setattr(etl, "Base", None)
    monkeypatch.setattr(etl, "db_session", None)
    monkeypatch.setattr(etl, "AppUser", None)
    monkeypatch.setenv("DB_USER", "test-user")
    monkeypatch.setenv("DB_PASS", "test-pass")
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("DB_PORT", "5432")
    monkeypatch.setenv("DB_NAME", "test-catalog")
    monkeypatch.setattr(
        etl.sqlalchemy,
        "create_engine",
        lambda url, **kwargs: (created_engines.append((url, kwargs)) or engine),
    )
    monkeypatch.setattr(
        etl.sqlalchemy,
        "inspect",
        lambda value: SimpleNamespace(get_schema_names=lambda: ["public", "staging"]),
    )
    monkeypatch.setattr(etl.sqlalchemy, "MetaData", FakeMetadata)
    monkeypatch.setattr(
        etl.sqlalchemy.ext.automap,
        "automap_base",
        lambda metadata: automap_base,
    )
    monkeypatch.setattr(
        etl.sqlalchemy.orm,
        "sessionmaker",
        lambda bind: lambda: session,
    )
    monkeypatch.setitem(etl.pg.base.ischema_names, "vector", etl.Vector)

    etl.db_connect()

    assert etl.db_session is session
    assert etl.AppUser is app_user
    assert reflected == [(engine, "public"), (engine, "staging")]
    assert created_engines[0][1] == {
        "pool_size": 20,
        "max_overflow": 20,
        "echo": False,
        "isolation_level": "READ COMMITTED",
    }

    classname_for_table = automap_base.classname_for_table
    assert classname_for_table(
        None, "import_batch", SimpleNamespace(schema="staging")
    ) == ( # pyright: ignore[reportCallIssue]  # fmt: skip
        "staging_import_batch"
    )
    assert (
        classname_for_table(None, "users", SimpleNamespace(schema=None)) # pyright: ignore[reportCallIssue]  # fmt: skip
        == "users"
    )


def test_logit_supports_bare_and_configured_decorators(caplog):
    @etl.logit
    def increment(value: int) -> int:
        return value + 1

    def double(value: int) -> int:
        return value * 2

    wrapped_double = etl.logit(level=logging.INFO)(double)

    assert increment(2) == 3
    assert increment.__name__ == "increment"
    with caplog.at_level(logging.INFO, logger=etl.logger.name):
        assert wrapped_double(4) == 8
    assert "Calling double(4) => 8" in caplog.text


def test_etl_job_creates_and_commits_missing_job(monkeypatch, caplog):
    class JobORM:
        import_batch_id = FakeColumn("import_batch_id")
        job_name = FakeColumn("job_name")
        phase = FakeColumn("phase")

        def __init__(self, **values: object):
            self.etl_job_id = 52
            self.__dict__.update(values)

    session = Mock()
    session.scalars.return_value.first.return_value = None
    statements = install_fake_select(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: JobORM)

    with caplog.at_level(logging.INFO, logger=etl.logger.name):
        job = etl.etl_job("Books", batch_id=9)

    assert isinstance(job, JobORM)
    assert job.import_batch_id == 9 # pyright: ignore[reportAssertAlwaysTrue]  # fmt: skip
    assert job.job_name == "Books" # pyright: ignore[reportAssertAlwaysTrue]  # fmt: skip
    assert job.status == "pending" # pyright: ignore[reportAttributeAccessIssue]  # fmt: skip
    assert (
        job.rows_processed == job.rows_loaded == job.rows_failed == 0 # pyright: ignore[reportAttributeAccessIssue]  # fmt: skip
    )
    assert statements[0].conditions == [
        ("import_batch_id", 9),
        ("job_name", "Books"),
        ("phase", "stage"),
    ]
    session.add.assert_called_once_with(job)
    session.flush.assert_called_once_with()
    session.commit.assert_called_once_with()
    assert "Created ETL job id 52 for Books with status pending" in caplog.text


def test_etl_job_returns_existing_job_without_inserting(monkeypatch):
    class JobORM:
        import_batch_id = FakeColumn("import_batch_id")
        job_name = FakeColumn("job_name")
        phase = FakeColumn("phase")

    existing_job = SimpleNamespace(etl_job_id=81)
    session = Mock()
    session.scalars.return_value.first.return_value = existing_job
    install_fake_select(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: JobORM)

    assert etl.etl_job("Games", batch_id=12) is existing_job
    session.add.assert_not_called()
    session.flush.assert_not_called()
    session.commit.assert_not_called()


def test_staging_batch_creates_a_new_batch_without_implicit_resume(
    monkeypatch,
    tmp_path,
):
    class BatchORM:
        source_filename = FakeColumn("source_filename")

        def __init__(self, **values: object):
            self.import_batch_id = 23
            self.__dict__.update(values)

    source = tmp_path / "catalog.xlsx"
    source.touch()
    workbook = Workbook(path=source, sheets={}, sha256="digest")
    session = Mock()
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: BatchORM)
    monkeypatch.setattr(etl, "get_primary_fqdn", lambda: "etl.example.test")
    monkeypatch.setattr(etl, "get_primary_ip", lambda: "192.0.2.2")

    batch = etl.staging_batch(workbook, "Books", user_id=4)
    second_batch = etl.staging_batch(workbook, "Books", user_id=4)

    assert batch is not second_batch
    assert batch.user_id == 4 # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    assert (
        batch.source_filename == source.resolve().as_uri() # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert (
        batch.source_sha256 == "digest" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert (
        batch.source_host == "etl.example.test" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert batch.source_ip == "192.0.2.2" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    session.scalars.assert_not_called()
    assert session.add.call_count == 2
    assert session.flush.call_count == 2
    assert session.commit.call_count == 2


def test_staging_batch_resumes_an_explicitly_requested_batch(monkeypatch, tmp_path):
    class BatchORM:
        source_filename = FakeColumn("source_filename")
        import_batch_id = FakeColumn("import_batch_id")

    source = tmp_path / "catalog.xlsx"
    source.touch()
    workbook = Workbook(path=source, sheets={}, sha256="digest")
    existing_batch = SimpleNamespace(
        import_batch_id=24,
        source_filename=source.resolve().as_uri(),
        source_sha256="digest",
        source_host="old-host",
        source_ip="old-ip",
        import_started_at=None,
        import_completed_at=None,
        status="failed",
    )
    session = Mock()
    session.scalars.return_value.first.return_value = existing_batch
    install_fake_select(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: BatchORM)
    monkeypatch.setattr(etl, "get_primary_fqdn", lambda: "new-host")
    monkeypatch.setattr(etl, "get_primary_ip", lambda: "192.0.2.3")

    result = etl.staging_batch(
        workbook,
        "Books",
        user_id=4,
        batch_id=24,
    )

    assert result is existing_batch
    assert (
        result.source_host == "new-host" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert (
        result.source_ip == "192.0.2.3" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert result.import_started_at is None # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    assert result.status == "running" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    session.add.assert_not_called()
    session.commit.assert_called_once_with()


def test_find_completed_batch_for_sha_uses_content_hash_and_status(monkeypatch):
    class BatchORM:
        source_sha256 = FakeColumn("source_sha256")
        status = FakeColumn("status")

    completed_batch = SimpleNamespace(import_batch_id=34)
    session = Mock()
    session.scalars.return_value.first.return_value = completed_batch
    statements = install_fake_select(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: BatchORM)

    result = etl._find_completed_batch_for_sha(
        Workbook(path=Path("unused.xlsx"), sheets={}, sha256="same-content")
    )

    assert result is completed_batch
    assert statements[0].conditions == [
        ("source_sha256", "same-content"),
        ("status", "completed"),
    ]


def test_build_raw_record_applies_raw_override_and_adds_index():
    row_data = {
        "title": "Dune",
        "authors": '"Frank Herbert","F. H."',
        "_authors": ["Frank Herbert", "F. H."],
    }

    result = etl.build_raw_record(row_data, row_index="7")

    assert result == {
        "title": "Dune",
        "authors": ["Frank Herbert", "F. H."],
        "idx": "7",
    }
    assert row_data["_authors"] == ["Frank Herbert", "F. H."]


def install_fake_staging_insert(monkeypatch):
    class FakeInsert:
        def __init__(self):
            self.records: list[dict[str, object]] = []

        def values(self, records: list[dict[str, object]]) -> "FakeInsert":
            self.records = records
            return self

        def on_conflict_do_nothing(self, **kwargs: object) -> "FakeInsert":
            self.conflict_kwargs = kwargs
            return self

        def returning(self, *columns: object) -> "FakeInsert":
            self.returning_columns = columns
            return self

    insert = FakeInsert()
    table = etl.sqlalchemy.Table(
        "stg_books",
        etl.sqlalchemy.MetaData(),
        etl.sqlalchemy.Column("stg_book_id", etl.sqlalchemy.Integer, primary_key=True),
        etl.sqlalchemy.Column("title", etl.sqlalchemy.String),
        etl.sqlalchemy.Column("authors", etl.sqlalchemy.String),
        etl.sqlalchemy.Column("rating", etl.sqlalchemy.String),
        etl.sqlalchemy.Column("import_batch_id", etl.sqlalchemy.Integer),
        etl.sqlalchemy.Column("source_row_number", etl.sqlalchemy.Integer),
        etl.sqlalchemy.Column("raw_record", etl.sqlalchemy.JSON),
        schema="staging",
    )
    monkeypatch.setattr(
        etl.sqlalchemy,
        "inspect",
        lambda orm: SimpleNamespace(
            column_attrs=[
                SimpleNamespace(key=name) for name in ("title", "authors", "rating")
            ],
            local_table=table,
        ),
    )
    monkeypatch.setattr(etl.pg, "insert", lambda orm: insert)
    return insert, table


def test_store_staging_logs_total_worksheet_rows_without_changing_job_counts(
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.INFO, logger=etl.logger.name)
    session = Mock()
    session.execute.side_effect = [
        SimpleNamespace(all=lambda: [(1,)]),
        [],
    ]
    insert, table = install_fake_staging_insert(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    df = pd.DataFrame(
        {
            "title": ["Dune"],
            "authors": ['"Frank Herbert"'],
            "_authors": [["Frank Herbert"]],
            "rating": [float("nan")],
        },
        index=pd.Index([7], name="#"),
    )
    job = SimpleNamespace(rows_processed=0, rows_loaded=0)

    result = etl.store_staging(
        df,
        orm=object, # pyright: ignore[reportArgumentType]  # fmt: skip
        batch_id=16,
        job=job,
        worksheet_rows_examined=3,
    )

    assert insert.records == [
        {
            "title": "Dune",
            "authors": '"Frank Herbert"',
            "rating": None,
            "import_batch_id": 16,
            "source_row_number": 7,
            "raw_record": {
                "title": "Dune",
                "authors": ["Frank Herbert"],
                "rating": None,
                "idx": 7,
            },
        },
    ]
    assert insert.conflict_kwargs == {
        "index_elements": [
            table.c.import_batch_id,
            table.c.source_row_number,
        ]
    }
    assert insert.returning_columns
    assert session.execute.call_args_list[0].args == (insert,)
    assert result == (1, 1)
    assert job.rows_processed == 1
    assert job.rows_loaded == 1
    assert session.execute.call_count == 2
    session.commit.assert_called_once_with()
    assert "Staging complete: examined=3 inserted=1" in caplog.text


def test_store_staging_does_not_count_conflict_as_insert(monkeypatch):
    session = Mock()
    session.execute.side_effect = [
        SimpleNamespace(all=lambda: []),
        [
            SimpleNamespace(
                _mapping={
                    "source_row_number": 7,
                    "raw_record": {"title": "Dune", "idx": 7},
                }
            )
        ],
    ]
    install_fake_staging_insert(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    df = pd.DataFrame({"title": ["Dune"]}, index=pd.Index([7], name="#"))

    result = etl.store_staging(
        df,
        orm=object, # pyright: ignore[reportArgumentType]  # fmt: skip
        batch_id=16,
    )

    assert result == (1, 0)
    assert session.execute.call_count == 2
    session.commit.assert_called_once_with()


def test_filter_new_or_updated_rows_keeps_new_and_modified_rows():
    df = pd.DataFrame(
        {
            "title": ["same", "changed", "new"],
            "updated_on": ["2025-01-01", "2025-02-01", ""],
        },
        index=pd.Index([1, 2, 3], name="#"),
    )

    result = etl._filter_new_or_updated_rows(
        df,
        {1: "2025-01-01", 2: "2025-01-01"},
    )

    assert result.index.tolist() == [2, 3]
    assert result["title"].tolist() == ["changed", "new"]


def test_filter_new_or_updated_rows_returns_empty_when_updates_match():
    df = pd.DataFrame(
        {"updated_on": ["2025-01-01"]},
        index=pd.Index([1], name="#"),
    )

    result = etl._filter_new_or_updated_rows(df, {1: "2025-01-01"})

    assert result.empty
    assert result.columns.tolist() == ["updated_on"]


def test_load_previous_updated_on_uses_latest_completed_batch(monkeypatch):
    engine = etl.sqlalchemy.create_engine("sqlite://")
    metadata = etl.sqlalchemy.MetaData()
    batch_table = etl.sqlalchemy.Table(
        "import_batch",
        metadata,
        etl.sqlalchemy.Column("import_batch_id", etl.sqlalchemy.Integer, primary_key=True),
        etl.sqlalchemy.Column("source_filename", etl.sqlalchemy.String),
        etl.sqlalchemy.Column("status", etl.sqlalchemy.String),
        etl.sqlalchemy.Column("import_completed_at", etl.sqlalchemy.DateTime),
    )
    staging_table = etl.sqlalchemy.Table(
        "stg_books",
        metadata,
        etl.sqlalchemy.Column("import_batch_id", etl.sqlalchemy.Integer),
        etl.sqlalchemy.Column("source_row_number", etl.sqlalchemy.Integer),
        etl.sqlalchemy.Column("updated_on", etl.sqlalchemy.String),
    )
    metadata.create_all(engine)
    source_uri = "file:///catalog.xlsx"
    with engine.begin() as connection:
        connection.execute(
            batch_table.insert(),
            [
                {
                    "import_batch_id": 1,
                    "source_filename": source_uri,
                    "status": "completed",
                    "import_completed_at": datetime(2025, 1, 1),
                },
                {
                    "import_batch_id": 2,
                    "source_filename": source_uri,
                    "status": "completed",
                    "import_completed_at": datetime(2025, 2, 1),
                },
                {
                    "import_batch_id": 3,
                    "source_filename": source_uri,
                    "status": "failed",
                    "import_completed_at": datetime(2025, 3, 1),
                },
            ],
        )
        connection.execute(
            staging_table.insert(),
            [
                {
                    "import_batch_id": 1,
                    "source_row_number": 1,
                    "updated_on": "old",
                },
                {
                    "import_batch_id": 1,
                    "source_row_number": 2,
                    "updated_on": "unchanged",
                },
                {
                    "import_batch_id": 2,
                    "source_row_number": 1,
                    "updated_on": "new",
                },
                {
                    "import_batch_id": 3,
                    "source_row_number": 3,
                    "updated_on": "failed",
                },
            ],
        )

    staging_orm = object()
    batch_orm = object()
    tables = {staging_orm: staging_table, batch_orm: batch_table}
    session = etl.sqlalchemy.orm.Session(engine)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(
        etl,
        "get_orm",
        lambda name: (
            staging_orm if name == "staging.stg_books" else batch_orm
        ),
    )
    monkeypatch.setattr(
        etl.sqlalchemy,
        "inspect",
        lambda orm: SimpleNamespace(local_table=tables[orm]),
    )

    try:
        result = etl._load_previous_updated_on("Books", source_uri)
    finally:
        session.close()
        engine.dispose()

    assert result == {1: "new", 2: "unchanged"}


def test_run_import_skips_already_completed_workbook_hash(monkeypatch):
    workbook = Workbook(path=Path("unused.xlsx"), sheets={}, sha256="unchanged-sha")
    completed_batch = SimpleNamespace(import_batch_id=17)
    session = Mock()
    staging_batch = Mock()
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(
        etl,
        "_find_completed_batch_for_sha",
        Mock(return_value=completed_batch),
    )
    monkeypatch.setattr(etl, "staging_batch", staging_batch)

    etl.run_import(workbook)

    staging_batch.assert_not_called()
    session.commit.assert_not_called()


def test_load_sheet_skips_already_completed_workbook_hash(monkeypatch):
    workbook = Workbook(path=Path("unused.xlsx"), sheets={}, sha256="unchanged-sha")
    session = Mock()
    completed_batch = SimpleNamespace(import_batch_id=18)
    prepare = Mock()
    create_batch = Mock()
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "prepare_sheet", prepare)
    monkeypatch.setattr(etl, "staging_batch", create_batch)
    monkeypatch.setattr(
        etl,
        "_find_completed_batch_for_sha",
        Mock(return_value=completed_batch),
    )

    etl.load_sheet(workbook, "Books")

    prepare.assert_not_called()
    create_batch.assert_not_called()
    session.commit.assert_not_called()


def test_load_sheet_prepares_and_stores_sheet(monkeypatch, tmp_path):
    source = tmp_path / "catalog.xlsx"
    source.touch()
    workbook = Workbook(path=source, sheets={}, sha256="digest")
    df = pd.DataFrame(
        {
            "title": ["same", "changed", "new"],
            "updated_on": ["2025-01-01", "2025-02-01", ""],
        },
        index=pd.Index([1, 2, 3], name="#"),
    )
    batch = SimpleNamespace(import_batch_id=19)
    orm = object()
    prepare = Mock(return_value=df)
    get_batch = Mock(return_value=batch)
    get_orm = Mock(return_value=orm)
    store = Mock()
    job = SimpleNamespace(
        etl_job_id=20,
        status="pending",
        rows_failed=0,
    )
    session = Mock()
    monkeypatch.setattr(etl, "prepare_sheet", prepare)
    monkeypatch.setattr(etl, "_find_completed_batch_for_sha", Mock(return_value=None))
    monkeypatch.setattr(
        etl,
        "_load_previous_updated_on",
        Mock(return_value={1: "2025-01-01", 2: "2025-01-01"}),
    )
    monkeypatch.setattr(etl, "staging_batch", get_batch)
    monkeypatch.setattr(etl, "etl_job", Mock(return_value=job))
    monkeypatch.setattr(etl, "get_orm", get_orm)
    monkeypatch.setattr(etl, "store_staging", store)
    monkeypatch.setattr(etl, "db_session", session)

    etl.load_sheet(workbook, "Books") # pyright: ignore[reportArgumentType]  # fmt: skip

    prepare.assert_called_once_with(
        workbook,
        "Books",
        pickle_dir=etl.PICKLE_DIR,
    )
    get_batch.assert_called_once_with(
        workbook=workbook,
        sheet_name="Books",
        user_id=1,
        batch_id=None,
    )
    get_orm.assert_called_once_with("staging.stg_books")
    store.assert_called_once()
    assert store.call_args.kwargs["df"].equals(df.loc[[2, 3]])
    assert store.call_args.kwargs["orm"] is orm
    assert store.call_args.kwargs["batch_id"] == 19
    assert store.call_args.kwargs["job"] is job
    assert store.call_args.kwargs["worksheet_rows_examined"] == 3
    assert job.status == "completed"
    assert session.commit.call_count == 2


@pytest.mark.parametrize(
    ("connect_error", "expected_ip"),
    [
        (None, "192.0.2.4"),
        (OSError("no route"), "127.0.0.1"),
    ],
)
def test_get_primary_ip_returns_address_and_closes_socket(
    monkeypatch,
    connect_error: Exception | None,
    expected_ip: str,
):
    fake_socket = Mock()
    fake_socket.getsockname.return_value = ("192.0.2.4", 12345)
    fake_socket.connect.side_effect = connect_error
    socket_factory = Mock(return_value=fake_socket)
    monkeypatch.setattr(etl.socket, "socket", socket_factory)

    assert etl.get_primary_ip() == expected_ip
    assert etl.get_primary_ip() == expected_ip

    assert socket_factory.call_count == 2
    assert socket_factory.call_args_list == [
        ((etl.socket.AF_INET, etl.socket.SOCK_DGRAM), {}),
        ((etl.socket.AF_INET, etl.socket.SOCK_DGRAM), {}),
    ]
    assert fake_socket.connect.call_count == 2
    assert fake_socket.connect.call_args_list == [
        call(("10.254.254.254", 1)),
        call(("10.254.254.254", 1)),
    ]
    assert fake_socket.close.call_count == 2


def test_get_primary_fqdn_resolves_again_on_each_call(monkeypatch):
    get_ip = Mock(return_value="192.0.2.5")
    get_fqdn = Mock(return_value="etl.example.test")
    monkeypatch.setattr(etl, "get_primary_ip", get_ip)
    monkeypatch.setattr(etl.socket, "getfqdn", get_fqdn)

    assert etl.get_primary_fqdn() == "etl.example.test"
    assert etl.get_primary_fqdn() == "etl.example.test"

    assert get_ip.call_count == 2
    assert get_fqdn.call_args_list == [
        call("192.0.2.5"),
        call("192.0.2.5"),
    ]


@pytest.mark.parametrize(
    "excel_file",
    ["missing.xlsx", "/tmp"],
    ids=["nonexistent-file", "directory"],
)
def test_main_rejects_non_file_excel_arguments(monkeypatch, tmp_path, excel_file):
    source = tmp_path / excel_file if excel_file == "missing.xlsx" else Path(excel_file)
    monkeypatch.setattr(etl, "EXCEL_FILE", None)
    monkeypatch.setattr(
        etl.argparse.ArgumentParser,
        "parse_args",
        lambda self: SimpleNamespace(
            resume_batch_id=None,
            excel_file=str(source),
        ),
    )

    with pytest.raises(FileNotFoundError, match="Excel file not found"):
        etl.main()


@pytest.mark.filterwarnings(
    r"ignore:Data Validation extension is not supported and will be removed:"
    r"UserWarning:openpyxl\.worksheet\._reader"
)
def test_main_reads_workbook_from_excel_file_environment(
    monkeypatch,
    tmp_path,
):
    excel_file = os.getenv("EXCEL_FILE")
    if not excel_file or not Path(excel_file).is_file():
        pytest.skip("EXCEL_FILE must point to a readable workbook")

    run_import = Mock()
    monkeypatch.setattr(etl, "EXCEL_FILE", excel_file)
    monkeypatch.setattr(etl, "PICKLE_DIR", tmp_path)
    monkeypatch.setattr(etl.pd, "set_option", Mock())
    monkeypatch.setattr(etl, "run_import", run_import)
    monkeypatch.setattr(
        etl.argparse.ArgumentParser,
        "parse_args",
        lambda self: SimpleNamespace(
            resume_batch_id=None,
            excel_file=None,
        ),
    )

    etl.main()

    workbook = run_import.call_args.args[0]
    assert isinstance(workbook, Workbook)
    assert workbook.path == Path(excel_file)
    assert (tmp_path / "workbook.pkl").is_file()
    run_import.assert_called_once_with(workbook, resume_batch_id=None)
