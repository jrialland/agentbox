"""Agent runtime construction and session-data cleanup for the API.

Resolves an Agent configuration and its model into an :class:`AgentRuntime`,
assembles the per-session tool registry, and removes a session's rows,
descendant sessions, and stored media.
"""

import pathlib
from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger
from pydantic_ai.models import Model as PydanticModel
from sqlmodel import select

from agentbox_harness.compaction import CompactionConfig
from agentbox_harness.context_editing import ContextEditingConfig
from agentbox_harness.spec import AgentSpec
from agentbox_harness.tools.filesystem import FilesystemToolbox
from agentbox_harness.tools.registry import ToolRegistry
from agentbox_harness.tools.terminal import get_job_manager
from agentbox_harness.tools.web import WebToolbox, WebToolConfig
from agentbox_models.repos.agents import AgentRepository
from agentbox_models.tables.core import (
    Agent,
    MediaFile,
    Model,
    Provider,
    SessionAttachment,
    SessionRow,
)
from agentbox_providers.resolver import resolve_model


def compaction_config_from_settings(settings) -> CompactionConfig:
    """Build the harness compaction config from API settings.

    Args:
        settings: Application settings carrying the ``compaction_*`` fields.

    Returns:
        The compaction configuration passed to the harness.
    """
    return CompactionConfig(
        enabled=settings.compaction_enabled,
        ratio=settings.compaction_ratio,
        keep_turns=settings.compaction_keep_turns,
        input_budget_tokens=settings.compaction_input_budget_tokens,
        max_summary_chars=settings.compaction_max_summary_chars,
    )


def context_editing_config_from_settings(settings) -> ContextEditingConfig:
    """Build the harness context-editing config from API settings.

    The comma-separated ``context_editing_exclude_tools`` value is split into a
    tuple, and the trigger/target ratios are clamped to ``[0.05, 1.0]`` so the
    harness never receives an out-of-range value.

    Args:
        settings: Application settings carrying the ``context_editing_*`` fields.

    Returns:
        The context-editing configuration passed to the harness.
    """
    excluded = tuple(
        name.strip()
        for name in (settings.context_editing_exclude_tools or "").split(",")
        if name.strip()
    )
    return ContextEditingConfig(
        enabled=settings.context_editing_enabled,
        trigger_tokens=max(0, settings.context_editing_trigger_tokens),
        trigger_ratio=min(1.0, max(0.05, settings.context_editing_trigger_ratio)),
        target_ratio=min(1.0, max(0.05, settings.context_editing_target_ratio)),
        keep_tool_results=max(0, settings.context_editing_keep_tool_results),
        keep_recent_messages=max(0, settings.context_editing_keep_recent_messages),
        clear_tool_inputs=settings.context_editing_clear_tool_inputs,
        clear_binary=settings.context_editing_clear_binary,
        exclude_tools=excluded,
        placeholder=settings.context_editing_placeholder,
        binary_placeholder=settings.context_editing_binary_placeholder,
    )


def web_config_from_settings(settings) -> WebToolConfig:
    """Build the harness web-tool config from API settings.

    Args:
        settings: Application settings carrying the ``web_*`` and ``searxng_*``
            fields.

    Returns:
        The web search/fetch configuration passed to the harness toolbox.
    """
    return WebToolConfig(
        search_provider=settings.web_search_provider,
        search_timeout=settings.web_search_timeout,
        search_max_results=settings.web_search_max_results,
        search_region=settings.web_search_region,
        search_safesearch=settings.web_search_safesearch,
        ddgs_backend=settings.web_search_ddgs_backend,
        searxng_url=settings.searxng_url,
        fetch_timeout=settings.web_fetch_timeout,
        fetch_max_chars=settings.web_fetch_max_chars,
        fetch_max_bytes=settings.web_fetch_max_bytes,
        user_agent=settings.web_fetch_user_agent,
    )


def build_registry(
    project_root: str,
    extra_read_roots: list[pathlib.Path] | None = None,
    extra_tools: dict[str, Callable] | None = None,
    media_max_dimension: int = 1568,
    media_max_bytes: int = 1_500_000,
    web_config: WebToolConfig | None = None,
    extra_write_roots: list[pathlib.Path] | None = None,
) -> ToolRegistry:
    """Build a tool registry rooted at a project directory.

    Registers the filesystem and web tools as read-only, the write tools as
    write-requiring, and any caller-supplied extra tools. Read and write
    toolboxes share the same sandbox roots, so ``extra_read_roots`` and
    ``extra_write_roots`` define what tools may reach outside the project.

    Args:
        project_root: Directory the session's tools are sandboxed to.
        extra_read_roots: Additional absolute paths read tools may access.
        extra_tools: Native tools keyed by name to register as-is.
        media_max_dimension: Maximum image dimension for media reads.
        media_max_bytes: Maximum image size for media reads.
        web_config: Web search/fetch configuration; defaults when omitted.
        extra_write_roots: Additional absolute paths write tools may reach.

    Returns:
        The populated :class:`~agentbox_harness.tools.registry.ToolRegistry`.
    """
    box = FilesystemToolbox(
        pathlib.Path(project_root),
        extra_read_roots=list(extra_read_roots or []),
        extra_write_roots=list(extra_write_roots or []),
        media_max_dimension=media_max_dimension,
        media_max_bytes=media_max_bytes,
    )
    registry = ToolRegistry()
    read_tools = [
        ("read_text_file", box.read_text_file),
        ("read_file", box.read_file),
        ("read_media_file", box.read_media_file),
        ("read_multiple_files", box.read_multiple_files),
        ("list_directory", box.list_directory),
        ("list_directory_with_sizes", box.list_directory_with_sizes),
        ("directory_tree", box.directory_tree),
        ("search_files", box.search_files),
        ("grep", box.grep),
        ("get_file_info", box.get_file_info),
        ("list_allowed_directories", box.list_allowed_directories),
    ]
    web = WebToolbox(web_config)
    read_tools.extend(
        [
            ("web_search", web.web_search),
            ("fetch_url", web.fetch_url),
        ]
    )
    write_tools = [
        ("write_file", box.write_file),
        ("append_file", box.append_file),
        ("edit_file", box.edit_file),
        ("create_directory", box.create_directory),
        ("move_file", box.move_file),
        ("copy_file", box.copy_file),
        ("delete_path", box.delete_path),
    ]
    for name, fn in read_tools:
        registry.register_native(name, fn, required_flags=("read",))
    for name, fn in write_tools:
        registry.register_native(name, fn, required_flags=("write",))
    for name, fn in (extra_tools or {}).items():
        registry.register_native(name, fn)
    return registry


@dataclass
class AgentRuntime:
    """A resolved Agent configuration together with its concrete model.

    This is configuration, not a live session: it pairs the stored agent row's
    identity with the parsed :class:`~agentbox_harness.spec.AgentSpec` and a
    provider-backed model instance that sessions can run.
    """

    agent_id: str
    created_by: str | None
    spec: AgentSpec
    model: PydanticModel


async def resolve_agent_runtime(factory, agent_name: str) -> AgentRuntime:
    """Load an Agent configuration and resolve its provider model.

    Args:
        factory: Async session factory used to read the agent, model, and
            provider rows.
        agent_name: Unique name of the Agent configuration to resolve.

    Returns:
        The resolved :class:`AgentRuntime`.

    Raises:
        KeyError: If the agent or its parsed spec does not exist.
    """
    async with factory() as s:
        agent = (await s.execute(select(Agent).where(Agent.name == agent_name))).scalars().first()
        if agent is None:
            raise KeyError(agent_name)
        model = (await s.execute(select(Model).where(Model.id == agent.model_id))).scalars().first()
        provider = (
            (await s.execute(select(Provider).where(Provider.id == model.provider_id)))
            .scalars()
            .first()
        )
    spec = await AgentRepository(factory).load(agent_name)
    if spec is None:
        raise KeyError(agent_name)
    logger.debug("agent runtime resolved agent={} model={}", agent_name, model.name)
    return AgentRuntime(
        agent_id=agent.id,
        created_by=agent.created_by,
        spec=spec,
        model=resolve_model(provider, model.name, model.context_window),
    )


async def delete_session_data(factory, session_id: str, media_store) -> None:
    """Delete a session's rows, child sessions, and media files."""
    from agentbox_api.plugin_hooks import get_plugin_hook_runtime
    from agentbox_api.project_instructions import clear_instruction_state
    from agentbox_api.subagent_sessions import cancel_subagent_sessions
    from agentbox_harness.tools.mcp_session import get_mcp_session_manager

    await get_plugin_hook_runtime().end_session(session_id)
    await get_mcp_session_manager().close_session(session_id)
    clear_instruction_state(session_id)
    await get_job_manager().kill_session(session_id)
    await cancel_subagent_sessions(factory, session_id)
    async with factory() as s:
        child_ids = [
            row.id
            for row in (
                await s.execute(
                    select(SessionRow).where(SessionRow.parent_session_id == session_id)
                )
            )
            .scalars()
            .all()
        ]
    for child_id in child_ids:
        await delete_session_data(factory, child_id, media_store)

    paths: list[str] = []
    async with factory() as s:
        attachments = (
            (
                await s.execute(
                    select(SessionAttachment).where(SessionAttachment.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
        file_ids = [attachment.file_id for attachment in attachments]
        media_rows = []
        if file_ids:
            media_rows = (
                (
                    await s.execute(select(MediaFile).where(MediaFile.id.in_(file_ids)))  # ty: ignore[missing-attribute]
                )
                .scalars()
                .all()
            )
        paths = [media.storage_path for media in media_rows]
        for attachment in attachments:
            await s.delete(attachment)
        await s.flush()
        for media in media_rows:
            await s.delete(media)
        row = await s.get(SessionRow, session_id)
        if row is not None:
            await s.delete(row)
        await s.commit()
    for path in paths:
        media_store.delete(path)
