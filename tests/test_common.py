import json
import logging
from datetime import datetime
from decimal import Decimal

import pytest

import common


def test_money_rounds_half_up():
    assert common.money("1.005") == Decimal("1.01")
    assert common.money_text(25) == "25.00"


@pytest.mark.parametrize("value", [1.5, True, None])
def test_money_rejects_other_types(value):
    with pytest.raises(TypeError):
        common.money(value)


def test_time():
    now = common.now_utc()
    assert now.tzinfo is None and now.microsecond == 0
    assert common.time_text(datetime(2026, 12, 23, 20)) == "2026-12-23T20:00:00Z"


def test_log_writes_one_json_line(caplog):
    caplog.set_level(logging.INFO)
    common.log("paid", amount=Decimal("1.00"), detail="a\nb")
    assert "\n" not in caplog.messages[0]
    assert json.loads(caplog.messages[0]) == {"message": "paid", "amount": "1.00", "detail": "a\nb"}


def test_error_name_survives_wrapping():
    text = common.error_text(common.FinalizeError("no; luck"))
    assert text == "error_name=FinalizeError; no; luck"
    assert common.error_name(f"Activity function 'x' failed: RuntimeError: {text}") == "FinalizeError"
    assert common.error_name(RuntimeError(text)) == "FinalizeError"
    assert common.error_name("timed out") == "UnknownError"
