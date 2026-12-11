"""Post-success tool hooks offered through ``ToolHookCapability``.

These tests replace the hook tests the tool registry used to carry: the
registry now stores tool definitions only.
"""

from typing import Any

from loguru import logger
from pydantic_ai import Agent, AgentRunResultEvent
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.tools import RunContext, ToolDefinition

from agentbox_harness.capabilities import ToolHookCapability

COVERED = frozenset({"echo"})


def _capability(hooks: list, covered: frozenset[str] = COVERED) -> ToolHookCapability:
    """Build the capability the way ``build_agent`` builds its list."""
    return ToolHookCapability(hooks, covered=covered)


async def _after(capability: ToolHookCapability, *, result: Any = "ok", name: str = "echo") -> Any:
    """Run one successful call through the capability's hook directly.

    Args:
        capability: Capability whose after hook receives the call.
        result: Value the tool function returned.
        name: Name of the tool that ran.

    Returns:
        The result the capability keeps.
    """
    call = ToolCallPart(tool_name=name, args={}, tool_call_id="call-1")
    return await capability.after_tool_execute(
        None,  # ty: ignore[invalid-argument-type]
        call=call,
        tool_def=ToolDefinition(name=name),
        args={"text": "hi"},
        result=result,
    )


def _has_tool_return(messages: list) -> bool:
    return any(
        getattr(part, "part_kind", "") == "tool-return"
        for message in messages
        for part in message.parts
    )


def _tool_answer(messages: list) -> str:
    """Return what the model is told in answer to the ``echo`` call."""
    return "\n".join(
        str(part.content)
        for message in messages
        for part in message.parts
        if getattr(part, "part_kind", "") == "tool-return"
    )


async def _run(
    hooks: list, *, covered: frozenset[str] = COVERED, output: Any = "ok"
) -> str:
    """Run one turn that calls ``echo`` once and return the tool answer.

    Args:
        hooks: Hooks the agent's capability list holds.
        covered: Tools whose calls are offered to the hooks.
        output: Value ``echo`` returns.

    Returns:
        The tool answer the model receives, after the hooks.
    """

    async def echo(ctx: RunContext[Any], text: str) -> str:
        return output

    async def stream_function(messages, info) -> Any:
        if not _has_tool_return(messages):
            yield {
                0: DeltaToolCall(
                    name="echo", json_args='{"text": "hi"}', tool_call_id="call-1"
                )
            }
            return
        yield "done"

    agent = Agent(
        FunctionModel(stream_function=stream_function),
        tools=[echo],
        capabilities=[ToolHookCapability(hooks, covered=covered)],
    )
    final: Any = None
    async with agent.run_stream_events("hi") as events:
        async for event in events:
            if isinstance(event, AgentRunResultEvent):
                final = event.result
    return _tool_answer(final.all_messages())


async def test_hook_receives_name_args_and_result():
    seen: list[tuple] = []

    async def hook(ctx) -> str | None:
        seen.append((ctx.tool_name, ctx.args, ctx.result))
        return None

    await _run([hook])

    assert seen == [("echo", {"text": "hi"}, "ok")]


async def test_hook_text_is_appended_to_a_string_result():
    async def note(ctx) -> str | None:
        return "note"

    assert await _run([note]) == "ok\n\nnote"
    assert await _after(_capability([note])) == "ok\n\nnote"


async def test_hook_text_leaves_a_non_string_result_unchanged():
    async def extra(ctx) -> str | None:
        return "extra"

    result = {"ok": True}

    assert await _after(_capability([extra]), result=result) is result


async def test_failing_hook_is_logged_and_skipped():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    try:

        async def boom(ctx) -> str | None:
            raise RuntimeError("nope")

        async def note(ctx) -> str | None:
            return "note"

        answer = await _run([boom, note])
    finally:
        logger.remove(sink)

    assert answer == "ok\n\nnote"
    assert sum("tool hook failed tool=echo" in line for line in lines) == 1


async def test_hooks_run_in_registration_order():
    order: list[str] = []

    async def one(ctx) -> str | None:
        order.append("one")
        return "one"

    async def two(ctx) -> str | None:
        order.append("two")
        return "two"

    assert await _run([one, two]) == "ok\n\none\n\ntwo"
    assert order == ["one", "two"]


async def test_tool_outside_covered_is_not_offered():
    seen: list[str] = []

    async def hook(ctx) -> str | None:
        seen.append(ctx.tool_name)
        return "note"

    assert await _run([hook], covered=frozenset({"other"})) == "ok"
    assert seen == []
