"""Run the real Step Functions definitions locally, inside the `aws` fixture's moto mock.

moto contains LocalStack's Step Functions interpreter. Here its Lambda tasks call the real
handlers in src/, and the few moto parts that are missing or wrong are replaced (see
_patched_moto). A run that passes here is not a test result on AWS.

Known differences from AWS: an expression error in a state's Output ends the execution even
if the state has a Catch; retry jitter is not applied; a Wait state really waits.
"""

import contextlib
import importlib
import json
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError
from jsonata.jsonata import Jsonata
from moto.stepfunctions.parser.api import EvaluationFailedEventDetails, HistoryEventType
from moto.stepfunctions.parser.asl.component.common.error_name.failure_event import (
    FailureEvent,
    FailureEventException,
)
from moto.stepfunctions.parser.asl.component.common.error_name.states_error_name import StatesErrorName
from moto.stepfunctions.parser.asl.component.common.error_name.states_error_name_type import (
    StatesErrorNameType,
)
from moto.stepfunctions.parser.asl.component.common.retry import retrier_decl
from moto.stepfunctions.parser.asl.component.common.retry.jitter_strategy_decl import JitterStrategyDecl
from moto.stepfunctions.parser.asl.component.common.string.string_expression import StringJSONata
from moto.stepfunctions.parser.asl.component.common.timeouts.timeout import TimeoutSeconds
from moto.stepfunctions.parser.asl.component.state.exec.state_task import lambda_eval_utils
from moto.stepfunctions.parser.asl.component.state.exec.state_task.service.state_task_service_dynamodb import (
    StateTaskServiceDynamoDB,
)
from moto.stepfunctions.parser.asl.eval import states, variable_store
from moto.stepfunctions.parser.asl.eval.event.event_detail import EventDetails
from moto.stepfunctions.parser.asl.jsonata import jsonata as moto_jsonata

DEFINITIONS_DIR = Path(__file__).resolve().parent.parent / "statemachines"
RUN_TIMEOUT_SECONDS = 30
FORCED = "forced by the test"

# moto logs whole state machines when a state fails; errors still reach the test through Run.
# Not undone, because a thread left over from a timed-out run may log later.
logging.getLogger("moto.stepfunctions").setLevel(logging.CRITICAL + 1)

# Runs in progress, by state machine ARN (each run has its own state machine).
_runs = {}


def load_definition(file_name, substitutions):
    """Read a file in statemachines/ and fill in its ${Name} placeholders, as SAM does."""
    text = (DEFINITIONS_DIR / file_name).read_text(encoding="utf-8")
    # A placeholder that is not in substitutions raises KeyError with its name.
    return json.loads(re.sub(r"\$\{(\w+)\}", lambda match: substitutions[match.group(1)], text))


class Run:
    """One execution: what the test asked for, and what happened."""

    def __init__(self, fail, lose_replies, before):
        self.fail = dict(fail or {})
        self.lose_replies = set(lose_replies)
        self.before = dict(before or {})

        self.status = self.output = self.error = self.cause = None
        self.states = []  # names of the states entered, in order
        self.calls = []  # (function name, payload), every attempt
        self.waits = []  # retry delays in seconds; nothing really waits

        self.crash = None
        # Parallel and Map call Lambdas from several threads.
        self.lock = threading.Lock()

    def start_call(self, function, arguments):
        """Run the `before` hook, record the call, and return the error `fail` wants (or None)."""
        hook = self.before.pop(function, None)
        if hook:
            hook()
        with self.lock:
            attempt = sum(name == function for name, _ in self.calls)
            self.calls.append((function, arguments))
        wanted = self.fail.get(function)
        if wanted is None or isinstance(wanted, str):
            return wanted
        return wanted[attempt] if attempt < len(wanted) else None

    @contextlib.contextmanager
    def keeping_crashes(self):
        """moto turns every exception into a workflow error, which a Catch could hide.

        Keep the ones that are not a handler's own (a failed assert in `before`, a missing
        module), so that run() can raise them in the test.
        """
        try:
            yield
        except BaseException as error:
            self.crash = self.crash or error
            raise


def run(definition, event, name="exec-1", fail=None, lose_replies=(), before=None):
    """Run one execution to the end and return its Run.

    fail: {function: "ErrorName"} fails every call without running the function;
        {function: ["ErrorName", None, ...]} gives the result of each attempt in turn.
    lose_replies: functions that do their work but always report Sandbox.Timedout.
    before: {function: callable}, run once just before the function's first call.

    Functions are Lambda folder names ("check_product") or "dynamodb:updateItem".
    """
    current = Run(fail, lose_replies, before)
    with _patched_moto():
        client = boto3.client("stepfunctions")
        machine = client.create_state_machine(
            name=f"test-{uuid.uuid4().hex}",
            definition=json.dumps(definition),
            roleArn="arn:aws:iam::123456789012:role/test",
        )["stateMachineArn"]
        _runs[machine] = current
        try:
            execution = client.start_execution(
                stateMachineArn=machine, name=name, input=json.dumps(event)
            )["executionArn"]
            current.status = _wait_for_end(client, execution)
            pages = client.get_paginator("get_execution_history").paginate(executionArn=execution)
            events = [event for page in pages for event in page["events"]]
        finally:
            del _runs[machine]

    if current.crash:
        raise current.crash
    _read_history(current, events)
    return current


def _read_history(current, events):
    """Fill in the states entered and the result of the execution."""
    for event in events:
        if event["type"].endswith("StateEntered"):
            current.states.append(event["stateEnteredEventDetails"]["name"])
        elif event["type"] == "ExecutionSucceeded":
            # Not describe_execution: there moto loses the quotes around a string output.
            current.output = json.loads(event["executionSucceededEventDetails"]["output"])
        elif event["type"] == "ExecutionFailed":
            current.error = event["executionFailedEventDetails"].get("error")
            current.cause = event["executionFailedEventDetails"].get("cause")


def _wait_for_end(client, execution):
    """Return the final status."""
    deadline = time.monotonic() + RUN_TIMEOUT_SECONDS
    while True:
        status = client.describe_execution(executionArn=execution)["status"]
        if status != "RUNNING":
            return status
        if time.monotonic() > deadline:
            client.stop_execution(executionArn=execution)
            raise TimeoutError(f"execution did not finish in {RUN_TIMEOUT_SECONDS} seconds")
        time.sleep(0.01)


# ---------------------------------------------------------------- replacements

def _run_of(env):
    return _runs[env.states.context_object.context_object_data["StateMachine"]["Id"]]


def _folder_name(function_name):
    """"CheckProduct", "CheckProductFunctionArn" or an ARN ending so -> "check_product"."""
    name = function_name.rsplit(":", 1)[-1].removesuffix("FunctionArn")
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _call_handler(function, payload):
    """Run the real handler. Returns (result, None) or (None, (error type, message))."""
    handler = importlib.import_module(f"{function}.app").lambda_handler
    try:
        return json.loads(json.dumps(handler(payload, None))), None
    except Exception as error:
        return None, (type(error).__name__, str(error))


def _invoke_lambda(env, parameters, region, state_credentials):
    current = _run_of(env)
    with current.keeping_crashes():
        function = _folder_name(parameters["FunctionName"])
        forced = current.start_call(function, json.loads(parameters["Payload"]))
        if forced:
            failure = (forced, FORCED)
        else:
            result, failure = _call_handler(function, json.loads(parameters["Payload"]))
            if function in current.lose_replies:
                failure = ("Sandbox.Timedout", "the reply was lost")

    if failure:
        reply = {"errorType": failure[0], "errorMessage": failure[1]}
        raise lambda_eval_utils.LambdaFunctionErrorException("Unhandled", json.dumps(reply))
    env.stack.append({"StatusCode": 200, "Payload": result})


_real_dynamodb_task = StateTaskServiceDynamoDB._eval_service_task


def _dynamodb_task(self, env, resource_runtime_part, normalised_parameters, state_credentials):
    current = _run_of(env)
    function = f"dynamodb:{self.resource.api_action}"
    with current.keeping_crashes():
        forced = current.start_call(function, json.loads(json.dumps(normalised_parameters)))
        if forced and not forced.startswith("DynamoDB."):
            raise ValueError(f"fail: {function} errors must start with 'DynamoDB.', got {forced!r}")

    if forced:
        # moto names a ClientError "DynamoDB.<Code>".
        response = {
            "Error": {"Code": forced.removeprefix("DynamoDB."), "Message": FORCED},
            "ResponseMetadata": {"HTTPStatusCode": 400, "RequestId": "test"},
        }
        raise ClientError(response, self.resource.api_action)
    _real_dynamodb_task(self, env, resource_runtime_part, normalised_parameters, state_credentials)


def _evaluate_jsonata(expression):
    try:
        result = Jsonata(expression).evaluate(None)
    except Exception as error:
        raise moto_jsonata.JSONataException("UNKNOWN", str(error))
    return json.loads(json.dumps(result))


_real_jsonata_string = StringJSONata._eval_body


def _jsonata_string(self, env):
    """Report a failed expression (such as "a" + 1) as AWS does, so a Catch can match it."""
    try:
        _real_jsonata_string(self, env)
    except moto_jsonata.JSONataException as error:
        name = StatesErrorName(typ=StatesErrorNameType.StatesQueryEvaluationError)
        details = EvaluationFailedEventDetails(error=name.error_name, cause=error.details)
        raise FailureEventException(
            failure_event=FailureEvent(
                env=env,
                error_name=name,
                event_type=HistoryEventType.EvaluationFailed,
                event_details=EventDetails(evaluationFailedEventDetails=details),
            )
        )


def _encode_variables(bindings):
    """Write variables as JSONata assignments. JSON values are valid JSONata literals."""
    # ensure_ascii=False: jsonata-python does not rejoin \\ud83d\\ude00 style pairs.
    return "".join(
        f"{name}:={json.dumps(value, ensure_ascii=False, default=str)};" for name, value in bindings.items()
    )


def _record_wait(self, env):
    # moto applies jitter just before it sleeps, with the delay on top of its stack. Recording
    # it here, and adding no jitter, gives tests the same numbers every time.
    _run_of(env).waits.append(env.stack[-1])


@contextlib.contextmanager
def _patched_moto():
    """Every replacement of a moto internal is here, and all are undone afterwards."""
    with pytest.MonkeyPatch.context() as patch:
        # moto expects LocalStack's Java JSONata, which it does not include.
        patch.setattr(moto_jsonata, "_eval_jsonata", _evaluate_jsonata)
        # moto reports a failed expression as States.Runtime, which no Catch can handle.
        patch.setattr(StringJSONata, "_eval_body", _jsonata_string)
        # moto puts strings between quotes without escaping them. Both modules import the name.
        patch.setattr(states, "encode_jsonata_variable_declarations", _encode_variables)
        patch.setattr(variable_store, "encode_jsonata_variable_declarations", _encode_variables)
        # moto would invoke a simulated Lambda (which needs Docker); call src/ instead.
        patch.setattr(lambda_eval_utils, "execute_lambda_function_integration", _invoke_lambda)
        # For `calls` and `fail`; the real update of the moto table still happens.
        patch.setattr(StateTaskServiceDynamoDB, "_eval_service_task", _dynamodb_task)
        # moto's default of 99999999 seconds is too large for a thread wait on Windows.
        patch.setattr(TimeoutSeconds, "DEFAULT_TIMEOUT_SECONDS", 60)
        # Record retry delays instead of sleeping.
        patch.setattr(retrier_decl, "time", SimpleNamespace(sleep=lambda seconds: None))
        patch.setattr(JitterStrategyDecl, "_eval_body", _record_wait)

        yield
