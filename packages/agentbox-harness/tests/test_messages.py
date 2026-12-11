from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from agentbox_harness.messages import drop_trailing_turn, turns_to_messages
from agentbox_harness.session import Turn


def test_turns_to_messages_maps_roles():
    turns = [
        Turn(id="t1", role="user", content="hello", parent_id=None),
        Turn(id="t2", role="assistant", content="hi there", parent_id="t1"),
    ]
    msgs = turns_to_messages(turns)

    assert len(msgs) == 2
    assert isinstance(msgs[0], ModelRequest)
    assert isinstance(msgs[1], ModelResponse)
    assert isinstance(msgs[0].parts[0], UserPromptPart)
    assert msgs[0].parts[0].content == "hello"
    assert isinstance(msgs[1].parts[0], TextPart)
    assert msgs[1].parts[0].content == "hi there"


def test_turns_to_messages_skips_unknown_roles():
    turns = [
        Turn(id="t1", role="user", content="hello", parent_id=None),
        Turn(id="t2", role="tool", content="ignored", parent_id="t1"),
    ]
    msgs = turns_to_messages(turns)
    assert len(msgs) == 1


def test_drop_trailing_turn_removes_a_repeated_request():
    turns = [Turn(id="t1", role="user", content="hello", parent_id=None)]
    assert drop_trailing_turn(turns_to_messages(turns), "hello") == []


def test_drop_trailing_turn_keeps_an_earlier_turn():
    turns = [Turn(id="t1", role="user", content="earlier", parent_id=None)]
    assert len(drop_trailing_turn(turns_to_messages(turns), "hello")) == 1


def test_drop_trailing_turn_keeps_a_trailing_response():
    turns = [
        Turn(id="t1", role="user", content="hello", parent_id=None),
        Turn(id="t2", role="assistant", content="hello", parent_id="t1"),
    ]
    assert len(drop_trailing_turn(turns_to_messages(turns), "hello")) == 2


def test_drop_trailing_turn_keeps_an_empty_history():
    assert drop_trailing_turn([], "hello") == []
