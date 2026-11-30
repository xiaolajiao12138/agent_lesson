import pytest
from pydantic import ValidationError

from app.schemas.agent import DashorderArgs


def test_order_reference_is_optional_and_preserves_leading_zeroes():
    assert DashorderArgs().order_ref is None
    assert DashorderArgs(order_ref=None).order_ref is None
    assert DashorderArgs(order_ref="  000123  ").order_ref == "000123"


@pytest.mark.parametrize(
    "data",
    [
        {"order_ref": ""},
        {"order_ref": "   "},
        {"order_ref": "a" * 65},
        {"order_ref": 123},
        {"order_ref": ["NO-001"]},
        {"order_ref": None, "username": "other-user"},
        {"message": "帮我查询订单"},
    ],
)
def test_invalid_tool_arguments_are_rejected(data):
    with pytest.raises(ValidationError):
        DashorderArgs.model_validate(data)
