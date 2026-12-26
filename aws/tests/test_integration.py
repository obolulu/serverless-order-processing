"""Whole-system checks: the structure of both workflows, the contracts between the ASL files,
template.yaml, the Lambdas and docs/design.md, and the sample files run end to end.

Everything runs locally (moto and tests/asl_runner.py). None of these runs is a test result
on AWS.
"""

import copy
import importlib
import importlib.util
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from cfnlint.api import lint_file
from jsonata.jsonata import Jsonata

from asl_runner import load_definition, run
from test_order_flow import check_books, payment, saved_items, saved_order, stock
from test_template import RESOURCES, TEMPLATE, properties, statements

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = load_script("seed")
submit_order = load_script("submit_order")


# ---- reading the workflows

ORDER, REPORT = "order_processing.asl.json", "reporting.asl.json"
MACHINES = {ORDER: "OrderProcessingStateMachine", REPORT: "ReportingStateMachine"}
RAW = {name: json.loads((ROOT / "statemachines" / name).read_text(encoding="utf-8")) for name in MACHINES}
FUNCTIONS = [name.removesuffix("Function") for name, resource in RESOURCES.items()
             if resource["Type"] == "AWS::Serverless::Function"]


def walk(scope, enclosing=()):
    """Every state, also inside Parallel and Map: (name, state, its scope, enclosing states)."""
    for name, state in scope["States"].items():
        yield name, state, scope, enclosing
        inner = list(state.get("Branches", []))
        if "ItemProcessor" in state:
            inner.append(state["ItemProcessor"])
        for child in inner:
            yield from walk(child, enclosing + (state,))


def successors(state):
    targets = [state[key] for key in ("Next", "Default") if key in state]
    return targets + [rule["Next"] for key in ("Choices", "Catch") for rule in state.get(key, [])]


def nodes(value):
    """Every dict key and every string anywhere in a definition."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield "key", key
            yield from nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from nodes(child)
    elif isinstance(value, str):
        yield "string", value


def variables_read(value):
    """$name, but not $states and not a function call such as $count(...)."""
    expressions = [text for kind, text in nodes(value) if kind == "string" and text.startswith("{%")]
    return {name for text in expressions for name in re.findall(r"\$([A-Za-z_]\w*)\b(?!\s*\()", text)} - {"states"}


def lambda_tasks(name):
    """(state name, function, payload) of every Lambda task in a definition."""
    for state_name, state, _, _ in walk(RAW[name]):
        arguments = state.get("Arguments", {})
        if state["Type"] == "Task" and "FunctionName" in arguments:
            function = re.fullmatch(r"\$\{(\w+)FunctionArn\}", arguments["FunctionName"]).group(1)
            yield state_name, function, arguments["Payload"]


# ---- part 1: structure

both = pytest.mark.parametrize("file_name", MACHINES)


@both
def test_every_state_is_reachable_and_can_end(file_name):
    for _, _, scope, _ in walk(RAW[file_name]):
        states = scope["States"]
        missing = {target for state in states.values() for target in successors(state)} - set(states)
        assert not missing and scope["StartAt"] in states, missing

        reached, todo = set(), [scope["StartAt"]]
        while todo:
            name = todo.pop()
            if name not in reached:
                reached.add(name)
                todo += successors(states[name])
        assert reached == set(states), set(states) - reached

        ending = {name for name, state in states.items() if state["Type"] in ("Succeed", "Fail") or state.get("End")}
        for _ in states:
            ending |= {name for name, state in states.items() if ending.intersection(successors(state))}
        assert ending == set(states), set(states) - ending


@both
def test_every_task_has_retry_catch_and_a_long_enough_timeout(file_name):
    lambda_timeout = TEMPLATE["Globals"]["Function"]["Timeout"]
    for name, state, _, enclosing in walk(RAW[file_name]):
        if state["Type"] != "Task":
            continue
        assert state.get("Retry"), name
        assert state["TimeoutSeconds"] > lambda_timeout, name
        catchers = [catcher for owner in (state, *enclosing) for catcher in owner.get("Catch", [])]
        assert any(catcher["ErrorEquals"] == ["States.ALL"] for catcher in catchers), name


@both
def test_states_all_is_alone_and_last(file_name):
    for name, state, _, _ in walk(RAW[file_name]):
        for key in ("Retry", "Catch"):
            rules = [rule["ErrorEquals"] for rule in state.get(key, [])]
            assert all(errors == ["States.ALL"] for errors in rules if "States.ALL" in errors), (name, key)
            assert ["States.ALL"] not in rules[:-1], (name, key)
        if "Retry" in state:
            assert state["Retry"][-1]["ErrorEquals"] == ["States.ALL"], name


@both
def test_only_jsonata_and_every_expression_parses(file_name):
    definition = RAW[file_name]
    assert definition["QueryLanguage"] == "JSONata"
    jsonpath = {"Parameters", "ResultPath", "InputPath", "OutputPath", "ResultSelector"}
    for kind, text in nodes(definition):
        if kind == "key":
            assert text not in jsonpath
        elif "{%" in text:
            assert text.startswith("{%") and text.endswith("%}"), text
            Jsonata(text[2:-2])  # raises on a syntax error


@both
def test_every_variable_read_is_assigned(file_name):
    definition = RAW[file_name]
    owners = [state for _, state, _, _ in walk(definition)]
    owners += [rule for state in owners for key in ("Choices", "Catch") for rule in state.get(key, [])]
    assigned = {name for owner in owners for name in owner.get("Assign", {})}
    assert variables_read(definition) <= assigned


def test_error_states_only_read_variables_that_have_a_default():
    states = RAW[ORDER]["States"]
    read = variables_read([states[name] for name in ("RecordFailure", "OrderFailed", "OrderRejected")])
    assert read and read <= set(states["SetDefaults"]["Assign"])


def lint_definition(tmp_path, definition):
    template = {"Resources": {"Machine": {
        "Type": "AWS::StepFunctions::StateMachine",
        "Properties": {"RoleArn": "arn:aws:iam::123456789012:role/test", "Definition": definition},
    }}}
    path = tmp_path / "machine.json"
    path.write_text(json.dumps(template, indent=2), encoding="utf-8")
    return lint_file(path)


@both
def test_cfn_lint_accepts_the_definition(tmp_path, file_name):
    assert lint_definition(tmp_path, RAW[file_name]) == []


@both
def test_cfn_lint_check_can_fail(tmp_path, file_name):
    broken = copy.deepcopy(RAW[file_name])
    broken["States"][broken["StartAt"]]["Type"] = "Tsak"
    assert lint_definition(tmp_path, broken) != []


def test_order_workflow_error_routes():
    routes = {name: {catcher["Next"] for catcher in state["Catch"]}
              for name, state, _, _ in walk(RAW[ORDER]) if "Catch" in state}
    compensated = ["CheckCustomerAndProducts", "CalculateTotal", "ReserveInventory", "ProcessPayment",
                   "FinalizeOrder", "RejectOrder"]
    assert routes == {
        **{name: {"RecordFailure"} for name in ("ValidateOrder", "RecordInvalidOrder", "RegisterOrder")},
        **{name: {"CompensateOrder"} for name in compensated},
        "CompensateOrder": {"RecordFailure"},
        "RecordFailure": {"OrderFailed"},
        "SendNotification": {"MarkNotificationFailed"},
        "MarkNotificationFailed": {"WasOrderConfirmed"},
    }


def test_required_state_types_are_present():
    types = {state["Type"] for _, state, _, _ in walk(RAW[ORDER])}
    assert {"Task", "Choice", "Parallel", "Map", "Succeed", "Fail"} <= types


# ---- part 2: contracts

PAYLOAD_KEYS = {
    "ValidateOrder": "bucket key",
    "RegisterOrder": "order executionName",
    "CheckCustomer": "customerId",
    "CheckProduct": "productId quantity",
    "CalculateTotal": "items deliveryType",
    "ReserveInventory": "orderId executionName items",
    "ProcessPayment": "orderId amount paymentMethod retryCount simulation",
    "FinalizeOrder": "orderId executionName items totals simulation",
    "CompensateOrder": "orderId executionName items",
    "RejectOrder": "orderId customerId executionName status reason detail totals",
    "SendNotification": "orderId customerId status simulation",
    "AggregateOrders": "scheduledTime",
    "WriteReport": "summary note",
}


def test_every_payload_has_exactly_the_contract_keys():
    used = set()
    for file_name in MACHINES:
        for state_name, function, payload in lambda_tasks(file_name):
            assert set(payload) == set(PAYLOAD_KEYS[function].split()), state_name
            used.add(function)
    assert used == set(PAYLOAD_KEYS)


@pytest.mark.parametrize("file_name, machine", MACHINES.items())
def test_substitutions_and_role_match_the_tasks(file_name, machine):
    substitutions = properties(machine)["DefinitionSubstitutions"]
    text = (ROOT / "statemachines" / file_name).read_text(encoding="utf-8")
    assert set(re.findall(r"\$\{(\w+)\}", text)) == set(substitutions)

    used = {function for _, function, _ in lambda_tasks(file_name)}
    for function in used:
        assert substitutions[f"{function}FunctionArn"] == {"Fn::GetAtt": [f"{function}Function", "Arn"]}
    [invoke] = [s for s in statements(machine) if s["Action"] == "lambda:InvokeFunction"]
    assert sorted(r["Fn::GetAtt"][0] for r in invoke["Resource"]) == sorted(f"{f}Function" for f in used)


def test_order_role_may_mark_a_failed_notification():
    arguments = RAW[ORDER]["States"]["MarkNotificationFailed"]["Arguments"]
    assert arguments["TableName"] == "${OrdersTableName}"
    assert properties("OrderProcessingStateMachine")["DefinitionSubstitutions"]["OrdersTableName"] == {
        "Ref": "OrdersTable"}
    assert {"Effect": "Allow", "Action": "dynamodb:UpdateItem",
            "Resource": {"Fn::GetAtt": ["OrdersTable", "Arn"]}} in statements("OrderProcessingStateMachine")


# The "Function settings" table of docs/design.md, checked against src/*/app.py by reading it.
INCOMING = "${OrdersBucket.Arn}/incoming/*"
REPORT_INDEX = "${OrdersTable.Arn}/index/processedDate-processedAt-index"
PERMISSIONS = {
    "ValidateOrder": {INCOMING: "s3:GetObject"},
    "RegisterOrder": {"OrdersTable": "Put Get"},
    "CheckCustomer": {"CustomersTable": "Get"},
    "CheckProduct": {"ProductsTable": "Get"},
    "CalculateTotal": {},
    "ReserveInventory": {"OrdersTable": "Get Update", "ProductsTable": "Update"},
    "ProcessPayment": {"PaymentsTable": "Get Put"},
    "FinalizeOrder": {"OrdersTable": "Get Update", "ProductsTable": "Update", "OrderItemsTable": "Put",
                      "PaymentsTable": "ConditionCheck"},
    "CompensateOrder": {"OrdersTable": "Get Update ConditionCheck", "ProductsTable": "Update",
                        "PaymentsTable": "Get Update"},
    "RejectOrder": {"OrdersTable": "Get Put Update"},
    "SendNotification": {"OrdersTable": "Get Update"},
    "AggregateOrders": {REPORT_INDEX: "dynamodb:Query"},
    "WriteReport": {"${ReportsBucket.Arn}/reports/*": "s3:PutObject"},
}


def action_name(word):
    if ":" in word:
        return word
    return "dynamodb:ConditionCheckItem" if word == "ConditionCheck" else f"dynamodb:{word}Item"


@pytest.mark.parametrize("function", FUNCTIONS)
def test_function_has_exactly_its_permissions(function):
    allowed = {}
    policies = properties(f"{function}Function").get("Policies", [])
    for statement in (s for policy in policies for s in policy["Statement"]):
        assert statement["Effect"] == "Allow"
        resource = statement["Resource"]
        resource = resource["Fn::Sub"] if "Fn::Sub" in resource else resource["Fn::GetAtt"][0]
        actions = statement["Action"]
        allowed.setdefault(resource, set()).update([actions] if isinstance(actions, str) else actions)
    expected = {resource: {action_name(word) for word in words.split()}
                for resource, words in PERMISSIONS[function].items()}
    assert allowed == expected


def test_one_source_folder_per_function():
    folders = {function: re.sub(r"(?<=[a-z])(?=[A-Z])", "_", function).lower() for function in FUNCTIONS}
    assert set(folders) == set(PERMISSIONS)
    assert {p.name for p in (ROOT / "src").iterdir() if p.name != "__pycache__"} == set(folders.values())
    for function, folder in folders.items():
        assert properties(f"{function}Function")["CodeUri"] == f"src/{folder}/"
        assert callable(importlib.import_module(f"{folder}.app").lambda_handler), folder


def test_table_variables_and_keys_match_the_template(aws):
    """The test tables are made by hand in conftest.py, so compare them with the real ones."""
    variables = TEMPLATE["Globals"]["Function"]["Environment"]["Variables"]
    tables = {"CUSTOMERS": "customers", "PRODUCTS": "products", "ORDERS": "orders",
              "ORDER_ITEMS": "order_items", "PAYMENTS": "payments"}
    assert set(variables) == {f"{prefix}_TABLE" for prefix in tables}
    for prefix, attribute in tables.items():
        resource = variables[f"{prefix}_TABLE"]["Ref"]
        assert resource.removesuffix("Table").lower() == attribute.replace("_", "")
        assert getattr(aws, attribute).key_schema == properties(resource)["KeySchema"]
    [real], [local] = properties("OrdersTable")["GlobalSecondaryIndexes"], aws.orders.global_secondary_indexes
    for key in ("IndexName", "KeySchema", "Projection"):
        assert local[key] == real[key]


# ---- part 3: scenarios


def definition(file_name):
    substitutions = properties(MACHINES[file_name])["DefinitionSubstitutions"]
    local = {key: key for key in substitutions}
    if "OrdersTableName" in local:
        local["OrdersTableName"] = "Orders"
    return load_definition(file_name, local)


@pytest.fixture
def shop(aws):
    """Seeded tables. Stock, payments, items and final statuses are checked after each test."""
    seed.seed(boto3.resource("dynamodb"), "Customers", "Products")
    yield aws
    check_books(aws)


def upload(aws, file_name):
    """Upload a sample with submit_order's own code and return the key it chose."""
    keys = []

    def put_object(**request):
        keys.append(request["Key"])
        aws.s3.put_object(**request)

    path = ROOT / "samples" / file_name
    submit_order.upload(SimpleNamespace(put_object=put_object), "orders-bucket", [(path, path.read_bytes())])
    return keys[0]


def start(key, **options):
    """Run the order workflow with the event EventBridge would send for this key."""
    pattern = properties("OrderProcessingStateMachine")["Events"]["OrderUploaded"]["Properties"]["Pattern"]
    assert fnmatchcase(key, pattern["detail"]["object"]["key"][0]["wildcard"])
    event = {
        "source": pattern["source"][0],
        "detail-type": pattern["detail-type"][0],
        "detail": {"bucket": {"name": "orders-bucket"}, "object": {"key": key}},
    }
    return run(definition(ORDER), event, name=Path(key).stem, **options)


def submit(aws, file_name, **options):
    return start(upload(aws, file_name), **options)


def assert_result(result, status, reason=None):
    assert result.status == "SUCCEEDED", (result.error, result.cause)
    assert (result.output["status"], result.output.get("reason")) == (status, reason)


def count(result, function):
    return sum(name == function for name, _ in result.calls)


def payments(aws):
    return aws.payments.scan()["Items"]


def test_t1_valid_order_is_confirmed(shop):
    result = submit(shop, "t1-valid.json")

    assert_result(result, "CONFIRMED")
    assert result.output["totals"]["totalAmount"] == "154.90"
    order = saved_order(shop)
    assert (order["totalAmount"], order["notificationStatus"]) == (Decimal("154.90"), "SENT")
    assert [p["amount"] for p in payments(shop)] == [Decimal("154.90")]


# file, saved order ID (None: a generated key), reason, payment attempts
REJECTED = [
    ("t2-missing-field.json", None, "INVALID_ORDER", 0),
    ("t2-malformed.json", None, "INVALID_ORDER", 0),
    ("t3-insufficient-stock.json", "ORD-1003", "INSUFFICIENT_STOCK", 0),
    ("t4-blocked-customer.json", "ORD-1004", "CUSTOMER_BLOCKED", 0),
    ("t6-retries-used-up.json", "ORD-1016", "PAYMENT_UNAVAILABLE", 4),
    ("t7-permanent-payment-failure.json", "ORD-1007", "PAYMENT_DECLINED", 1),
]


@pytest.mark.parametrize("file_name, order_id, reason, attempts", REJECTED)
def test_t2_t3_t4_t6_t7_rejected_without_payment(shop, file_name, order_id, reason, attempts):
    result = submit(shop, file_name)

    assert_result(result, "REJECTED", reason)
    [order] = shop.orders.scan()["Items"]
    assert order["orderId"] == (order_id or f"UNREGISTERED#{order['executionName']}")
    assert (order["status"], order["reason"]) == ("REJECTED", reason)
    assert count(result, "process_payment") == attempts and payments(shop) == []
    # Nothing stays held: stock is as seeded.
    assert (stock(shop, "P100"), stock(shop, "P200")) == ((100, 0), (50, 0))


def test_t5_multiple_products(shop):
    result = submit(shop, "t5-multiple-products.json")

    assert_result(result, "CONFIRMED")
    assert saved_order(shop, "ORD-1005")["totalAmount"] == Decimal("694.41")
    checked = sorted(payload["productId"] for name, payload in result.calls if name == "check_product")
    assert checked == ["P100", "P200", "P300"]


def test_t6_temporary_payment_failure_recovers(shop):
    result = submit(shop, "t6-temporary-payment-failure.json")

    assert_result(result, "CONFIRMED")
    assert count(result, "process_payment") == 3 and result.waits == [2, 4]
    assert [p["amount"] for p in payments(shop)] == [Decimal("25.00")]


def test_t8_duplicate_is_ignored(shop):
    submit(shop, "t1-valid.json")

    result = submit(shop, "t8-duplicate.json")

    assert_result(result, "DUPLICATE")
    assert result.states[-1] == "DuplicateIgnored"
    assert len(payments(shop)) == 1
    assert (stock(shop, "P100"), stock(shop, "P200")) == ((98, 0), (49, 0))


def test_t9_stock_drops_by_the_ordered_quantity(shop):
    assert (stock(shop, "P100"), stock(shop, "P200")) == ((100, 0), (50, 0))

    submit(shop, "t1-valid.json")

    assert (stock(shop, "P100"), stock(shop, "P200")) == ((98, 0), (49, 0))


def test_t10_price_change_leaves_the_stored_order(shop):
    submit(shop, "t1-valid.json")
    order, items = saved_order(shop), saved_items(shop)

    shop.products.update_item(Key={"productId": "P100"}, UpdateExpression="SET unitPrice = :p",
                              ExpressionAttributeValues={":p": Decimal("99.00")})

    assert (saved_order(shop), saved_items(shop)) == (order, items)
    assert items[0]["unitPrice"] == Decimal("25.00")


def test_x1_two_orders_for_the_last_unit(shop):
    first, second = upload(shop, "x1-last-unit-a.json"), upload(shop, "x1-last-unit-b.json")
    others = []

    # B runs completely after A has passed its stock check and before A reserves.
    result = start(first, before={"reserve_inventory": lambda: others.append(start(second))})

    assert_result(others[0], "CONFIRMED")
    assert_result(result, "REJECTED", "INSUFFICIENT_STOCK")
    assert count(result, "reserve_inventory") == 1
    assert stock(shop, "P400") == (0, 0)
    assert [p["orderId"] for p in payments(shop)] == ["ORD-2002"]


def test_x2_notification_failure(shop):
    result = submit(shop, "x2-notification-failure.json")

    assert_result(result, "CONFIRMED")
    assert saved_order(shop, "ORD-2003")["notificationStatus"] == "FAILED"
    assert len(payments(shop)) == 1


def test_x3_finalize_failure_is_compensated(shop):
    result = submit(shop, "x3-finalize-failure.json")

    assert (result.status, result.error) == ("FAILED", "TECHNICAL_ERROR")
    order = saved_order(shop, "ORD-2004")
    assert (order["status"], order["inventoryStatus"]) == ("FAILED", "RELEASED")
    assert payment(shop, "ORD-2004")["status"] == "REFUNDED"
    assert stock(shop, "P100") == (100, 0)


# ---------------------------------------------------------------- the report

def report_after(aws, scheduled_time):
    """Run the report workflow and return the saved report."""
    result = run(definition(REPORT), {"scheduledTime": scheduled_time}, name="report")
    assert result.status == "SUCCEEDED", (result.error, result.cause)
    body = aws.s3.get_object(Bucket=result.output["bucket"], Key=result.output["key"])["Body"]
    return json.loads(body.read())


def counts(report):
    names = ("totalProcessed", "successful", "rejected", "technicalFailures", "totalRevenue")
    return tuple(report[name] for name in names)


def test_x4_report_without_orders(shop):
    report = report_after(shop, "2026-12-23T20:00:00Z")

    assert counts(report) == (0, 0, 0, 0, "0.00")
    assert report["note"]


def test_t11_report_matches_the_orders_table(shop):
    for file_name in (
        "t1-valid.json", "t2-missing-field.json", "t2-malformed.json", "t3-insufficient-stock.json",
        "t4-blocked-customer.json", "t5-multiple-products.json", "t6-temporary-payment-failure.json",
        "t6-retries-used-up.json", "t7-permanent-payment-failure.json", "x2-notification-failure.json",
        "x3-finalize-failure.json",
    ):
        submit(shop, file_name)
    soon = datetime.now(timezone.utc) + timedelta(minutes=1)

    report = report_after(shop, soon.strftime("%Y-%m-%dT%H:%M:%SZ"))

    orders = shop.orders.scan()["Items"]
    statuses = [order["status"] for order in orders]
    revenue = sum((o["totalAmount"] for o in orders if o["status"] == "CONFIRMED"), Decimal(0))
    confirmed, rejected = statuses.count("CONFIRMED"), statuses.count("REJECTED")
    assert counts(report) == (confirmed + rejected, confirmed, rejected, statuses.count("FAILED"), f"{revenue:.2f}")
    # By hand: confirmed T1 154.90, T5 694.41, T6 25.00 and X2 25.00; rejected both T2 files,
    # T3, T4, T6 with the retries used up and T7; X3 failed.
    assert counts(report) == (10, 4, 6, 1, "899.31")
    assert report["note"] is None
