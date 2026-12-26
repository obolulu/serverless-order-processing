"""Triggers and registrations; the work is done in activities/ and workflows/."""

import json
import logging
import os

import azure.durable_functions as df
import azure.functions as func

import common
import starter
from activities import (
    aggregate_orders,
    calculate_total,
    check_customer,
    check_product,
    compensate_order,
    finalize_order,
    mark_notification_failed,
    process_payment,
    register_order,
    reject_order,
    reserve_inventory,
    send_notification,
    validate_order,
    write_report,
)
from workflows import order_processing, reporting

ACTIVITIES = (
    validate_order,
    register_order,
    check_customer,
    check_product,
    calculate_total,
    reserve_inventory,
    process_payment,
    finalize_order,
    compensate_order,
    reject_order,
    send_notification,
    mark_notification_failed,
    aggregate_orders,
    write_report,
)

app = df.DFApp()

app.orchestration_trigger(context_name="context")(order_processing.order_processing)
app.orchestration_trigger(context_name="context")(reporting.reporting)


# A function of its own, so that each wrapper keeps its own module (not the loop's last one).
def register_activity(module):
    name = module.__name__.rsplit(".", 1)[-1]

    def activity(event: dict) -> dict:
        try:
            return module.run(event)
        except Exception as error:
            order_id = event.get("orderId") or (event.get("order") or {}).get("orderId")
            logging.exception("Activity %s failed, orderId=%s", name, order_id)
            raise RuntimeError(common.error_text(error)) from error

    # The SDK takes the function name from here, and the binding name must equal the parameter name.
    activity.__name__ = name
    app.activity_trigger(input_name="event")(activity)


for module in ACTIVITIES:
    register_activity(module)


async def start_once(client, workflow, instance_id, payload):
    # start_new would replace an existing instance. An unknown ID gives a status without a runtime status.
    status = await client.get_status(instance_id)
    if status.runtime_status is not None:
        common.log("Workflow already started", workflow=workflow, instanceId=instance_id)
        return
    await client.start_new(workflow, instance_id, payload)
    common.log("Workflow started", workflow=workflow, instanceId=instance_id)


@app.queue_trigger(arg_name="message", queue_name="order-events", connection="DataStorage")
@app.durable_client_input(client_name="client")
async def start_order(message: func.QueueMessage, client):
    try:
        parsed = starter.parse_event(json.loads(message.get_body().decode("utf-8")))
    except ValueError:
        parsed = None
    if parsed is None:
        # Returning removes the message: trying it again could not help.
        logging.warning("Dropped queue message %s: not a new order file", message.id)
        return
    await start_once(client, "order_processing", *parsed)


@app.timer_trigger(arg_name="timer", schedule="%REPORT_SCHEDULE%")
@app.durable_client_input(client_name="client")
async def report_timer(timer: func.TimerRequest, client):
    if os.environ.get("REPORT_ENABLED", "").lower() != "true":
        return
    scheduled_time = starter.report_time(common.now_utc())
    await start_once(client, "reporting", f"report-{scheduled_time}", {"scheduledTime": scheduled_time})
