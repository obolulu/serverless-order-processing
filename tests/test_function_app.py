import asyncio
import importlib
import importlib.util
import inspect
import json
import logging
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest
from azure.durable_functions.models.DurableOrchestrationStatus import DurableOrchestrationStatus
from azure.functions import QueueMessage

APP = Path(__file__).parent.parent / "app"
ACTIVITIES = [
    "validate_order", "register_order", "check_customer", "check_product", "calculate_total",
    "reserve_inventory", "process_payment", "finalize_order", "compensate_order", "reject_order",
    "send_notification", "mark_notification_failed", "aggregate_orders", "write_report",
]
WORKFLOWS = ["order_processing", "reporting"]
SUBJECT = "/blobServices/default/containers/orders/blobs/incoming/sub folder/order 1.json"


def stub_missing(patch, package, names):
    """Stand in for modules that are not written yet; real ones are left alone."""
    if importlib.util.find_spec(package) is None:
        parent = types.ModuleType(package)
        parent.__path__ = []
        patch.setitem(sys.modules, package, parent)
    for name in names:
        full_name = f"{package}.{name}"
        if (APP / package / f"{name}.py").exists():
            continue
        module = types.ModuleType(full_name)
        if package == "workflows":
            def workflow(context):
                yield

            workflow.__name__ = name
            setattr(module, name, workflow)
        else:
            module.run = lambda event: {}
        patch.setitem(sys.modules, full_name, module)
        patch.setattr(sys.modules.get(package) or importlib.import_module(package), name, module,
                      raising=False)


@pytest.fixture(scope="module")
def function_app():
    with pytest.MonkeyPatch.context() as patch:
        stub_missing(patch, "activities", ACTIVITIES)
        stub_missing(patch, "workflows", WORKFLOWS)
        patch.delitem(sys.modules, "function_app", raising=False)
        yield importlib.import_module("function_app")
        sys.modules.pop("function_app", None)


# The SDK refuses a second get_functions() call on one app, so read it once.
@pytest.fixture(scope="module")
def registered(function_app):
    return function_app.app.get_functions()


@pytest.fixture
def functions(registered):
    return {f.get_function_name(): f for f in registered}


def bindings(function):
    return {b["type"]: b for b in (binding.get_dict_repr() for binding in function.get_bindings())}


class FakeClient:
    def __init__(self, status=None, error=None):
        self.status = status
        self.error = error
        self.started = []

    async def get_status(self, instance_id):
        # What the SDK builds from the empty body of a 404.
        return DurableOrchestrationStatus.from_json(self.status or "")

    async def start_new(self, name, instance_id, client_input):
        if self.error:
            raise self.error
        self.started.append((name, instance_id, client_input))


def call(functions, name, trigger_value, client):
    handler = functions[name].get_user_function().client_function
    asyncio.run(handler(trigger_value, client))


def queue_message(body):
    if not isinstance(body, (str, bytes)):
        body = json.dumps(body)
    return QueueMessage(id="message-1", body=body)


def blob_event(**changes):
    return {"id": "event-1", "eventType": "Microsoft.Storage.BlobCreated", "subject": SUBJECT,
            **changes}


def test_every_function_is_registered_once_by_module_name(registered):
    names = [f.get_function_name() for f in registered]

    assert sorted(names) == sorted(ACTIVITIES + WORKFLOWS + ["start_order", "report_timer"])


@pytest.mark.parametrize("name", ACTIVITIES)
def test_activity_binding_and_its_own_module(function_app, functions, monkeypatch, name):
    monkeypatch.setattr(getattr(function_app, name), "run", lambda event: {"ran": name, **event})

    assert bindings(functions[name])["activityTrigger"]["name"] == "event"
    assert functions[name].get_user_function()({"a": 1}) == {"ran": name, "a": 1}


@pytest.mark.parametrize("name", WORKFLOWS)
def test_workflow_binding(function_app, functions, name):
    handle = functions[name].get_user_function()

    assert bindings(functions[name])["orchestrationTrigger"]["name"] == "context"
    assert handle.orchestrator_function is getattr(getattr(function_app, name), name)


def test_parameters_are_named_like_the_bindings(functions):
    for function in functions.values():
        parameters = set(inspect.signature(function.get_user_function()).parameters)
        assert parameters == {b.name for b in function.get_bindings()}, function.get_function_name()


def test_queue_trigger(functions):
    found = bindings(functions["start_order"])

    assert found["queueTrigger"]["queueName"] == "order-events"
    assert found["queueTrigger"]["connection"] == "DataStorage"
    assert "durableClient" in found


def test_timer_trigger(functions):
    found = bindings(functions["report_timer"])

    assert found["timerTrigger"]["schedule"] == "%REPORT_SCHEDULE%"
    assert not found["timerTrigger"].get("runOnStartup")
    assert "durableClient" in found


@pytest.mark.parametrize("event, order_id", [
    ({"orderId": "ORD-1"}, "ORD-1"),
    ({"order": {"orderId": "ORD-2"}}, "ORD-2"),
    ({"order": None}, "None"),
])
def test_activity_failure_is_logged_and_keeps_the_error_name(
        function_app, functions, monkeypatch, caplog, event, order_id):
    error = function_app.common.TemporaryPaymentError("try later")

    def fail(event):
        raise error

    monkeypatch.setattr(function_app.process_payment, "run", fail)

    with pytest.raises(RuntimeError) as raised:
        functions["process_payment"].get_user_function()(event)

    assert str(raised.value) == "error_name=TemporaryPaymentError; try later"
    assert raised.value.__cause__ is error
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.getMessage() == f"Activity process_payment failed, orderId={order_id}"
    assert record.exc_info[1] is error


def test_start_order_starts_one_workflow_per_event(functions):
    client = FakeClient()

    call(functions, "start_order", queue_message(blob_event()), client)

    assert client.started == [("order_processing", "event-1",
                               {"container": "orders", "blob": "incoming/sub folder/order 1.json"})]


@pytest.mark.parametrize("runtime_status", ["Pending", "Running", "Completed", "Failed", "Terminated"])
def test_start_order_leaves_an_existing_instance(functions, runtime_status):
    client = FakeClient(status={"runtimeStatus": runtime_status, "instanceId": "event-1"})

    call(functions, "start_order", queue_message(blob_event()), client)

    assert client.started == []


@pytest.mark.parametrize("body", [
    "not json", b"\xff\xfe", "[]", "null", blob_event(eventType="Microsoft.Storage.BlobDeleted"),
])
def test_start_order_drops_messages_it_cannot_use(functions, caplog, body):
    client = FakeClient()

    call(functions, "start_order", queue_message(body), client)

    assert client.started == []
    assert "message-1" in caplog.text


def test_start_order_raises_real_errors_for_the_queue_to_retry(functions):
    client = FakeClient(error=OSError("storage unavailable"))

    with pytest.raises(OSError):
        call(functions, "start_order", queue_message(blob_event()), client)


@pytest.mark.parametrize("enabled", ["true", "True", "TRUE"])
def test_report_timer_starts_the_slot(function_app, functions, monkeypatch, enabled):
    monkeypatch.setenv("REPORT_ENABLED", enabled)
    monkeypatch.setattr(function_app.common, "now_utc", lambda: datetime(2026, 12, 23, 20, 0, 2))
    client = FakeClient()

    call(functions, "report_timer", None, client)

    assert client.started == [("reporting", "report-2026-12-23T20:00:00Z",
                               {"scheduledTime": "2026-12-23T20:00:00Z"})]


def test_report_timer_runs_a_slot_once(functions, monkeypatch):
    monkeypatch.setenv("REPORT_ENABLED", "true")
    client = FakeClient(status={"runtimeStatus": "Completed"})

    call(functions, "report_timer", None, client)

    assert client.started == []


@pytest.mark.parametrize("enabled", [None, "", "false", "1", "yes"])
def test_report_timer_is_off_unless_enabled(functions, monkeypatch, enabled):
    monkeypatch.delenv("REPORT_ENABLED", raising=False)
    if enabled is not None:
        monkeypatch.setenv("REPORT_ENABLED", enabled)
    client = FakeClient()

    call(functions, "report_timer", None, client)

    assert client.started == []


def test_host_json():
    host = json.loads((APP / "host.json").read_text(encoding="utf-8"))

    assert host["version"] == "2.0"
    assert host["extensionBundle"] == {
        "id": "Microsoft.Azure.Functions.ExtensionBundle", "version": "[4.32.0, 5.0.0)"}
    assert host["functionTimeout"] == "00:05:00"
    assert host["extensions"]["queues"] == {"maxDequeueCount": 5, "messageEncoding": "base64"}
    assert host["extensions"]["durableTask"] == {
        "overridableExistingInstanceStates": "NonRunningStates",
        "maxConcurrentActivityFunctions": 10, "maxConcurrentOrchestratorFunctions": 10}
    sampling = host["logging"]["applicationInsights"]["samplingSettings"]
    assert sampling["excludedTypes"] == "Exception;Request"
