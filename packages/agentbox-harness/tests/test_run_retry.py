"""A context-window overflow is recovered inside the run, through compaction."""

from typing import Any

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelContextWindowExceededError, RetryModelRequest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel

from agentbox_harness.compaction import CompactionConfig
from agentbox_harness.context_editing import ContextEditingConfig
from agentbox_harness.events import EventBus
from agentbox_harness.harness import Harness
from agentbox_harness.session import InMemoryMessageLogStore, Session, Turn
from agentbox_harness.spec import DEFAULT_MODES, AgentSpec, ModelBinding, NativeToolBinding
from agentbox_harness.tools.registry import ToolRegistry

REMINDER = "<lsp_diagnostics>reminder</lsp_diagnostics>"


class AttemptRecorder(AbstractCapability[Any]):
    """Capability recording every request the graph prepares, before the model sees it.

    Attributes:
        requests: Messages of every prepared attempt, in order.
    """

    def __init__(self) -> None:
        self.requests: list[list] = []

    async def prepare_model_request(
        self, ctx: Any, request_context: ModelRequestContext
    ) -> ModelRequestContext:
        # The list itself is kept, not a copy: a later capability rewrites it
        # in place, and the test wants the request as the model received it.
        self.requests.append(request_context.messages)
        return request_context

    async def on_model_request_error(
        self, ctx: Any, *, request_context: ModelRequestContext, error: Exception
    ) -> ModelResponse:
        # Stand-in for any other capability that retries a request step: a
        # ``RuntimeError`` asks for another attempt of the same request.
        if isinstance(error, RuntimeError):
            raise RetryModelRequest()
        raise error


def _spec() -> AgentSpec:
    return AgentSpec(
        name="coder",
        description="d",
        instructions="i",
        tool_bindings=[NativeToolBinding(name="ping")],
        mode_definitions=list(DEFAULT_MODES),
        model_binding=ModelBinding(model="test", provider="test"),
    )


async def _session() -> Session:
    """Build a session holding six earlier turns, enough history to compact."""
    session = Session(
        session_id="s1",
        project_root=".",
        agent_spec=_spec(),
        store=InMemoryMessageLogStore(),
        head_id=None,
    )
    for index in range(6):
        role = "user" if index % 2 == 0 else "assistant"
        await session.append(
            Turn(id=f"t{index}", role=role, content=f"turn {index}", parent_id=None),
            parent_id=session.head_id,
        )
    return session


def _harness(
    reminders: list | None = None,
    *,
    context_editing: ContextEditingConfig | None = None,
    plugin_hooks: AbstractCapability[Any] | None = None,
) -> Harness:
    """Build a harness that keeps the two newest turns when it compacts."""
    registry = ToolRegistry()

    async def ping() -> str:
        return "pong"

    registry.register_native("ping", ping)
    return Harness(
        registry=registry,
        model=TestModel(),
        store_factory=InMemoryMessageLogStore,
        compaction=CompactionConfig(keep_turns=2, input_budget_tokens=100_000),
        reminders=reminders,
        context_editing=context_editing,
        plugin_hooks=plugin_hooks,
    )


def _model(
    received: list[list],
    *,
    overflow_on: tuple[int, ...] = (),
    tool_call_on: int | None = None,
    error_on: dict[int, Exception] | None = None,
) -> FunctionModel:
    """Build a model that records each call and fails on the calls chosen.

    Args:
        received: List each call's messages are appended to.
        overflow_on: Calls that raise a context-window error.
        tool_call_on: Call that requests the ``ping`` tool.
        error_on: Calls that raise another error, by call number.

    Returns:
        The model; its non-streamed side answers the compaction summarizer.
    """
    state = {"calls": 0}

    def summary(messages, info) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="SUMMARY")])

    async def stream_function(messages, info) -> Any:
        state["calls"] += 1
        received.append(messages)
        call = state["calls"]
        if call in overflow_on:
            raise ModelContextWindowExceededError("test", "too long")
        if error_on and call in error_on:
            raise error_on[call]
        if call == tool_call_on:
            yield {0: DeltaToolCall(name="ping", json_args="{}", tool_call_id="call-1")}
            return
        yield "done"

    return FunctionModel(function=summary, stream_function=stream_function)


async def _run(harness: Harness, received: list[list], **model_kwargs) -> tuple[Any, Any]:
    """Run one turn with the recording model and return the outcome and result."""
    session = await _session()
    run = await harness.run(
        session,
        "hello",
        bus=EventBus(),
        model_override=_model(received, **model_kwargs),
    )
    outcome = await run.await_outcome()
    result = await run.await_result() if outcome.status == "success" else None
    return outcome, result


def _user_prompts(messages: list) -> list[str]:
    """Return the text of every user prompt a list of messages holds."""
    return [
        content if isinstance(content, str) else " ".join(map(str, content))
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart)
        for content in [part.content]
    ]


def _request_scoped(messages: list) -> list[str]:
    """Return the text of every request-scoped system prompt a list holds."""
    return [
        part.content
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, SystemPromptPart) and part.scope == "request"
    ]


def _texts(messages: list) -> str:
    """Return the text of every text-bearing part a list of messages holds."""
    return "\n".join(
        str(part.content)
        for message in messages
        for part in getattr(message, "parts", ())
        if getattr(part, "part_kind", "") in ("user-prompt", "text", "tool-return")
    )


def _assert_summary_then_turn_once(messages: list) -> None:
    """Assert a request starts with the summary and holds the user turn once."""
    prompts = _user_prompts(messages)
    assert prompts[0].startswith("Earlier conversation summary")
    assert prompts.count("hello") == 1


async def test_overflow_is_recovered_inside_the_run():
    received: list[list] = []
    outcome, _ = await _run(_harness(), received, overflow_on=(1,))

    assert outcome.status == "success", outcome
    # One failed attempt and one retry: no second run was started.
    assert len(received) == 2
    _assert_summary_then_turn_once(received[1])


async def test_summary_turn_is_persisted():
    recorder = AttemptRecorder()
    harness = _harness([_Reminder(REMINDER)], plugin_hooks=recorder)
    session = await _session()

    run = await harness.run(
        session, "hello", bus=EventBus(), model_override=_model([], overflow_on=(1,))
    )
    outcome = await run.await_outcome()

    assert outcome.status == "success", outcome
    roles = [turn.role for turn in await session.history()]
    assert roles.count("summary") == 1
    assert [turn.content for turn in await session.history() if turn.role == "user"][-1] == "hello"


class _Reminder:
    """Reminder provider returning one text."""

    def __init__(self, text: str) -> None:
        self.text = text

    async def reminder(self, session):
        return self.text


async def test_retry_request_carries_the_turn_once_and_the_reminders():
    recorder = AttemptRecorder()
    received: list[list] = []
    harness = _harness([_Reminder(REMINDER)], plugin_hooks=recorder)

    outcome, _ = await _run(harness, received, overflow_on=(1,), tool_call_on=2)

    assert outcome.status == "success", outcome
    # Attempts of the recovered request, then one attempt of the next request step.
    assert len(recorder.requests) == 3
    _assert_summary_then_turn_once(recorder.requests[1])
    assert _request_scoped(recorder.requests[1]) == [REMINDER]
    assert "<system>" not in _texts(recorder.requests[1])
    # The next request step is sent the reminder again, on top of its own
    # tool return. The history keeps the reminder carried into the retry as
    # a superseded part; the model is shown one reminder in each request.
    assert _request_scoped(recorder.requests[2]) == [REMINDER, REMINDER]
    assert "pong" in _texts(recorder.requests[2])
    assert [_texts(request).count("reminder") for request in received] == [1, 1, 1]


async def test_second_overflow_is_not_recovered():
    received: list[list] = []
    outcome, result = await _run(_harness(), received, overflow_on=(1, 2))

    assert outcome.status != "success"
    assert result is None
    # The failed attempt, the retry, and nothing more.
    assert len(received) == 2


async def test_later_step_retry_keeps_its_own_messages():
    recorder = AttemptRecorder()
    received: list[list] = []
    harness = _harness(plugin_hooks=recorder)

    outcome, _ = await _run(
        harness,
        received,
        overflow_on=(1,),
        tool_call_on=2,
        error_on={3: RuntimeError("overloaded")},
    )
    assert outcome.status == "success", outcome
    # Recovery retry of the first request, then two attempts of the next step.
    assert len(recorder.requests) == 4
    assert "pong" in _texts(recorder.requests[3])
    _assert_summary_then_turn_once(recorder.requests[3])


async def test_retry_request_with_context_editing():
    recorder = AttemptRecorder()
    received: list[list] = []
    harness = _harness(
        [_Reminder(REMINDER)],
        context_editing=ContextEditingConfig(enabled=True),
        plugin_hooks=recorder,
    )

    outcome, _ = await _run(harness, received, overflow_on=(1,))

    assert outcome.status == "success", outcome
    _assert_summary_then_turn_once(recorder.requests[1])
    assert _request_scoped(recorder.requests[1]) == [REMINDER]
