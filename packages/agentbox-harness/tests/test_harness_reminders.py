"""Session reminders are attached to every model request of a run."""

from typing import Any

from pydantic_ai.messages import ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel

from agentbox_harness.events import EventBus
from agentbox_harness.harness import Harness
from agentbox_harness.session import InMemoryMessageLogStore
from agentbox_harness.spec import (
    DEFAULT_MODES,
    AgentSpec,
    ModelBinding,
    NativeToolBinding,
)
from agentbox_harness.tools.registry import ToolRegistry

FIRST = "<lsp_diagnostics>boom</lsp_diagnostics>"
SECOND = "second reminder"


class FakeReminder:
    """Reminder provider that always returns one text."""

    def __init__(self, text):
        self.text = text

    async def reminder(self, session):
        return self.text


class BrokenReminder:
    """Reminder provider whose ``reminder`` always raises."""

    async def reminder(self, session):
        raise RuntimeError("boom")


def _spec() -> AgentSpec:
    return AgentSpec(
        name="coder",
        description="d",
        instructions="i",
        tool_bindings=[NativeToolBinding(name="ping")],
        mode_definitions=list(DEFAULT_MODES),
        model_binding=ModelBinding(model="test", provider="test"),
    )


def _harness(reminders) -> Harness:
    """Build a harness whose registry holds one tool, ``ping``."""
    registry = ToolRegistry()

    async def ping() -> str:
        return "pong"

    registry.register_native("ping", ping)
    return Harness(
        registry=registry,
        model=TestModel(),
        store_factory=InMemoryMessageLogStore,
        reminders=reminders,
    )


def _model(received: list[list]) -> FunctionModel:
    """Build a model that records each request, calls ``ping`` once, then answers."""

    async def stream_function(messages, info) -> Any:
        received.append(messages)
        answered = any(
            getattr(part, "part_kind", "") == "tool-return"
            for message in messages
            for part in message.parts
        )
        if answered:
            yield "done"
            return
        yield {
            0: DeltaToolCall(name="ping", json_args="{}", tool_call_id="call-1")
        }

    return FunctionModel(stream_function=stream_function)



def _texts(messages: list) -> list[str]:
    """Return the text of every text-bearing part a list of messages holds."""
    return [
        str(part.content)
        for message in messages
        for part in getattr(message, "parts", ())
        if getattr(part, "part_kind", "")
        in ("user-prompt", "system-prompt", "text", "tool-return")
    ]


def _reminders_in_history(messages: list) -> list[tuple[str, str]]:
    """Return ``(scope, content)`` of every reminder part the history holds."""
    return [
        (part.scope, part.content)
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, SystemPromptPart)
    ]


async def _run(harness: Harness, session, **run_kwargs):
    """Run one turn that makes two model requests and return what was recorded."""
    received: list[list] = []
    run = await harness.run(
        session,
        "hello",
        bus=EventBus(),
        model_override=_model(received),
        **run_kwargs,
    )
    result = await run.await_result()
    return received, result.all_messages()


async def test_every_request_holds_one_part_per_reminder(tmp_path):
    harness = _harness([FakeReminder(FIRST), FakeReminder(SECOND)])
    session = harness.start_session(_spec(), project_root=str(tmp_path), mode_name="agent")

    received, messages = await _run(harness, session)

    assert len(received) == 2
    for request in received:
        # Each request shows the model every reminder, in order. A model
        # without native request-scoped prompts reads them as system text.
        shown = [text for text in _texts(request) if FIRST in text or SECOND in text]
        assert [FIRST if FIRST in text else SECOND for text in shown] == [FIRST, SECOND]
        assert "hello" in _texts(request)
    # One request-scoped part per reminder is stored for each request, in order.
    assert _reminders_in_history(messages) == [
        ("request", FIRST),
        ("request", SECOND),
        ("request", FIRST),
        ("request", SECOND),
    ]


def _as_text(content) -> str:
    """Return a user prompt's content as text, whether plain or a list."""
    if isinstance(content, str):
        return content
    return " ".join(map(str, content))


def _prompt_texts(messages: list) -> list[str]:
    """Return the text of every user prompt a list of messages holds."""
    return [
        _as_text(part.content)
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart)
    ]


async def test_prompt_and_user_turn_hold_no_reminder_text(tmp_path):
    harness = _harness([FakeReminder(FIRST)])
    session = harness.start_session(_spec(), project_root=str(tmp_path), mode_name="agent")

    _, messages = await _run(harness, session)

    prompts = _prompt_texts(messages)
    assert prompts
    assert all(prompt == "hello" for prompt in prompts)
    history = await session.history()
    assert [turn.content for turn in history if turn.role == "user"] == ["hello"]


async def test_failing_reminder_provider_is_skipped(tmp_path):
    harness = _harness([BrokenReminder(), FakeReminder(SECOND)])
    session = harness.start_session(_spec(), project_root=str(tmp_path), mode_name="agent")

    _, messages = await _run(harness, session)

    assert _reminders_in_history(messages) == [("request", SECOND), ("request", SECOND)]


async def test_structured_prompt_gets_the_reminder_parts(tmp_path):
    harness = _harness([FakeReminder(FIRST)])
    session = harness.start_session(_spec(), project_root=str(tmp_path), mode_name="agent")

    _, messages = await _run(harness, session, prompt_override=["structured question"])

    assert _reminders_in_history(messages) == [("request", FIRST), ("request", FIRST)]
    prompts = _prompt_texts(messages)
    assert "structured question" in prompts
    assert all(FIRST not in prompt for prompt in prompts)
