"""setup_database.py and submit_order.py with fake connections and clients."""

import json
import re
import struct
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from azure.core.exceptions import ClientAuthenticationError, ResourceNotFoundError

import db
import helpers
import setup_database
import submit_order
from common import DatabaseBusyError

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
ARGS = ["--server", "s.database.windows.net", "--database", "orderdb", "--app-name", "order-func-abc"]


# ---------- setup_database ----------

class FakeCursor:
    """Records every statement. `existing` holds the names the catalog queries find."""

    def __init__(self):
        self.existing = set()
        self.statements = []
        self.rowcount = 0
        self.description = [("name",)]
        self.found = None

    def execute(self, sql, params=()):
        self.statements.append((sql, tuple(params)))
        if sql.startswith("SELECT name FROM sys."):
            self.found = (params[0],) if params[0] in self.existing else None
        return self

    def fetchone(self):
        return self.found

    def run(self, start):
        return [(sql, params) for sql, params in self.statements if sql.startswith(start)]


class FakeConnection:
    def __init__(self, cursor):
        self.fake = cursor

    def cursor(self):
        return self.fake

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


@pytest.fixture
def server(monkeypatch):
    """main() without Azure: a recording cursor behind a fake connect()."""
    cursor = FakeCursor()
    # main() replaces db.connect; monkeypatch puts the real one back afterwards.
    monkeypatch.setattr(db, "connect", db.connect)
    monkeypatch.setattr(setup_database, "access_token", lambda: "token")
    monkeypatch.setattr(setup_database, "connect", lambda server, database, token: FakeConnection(cursor))
    return cursor


def test_token_is_length_prefixed_utf16():
    assert setup_database.token_bytes("ab") == struct.pack("<I", 4) + b"a\x00b\x00"


def test_connect_passes_the_token_and_no_password(monkeypatch):
    calls = []

    class FakePyodbc:
        @staticmethod
        def connect(text, **options):
            calls.append((text, options))
            return type("Connection", (), {})()

    monkeypatch.setitem(sys.modules, "pyodbc", FakePyodbc)

    setup_database.connect("s.database.windows.net", "orderdb", "abc")

    [(text, options)] = calls
    assert "Server=tcp:s.database.windows.net,1433" in text and "Database=orderdb" in text
    assert not re.search(r"PWD|UID|Password|Authentication", text, re.IGNORECASE)
    assert options["attrs_before"] == {1256: setup_database.token_bytes("abc")}
    assert options["autocommit"] is False


def test_creates_everything_in_an_empty_database(server):
    setup_database.main(ARGS)

    tables = [sql.split()[2] for sql, _ in server.run("CREATE TABLE")]
    assert tables == ["Customers", "Products", "Orders", "OrderItems", "Payments"]
    assert server.run("CREATE INDEX IX_Orders_processedAt")
    assert server.run("CREATE USER") == [("CREATE USER [order-func-abc] FROM EXTERNAL PROVIDER", ())]
    assert [sql for sql, _ in server.run("ALTER ROLE")] == [
        "ALTER ROLE db_datareader ADD MEMBER [order-func-abc]",
        "ALTER ROLE db_datawriter ADD MEMBER [order-func-abc]",
    ]


def test_running_again_creates_nothing(server):
    server.existing = {"Customers", "Products", "Orders", "OrderItems", "Payments",
                       "IX_Orders_processedAt", "order-func-abc"}

    setup_database.main(ARGS)

    assert server.run("CREATE ") == []
    assert len(server.run("ALTER ROLE")) == 2


def test_never_touches_orders_or_payments(server):
    setup_database.main(ARGS)

    writes = [sql for sql, _ in server.statements if sql.startswith(("INSERT", "UPDATE", "DELETE", "DROP"))]
    assert writes
    assert all(re.match(r"(INSERT INTO|UPDATE) (Customers|Products)\b", sql) for sql in writes)


def test_app_name_is_quoted():
    assert setup_database.quote_name("a]; DROP TABLE Orders --") == "[a]]; DROP TABLE Orders --]"


def rows(sql):
    with db.transaction() as cursor:
        return db.fetch_all(cursor, sql)


def seed():
    with db.transaction() as cursor:
        setup_database.seed(cursor)


def test_seed_writes_the_test_data(database):
    seed()
    seed()

    assert [r["eligibilityStatus"] for r in rows("SELECT * FROM Customers ORDER BY customerId")] == [
        "ELIGIBLE", "ELIGIBLE", "BLOCKED"]
    products = rows("SELECT * FROM Products ORDER BY productId")
    assert [p["unitPrice"] for p in products] == [Decimal(v) for v in ("25.00", "89.90", "320.00", "150.00")]
    assert [p["availableQuantity"] for p in products] == [100, 50, 20, 1]
    assert [p["reservedQuantity"] for p in products] == [0, 0, 0, 0]


def test_seed_resets_stock_and_keeps_orders(database):
    seed()
    with db.transaction() as cursor:
        cursor.execute("UPDATE Products SET availableQuantity = 0, reservedQuantity = 1, unitPrice = ?",
                       (Decimal("1.00"),))
    helpers.add_order("ORD-1")
    helpers.add_payment("ORD-1")

    seed()

    product = helpers.get_product("P400")
    assert (product["availableQuantity"], product["reservedQuantity"], product["unitPrice"]) == (
        1, 0, Decimal("150.00"))
    assert helpers.get_order("ORD-1") and helpers.get_payment("ORD-1")


def test_values_are_passed_as_parameters(server):
    setup_database.main(ARGS)

    for sql, params in server.run("INSERT") + server.run("UPDATE"):
        assert "'" not in sql and sql.count("?") == len(params)


def test_waits_for_a_paused_database(monkeypatch):
    attempts, waits = [], []

    def setup(app_name):
        attempts.append(app_name)
        if len(attempts) < 3:
            raise DatabaseBusyError("40613")

    monkeypatch.setattr(setup_database, "setup", setup)

    setup_database.setup_with_retries("app", sleep=waits.append)

    assert len(attempts) == 3 and waits == [setup_database.WAIT_SECONDS] * 2


def test_a_database_that_stays_busy_ends_with_a_message(server, monkeypatch):
    def fail(*args):
        raise Exception("08001", "[08001] cannot connect (0)")

    waits = []
    original = setup_database.setup_with_retries
    monkeypatch.setattr(setup_database, "connect", fail)
    monkeypatch.setattr(setup_database, "setup_with_retries", lambda name: original(name, sleep=waits.append))

    with pytest.raises(SystemExit) as error:
        setup_database.main(ARGS)

    assert "cannot connect" in str(error.value.code)
    assert len(waits) == setup_database.ATTEMPTS - 1


def test_sign_in_failure_ends_with_a_message(server, monkeypatch):
    def fail():
        raise ClientAuthenticationError("Please run az login")

    monkeypatch.setattr(setup_database, "access_token", fail)

    with pytest.raises(SystemExit) as error:
        setup_database.main(ARGS)

    assert "az login" in str(error.value.code)
    assert server.statements == []


def test_rejects_connection_string_characters(server):
    with pytest.raises(SystemExit) as error:
        setup_database.main(["--server", "s;PWD=x", "--database", "d", "--app-name", "a"])

    assert "--server" in str(error.value.code)


# ---------- submit_order ----------

class FakeStorage:
    def __init__(self):
        self.blobs = {}
        self.error = None

    def get_blob_client(self, container, name):
        storage = self

        class Client:
            def upload_blob(self, body, overwrite, content_settings):
                if storage.error:
                    raise storage.error
                storage.blobs[container, name] = (body, content_settings.content_type)

        return Client()


@pytest.fixture
def storage_account(monkeypatch):
    fake = FakeStorage()
    monkeypatch.setattr(submit_order, "blob_service", lambda account: fake)
    return fake


def sample(name):
    return SAMPLES / f"{name}.json"


def submit(*args):
    submit_order.main(["--account", "orderdata", *map(str, args)])


def exit_message(*args):
    with pytest.raises(SystemExit) as error:
        submit(*args)
    return str(error.value.code)


@pytest.mark.parametrize("name", ["t1-valid", "t2-malformed"])
def test_uploads_unchanged_bytes_under_a_timestamped_name(storage_account, capsys, name):
    submit(sample(name))

    [((container, blob), (body, content_type))] = storage_account.blobs.items()
    assert container == "orders"
    assert re.fullmatch(rf"incoming/{name}-\d{{8}}T\d{{6}}Z\.json", blob)
    assert (body, content_type) == (sample(name).read_bytes(), "application/json")
    assert f"orderdata/orders/{blob}" in capsys.readouterr().out


def test_uploads_several_files_in_order(storage_account):
    submit(sample("x1-last-unit-b"), sample("x1-last-unit-a"))

    assert [blob.rsplit("-", 1)[0] for _, blob in storage_account.blobs] == [
        "incoming/x1-last-unit-b", "incoming/x1-last-unit-a"]


def test_order_id_replaces_only_the_id(storage_account):
    submit("--order-id", "ORD-9999", sample("t1-valid"))

    [(body, _)] = storage_account.blobs.values()
    original = json.loads(sample("t1-valid").read_text(encoding="utf-8"))
    assert json.loads(body) == {**original, "orderId": "ORD-9999"}


def test_order_id_with_two_files_uploads_nothing(storage_account):
    message = exit_message("--order-id", "ORD-9999", sample("t1-valid"), sample("t5-multiple-products"))

    assert "one file" in message
    assert storage_account.blobs == {}


@pytest.mark.parametrize("body", [b'{"orderId": "ORD-1', b"[1, 2]", b"\xff\xfe"])
def test_order_id_needs_a_json_object(storage_account, tmp_path, body):
    path = tmp_path / "bad.json"
    path.write_bytes(body)

    assert "JSON object" in exit_message("--order-id", "ORD-9999", path)
    assert storage_account.blobs == {}


def test_missing_file_uploads_nothing(storage_account, tmp_path):
    message = exit_message(sample("t1-valid"), tmp_path / "nope.json")

    assert "nope.json" in message
    assert storage_account.blobs == {}


@pytest.mark.parametrize("error", [ResourceNotFoundError("ContainerNotFound"),
                                   ClientAuthenticationError("Please run az login")])
def test_azure_error_exits_with_message(storage_account, error):
    storage_account.error = error

    assert str(error) in exit_message(sample("t1-valid"))


def test_account_must_be_a_name_not_a_url():
    with pytest.raises(SystemExit) as error:
        submit_order.main(["--account", "evil.example/x", str(sample("t1-valid"))])

    assert "--account" in str(error.value.code)
