"""Run a workflow generator locally with a fake Durable context. This is not a test result on Azure.

run(workflow, payload, name="exec-1", activities=None, fail=None, lose_replies=(), before=None, run_id="run-1")

- activities: {name: function(payload) -> dict}; other names use activities.<name>.run.
- fail: {name: error name} fails every call without running it,
  or {name: [error name or None, ...]} for each call in turn (later calls run normally).
- lose_replies: names that do their work but whose replies are all lost.
- before: {name: callable}, run once just before the first call of that activity.

Timers are not really waited for. Tasks of task_all run one after another, and all of them run
even if one fails, as on Azure.
"""

import importlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from common import error_text

MAX_CALLS = 300  # more than this means a route that loops


@dataclass
class Result:
    status: str = None  # "Completed" or "Failed"
    output: object = None
    error: str = None  # message of the exception the workflow raised
    exception: Exception = None
    calls: list = field(default_factory=list)  # (activity name, input), one per attempt
    waits: list = field(default_factory=list)  # seconds of each timer or retry delay
    statuses: list = field(default_factory=list)  # custom status, each time it was set


class ActivityFailed(Exception):
    """What a workflow sees when an activity raises: only text."""

    def __init__(self, name, reason):
        super().__init__(f"Activity function '{name}' failed: {reason} \n (stack trace)")


class Activity:
    def __init__(self, name, payload, retry=None):
        self.name, self.payload, self.retry = name, payload, retry
        self.done, self.value, self.failure = False, None, None


class Group:
    def __init__(self, tasks):
        self.tasks = tasks


class Timer:
    def __init__(self, fire_at):
        self.fire_at = fire_at


class Context:
    is_replaying = False

    def __init__(self, payload, instance_id, run_id, result):
        self._input = json.dumps(payload)
        self.instance_id = instance_id
        self._run_id = run_id
        self.current_utc_datetime = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
        self._result = result

    def get_input(self):
        return json.loads(self._input)

    def new_uuid(self):
        return self._run_id

    def set_custom_status(self, status):
        self._result.statuses.append(json.loads(json.dumps(status)))

    def call_activity(self, name, input_=None):
        return Activity(name, input_)

    def call_activity_with_retry(self, name, retry_options, input_=None):
        return Activity(name, input_, retry_options)

    def task_all(self, tasks):
        return Group(tasks)

    def create_timer(self, fire_at):
        return Timer(fire_at)


class Runner:
    def __init__(self, result, activities, fail, lose_replies, before):
        self.result = result
        self.activities = activities or {}
        self.fail = {name: plan if isinstance(plan, str) else list(plan) for name, plan in (fail or {}).items()}
        self.lose_replies = set(lose_replies)
        self.before = dict(before or {})

    def complete(self, context, task):
        """Return the task's value or raise its ActivityFailed."""
        if isinstance(task, Timer):
            self.wait(context, (task.fire_at - context.current_utc_datetime).total_seconds())
            return None
        if isinstance(task, Group):
            failures = []
            for child in task.tasks:
                try:
                    self.complete(context, child)
                except ActivityFailed as failure:
                    failures.append(failure)
            if failures:
                raise failures[0]
            return [child.value for child in task.tasks]
        if not task.done:
            self.run_activity(context, task)
            task.done = True
        if task.failure:
            raise task.failure
        return task.value

    def run_activity(self, context, task):
        attempts = task.retry.max_number_of_attempts if task.retry else 1
        for attempt in range(attempts):
            if attempt:
                self.wait(context, task.retry.first_retry_interval_in_milliseconds / 1000)
            try:
                task.value, task.failure = self.call(task.name, task.payload), None
                return
            except ActivityFailed as failure:
                task.failure = failure

    def call(self, name, payload):
        # Outside the workflow's `try`, so a value that cannot be serialized fails the test.
        payload = json.loads(json.dumps(payload))
        self.result.calls.append((name, payload))
        assert len(self.result.calls) <= MAX_CALLS, f"the workflow loops: {self.result.calls[-10:]}"
        if name in self.before:
            self.before.pop(name)()

        plan = self.fail.get(name)
        error = plan if isinstance(plan, str) else plan.pop(0) if plan else None
        if error:
            raise ActivityFailed(name, f"RuntimeError: error_name={error}; simulated")

        function = self.activities.get(name) or importlib.import_module(f"activities.{name}").run
        try:
            # A copy, so that an activity cannot change what `calls` recorded.
            value = function(json.loads(json.dumps(payload)))
        except Exception as raised:
            raise ActivityFailed(name, f"RuntimeError: {error_text(raised)}") from raised
        if name in self.lose_replies:
            raise ActivityFailed(name, "Timeout value of 00:05:00 was exceeded")
        return json.loads(json.dumps(value))

    def wait(self, context, seconds):
        self.result.waits.append(int(seconds) if seconds == int(seconds) else seconds)
        context.current_utc_datetime += timedelta(seconds=seconds)


def run(workflow, payload, name="exec-1", activities=None, fail=None, lose_replies=(), before=None, run_id="run-1"):
    result = Result()
    context = Context(payload, name, run_id, result)
    runner = Runner(result, activities, fail, lose_replies, before)
    generator = workflow(context)
    send, value = generator.send, None
    while True:
        try:
            task = send(value)
        except StopIteration as stop:
            result.status, result.output = "Completed", json.loads(json.dumps(stop.value))
            return result
        except Exception as raised:
            result.status, result.error, result.exception = "Failed", str(raised), raised
            return result
        try:
            send, value = generator.send, runner.complete(context, task)
        except ActivityFailed as failure:
            send, value = generator.throw, failure
