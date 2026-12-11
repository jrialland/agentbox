"""Middleware hooks that observe and adjust a run before it executes."""

from dataclasses import dataclass, field
from typing import Protocol

from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model

from agentbox_harness.errors import RunOutcome
from agentbox_harness.events import EventBus
from agentbox_harness.session import Session


@dataclass
class RunContext:
    """Mutable state shared with middleware during a single run."""

    session: Session
    model: Model
    bus: EventBus
    prompt: str
    prompt_override: list | None = None
    message_history: list[ModelMessage] = field(default_factory=list)
    outcome: RunOutcome | None = None


class RunMiddleware(Protocol):
    """Hooks a middleware implementation can provide around a run."""

    async def before_run(self, ctx: RunContext) -> None: ...  # noqa: D102


class MiddlewarePipeline:
    """Run the ``before_run`` hook of every middleware in registration order."""

    def __init__(self, middleware: list[RunMiddleware] | None = None):  # noqa: D107
        self._middleware = list(middleware or [])

    async def prepare(self, ctx: RunContext) -> None:
        """Run ``before_run`` on every middleware in registration order."""
        for item in self._middleware:
            await item.before_run(ctx)
