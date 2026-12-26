"""Create the tables and the app's database user, and reset customers and products.

    python scripts/setup_database.py --server <host name> --database <name> --app-name <function app>

Signs in as the Azure CLI user, who must be the server's Microsoft Entra admin.
Running it again resets prices and stock, so do not run it while orders are being
processed. It never touches orders or payments.
"""

import argparse
import json
import re
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import db  # noqa: E402
from common import DatabaseBusyError, money  # noqa: E402

# ODBC connection attribute that takes a Microsoft Entra access token.
SQL_COPT_SS_ACCESS_TOKEN = 1256
TOKEN_SCOPE = "https://database.windows.net/.default"
# A paused database refuses connections while it wakes up, usually for under a minute.
ATTEMPTS = 12
WAIT_SECONDS = 10


def token_bytes(token):
    """The driver wants a 4-byte length followed by the token in UTF-16."""
    data = token.encode("utf-16-le")
    return struct.pack(f"<I{len(data)}s", len(data), data)


def connect(server, database, token):
    import pyodbc

    connection = pyodbc.connect(
        "Driver={ODBC Driver 18 for SQL Server};"
        f"Server=tcp:{server},1433;Database={database};Encrypt=yes;TrustServerCertificate=no",
        attrs_before={SQL_COPT_SS_ACCESS_TOKEN: token_bytes(token)},
        autocommit=False,
        timeout=30,
    )
    connection.timeout = 30
    return connection


def access_token():
    from azure.identity import AzureCliCredential

    return AzureCliCredential().get_token(TOKEN_SCOPE).token


def quote_name(name):
    """A SQL identifier; names cannot be passed as parameters."""
    return "[" + name.replace("]", "]]") + "]"


def create_missing(cursor):
    schema = (ROOT / "sql" / "schema.sql").read_text(encoding="utf-8")
    for statement in filter(None, map(str.strip, schema.split(";"))):
        kind, name = re.match(r"CREATE (TABLE|INDEX) (\w+)", statement).groups()
        catalog = "sys.tables" if kind == "TABLE" else "sys.indexes"
        if db.fetch_one(cursor, f"SELECT name FROM {catalog} WHERE name = ?", name) is None:
            cursor.execute(statement)
            print(f"Created {kind.lower()} {name}")


def create_app_user(cursor, app_name):
    """The function app's managed identity has the same name as the app."""
    user = quote_name(app_name)
    if db.fetch_one(cursor, "SELECT name FROM sys.database_principals WHERE name = ?", app_name) is None:
        cursor.execute(f"CREATE USER {user} FROM EXTERNAL PROVIDER")
        print(f"Created database user {app_name}")
    # Adding a member twice does nothing.
    for role in ("db_datareader", "db_datawriter"):
        cursor.execute(f"ALTER ROLE {role} ADD MEMBER {user}")


def load_rows(file_name):
    return json.loads((ROOT / "data" / file_name).read_text(encoding="utf-8"))


def seed(cursor):
    for row in load_rows("customers.json"):
        cursor.execute(
            "UPDATE Customers SET name = ?, eligibilityStatus = ? WHERE customerId = ?",
            (row["name"], row["eligibilityStatus"], row["customerId"]),
        )
        if cursor.rowcount == 0:
            cursor.execute(
                "INSERT INTO Customers (customerId, name, eligibilityStatus) VALUES (?, ?, ?)",
                (row["customerId"], row["name"], row["eligibilityStatus"]),
            )
        print(f"Customers: {json.dumps(row)}")

    for row in load_rows("products.json"):
        values = (row["name"], money(row["unitPrice"]), row["availableQuantity"], row["reservedQuantity"])
        cursor.execute(
            "UPDATE Products SET name = ?, unitPrice = ?, availableQuantity = ?, reservedQuantity = ? "
            "WHERE productId = ?",
            (*values, row["productId"]),
        )
        if cursor.rowcount == 0:
            cursor.execute(
                "INSERT INTO Products (name, unitPrice, availableQuantity, reservedQuantity, productId) "
                "VALUES (?, ?, ?, ?, ?)",
                (*values, row["productId"]),
            )
        print(f"Products: {json.dumps(row)}")


def setup(app_name):
    with db.transaction() as cursor:
        create_missing(cursor)
    with db.transaction() as cursor:
        create_app_user(cursor, app_name)
    with db.transaction() as cursor:
        seed(cursor)


def setup_with_retries(app_name, sleep=time.sleep):
    # Every part is safe to repeat, so the whole setup is simply run again.
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return setup(app_name)
        except DatabaseBusyError:
            if attempt == ATTEMPTS:
                raise
            print(f"The database is not ready (a paused one takes about a minute). Attempt {attempt} of {ATTEMPTS}.")
            sleep(WAIT_SECONDS)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Set up the database. Resets prices and stock.")
    parser.add_argument("--server", required=True, help="host name, such as name.database.windows.net")
    parser.add_argument("--database", required=True)
    parser.add_argument("--app-name", required=True, help="name of the function app")
    args = parser.parse_args(argv)

    # These two go into the connection string, where ; and = have a meaning.
    for option, value in (("--server", args.server), ("--database", args.database)):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
            sys.exit(f"{option} may only contain letters, digits, '.', '-' and '_'.")

    try:
        token = access_token()
        db.connect = lambda: connect(args.server, args.database, token)
        setup_with_retries(args.app_name)
    except Exception as error:
        sys.exit(
            f"Database setup failed: {error}\n"
            "Check that 'az login' is done with the database admin, that ODBC Driver 18 is installed "
            "and that the SQL firewall allows your current IP address."
        )
    print("Database is ready.")


if __name__ == "__main__":
    main()
