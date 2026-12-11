"""Build pydantic-ai agents from an Agent configuration and mode.

The factory resolves native and MCP tools and attaches the agent's ordered
capability list: context editing and plugin hooks first, then the harness
capabilities (reminders, tool hooks, context-window recovery), and the tool
error guard last.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from loguru import logger
from pydantic_ai import Agent
from pydantic_ai.capabilities import AbstractCapability, ProcessHistory
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model

from agentbox_harness.capabilities import (
    ContextRecoveryCapability,
    ReminderCapability,
    ToolErrorGuard,
    ToolHook,
    ToolHookCapability,
)
from agentbox_harness.context_editing import (
    ContextEditingConfig,
    make_context_editing_processor,
)
from agentbox_harness.spec import AgentSpec, McpToolBinding, Mode, NativeToolBinding
from agentbox_harness.subagent_sessions import build_subagent_session_tools
from agentbox_harness.tools.mcp import build_mcp_toolset
from agentbox_harness.tools.registry import ToolRegistry


def _tool_name(tool: Callable) -> str:
    """Return the name pydantic-ai exposes a tool function under."""
    return getattr(tool, "__name__", "tool")


def build_agent(
    spec: AgentSpec,
    mode: Mode,
    registry: ToolRegistry,
    model: Model,
    subagent_session_runner=None,
    session_id: str | None = None,
    stdio_toolsets: list[MCPToolset] | None = None,
    context_editing: ContextEditingConfig | None = None,
    plugin_hooks: AbstractCapability | None = None,
    tool_hooks: Sequence[ToolHook] | None = None,
    reminders: Sequence[str] | None = None,
    compact: Callable[[], Awaitable[list[ModelMessage] | None]] | None = None,
    user_turn_recorded: bool = False,
) -> Agent:
    """Build the pydantic-ai agent used for one session run.

    Native tools come from the registry filtered by the mode, subagent-session
    tools are added when the mode allows them, and MCP bindings become
    toolsets. Failures of those tools surface to the model as retries through
    the tool error guard, the last capability of the list.

    Args:
        spec: Agent configuration providing the name, instructions, and tool
            bindings.
        mode: Mode whose flags gate which native tools are eligible.
        registry: Tool registry used to resolve native tool bindings.
        model: Model the agent runs against.
        subagent_session_runner: Optional runner backing the subagent-session
            tools; tools are omitted when it is unset.
        session_id: Parent session id exposed to the subagent-session tools.
        stdio_toolsets: Pre-opened stdio MCP toolsets managed by the harness.
        context_editing: Optional context-editing configuration; a disabled
            configuration is ignored.
        plugin_hooks: Optional plugin capability, added after context editing
            and before the harness capabilities (tool hooks, reminders and
            context-window recovery) and the tool error guard.
        tool_hooks: Optional post-success hooks, offered the result of every
            successful call of a native tool.
        reminders: Optional reminder texts, attached to every model request
            of the run as request-scoped system prompt parts.
        compact: Optional async callable returning replacement history for a
            context-window overflow, or ``None`` when compaction cannot help.
            When given, one overflow per run is recovered inside the run.
        user_turn_recorded: Whether the session history passed to the run
            already ends with the current user turn.

    Returns:
        A configured pydantic-ai :class:`~pydantic_ai.Agent`.
    """
    native_names: set[str] = set()
    mcp_bindings: list[McpToolBinding] = []
    for binding in spec.tool_bindings:
        if isinstance(binding, NativeToolBinding):
            native_names.add(binding.name)
        elif isinstance(binding, McpToolBinding):
            mcp_bindings.append(binding)

    tools = registry.select_tools(mode, names=native_names)
    native = frozenset(_tool_name(tool) for tool in tools)
    tools.extend(build_subagent_session_tools(mode, subagent_session_runner, session_id))
    # The guard covers exactly the tools registered here: the native and the
    # subagent-session tools. MCP tools are left to the plugin hooks.
    covered = frozenset(_tool_name(tool) for tool in tools)
    # Command-less bindings are always built here. Command-based bindings are
    # built here only when the caller supplies no managed stdio toolsets;
    # otherwise they are opened by the caller and arrive via stdio_toolsets.
    toolsets = [
        build_mcp_toolset(b)
        for b in mcp_bindings
        if not b.command or stdio_toolsets is None
    ]
    toolsets.extend(stdio_toolsets or [])
    capabilities: list[AbstractCapability[Any]] = []
    if context_editing is not None and context_editing.enabled:
        capabilities.append(
            ProcessHistory(make_context_editing_processor(context_editing))
        )
    # Context editing comes first; plugin hooks follow in registration order.
    if plugin_hooks is not None:
        capabilities.append(plugin_hooks)
    if reminders:
        capabilities.append(ReminderCapability(reminders))
    if tool_hooks:
        capabilities.append(ToolHookCapability(tool_hooks, covered=native))
    if compact is not None:
        capabilities.append(
            ContextRecoveryCapability(compact, user_turn_recorded=user_turn_recorded)
        )
    capabilities.append(ToolErrorGuard(covered=covered))
    logger.debug(
        "agent built name={} tools={} toolsets={} capabilities={}",
        spec.name,
        len(tools),
        len(toolsets),
        len(capabilities),
    )
    return Agent(
        model=model,
        name=spec.name,
        instructions=spec.instructions,
        tools=tools,
        toolsets=toolsets,
        capabilities=capabilities,
    )
