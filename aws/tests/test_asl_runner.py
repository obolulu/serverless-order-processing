"""Check that tests/asl_runner.py behaves as the workflow tests expect, on small definitions."""

import json
import time

import pytest

import asl_runner
from asl_runner import load_definition, run
from helpers import add_customer, add_order, add_product

NO_FAILURES = {"temporaryPaymentFailures": 0, "permanentPaymentFailure": False}
ODD_TEXT = 'say "hi" \\ C:\\new\\u0041 \n {x} é 😀 \' $y'


def branch(start, **states):
    return {"StartAt": start, "States": states}


def machine(start, **states):
    return {"QueryLanguage": "JSONata", **branch(start, **states)}


def task(function, payload, **fields):
    return {
        "Type": "Task",
        "Resource": "arn:aws:states:::lambda:invoke",
        "Arguments": {"FunctionName": function, "Payload": payload},
        "Output": "{% $states.result.Payload %}",
        "TimeoutSeconds": 30,
        **({} if "Next" in fields else {"End": True}),
        **fields,
    }


CHECK_CUSTOMER = task("CheckCustomer", {"customerId": "CUST-101"})

PAY = task(
    "arn:aws:lambda:eu-central-1:123456789012:function:ProcessPayment",
    {
        "orderId": "ORD-1",
        "amount": "25.00",
        "paymentMethod": "CREDIT_CARD",
        "retryCount": "{% $states.context.State.RetryCount %}",
        "simulation": "{% $states.context.Execution.Input %}",
    },
    Retry=[
        {"ErrorEquals": ["PermanentPaymentError"], "MaxAttempts": 0},
        {"ErrorEquals": ["TemporaryPaymentError"], "IntervalSeconds": 2, "BackoffRate": 2, "MaxAttempts": 3},
        {"ErrorEquals": ["States.ALL"], "IntervalSeconds": 1, "MaxAttempts": 1},
    ],
    Catch=[{"ErrorEquals": ["States.ALL"], "Assign": {"error": "{% $states.errorOutput.Error %}"}, "Next": "Failed"}],
)
PAYMENT = machine(
    "Pay",
    Pay=PAY,
    Failed={"Type": "Fail", "Error": "{% $error %}", "Cause": "{% 'Pay failed with ' & $error %}"},
)


def pay(**simulation):
    return run(PAYMENT, {**NO_FAILURES, **simulation})


def retry_counts(result):
    return [payload["retryCount"] for _, payload in result.calls]


CHECKS = machine(
    "Both",
    Both={
        "Type": "Parallel",
        "Branches": [
            branch("CheckCustomer", CheckCustomer=CHECK_CUSTOMER),
            branch(
                "Each",
                Each={
                    "Type": "Map",
                    "Items": "{% $states.context.Execution.Input.items %}",
                    "MaxConcurrency": 5,
                    "ItemProcessor": branch(
                        "CheckProduct",
                        CheckProduct=task(
                            "CheckProductFunctionArn",
                            {"productId": "{% $states.input %}", "quantity": 1},
                        ),
                    ),
                    "End": True,
                },
            ),
        ],
        "Assign": {"customer": "{% $states.result[0] %}", "products": "{% $states.result[1] %}"},
        "Next": "Allowed",
    },
    Allowed={
        "Type": "Choice",
        "Choices": [
            {
                "Condition": "{% $count($products[available = false]) > 0 %}",
                "Assign": {"reason": "{% $products[available = false][0].reason %}"},
                "Next": "No",
            }
        ],
        "Default": "Yes",
    },
    No={"Type": "Succeed", "Output": {"reason": "{% $reason %}"}},
    Yes={"Type": "Succeed", "Output": {"products": "{% $products %}", "customer": "{% $customer %}"}},
)


@pytest.mark.parametrize("items", [["P100"], ["P100", "P200"]])
def test_parallel_and_map(aws, items):
    add_customer(aws)
    add_product(aws)
    add_product(aws, "P200")

    result = run(CHECKS, {"items": items})

    assert result.status == "SUCCEEDED"
    # A Map with one item must still give a list.
    assert [p["productId"] for p in result.output["products"]] == items
    assert result.output["customer"]["eligible"] is True
    assert result.states[0] == "Both" and result.states[-2:] == ["Allowed", "Yes"]
    assert result.states.count("CheckProduct") == len(items)
    assert "CheckCustomer" in result.states
    assert sorted(function for function, _ in result.calls) == ["check_customer"] + ["check_product"] * len(items)


def test_choice_assigns_variables(aws):
    add_customer(aws)

    result = run(CHECKS, {"items": ["NONE"]})

    assert result.output == {"reason": "PRODUCT_NOT_FOUND"}


def test_variables_keep_null_and_odd_characters(aws):
    definition = machine(
        "Set",
        Set={
            "Type": "Pass",
            "Assign": {"text": "{% $states.input.text %}", "nothing": None, "nested": "{% $states.input %}"},
            "Next": "Send",
        },
        Send=task("Echo", {"text": "{% $text %}", "nothing": "{% $nothing %}"},
                  Catch=[{"ErrorEquals": ["States.ALL"], "Next": "Done"}]),
        Done={"Type": "Succeed", "Output": {"text": "{% $text %}", "nothing": "{% $nothing %}",
                                            "nested": "{% $nested %}"}},
    )

    result = run(definition, {"text": ODD_TEXT}, fail={"echo": "Boom"})

    assert result.output == {"text": ODD_TEXT, "nothing": None, "nested": {"text": ODD_TEXT}}
    assert result.calls == [("echo", {"text": ODD_TEXT, "nothing": None})]


def test_retry_count_and_waits(aws):
    result = pay(temporaryPaymentFailures=2)

    assert result.status == "SUCCEEDED"
    assert result.output["status"] == "SUCCEEDED"
    assert retry_counts(result) == [0, 1, 2]
    assert result.waits == [2, 4]


def test_retries_used_up_then_catch_and_dynamic_fail(aws):
    started = time.monotonic()

    result = pay(temporaryPaymentFailures=4)

    assert time.monotonic() - started < 5  # 14 seconds of retry delays are not slept
    assert result.status == "FAILED"
    assert result.output is None
    assert result.error == "TemporaryPaymentError"
    assert result.cause == "Pay failed with TemporaryPaymentError"
    assert result.waits == [2, 4, 8]
    assert retry_counts(result) == [0, 1, 2, 3]
    assert result.states == ["Pay", "Failed"]


def test_max_attempts_zero(aws):
    result = pay(permanentPaymentFailure=True)

    assert result.error == "PermanentPaymentError"
    assert retry_counts(result) == [0]
    assert result.waits == []


def test_fail_every_call_without_running_the_handler(aws):
    result = run(PAYMENT, NO_FAILURES, fail={"process_payment": "OrderStateError"})

    assert result.error == "OrderStateError"
    assert len(result.calls) == 2
    assert aws.payments.scan()["Items"] == []


def test_fail_per_attempt(aws):
    errors = ["TemporaryPaymentError", None]

    result = run(PAYMENT, NO_FAILURES, fail={"process_payment": errors})

    assert result.status == "SUCCEEDED"
    assert retry_counts(result) == [0, 1]
    assert len(aws.payments.scan()["Items"]) == 1
    assert errors == ["TemporaryPaymentError", None]


def test_lost_replies(aws):
    result = run(PAYMENT, NO_FAILURES, lose_replies=["process_payment"])

    assert result.error == "Sandbox.Timedout"
    assert len(result.calls) == 2
    assert len(aws.payments.scan()["Items"]) == 1  # the work was done


def test_before_runs_once_and_can_start_another_execution(aws):
    add_customer(aws)
    first = task("CheckCustomer", {"customerId": "CUST-101"}, Next="Second")
    definition = machine("First", First=first, Second=CHECK_CUSTOMER)
    inner = []

    def other_order():
        inner.append(run(PAYMENT, {**NO_FAILURES, "temporaryPaymentFailures": 1}, name="exec-2"))

    result = run(definition, {}, before={"check_customer": other_order})

    assert len(inner) == 1
    assert inner[0].status == "SUCCEEDED" and inner[0].waits == [2]
    assert retry_counts(inner[0]) == [0, 1]
    assert result.status == "SUCCEEDED" and result.waits == []
    assert [function for function, _ in result.calls] == ["check_customer"] * 2
    assert result.states == ["First", "Second"]
    # The same execution name can be used again.
    assert run(definition, {}).status == "SUCCEEDED"


def test_failed_assert_in_before_is_not_hidden_by_a_catch(aws):
    def check():
        assert 1 == 2, "broken"

    with pytest.raises(AssertionError, match="broken"):
        run(PAYMENT, NO_FAILURES, before={"process_payment": check})


def test_unfinished_execution_raises(aws, monkeypatch):
    monkeypatch.setattr(asl_runner, "RUN_TIMEOUT_SECONDS", 0.2)

    # `fail` means no handler runs after the test has ended.
    with pytest.raises(TimeoutError):
        run(PAYMENT, NO_FAILURES, fail={"process_payment": "OrderStateError"},
            before={"process_payment": lambda: time.sleep(1)})


@pytest.mark.parametrize("value", ["text", '"quoted"', '{"a": 1}', "5", 5, None])
def test_output_keeps_its_type(aws, value):
    definition = machine("Done", Done={"Type": "Succeed", "Output": "{% $states.input.value %}"})

    assert run(definition, {"value": value}).output == value


def test_undefined_result_fails(aws):
    definition = machine("Set", Set={"Type": "Pass", "Output": "{% $states.input.missing %}", "End": True})

    result = run(definition, {})

    assert result.status == "FAILED"
    assert result.error == "States.QueryEvaluationError"


def test_failed_expression_can_be_caught(aws):
    definition = machine(
        "Add",
        Add=task("Echo", {"sum": "{% $states.input.text + 1 %}"},
                 Catch=[{"ErrorEquals": ["States.ALL"], "Next": "Caught"}]),
        Caught={"Type": "Succeed", "Output": "{% $states.input.Error %}"},
    )

    result = run(definition, {"text": "a"})

    assert result.output == "States.QueryEvaluationError"
    assert result.calls == []


MARK = machine(
    "Mark",
    Mark={
        "Type": "Task",
        "Resource": "arn:aws:states:::dynamodb:updateItem",
        "Arguments": {
            "TableName": "Orders",
            "Key": {"orderId": {"S": "{% $states.input.orderId %}"}},
            "UpdateExpression": "SET notificationStatus = :failed",
            "ConditionExpression": "attribute_exists(orderId)",
            "ExpressionAttributeValues": {":failed": {"S": "FAILED"}},
        },
        "TimeoutSeconds": 30,
        "Retry": [{"ErrorEquals": ["DynamoDB.ConditionalCheckFailedException"], "MaxAttempts": 0},
                  {"ErrorEquals": ["States.ALL"], "MaxAttempts": 1}],
        "End": True,
    },
)


def test_dynamodb_update(aws):
    add_order(aws)

    result = run(MARK, {"orderId": "ORD-1"})

    assert result.status == "SUCCEEDED"
    assert aws.orders.get_item(Key={"orderId": "ORD-1"})["Item"]["notificationStatus"] == "FAILED"
    function, arguments = result.calls[0]
    assert function == "dynamodb:updateItem"
    assert arguments["Key"] == {"orderId": {"S": "ORD-1"}}


def test_dynamodb_failed_condition(aws):
    result = run(MARK, {"orderId": "NONE"})

    assert result.error == "DynamoDB.ConditionalCheckFailedException"
    assert len(result.calls) == 1


def test_dynamodb_forced_error(aws):
    add_order(aws)

    result = run(MARK, {"orderId": "ORD-1"}, fail={"dynamodb:updateItem": "DynamoDB.InternalServerError"})

    assert result.error == "DynamoDB.InternalServerError"
    assert len(result.calls) == 2
    assert "notificationStatus" not in aws.orders.get_item(Key={"orderId": "ORD-1"})["Item"]


def test_load_definition(tmp_path, monkeypatch):
    monkeypatch.setattr(asl_runner, "DEFINITIONS_DIR", tmp_path)
    definition = {"Resource": "${CheckProductFunctionArn}", "Table": "${OrdersTableName}"}
    (tmp_path / "one.asl.json").write_text(json.dumps(definition), encoding="utf-8")

    loaded = load_definition("one.asl.json", {"CheckProductFunctionArn": "CheckProduct", "OrdersTableName": "Orders"})

    assert loaded == {"Resource": "CheckProduct", "Table": "Orders"}
    with pytest.raises(KeyError, match="OrdersTableName"):
        load_definition("one.asl.json", {"CheckProductFunctionArn": "CheckProduct"})
