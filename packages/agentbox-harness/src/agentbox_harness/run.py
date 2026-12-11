"""Drive an agent stream as a background task and publish its events.

:class:`RunManager` starts a task that streams agent events onto the event bus.
Recovery from a context-window overflow happens inside the run, through the
agent's capabilities, not by starting the run again.
"""

import asyncio
from dataclasses import dataclass

from pydantic_ai import Agent, AgentRunResultEvent, CancellationToken

from agentbox_harness.errors import RunOutcome, normalize_error
from agentbox_harness.events import EventBus, RunEvent
from agentbox_harness.logging import log_exception


@dataclass
class Run:
    """Handle to a running agent task and the token that controls it."""

    run_id: str
    task: asyncio.Task
    cancellation_token: CancellationToken | None = None

    async def await_result(self):
        """Await and return the underlying agent result.

        Returns:
            The value produced by the agent task.

        Raises:
            BaseException: Whatever the task raised, including cancellation.
        """
        return await self.task

    async def await_outcome(self) -> RunOutcome:
        """Await the task and normalize any failure into a run outcome.

        Returns:
            A success outcome, or the normalized outcome for the raised
            exception.
        """
        try:
            await self.task
            return RunOutcome(status="success")
        except BaseException as exc:
            return normalize_error(exc)

    def cancel(self) -> None:
        """Request cancellation of the running task through its token."""
        if self.cancellation_token is not None:
            self.cancellation_token.cancel()


class RunManager:
    """Start agent runs as background tasks that publish bus events."""

    def start(
        self,
        agent: Agent,
        prompt: str,
        run_id: str,
        bus: EventBus,
        model_override=None,
        cancellation_token: CancellationToken | None = None,
        message_history=None,
        prompt_override=None,
    ) -> Run:
        """Start a managed run and return its handle.

        Args:
            agent: Agent to drive.
            prompt: Plain prompt passed to the agent.
            run_id: Identifier used to tag published events.
            bus: Event bus that receives streamed events.
            model_override: Optional model passed to the agent run.
            cancellation_token: Token used to cancel the run; a new token is
                created when omitted. The token covers the whole run.
            message_history: Optional message history to seed the run.
            prompt_override: Structured prompt parts used instead of ``prompt``.

        Returns:
            A run handle owning the task and cancellation token.
        """
        # Each run gets its own token; that token is the cancellation boundary
        # of the whole run, recovery attempts inside it included.
        cancellation_token = cancellation_token or CancellationToken()
        task = asyncio.create_task(
            self._drive(
                agent,
                prompt,
                run_id,
                bus,
                model_override,
                cancellation_token,
                message_history,
                prompt_override,
            )
        )
        return Run(run_id=run_id, task=task, cancellation_token=cancellation_token)

    async def _drive(
        self,
        agent: Agent,
        prompt: str,
        run_id: str,
        bus: EventBus,
        model_override=None,
        cancellation_token: CancellationToken | None = None,
        message_history=None,
        prompt_override=None,
    ):
        """Stream agent events onto the bus and return the run's result.

        Every failure path publishes a normalized error event before re-raising.

        Returns:
            The agent's result, as carried by its result event.
        """
        prompt_arg = prompt_override if prompt_override is not None else prompt
        kwargs = {"model": model_override} if model_override is not None else {}
        if message_history is not None:
            kwargs["message_history"] = message_history
        if cancellation_token is not None:
            kwargs["cancellation_token"] = cancellation_token
        seq = 0
        final = None
        try:
            async with agent.run_stream_events(prompt_arg, **kwargs) as events:
                async for event in events:
                    bus.publish(RunEvent(run_id=run_id, seq=seq, event=event))
                    seq += 1
                    if isinstance(event, AgentRunResultEvent):
                        final = event.result
        except BaseException as exc:
            log_exception("run failed id={}", run_id)
            bus.publish(RunEvent(run_id=run_id, seq=seq, event=normalize_error(exc)))
            raise
        return final
