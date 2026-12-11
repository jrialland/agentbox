"""A2A executor: maps an A2A context to an Agentbox harness session."""

from __future__ import annotations

import asyncio
import uuid

from a2a.helpers import (
    get_message_text,
    new_task_from_user_message,
    new_text_message,
    new_text_part,
)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from loguru import logger
from pydantic_ai.messages import PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta
from sqlmodel import select

from agentbox_api.a2a_server import a2a_user
from agentbox_api.lsp_runtime import lsp_reminders
from agentbox_api.runtime import (
    compaction_config_from_settings,
    context_editing_config_from_settings,
    web_config_from_settings,
)
from agentbox_api.skills import prepare_agent
from agentbox_harness.events import EventBus
from agentbox_harness.harness import Harness
from agentbox_harness.session import Session, Turn
from agentbox_harness.usage import context_tokens_from_usage
from agentbox_models.repos.message_log import DatabaseMessageLogStore
from agentbox_models.repos.project_roots import load_extra_roots
from agentbox_models.tables.auth import User
from agentbox_models.tables.core import Project, SessionRow, TurnRow


def _text_chunk(event):
    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
        return event.part.content or None
    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
        return event.delta.content_delta or None
    return None


async def _latest_leaf(factory, session_id: str):
    async with factory() as s:
        turns = (
            await s.execute(select(TurnRow).where(TurnRow.session_id == session_id))
        ).scalars().all()
    if not turns:
        return None
    parents = {t.parent_id for t in turns if t.parent_id}
    leaves = [t for t in turns if t.id not in parents]
    return leaves[-1].id if leaves else None


class AgentboxA2AExecutor(AgentExecutor):
    """Execute A2A requests as Agentbox harness sessions.

    The A2A request handler owned by :class:`~agentbox_api.a2a_server.A2ADispatcher`
    calls :meth:`execute` and :meth:`cancel` on behalf of external A2A peers; the
    methods are not invoked directly by internal Agentbox code. A request context
    is mapped to a harness session keyed by the A2A ``context_id`` so a multi-turn
    task continues the same session.
    """

    def __init__(self, agent_name, factory, settings):
        self._agent_name = agent_name
        self._factory = factory
        self._settings = settings
        self._runs = {}

    async def _owner(self) -> str:
        uid = a2a_user.get()
        if uid:
            return uid
        async with self._factory() as s:
            user = (
                await s.execute(select(User).where(User.username == "admin"))
            ).scalars().first()
        if user is None:
            raise RuntimeError("no user to own A2A projects")
        return user.id

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Run one A2A request to completion and report the result as a task.

        Called by the A2A request handler for an external peer. The A2A task and
        its ``context_id`` are translated into an Agentbox session: the message
        text becomes the run prompt and streamed harness text becomes a single
        appended artifact.

        Args:
            context: A2A request context holding the incoming message and any
                task the peer is continuing.
            event_queue: Queue used to emit task status and artifact updates.

        Raises:
            ValueError: If the request carries no user message.
        """
        message = context.message
        if message is None:
            raise ValueError("A2A request has no message")
        # The peer owns an existing task when continuing a context; only a new
        # task is echoed back to the queue before work starts.
        task = context.current_task or new_task_from_user_message(message)
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        session_id = task.context_id
        logger.info("a2a run start agent={} session={}", self._agent_name, session_id)
        workspace = self._settings.a2a_workspace
        async with self._factory() as s:
            project = (
                await s.execute(select(Project).where(Project.path == workspace))
            ).scalars().first()
            extra_roots = (
                await load_extra_roots(s, project.id) if project is not None else []
            )
        prepared = await prepare_agent(
            self._factory,
            self._agent_name,
            workspace,
            self._settings.skills_user_dir,
            session_id=session_id,
            session_mode="agent",
            media_max_dimension=self._settings.media_max_dimension,
            media_max_bytes=self._settings.media_max_bytes,
            web_config=web_config_from_settings(self._settings),
            extra_roots=extra_roots or None,
            compaction=compaction_config_from_settings(self._settings),
            context_editing=context_editing_config_from_settings(
                self._settings
            ),
            project_id=project.id if project is not None else None,
            plugins_user_dir=self._settings.plugins_user_dir,
            plugins_data_dir=self._settings.plugins_data_dir,
        )
        owner = await self._owner()
        async with self._factory() as s:
            if project is None:
                project = Project(
                    id=uuid.uuid4().hex,
                    name=workspace,
                    path=workspace,
                    owner_id=owner,
                )
                s.add(project)
            existing = (
                await s.execute(select(SessionRow).where(SessionRow.id == session_id))
            ).scalars().first()
            if existing is None:
                s.add(
                    SessionRow(
                        id=session_id, project_id=project.id, agent_id=prepared.runtime.agent_id
                    )
                )
            await s.commit()
        session = Session(
            session_id=session_id,
            project_root=workspace,
            agent_spec=prepared.spec,
            store=DatabaseMessageLogStore(self._factory, session_id),
            head_id=await _latest_leaf(self._factory, session_id),
            mode_name="agent",
            extra_roots=extra_roots,
            plugin_roots=[str(path) for path in prepared.plugin_roots],
        )
        harness = Harness(
            registry=prepared.registry,
            model=prepared.runtime.model,
            store_factory=lambda: DatabaseMessageLogStore(self._factory, session_id),
            compaction=compaction_config_from_settings(self._settings),
            subagent_session_runner=prepared.subagent_session_runner,
            reminders=lsp_reminders(),
            context_editing=context_editing_config_from_settings(
                self._settings
            ),
            plugin_hooks=prepared.plugin_hooks,
            tool_hooks=prepared.tool_hooks,
        )
        warnings = (await harness.prepare_mcp(session)).warnings
        for warning in warnings:
            logger.warning(
                "a2a mcp server unavailable session={} server={} error={}",
                session_id,
                warning.server_id,
                warning.message,
            )
        bus = EventBus()
        sub = bus.subscribe()
        run = await harness.run(session, get_message_text(message), bus)
        self._runs[session_id] = run

        async def finish():
            await run.await_outcome()
            bus.close()

        closer = asyncio.create_task(finish())
        artifact_id = uuid.uuid4().hex
        first = True
        try:
            async for event in sub.stream():
                chunk = _text_chunk(event.event)
                if chunk:
                    await updater.add_artifact(
                        parts=[new_text_part(text=chunk)],
                        artifact_id=artifact_id,
                        append=not first,
                        last_chunk=False,
                    )
                    first = False
        finally:
            # Stop the background closer before awaiting the outcome so only the
            # request handler observes the finished run.
            closer.cancel()
        outcome = await run.await_outcome()
        self._runs.pop(session_id, None)
        if outcome.status == "success":
            result = await run.await_result()
            context_tokens = context_tokens_from_usage(result.response.usage)
            await session.append(
                Turn(
                    id=uuid.uuid4().hex,
                    role="assistant",
                    content=str(result.output),
                    parent_id=session.head_id,
                    context_tokens=context_tokens,
                ),
                parent_id=session.head_id,
            )
            await updater.complete()
        else:
            logger.warning("a2a run failed session={} status={}", session_id, outcome.status)
            await updater.failed(message=new_text_message(outcome.message or "error"))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Cancel the run backing an A2A context and report task cancellation.

        Called by the A2A request handler when an external peer cancels a task.
        The recorded run is cancelled first; the task is then marked cancelled
        on the event queue so the peer sees a terminal update.

        Args:
            context: A2A request context identifying the task and context.
            event_queue: Queue used to emit the cancellation update.
        """
        run = self._runs.get(context.context_id or "")
        if run is not None:
            run.cancel()
        updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
        await updater.cancel()

