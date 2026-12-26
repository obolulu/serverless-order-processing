"""Azure SQL access: one transaction per `with` block."""

import os
import re
from contextlib import contextmanager, suppress

from common import DatabaseBusyError, DuplicateKeyError

DUPLICATE_CODES = {2627, 2601}
BUSY_CODES = {1205, 40613, 40197, 40501, 49918, 49919, 49920, 10928, 10929}


def connect():
    # Imported here so that tests need no ODBC driver.
    import pyodbc

    connection = pyodbc.connect(os.environ["SQL_CONNECTION_STRING"], autocommit=False, timeout=30)
    connection.timeout = 30
    return connection


@contextmanager
def transaction():
    """Yield a cursor; commit at the end, or roll back on any error.

    Driver errors are translated only as they leave the block, so catch
    DuplicateKeyError and DatabaseBusyError outside the `with`.
    """
    try:
        connection = connect()
        try:
            try:
                yield connection.cursor()
                connection.commit()
            except BaseException:
                # On a broken connection this fails too and would hide the first error.
                with suppress(Exception):
                    connection.rollback()
                raise
        finally:
            with suppress(Exception):
                connection.close()
    except Exception as error:
        translated = _translate(error)
        if translated is error:
            raise
        raise translated from error


def _translate(error):
    # A pyodbc error is (SQLSTATE, message with the native error number in parentheses).
    args = error.args
    if not (len(args) >= 2 and isinstance(args[0], str) and isinstance(args[1], str)
            and re.fullmatch(r"[0-9A-Z]{5}", args[0])):
        return error
    state, message = args[0], args[1]
    codes = {int(code) for code in re.findall(r"\((\d+)\)", message)}
    # Checked first: the message also quotes the duplicate value in parentheses.
    if codes & DUPLICATE_CODES:
        return DuplicateKeyError(message)
    if codes & BUSY_CODES or state in ("40001", "HYT00", "HYT01") or state.startswith("08"):
        return DatabaseBusyError(message)
    return error


def fetch_one(cursor, sql, *params):
    cursor.execute(sql, params)
    row = cursor.fetchone()
    return None if row is None else _as_dict(cursor, row)


def fetch_all(cursor, sql, *params):
    cursor.execute(sql, params)
    return [_as_dict(cursor, row) for row in cursor.fetchall()]


def _as_dict(cursor, row):
    return {column[0]: value for column, value in zip(cursor.description, row)}
