"""Load the test customers and products into the deployed tables.

    python scripts/seed.py --stack-name <name> [--region <region>]

Running it again resets prices and stock, so do not run it while orders are
being processed. It never touches orders or payments.
"""

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def load_rows(file_name):
    return json.loads((DATA_DIR / file_name).read_text(encoding="utf-8"))


def table_names(cloudformation, stack_name):
    """Return (customers table, products table) from the stack outputs."""
    stack = cloudformation.describe_stacks(StackName=stack_name)["Stacks"][0]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    wanted = ("CustomersTableName", "ProductsTableName")
    missing = [key for key in wanted if key not in outputs]
    if missing:
        sys.exit(f"Stack {stack_name} has no output {', '.join(missing)}. Is it deployed from template.yaml?")
    return tuple(outputs[key] for key in wanted)


def put_rows(dynamodb, table_name, rows):
    table = dynamodb.Table(table_name)
    for row in rows:
        table.put_item(Item=row)
        print(f"{table_name}: {json.dumps(row, default=str)}")


def seed(dynamodb, customers_table, products_table):
    put_rows(dynamodb, customers_table, load_rows("customers.json"))
    # DynamoDB rejects floats, so prices are stored as strings in the file.
    products = [{**row, "unitPrice": Decimal(row["unitPrice"])} for row in load_rows("products.json")]
    put_rows(dynamodb, products_table, products)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Seed customers and products. Resets prices and stock.")
    parser.add_argument("--stack-name", required=True)
    parser.add_argument("--region")
    args = parser.parse_args(argv)

    try:
        session = boto3.Session(region_name=args.region)
        names = table_names(session.client("cloudformation"), args.stack_name)
        seed(session.resource("dynamodb"), *names)
    except (BotoCoreError, ClientError) as error:
        sys.exit(f"Seeding failed: {error}")


if __name__ == "__main__":
    main()
