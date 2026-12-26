"""The `database` and `blobs` fixtures: no Azure account, server or network needed."""

import os
import re
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from azure.core.exceptions import ResourceNotFoundError

import db
import storage

SCHEMA = (Path(__file__).parent.parent / "sql" / "schema.sql").read_text(encoding="utf-8")
# Children first, so that foreign keys allow the deletes.
TABLES = ("OrderItems", "Payments", "Orders", "Products", "Customers")
CENT = Decimal("0.01")

# SQLite has no decimal or time types, so convert on the way in and out.
sqlite3.register_adapter(Decimal, float)
sqlite3.register_adapter(datetime, lambda value: value.isoformat(" ", "seconds"))
sqlite3.register_converter("DECIMAL_REAL", lambda data: Decimal(data.decode()).quantize(CENT))
sqlite3.register_converter("DATETIME2", lambda data: datetime.fromisoformat(data.decode()))


class DriverError(Exception):
    """Shaped like a pyodbc error: (SQLSTATE, message)."""


class ExactSum:
    def __init__(self):
        self.total = None

    def step(self, value):
        if value is None:
            return
        if isinstance(value, float):
            value = Decimal(repr(value))
        self.total = value if self.total is None else self.total + value

    def finalize(self):
        return float(self.total) if isinstance(self.total, Decimal) else self.total


def from_sqlite(row):
    if row is None:
        return None
    # A float can only be money computed in SQL, which has no declared type to convert it.
    return tuple(Decimal(repr(v)).quantize(CENT) if isinstance(v, float) else v for v in row)


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, sql, *params):
        # Like pyodbc, accept the parameters one by one or as one sequence.
        if len(params) == 1 and isinstance(params[0], (tuple, list)):
            params = params[0]
        sql = re.sub(r"\s+WITH\s*\(\s*UPDLOCK\s*\)", "", sql, flags=re.IGNORECASE)
        try:
            self.cursor.execute(sql, tuple(params))
        except sqlite3.IntegrityError as error:
            text = str(error)
            code = 2627 if text.startswith("UNIQUE") else 515 if text.startswith("NOT NULL") else 547
            raise DriverError("23000", f"[23000] {text} ({code})") from error
        return self

    def fetchone(self):
        return from_sqlite(self.cursor.fetchone())

    def fetchall(self):
        return [from_sqlite(row) for row in self.cursor.fetchall()]

    @property
    def description(self):
        return self.cursor.description

    @property
    def rowcount(self):
        return self.cursor.rowcount


class SharedConnection:
    """One in-memory database for the whole test; close() does not destroy it."""

    def __init__(self):
        self.raw = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.raw.create_collation("Latin1_General_100_BIN2", lambda a, b: (a > b) - (a < b))
        self.raw.create_aggregate("SUM", 1, ExactSum)
        self.raw.execute("PRAGMA foreign_keys = ON")
        schema = re.sub(r"\s*INCLUDE\s*\([^)]*\)", "", SCHEMA)
        # A declared type containing REAL keeps 25.00 from being stored as the integer 25.
        self.raw.executescript(schema.replace("DECIMAL(18,2)", "DECIMAL_REAL"))

    def cursor(self):
        return Cursor(self.raw.cursor())

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        # A real connection discards what was not committed.
        self.raw.rollback()


@pytest.fixture
def database(monkeypatch):
    connection_string = os.environ.get("TEST_SQL_CONNECTION")
    if connection_string:
        yield from real_database(monkeypatch, connection_string)
        return
    shared = SharedConnection()
    monkeypatch.setattr(db, "connect", lambda: shared)
    yield
    shared.raw.close()


def real_database(monkeypatch, connection_string):
    """Use TEST_SQL_CONNECTION. All tests share it, so do not run them in parallel."""
    import pyodbc

    monkeypatch.setattr(db, "connect", lambda: pyodbc.connect(connection_string, autocommit=False, timeout=30))
    with db.transaction() as cursor:
        name = cursor.execute("SELECT DB_NAME()").fetchone()[0]
        # Checked before anything is created or deleted.
        if "test" not in name.lower():
            pytest.fail(f"TEST_SQL_CONNECTION must name a test database, not {name}")
        if cursor.execute("SELECT OBJECT_ID('Customers')").fetchone()[0] is None:
            for statement in filter(str.strip, SCHEMA.split(";")):
                cursor.execute(statement)
    clear_tables()
    yield
    clear_tables()


def clear_tables():
    with db.transaction() as cursor:
        for table in TABLES:
            cursor.execute(f"DELETE FROM {table}")


class Blobs(dict):
    """{(container, blob): bytes}; content types of written blobs are kept beside it."""

    def __init__(self):
        super().__init__()
        self.content_types = {}


@pytest.fixture
def blobs(monkeypatch):
    stored = Blobs()

    def read_blob(container, blob, max_bytes):
        if (container, blob) not in stored:
            raise ResourceNotFoundError(f"no blob {container}/{blob}")
        data = stored[container, blob]
        return None if len(data) > max_bytes else data

    def write_blob(container, blob, data, content_type):
        stored[container, blob] = data.encode() if isinstance(data, str) else bytes(data)
        stored.content_types[container, blob] = content_type

    monkeypatch.setattr(storage, "read_blob", read_blob)
    monkeypatch.setattr(storage, "write_blob", write_blob)
    return stored
