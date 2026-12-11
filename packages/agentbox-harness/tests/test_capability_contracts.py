"""Contracts of the pydantic-ai capability hooks the harness capabilities rely on.

These tests pin, on the installed pydantic-ai, the dispatcher behaviour the
harness capabilities in ``agentbox_harness.capabilities`` are designed against.
They use no agentbox production code, so a failure here means the library
changed a contract rather than a harness regression.
"""

from typing import Any

import pytest
from pydantic_ai import Agent, AgentRunResultEvent, ModelRetry, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import (
    ModelContextWindowExceededError,
    RetryModelRequest,
)
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.function import DeltaToolCall, FunctionModel


class ErrorRecorder(AbstractCapability[Any]):
    """Capability that records the errors a tool error hook receives.

    Attributes:
        seen: Class names of the errors the hook was called with.
    """

    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour
        self.seen: list[str] = []

    async def on_tool_execute_error(
        self,
        ctx: RunContext[Any],
        *,
        call: Any,
        tool_def: Any,
        args: dict[str, Any],
        error: Exception,
    ) -> Any:
        self.seen.append(type(error).__name__)
        if self.behaviour == "return":
            return None
        if self.behaviour == "retry":
            raise ModelRetry(f"{tool_def.name} failed: {error}")
        if self.behaviour == "value":
            return "fallback"
        raise error


class RequestRecorder(AbstractCapability[Any]):
    """Capability that records each model-request attempt.

    Attributes:
        attempts: ``attempt`` of every request prepared, in order.
        contexts: Identity of the request context of every attempt.
        seen: Class names of the errors the request error hook received.
    """

    def __init__(self, behaviour: str = "raise") -> None:
        self.behaviour = behaviour
        self.attempts: list[int] = []
        self.contexts: list[int] = []
        self.seen: list[str] = []

    async def prepare_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        self.attempts.append(request_context.attempt)
        self.contexts.append(id(request_context))
        return request_context

    async def on_model_request_error(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        error: Exception,
    ) -> ModelResponse:
        self.seen.append(type(error).__name__)
        if self.behaviour == "retry":
            raise RetryModelRequest()
        if self.behaviour == "return":
            return None  # ty: ignore[invalid-explicit-return]
        raise error


class NoteCapability(AbstractCapability[Any]):
    """Capability that adds a request-scoped system prompt to every request."""

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        ctx.enqueue(SystemPromptPart(content="note", scope="request"))
        return request_context


def _model(
    *, fail_first: bool = False, tool_call: bool = False
) -> tuple[FunctionModel, list[list]]:
    """Build a model that records what it receives and answers in a fixed order.

    Args:
        fail_first: Raise a context-window error on the first call.
        tool_call: Request ``risky`` on the first call that does not fail.

    Returns:
        The model and the list each call's messages are appended to.
    """
    received: list[list] = []
    state = {"first": True}

    async def stream_function(messages, info) -> Any:
        received.append(messages)
        first, state["first"] = state["first"], False
        if first and fail_first:
            raise ModelContextWindowExceededError("test", "too long")
        if tool_call and not _has_tool_return(received[-1]):
            yield {
                0: DeltaToolCall(name="risky", json_args="{}", tool_call_id="call-1")
            }
            return
        yield "done"

    return FunctionModel(stream_function=stream_function), received


def _has_tool_return(messages: list) -> bool:
    """Whether a request already carries the answer to the ``risky`` call."""
    return any(
        getattr(part, "part_kind", "") == "tool-return"
        for message in messages
        for part in message.parts
    )


def _agent(model: FunctionModel, *capabilities: AbstractCapability[Any]) -> tuple[Agent, dict]:
    """Build an agent with one tool whose failure is controlled by a shared dict."""
    state: dict[str, BaseException | None] = {"error": None}

    async def risky(ctx: RunContext[Any]) -> str:
        if state["error"] is not None:
            raise state["error"]
        return "ok"

    # Tools are passed to the constructor, the way ``build_agent`` passes them.
    agent = Agent(model, tools=[risky], capabilities=list(capabilities))
    return agent, state


async def _run(agent: Agent) -> Any:
    """Run ``agent`` to completion and return its result."""
    final = None
    async with agent.run_stream_events("hi") as events:
        async for event in events:
            if isinstance(event, AgentRunResultEvent):
                final = event.result
    return final


def _texts(messages: list) -> list[str]:
    """Return the text of every text-bearing part a list of messages holds."""
    texts = []
    for message in messages:
        for part in getattr(message, "parts", ()):
            kind = getattr(part, "part_kind", "")
            if kind in ("user-prompt", "system-prompt", "text", "retry-prompt", "tool-return"):
                texts.append(str(part.content))
    return texts


def _tool_answers(messages: list) -> str:
    """Return everything the model is told in answer to a tool call."""
    return "\n".join(
        str(part.content)
        for message in messages
        for part in getattr(message, "parts", ())
        if getattr(part, "part_kind", "") in ("tool-return", "retry-prompt")
    )


async def test_returned_value_is_the_tool_result():
    model, received = _model(tool_call=True)
    inner = ErrorRecorder("value")
    # Error hooks run from the last capability in the list to the first, so
    # ``inner`` is listed last and is the first hook to see the error.
    agent, state = _agent(model, ErrorRecorder("return"), inner)
    state["error"] = ValueError("boom")

    result = await _run(agent)

    assert "fallback" in _tool_answers(result.all_messages())
    assert len(received) == 2


async def test_return_ends_the_error_chain():
    model, _ = _model(tool_call=True)
    inner = ErrorRecorder("return")
    outer = ErrorRecorder("value")
    agent, state = _agent(model, outer, inner)
    state["error"] = ValueError("boom")

    await _run(agent)

    assert inner.seen == ["ValueError"]
    assert outer.seen == []


async def test_raised_error_reaches_the_next_hook():
    model, _ = _model(tool_call=True)
    inner = ErrorRecorder("raise")
    outer = ErrorRecorder("raise")
    agent, state = _agent(model, outer, inner)
    state["error"] = ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await _run(agent)

    assert inner.seen == ["ValueError"]
    assert outer.seen == ["ValueError"]


async def test_hook_model_retry_reaches_the_model():
    model, _ = _model(tool_call=True)
    inner = ErrorRecorder("retry")
    outer = ErrorRecorder("raise")
    agent, state = _agent(model, outer, inner)
    state["error"] = ValueError("boom")

    result = await _run(agent)

    assert inner.seen == ["ValueError"]
    assert outer.seen == ["ModelRetry"]
    assert "risky failed: boom" in _tool_answers(result.all_messages())


async def test_tool_model_retry_skips_the_error_hook():
    model, _ = _model(tool_call=True)
    inner = ErrorRecorder("value")
    agent, state = _agent(model, inner)
    state["error"] = ModelRetry("again")

    result = await _run(agent)

    assert inner.seen == []
    assert "again" in _tool_answers(result.all_messages())


async def test_retry_model_request_runs_prepare_on_attempt_two():
    model, received = _model(fail_first=True)
    recorder = RequestRecorder("retry")
    agent = Agent(model, capabilities=[recorder])

    result = await _run(agent)

    assert recorder.seen == ["ModelContextWindowExceededError"]
    assert recorder.attempts == [1, 2]
    assert len(received) == 2
    assert "done" in _texts(result.all_messages())


async def test_request_error_hook_raise_keeps_the_chain():
    model, _ = _model(fail_first=True)
    inner = RequestRecorder("raise")
    outer = RequestRecorder("value")
    agent = Agent(model, capabilities=[outer, inner])

    with pytest.raises(ModelContextWindowExceededError):
        await _run(agent)

    assert inner.seen == ["ModelContextWindowExceededError"]
    assert outer.seen == ["ModelContextWindowExceededError"]


async def test_request_error_hook_return_ends_the_chain():
    model, received = _model(fail_first=True)
    inner = RequestRecorder("return")
    outer = RequestRecorder("retry")
    agent = Agent(model, capabilities=[outer, inner])

    # A returned value ends the chain, but it is not a response the run can
    # use: the next hook never runs and no second attempt is made.
    with pytest.raises(AttributeError):
        await _run(agent)

    assert inner.seen == ["ModelContextWindowExceededError"]
    assert outer.seen == []
    assert len(received) == 1


async def test_attempts_restart_for_a_new_request_step():
    model, received = _model(fail_first=True, tool_call=True)
    recorder = RequestRecorder("retry")
    agent, _ = _agent(model, recorder)

    await _run(agent)

    # The retried attempt is the same request, so the same context object is
    # prepared again; the request step that follows the tool call is a new one.
    assert recorder.attempts == [1, 2, 1]
    assert recorder.contexts[0] == recorder.contexts[1]
    assert recorder.contexts[2] != recorder.contexts[0]
    assert len(received) == 3


async def test_request_scoped_system_prompt_is_in_every_request():
    model, received = _model(tool_call=True)
    agent, _ = _agent(model, NoteCapability())

    result = await _run(agent)

    assert len(received) == 2
    for messages in received:
        assert any("note" in text for text in _texts(messages))
    notes = [
        part
        for message in result.all_messages()
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, SystemPromptPart) and part.content == "note"
    ]
    assert [part.scope for part in notes] == ["request", "request"]
    # The note is a system prompt: the user's message is sent on its own.
    assert [
        part.content
        for message in result.all_messages()
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart)
    ] == ["hi"]
