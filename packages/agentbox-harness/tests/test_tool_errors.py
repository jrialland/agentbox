from typing import Any

import pytest
from loguru import logger
from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel

from agentbox_harness.capabilities import ToolErrorGuard
from agentbox_harness.events import EventBus
from agentbox_harness.harness import Harness
from agentbox_harness.session import InMemoryMessageLogStore
from agentbox_harness.spec import (
    DEFAULT_MODES,
    AgentSpec,
    ModelBinding,
    NativeToolBinding,
)
from agentbox_harness.tools.filesystem import FilesystemToolbox
from agentbox_harness.tools.registry import ToolRegistry


def _has_tool_return(messages) -> bool:
    return any(
        getattr(part, "part_kind", "") == "tool-return"
        for message in messages
        for part in message.parts
    )


def _has_tool_return(messages) -> bool:
    return any(
        getattr(part, "part_kind", "") == "tool-return"
        for message in messages
        for part in message.parts
    )


def _tool_answers(messages) -> str:
    """Return everything the model is told in answer to a tool call."""
    return "\n".join(
        str(part.content)
        for message in messages
        for part in message.parts
        if getattr(part, "part_kind", "") == "tool-return"
    )


async def _call_lookup_once(messages, info):
    if not _has_tool_return(messages):
        yield {
            0: DeltaToolCall(
                name="lookup", json_args='{"path": "a"}', tool_call_id="call-1"
            )
        }
        return
    yield "done"


def _lookup_registry():
    """Register ``lookup``; the returned dict controls whether it raises."""
    registry = ToolRegistry()
    state: dict[str, BaseException | None] = {"error": None}

    async def lookup(path: str) -> str:
        if state["error"] is not None:
            raise state["error"]
        return "ok"

    registry.register_native("lookup", lookup)
    return registry, state


def _lookup_spec() -> AgentSpec:
    return AgentSpec(
        name="coder",
        description="d",
        instructions="i",
        tool_bindings=[NativeToolBinding(name="lookup")],
        mode_definitions=list(DEFAULT_MODES),
        model_binding=ModelBinding(model="test", provider="test"),
    )


async def _run_lookup(error: BaseException) -> tuple[Any, list[str]]:
    """Run one turn that calls ``lookup`` once, failing with ``error``.

    Returns:
        The run result and every line logged while the run was active.
    """
    registry, state = _lookup_registry()
    state["error"] = error
    logs: list[str] = []
    sink = logger.add(lambda message: logs.append(str(message)), level="DEBUG")
    try:
        harness = Harness(
            registry=registry,
            model=TestModel(),
            store_factory=InMemoryMessageLogStore,
        )
        session = harness.start_session(_lookup_spec(), project_root=".", mode_name="agent")
        run = await harness.run(
            session,
            "look it up",
            bus=EventBus(),
            model_override=FunctionModel(stream_function=_call_lookup_once),
        )
        result = await run.await_result()
    finally:
        logger.remove(sink)
    return result, logs


async def test_covered_tool_failure_becomes_a_retry():
    result, logs = await _run_lookup(ValueError("boom"))

    assert "lookup failed: boom" in _tool_answers(result.all_messages())
    assert sum("tool failed name=lookup error=boom" in line for line in logs) == 1


async def test_failure_without_message_is_named_by_its_class():
    result, logs = await _run_lookup(ValueError())

    assert "lookup failed: ValueError" in _tool_answers(result.all_messages())
    assert sum("tool failed name=lookup error=ValueError" in line for line in logs) == 1


async def test_tool_retry_is_passed_on_and_not_logged():
    result, logs = await _run_lookup(ModelRetry("again"))

    assert "again" in _tool_answers(result.all_messages())
    assert not any("tool failed" in line for line in logs)


async def test_uncovered_tool_error_reaches_the_next_hook():
    seen: list[Exception] = []

    class Recorder(AbstractCapability[Any]):
        async def on_tool_execute_error(
            self,
            ctx: RunContext[Any],
            *,
            call: Any,
            tool_def: Any,
            args: dict,
            error: Exception,
        ) -> Any:
            seen.append(error)
            raise error

    async def lookup(ctx: RunContext[Any], path: str) -> str:
        raise ValueError("boom")

    # The guard is listed last, as ``build_agent`` lists it, so it runs first.
    capabilities: list[AbstractCapability[Any]] = [
        Recorder(),
        ToolErrorGuard(covered=frozenset()),
    ]
    agent = Agent(
        FunctionModel(stream_function=_call_lookup_once),
        tools=[lookup],
        capabilities=capabilities,
    )

    with pytest.raises(ValueError, match="boom"):
        async with agent.run_stream_events("hi") as events:
            async for _ in events:
                pass

    assert [type(error).__name__ for error in seen] == ["ValueError"]


async def test_tool_error_is_returned_to_model(tmp_path):
    (tmp_path / "file.txt").write_text("a\nb\n", encoding="utf-8")
    box = FilesystemToolbox(tmp_path)
    registry = ToolRegistry()
    registry.register_native("read_text_file", box.read_text_file)

    spec = AgentSpec(
        name="coder",
        description="d",
        instructions="i",
        tool_bindings=[NativeToolBinding(name="read_text_file")],
        mode_definitions=list(DEFAULT_MODES),
        model_binding=ModelBinding(model="test", provider="test"),
    )
    harness = Harness(
        registry=registry,
        model=TestModel(),
        store_factory=InMemoryMessageLogStore,
    )
    session = harness.start_session(spec, project_root=str(tmp_path), mode_name="agent")
    captured = []

    async def stream_fn(messages, info):
        captured.append(messages)
        if not _has_tool_return(messages):
            yield {
                0: DeltaToolCall(
                    name="read_text_file",
                    json_args='{"path": "file.txt", "head": 1, "tail": 1}',
                    tool_call_id="call-1",
                )
            }
            return
        yield "Recovered"

    outcome = await harness.run_turn(
        session,
        "read the file",
        bus=EventBus(),
        model_override=FunctionModel(stream_function=stream_fn),
    )

    assert outcome.status == "success", outcome
    history = await session.history()
    assert history[-1].role == "assistant"
    assert history[-1].content == "Recovered"
    tool_returns = [
        getattr(part, "content", "")
        for message in captured[-1]
        for part in message.parts
        if getattr(part, "part_kind", "") == "tool-return"
    ]
    assert any("mutually exclusive" in str(content) for content in tool_returns)
