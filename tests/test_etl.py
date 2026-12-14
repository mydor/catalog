import logging
from types import SimpleNamespace
from unittest.mock import Mock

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


@pytest.fixture(autouse=True)
def clear_etl_caches():
    etl.staging_batch.cache_clear()
    etl.get_primary_ip.cache_clear()
    etl.get_primary_fqdn.cache_clear()
    yield
    etl.staging_batch.cache_clear()
    etl.get_primary_ip.cache_clear()
    etl.get_primary_fqdn.cache_clear()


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
        "isolation_level": "REPEATABLE READ",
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


def test_etl_job_creates_and_commits_missing_job(monkeypatch, capsys):
    class JobORM:
        import_batch_id = FakeColumn("import_batch_id")
        job_name = FakeColumn("job_name")

        def __init__(self, **values: object):
            self.etl_job_id = 52
            self.__dict__.update(values)

    session = Mock()
    session.scalars.return_value.first.return_value = None
    statements = install_fake_select(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: JobORM)
    monkeypatch.setattr(etl, "pprint", lambda value: None)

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
    ]
    session.add.assert_called_once_with(job)
    session.commit.assert_called_once_with()
    assert "Added ETL job id: 52" in capsys.readouterr().out


def test_etl_job_returns_existing_job_without_inserting(monkeypatch, capsys):
    class JobORM:
        import_batch_id = FakeColumn("import_batch_id")
        job_name = FakeColumn("job_name")

    existing_job = SimpleNamespace(etl_job_id=81)
    session = Mock()
    session.scalars.return_value.first.return_value = existing_job
    install_fake_select(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: JobORM)
    monkeypatch.setattr(etl, "pprint", lambda value: None)

    assert etl.etl_job("Games", batch_id=12) is existing_job
    session.add.assert_not_called()
    session.commit.assert_not_called()
    assert "Loaded ETL job id: 81" in capsys.readouterr().out


def test_staging_batch_creates_batch_and_caches_result(monkeypatch, tmp_path):
    class BatchORM:
        source_filename = FakeColumn("source_filename")

        def __init__(self, **values: object):
            self.import_batch_id = 23
            self.__dict__.update(values)

    source = tmp_path / "catalog.xlsx"
    source.touch()
    workbook = Workbook(path=source, sheets={}, sha256="digest")
    session = Mock()
    session.scalars.return_value.first.return_value = None
    statements = install_fake_select(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: BatchORM)
    monkeypatch.setattr(etl, "get_primary_fqdn", lambda: "etl.example.test")
    monkeypatch.setattr(etl, "get_primary_ip", lambda: "192.0.2.2")

    batch = etl.staging_batch(workbook, "Books", user_id=4)
    cached_batch = etl.staging_batch(workbook, "Books", user_id=4)

    assert batch is cached_batch
    assert batch.user_id == 4 # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    assert (
        batch.source_filename == f"{source.resolve().as_uri()}#Books" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert (
        batch.source_sha256 == "digest" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert (
        batch.source_host == "etl.example.test" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert batch.source_ip == "192.0.2.2" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    assert statements[0].conditions == [
        ("source_filename", f"{source.resolve().as_uri()}#Books")
    ]
    session.scalars.assert_called_once()
    session.add.assert_called_once_with(batch)
    session.commit.assert_called_once_with()


def test_staging_batch_updates_an_existing_batch(monkeypatch, tmp_path):
    class BatchORM:
        source_filename = FakeColumn("source_filename")

    source = tmp_path / "catalog.xlsx"
    source.touch()
    workbook = Workbook(path=source, sheets={}, sha256="digest")
    existing_batch = SimpleNamespace(
        import_batch_id=24,
        source_host="old-host",
        source_ip="old-ip",
        import_started_at=None,
    )
    session = Mock()
    session.scalars.return_value.first.return_value = existing_batch
    install_fake_select(monkeypatch)
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(etl, "get_orm", lambda name: BatchORM)
    monkeypatch.setattr(etl, "get_primary_fqdn", lambda: "new-host")
    monkeypatch.setattr(etl, "get_primary_ip", lambda: "192.0.2.3")

    result = etl.staging_batch(workbook, "Books", user_id=4)

    assert result is existing_batch
    assert (
        result.source_host == "new-host" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert (
        result.source_ip == "192.0.2.3" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    assert (
        result.import_started_at.name == "now" # pyright: ignore[reportOptionalMemberAccess]  # fmt: skip
    )
    session.add.assert_not_called()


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


def test_store_staging_converts_nulls_and_executes_insert(monkeypatch):
    class FakeInsert:
        def __init__(self):
            self.record: dict[str, object] | None = None

        def values(self, record: dict[str, object]) -> "FakeInsert":
            self.record = record
            return self

        def on_conflict_do_nothing(self) -> "FakeInsert":
            return self

        def returning(self, *columns: object) -> "FakeInsert":
            self.returning_columns = columns
            return self

    session = Mock()
    session.execute.return_value.rowcount = -1
    session.execute.return_value.first.return_value = (1,)
    insert = FakeInsert()
    orm = SimpleNamespace(
        __table__=SimpleNamespace(
            schema="staging",
            name="stg_books",
            primary_key=SimpleNamespace(columns=["staging_id"]),
        )
    )
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(
        etl.sqlalchemy,
        "inspect",
        lambda orm: SimpleNamespace(
            column_attrs=[
                SimpleNamespace(key=name) for name in ("title", "authors", "rating")
            ]
        ),
    )
    monkeypatch.setattr(etl.pg, "insert", lambda orm: insert)
    df = pd.DataFrame(
        {
            "title": ["Dune"],
            "authors": ['"Frank Herbert"'],
            "_authors": [["Frank Herbert"]],
            "rating": [float("nan")],
        },
        index=pd.Index([7], name="#"),
    )

    etl.store_staging(
        df, orm=orm, batch_id=16 # pyright: ignore[reportArgumentType]  # fmt: skip
    )

    assert insert.record == {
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
    }
    assert insert.returning_columns
    session.execute.assert_called_once_with(insert)
    session.commit.assert_called_once_with()


def test_store_staging_does_not_count_conflict_as_insert(monkeypatch, capsys):
    class FakeInsert:
        def values(self, record):
            return self

        def on_conflict_do_nothing(self):
            return self

        def returning(self, *columns):
            return self

    session = Mock()
    session.execute.return_value.rowcount = -1
    session.execute.return_value.first.return_value = None
    orm = SimpleNamespace(
        __table__=SimpleNamespace(
            schema="staging",
            name="stg_books",
            primary_key=SimpleNamespace(columns=["staging_id"]),
        )
    )
    monkeypatch.setattr(etl, "db_connect", lambda: None)
    monkeypatch.setattr(etl, "db_session", session)
    monkeypatch.setattr(
        etl.sqlalchemy,
        "inspect",
        lambda orm: SimpleNamespace(
            column_attrs=[SimpleNamespace(key="title")]
        ),
    )
    monkeypatch.setattr(etl.pg, "insert", lambda orm: FakeInsert())
    df = pd.DataFrame({"title": ["Dune"]}, index=pd.Index([7], name="#"))

    etl.store_staging(df, orm=orm, batch_id=16) # pyright: ignore[reportArgumentType]  # fmt: skip

    assert "Total rows: 1, Inserted rows: 0" in capsys.readouterr().out
    session.execute.assert_called_once()


def test_load_sheet_prepares_and_stores_sheet(monkeypatch):
    workbook = object()
    df = pd.DataFrame({"title": ["Dune"]})
    batch = SimpleNamespace(import_batch_id=19)
    orm = object()
    prepare = Mock(return_value=df)
    get_batch = Mock(return_value=batch)
    get_orm = Mock(return_value=orm)
    store = Mock()
    monkeypatch.setattr(etl, "prepare_sheet", prepare)
    monkeypatch.setattr(etl, "staging_batch", get_batch)
    monkeypatch.setattr(etl, "get_orm", get_orm)
    monkeypatch.setattr(etl, "store_staging", store)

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
    )
    get_orm.assert_called_once_with("staging.stg_books")
    store.assert_called_once_with(df=df, orm=orm, batch_id=19)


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

    socket_factory.assert_called_once_with(etl.socket.AF_INET, etl.socket.SOCK_DGRAM)
    fake_socket.connect.assert_called_once_with(("10.254.254.254", 1))
    fake_socket.close.assert_called_once_with()


def test_get_primary_fqdn_uses_primary_ip_and_caches_result(monkeypatch):
    get_ip = Mock(return_value="192.0.2.5")
    get_fqdn = Mock(return_value="etl.example.test")
    monkeypatch.setattr(etl, "get_primary_ip", get_ip)
    monkeypatch.setattr(etl.socket, "getfqdn", get_fqdn)

    assert etl.get_primary_fqdn() == "etl.example.test"
    assert etl.get_primary_fqdn() == "etl.example.test"

    get_ip.assert_called_once_with()
    get_fqdn.assert_called_once_with("192.0.2.5")


def test_main_reads_workbook_saves_pickle_and_loads_all_sheets(monkeypatch, tmp_path):
    workbook = object()
    read_workbook = Mock(return_value=workbook)
    dump = Mock()
    set_option = Mock()
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        etl,
        "workbook_module",
        SimpleNamespace(Workbook=SimpleNamespace(read=read_workbook)),
    )
    monkeypatch.setattr(etl, "PICKLE_DIR", tmp_path)
    monkeypatch.setattr(etl.pickle, "dump", dump)
    monkeypatch.setattr(etl.pd, "set_option", set_option)
    load_sheet = Mock(
        side_effect=lambda workbook, sheet_name: calls.append((workbook, sheet_name))
    )
    monkeypatch.setattr(etl, "load_sheet", load_sheet)

    etl.main()

    read_workbook.assert_called_once_with(etl.EXCEL_FILE)
    assert dump.call_count == 1
    assert dump.call_args.args[0] is workbook
    assert dump.call_args.args[1].closed
    assert set_option.call_count == 3
    assert calls == [
        (workbook, "Books"),
        (workbook, "Games"),
        (workbook, "Movies"),
        (workbook, "Music"),
    ]
