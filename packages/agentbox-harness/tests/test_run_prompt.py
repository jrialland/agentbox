"""The first model request of a run carries the user turn once."""

from typing import Any

from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from agentbox_harness.events import EventBus
from agentbox_harness.harness import Harness
from agentbox_harness.session import InMemoryMessageLogStore, Session, Turn
from agentbox_harness.spec import DEFAULT_MODES, AgentSpec, ModelBinding
from agentbox_harness.tools.registry import ToolRegistry


def _spec() -> AgentSpec:
    return AgentSpec(
        name="coder",
        description="d",
        instructions="i",
        tool_bindings=[],
        mode_definitions=list(DEFAULT_MODES),
        model_binding=ModelBinding(model="test", provider="test"),
    )


def _harness(received: list[list]) -> Harness:
    """Build a harness whose model records every request it receives."""

    async def stream_function(messages, info) -> Any:
        received.append(messages)
        yield "ok"

    return Harness(
        registry=ToolRegistry(),
        model=FunctionModel(stream_function=stream_function),
        store_factory=InMemoryMessageLogStore,
    )


def _user_prompts(messages: list) -> list[Any]:
    """Return the content of every user prompt a list of messages holds."""
    return [
        part.content
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart)
    ]


async def test_recorded_turn_is_sent_once():
    received: list[list] = []
    harness = _harness(received)
    session = harness.start_session(_spec(), project_root=".", mode_name="agent")

    run = await harness.run(session, "hello", bus=EventBus())
    await run.await_result()

    assert _user_prompts(received[0]) == ["hello"]
    # The turn is still recorded once in the session.
    assert [turn.role for turn in await session.history()] == ["user"]


async def test_earlier_turns_are_sent_with_the_new_turn():
    received: list[list] = []
    harness = _harness(received)
    session = harness.start_session(_spec(), project_root=".", mode_name="agent")

    first = await harness.run(session, "first", bus=EventBus())
    await first.await_result()
    second = await harness.run(session, "second", bus=EventBus())
    await second.await_result()

    assert _user_prompts(received[1]) == ["first", "second"]


async def test_structured_prompt_carries_the_turn_instead_of_the_history():
    received: list[list] = []
    harness = _harness(received)
    session = harness.start_session(_spec(), project_root=".", mode_name="agent")

    run = await harness.run(
        session,
        "hello",
        bus=EventBus(),
        prompt_override=["skill prefix", "hello"],
    )
    await run.await_result()

    assert _user_prompts(received[0]) == [["skill prefix", "hello"]]
    # The recorded turn keeps the plain text, without the prompt parts.
    assert (await session.history())[0].content == "hello"


async def test_retry_sends_the_replayed_turn_once():
    received: list[list] = []
    harness = _harness(received)
    session = Session(
        session_id="s-retry",
        project_root=".",
        agent_spec=_spec(),
        store=InMemoryMessageLogStore(),
        head_id=None,
    )
    turn = Turn(id="u1", role="user", content="hello", parent_id=None)
    await session.append(turn, parent_id=None)

    # A retry replays an existing user turn instead of recording a new one.
    run = await harness.run(session, "hello", bus=EventBus(), record_user_turn=False)
    await run.await_result()

    assert _user_prompts(received[0]) == ["hello"]
    assert [turn.id for turn in await session.history() if turn.role == "user"] == ["u1"]
