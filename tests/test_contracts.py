import pytest
from pydantic import ValidationError

from agent.contracts import AgentOutput, MessageEvent, ToolResult


MESSAGE = {"event_id": "event-1", "chat_id": "chat-1", "sale_id": "ML-1001"}


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"message": "   "},
        {"message": 10},
        {"message": "Sí", "action": "confirm"},
        {"message": "Sí", "proposal_id": "prop-1"},
        {"action": "confirm", "proposal_id": "prop-1", "image_base64": "YQ=="},
        {"message": "hola", "unexpected": True},
    ],
)
def test_invalid_message_contract(fields):
    with pytest.raises(ValidationError):
        MessageEvent.model_validate({**MESSAGE, **fields})


def test_explicit_confirmation_and_attachment_only_are_valid():
    response = MessageEvent(**MESSAGE, action="confirm", proposal_id="prop-1")
    assert response.action == "confirm"
    assert MessageEvent(**MESSAGE, image_base64="YQ==").message == ""


@pytest.mark.parametrize("data", [{"message": "   "}, {"message": "hola", "proposal": "refund"}])
def test_output_rejects_invalid_message_or_proposal(data):
    with pytest.raises(ValidationError):
        AgentOutput.model_validate(data)


def test_tool_result_rejects_variable_coupon_amount():
    with pytest.raises(ValidationError):
        ToolResult(ok=True, coupon={"code": "ML-ABC", "amount": 15.0})
