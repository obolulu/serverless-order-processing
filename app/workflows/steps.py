"""Call an activity and retry it by the kind of error it raised."""

from datetime import timedelta
from typing import NamedTuple

from common import error_name


class Rule(NamedTuple):
    errors: tuple  # error names; empty means any error
    waits: tuple  # seconds before each retry; empty means never retry


NEVER = Rule(("OrderStateError",), ())
# 60 seconds in total: a paused database needs up to about a minute to wake up.
BUSY = Rule(("DatabaseBusyError",), (1, 2, 4, 8, 15, 30))
DEFAULT = Rule((), (2, 4, 8))


class StepFailed(Exception):
    def __init__(self, step, error):
        super().__init__(f"{step} failed with {error}")
        self.step = step
        self.error = error


def call_step(context, name, payload, rules, count_retries=False):
    """Use with `yield from`. The first rule that matches an error decides; each rule counts by itself."""
    context.set_custom_status(name)
    used = [0] * len(rules)
    while True:
        if count_retries:
            payload = {**payload, "retryCount": sum(used)}
        try:
            return (yield context.call_activity(name, payload))
        except Exception as failure:
            error = error_name(failure)
        index = next((i for i, rule in enumerate(rules) if not rule.errors or error in rule.errors), None)
        if index is None or used[index] == len(rules[index].waits):
            raise StepFailed(name, error)
        wait = rules[index].waits[used[index]]
        used[index] += 1
        yield context.create_timer(context.current_utc_datetime + timedelta(seconds=wait))
