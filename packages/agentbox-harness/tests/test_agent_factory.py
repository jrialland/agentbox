from pydantic_ai import Agent
from pydantic_ai.capabilities import AbstractCapability, ProcessHistory
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models.test import TestModel

from agentbox_harness import agent_factory
from agentbox_harness.agent_factory import build_agent
from agentbox_harness.capabilities import (
    ContextRecoveryCapability,
    ReminderCapability,
    ToolErrorGuard,
    ToolHookCapability,
)
from agentbox_harness.context_editing import ContextEditingConfig
from agentbox_harness.spec import (
    AgentSpec,
    McpToolBinding,
    Mode,
    ModelBinding,
    NativeToolBinding,
)
from agentbox_harness.tools.registry import ToolRegistry


async def write_file(path: str, content: str) -> str:
    return "ok"


def _spec(tool_bindings=None) -> AgentSpec:
    return AgentSpec(
        name="coder",
        description="writes code",
        instructions="Be helpful.",
        tool_bindings=tool_bindings or [],
        model_binding=ModelBinding(model="test", provider="test"),
    )


def test_build_agent_sets_instructions_and_tools():
    reg = ToolRegistry()
    reg.register_native("write_file", write_file, required_flags=("write",))

    spec = _spec([NativeToolBinding(name="write_file")])
    agent = build_agent(spec, Mode(name="agent", flags={"write": True}), reg, TestModel())

    assert isinstance(agent, Agent)
    result = agent.run_sync("hi", model=TestModel())
    assert result is not None


def test_build_agent_attaches_mcp_toolsets():
    reg = ToolRegistry()
    spec = _spec([McpToolBinding(server_url="https://example.com/mcp")])

    agent = build_agent(spec, Mode(name="agent", flags={}), reg, TestModel())

    mcp = [t for t in agent.toolsets if isinstance(t, MCPToolset)]
    assert len(mcp) == 1


def test_build_agent_attaches_context_editing_capability():
    reg = ToolRegistry()
    agent = build_agent(
        _spec(),
        Mode(name="agent", flags={"write": True}),
        reg,
        TestModel(),
        context_editing=ContextEditingConfig(enabled=True),
    )

    capabilities = agent._root_capability.capabilities  # pyright: ignore[reportPrivateUsage,reportAttributeAccessIssue]
    assert any(isinstance(cap, ProcessHistory) for cap in capabilities)


def test_build_agent_skips_context_editing_when_disabled():
    reg = ToolRegistry()
    agent = build_agent(
        _spec(),
        Mode(name="agent", flags={"write": True}),
        reg,
        TestModel(),
        context_editing=ContextEditingConfig(enabled=False),
    )

    capabilities = agent._root_capability.capabilities  # pyright: ignore[reportPrivateUsage,reportAttributeAccessIssue]
    assert not any(isinstance(cap, ProcessHistory) for cap in capabilities)


def test_build_agent_uses_provided_stdio_toolsets():
    from pydantic_ai.mcp import MCPToolset

    reg = ToolRegistry()
    provided = MCPToolset("https://example.com/stdio", id="provided")
    spec = _spec(
        [
            McpToolBinding(id="local", command="python", args=["-m", "srv"]),
            McpToolBinding(server_url="https://example.com/mcp"),
        ]
    )

    agent = build_agent(
        spec,
        Mode(name="agent", flags={}),
        reg,
        TestModel(),
        stdio_toolsets=[provided],
    )

    mcp = [t for t in agent.toolsets if isinstance(t, MCPToolset)]
    assert len(mcp) == 2
    assert provided in mcp
    assert all(t is not provided for t in mcp if t.id != "provided")


class _Plugin(AbstractCapability):
    """Stand-in for the plugin hooks capability."""


async def _tool_hook(ctx) -> str | None:
    return None


async def _compact() -> list:
    return []


def _built_capabilities(monkeypatch, **kwargs) -> list:
    """Build an agent and return the capability list handed to its constructor."""
    captured: dict = {}

    class RecordingAgent:
        def __init__(self, **init_kwargs):
            captured.update(init_kwargs)

    monkeypatch.setattr(agent_factory, "Agent", RecordingAgent)
    registry = ToolRegistry()
    registry.register_native("write_file", write_file, required_flags=("write",))
    agent_factory.build_agent(
        _spec([NativeToolBinding(name="write_file")]),
        Mode(name="agent", flags={"write": True}),
        registry,
        TestModel(),
        **kwargs,
    )
    return captured["capabilities"]


def test_build_agent_orders_capabilities(monkeypatch):
    capabilities = _built_capabilities(
        monkeypatch,
        context_editing=ContextEditingConfig(enabled=True),
        plugin_hooks=_Plugin(),
        tool_hooks=[_tool_hook],
        reminders=["reminder"],
        compact=_compact,
        user_turn_recorded=True,
    )

    # Context editing and plugin hooks first, then the harness capabilities,
    # and the tool error guard last, so that it is the first error hook to run.
    assert [type(capability) for capability in capabilities] == [
        ProcessHistory,
        _Plugin,
        ReminderCapability,
        ToolHookCapability,
        ContextRecoveryCapability,
        ToolErrorGuard,
    ]
    assert capabilities[2].reminders == ["reminder"]
    assert capabilities[3].hooks == [_tool_hook]
    assert capabilities[3].covered == frozenset({"write_file"})
    assert capabilities[5].covered == frozenset({"write_file"})


def test_build_agent_without_optional_inputs_adds_only_the_guard(monkeypatch):
    capabilities = _built_capabilities(monkeypatch)

    assert [type(capability) for capability in capabilities] == [ToolErrorGuard]
