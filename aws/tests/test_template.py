"""Checks on template.yaml that need no AWS account."""

import json
import re
from pathlib import Path

import pytest
from cfnlint.api import lint_file
from cfnlint.decode import decode

ROOT = Path(__file__).resolve().parents[1]
# The decoder turns !Ref, !Sub and the others into their long forms, such as {"Ref": ...}.
TEMPLATE = json.loads(json.dumps(decode(str(ROOT / "template.yaml"))[0]))
RESOURCES = TEMPLATE["Resources"]

ORDER_FUNCTIONS = [
    "ValidateOrder", "RegisterOrder", "CheckCustomer", "CheckProduct", "CalculateTotal", "ReserveInventory",
    "ProcessPayment", "FinalizeOrder", "CompensateOrder", "RejectOrder", "SendNotification",
]
MACHINES = ["OrderProcessingStateMachine", "ReportingStateMachine"]


def properties(name):
    return RESOURCES[name]["Properties"]


def statements(name):
    return [statement for policy in properties(name)["Policies"] for statement in policy["Statement"]]


def as_list(value):
    return value if isinstance(value, list) else [value]


def get_att(name):
    return {"Fn::GetAtt": [name, "Arn"]}


def event(machine, name):
    return properties(machine)["Events"][name]["Properties"]


def test_cfn_lint_reports_nothing():
    assert lint_file(ROOT / "template.yaml") == []


def test_event_pattern():
    assert event("OrderProcessingStateMachine", "OrderUploaded")["Pattern"] == {
        "source": ["aws.s3"],
        "detail-type": ["Object Created"],
        "detail": {
            "bucket": {"name": [{"Ref": "OrdersBucket"}]},
            "object": {"key": [{"wildcard": "incoming/*.json"}]},
        },
    }


@pytest.mark.parametrize(
    "key, matches",
    [
        ("incoming/a.json", True),
        ("incoming/x/a.json", True),
        ("reports/a.json", False),
        ("incoming/a.txt", False),
        ("a.json", False),
    ],
)
def test_wildcard_matches_only_incoming_json(key, matches):
    wildcard = event("OrderProcessingStateMachine", "OrderUploaded")["Pattern"]["detail"]["object"]["key"][0]["wildcard"]
    # In an EventBridge wildcard, * matches any characters, including "/"
    regex = ".*".join(re.escape(part) for part in wildcard.split("*"))
    assert bool(re.fullmatch(regex, key)) is matches


def test_only_the_orders_bucket_sends_events():
    assert properties("OrdersBucket")["NotificationConfiguration"]["EventBridgeConfiguration"]["EventBridgeEnabled"]
    assert "NotificationConfiguration" not in properties("ReportsBucket")


def test_failed_triggers_go_to_the_queue_and_only_the_rule_may_send():
    rule = event("OrderProcessingStateMachine", "OrderUploaded")
    assert rule["DeadLetterConfig"] == {"Arn": get_att("FailedTriggersQueue")}

    policy = properties("FailedTriggersQueuePolicy")
    assert policy["Queues"] == [{"Ref": "FailedTriggersQueue"}]
    [statement] = policy["PolicyDocument"]["Statement"]
    assert statement["Principal"] == {"Service": "events.amazonaws.com"}
    assert statement["Action"] == "sqs:SendMessage"
    assert statement["Resource"] == get_att("FailedTriggersQueue")
    # The policy names the rule by its fixed name, so the two must stay the same
    source_arn = statement["Condition"]["ArnEquals"]["aws:SourceArn"]["Fn::Sub"]
    assert source_arn.endswith(":rule/" + rule["RuleName"]["Fn::Sub"])


def test_report_schedule():
    parameters = TEMPLATE["Parameters"]
    assert parameters["ReportSchedule"]["Default"] == "nightly"
    assert parameters["ReportSchedule"]["AllowedValues"] == ["nightly", "demo"]
    assert parameters["ReportScheduleState"]["Default"] == "DISABLED"
    assert parameters["ReportScheduleState"]["AllowedValues"] == ["DISABLED", "ENABLED"]
    assert TEMPLATE["Conditions"]["UseDemoSchedule"] == {"Fn::Equals": [{"Ref": "ReportSchedule"}, "demo"]}

    schedule = event("ReportingStateMachine", "ReportSchedule")
    assert schedule["ScheduleExpression"] == {"Fn::If": ["UseDemoSchedule", "rate(5 minutes)", "cron(0 23 * * ? *)"]}
    assert schedule["ScheduleExpressionTimezone"] == "Europe/Istanbul"
    assert schedule["State"] == {"Ref": "ReportScheduleState"}
    assert schedule["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert json.loads(schedule["Input"]) == {"scheduledTime": "<aws.scheduler.scheduled-time>"}
    assert schedule["RetryPolicy"] == {"MaximumRetryAttempts": 3, "MaximumEventAgeInSeconds": 3600}


@pytest.mark.parametrize(
    "machine, names", [("OrderProcessingStateMachine", ORDER_FUNCTIONS), ("ReportingStateMachine", ["AggregateOrders", "WriteReport"])]
)
def test_workflow_may_invoke_exactly_its_functions(machine, names):
    substitutions = properties(machine)["DefinitionSubstitutions"]
    functions = {key: value for key, value in substitutions.items() if key.endswith("FunctionArn")}
    assert functions == {f"{name}FunctionArn": get_att(f"{name}Function") for name in names}

    [invoke] = [s for s in statements(machine) if "lambda:InvokeFunction" in as_list(s["Action"])]
    assert invoke["Action"] == "lambda:InvokeFunction"
    assert sorted(invoke["Resource"], key=str) == sorted(functions.values(), key=str)


def test_order_workflow_may_also_update_orders():
    assert properties("OrderProcessingStateMachine")["DefinitionSubstitutions"]["OrdersTableName"] == {"Ref": "OrdersTable"}
    [update] = [s for s in statements("OrderProcessingStateMachine") if s["Action"] == "dynamodb:UpdateItem"]
    assert update["Resource"] == get_att("OrdersTable")


@pytest.mark.parametrize("machine", MACHINES)
def test_definition_placeholders_all_have_a_substitution(machine):
    definition = ROOT / properties(machine)["DefinitionUri"]
    if not definition.exists():
        pytest.skip(f"{definition.name} is not written yet")
    placeholders = set(re.findall(r"\$\{(\w+)\}", definition.read_text(encoding="utf-8")))
    assert placeholders == set(properties(machine)["DefinitionSubstitutions"])


def test_star_resource_only_for_workflow_logging():
    starred = []
    for name, resource in RESOURCES.items():
        for policy in resource.get("Properties", {}).get("Policies", []):
            for statement in policy["Statement"]:
                if "*" in as_list(statement["Resource"]):
                    starred.append(name)
                    assert all(action.startswith("logs:") for action in as_list(statement["Action"]))
    assert starred == MACHINES


@pytest.mark.parametrize(
    "function, action, resource",
    [
        ("AggregateOrdersFunction", "dynamodb:Query", "${OrdersTable.Arn}/index/processedDate-processedAt-index"),
        ("WriteReportFunction", "s3:PutObject", "${ReportsBucket.Arn}/reports/*"),
    ],
)
def test_report_functions_have_one_permission_each(function, action, resource):
    [statement] = statements(function)
    assert statement["Effect"] == "Allow"
    assert as_list(statement["Action"]) == [action]
    assert statement["Resource"] == {"Fn::Sub": resource}


def test_only_write_report_gets_the_reports_bucket():
    assert "REPORTS_BUCKET" not in TEMPLATE["Globals"]["Function"]["Environment"]["Variables"]
    with_bucket = {
        name: resource["Properties"]["Environment"]["Variables"]
        for name, resource in RESOURCES.items()
        if resource["Type"] == "AWS::Serverless::Function" and "Environment" in resource["Properties"]
    }
    assert with_bucket == {"WriteReportFunction": {"REPORTS_BUCKET": {"Ref": "ReportsBucket"}}}


@pytest.mark.parametrize("machine", MACHINES)
def test_workflows_are_standard_and_log_everything(machine):
    assert properties(machine)["Type"] == "STANDARD"
    assert properties(machine)["Logging"] == {
        "Level": "ALL",
        "IncludeExecutionData": True,
        "Destinations": [{"CloudWatchLogsLogGroup": {"LogGroupArn": get_att("WorkflowLogGroup")}}],
    }


def test_workflow_log_group():
    group = RESOURCES["WorkflowLogGroup"]
    assert group["Properties"]["LogGroupName"] == {"Fn::Sub": "/aws/vendedlogs/states/${AWS::StackName}"}
    assert group["Properties"]["RetentionInDays"] == 14
    assert group["DeletionPolicy"] == group["UpdateReplacePolicy"] == "Delete"
