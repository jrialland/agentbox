"""Harness capabilities attached by :func:`agentbox_harness.agent_factory.build_agent`.

Each capability moves one harness extension onto the native pydantic-ai
capability hooks, so the agent's ordered capability list is the single place
where harness behaviour is added to a run. The tool registry therefore stores
tool definitions only; it does not wrap tools.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from loguru import logger
from pydantic_ai import ModelRetry
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelContextWindowExceededError, RetryModelRequest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import RunContext, ToolDefinition


class ReminderCapability(AbstractCapability[Any]):
    """Attach reminder texts to every model request of a run.

    Each text is enqueued as a request-scoped system prompt part, so the model
    reads the reminders in every request while the user's prompt and the
    stored user turn keep their own text.

    Attributes:
        reminders: Reminder texts, enqueued in order on every request.
    """

    def __init__(self, reminders: Sequence[str]) -> None:
        self.reminders = list(reminders)

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        """Enqueue one request-scoped system prompt part per reminder text.

        Args:
            ctx: Run context of the request being prepared.
            request_context: Request being prepared.

        Returns:
            ``request_context``, unchanged.
        """
        for text in self.reminders:
            ctx.enqueue(SystemPromptPart(content=text, scope="request"))
        return request_context


@dataclass
class ToolHookContext:
    """Context passed to a tool hook after a tool has run.

    Attributes:
        tool_name: Name of the tool that ran.
        args: Arguments the tool was called with.
        result: Value the tool function returned.
    """

    tool_name: str
    args: dict[str, Any]
    result: Any


ToolHook = Callable[[ToolHookContext], Awaitable[str | None]]


class ToolHookCapability(AbstractCapability[Any]):
    """Offer each successful call of a covered tool to post-success hooks.

    The capability keeps the contract of the registry wrapper it replaces. A
    hook receives the arguments the tool was called with and the value the
    tool function returned; text a hook returns is appended to a string
    result. A hook that raises is logged and never fails the tool call.

    Attributes:
        hooks: Hooks offered every successful call, in registration order.
        covered: Names of the tools whose calls are offered, the native tools
            the agent registers. Calls of MCP and subagent-session tools are
            not offered.
    """

    def __init__(self, hooks: Sequence[ToolHook], *, covered: frozenset[str]) -> None:
        self.hooks = list(hooks)
        self.covered = frozenset(covered)

    async def after_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        result: Any,
    ) -> Any:
        """Offer a tool's result to each hook and return the result to keep.

        Args:
            ctx: Run context of the call.
            call: Tool call that succeeded.
            tool_def: Definition of the tool that ran.
            args: Arguments the tool was called with.
            result: Value the tool function returned.

        Returns:
            ``result``, with the text the hooks returned appended when the
            result is a string.
        """
        if tool_def.name not in self.covered:
            return result
        extras: list[str] = []
        for hook in self.hooks:
            try:
                extra = await hook(
                    ToolHookContext(
                        tool_name=tool_def.name, args=dict(args), result=result
                    )
                )
            except Exception:
                logger.exception("tool hook failed tool={}", tool_def.name)
                continue
            if extra:
                extras.append(extra)
        if extras and isinstance(result, str):
            return "\n\n".join([result, *extras])
        return result
def _is_request_scoped(part: Any) -> bool:
    """Whether a message part is a system prompt shown in one request only."""
    return isinstance(part, SystemPromptPart) and part.scope == "request"


def _user_prompts(message: Any) -> list[UserPromptPart]:
    """Return the user prompt parts of a model request, or an empty list."""
    if not isinstance(message, ModelRequest):
        return []
    return [part for part in message.parts if isinstance(part, UserPromptPart)]


class ContextRecoveryCapability(AbstractCapability[Any]):
    """Recover one context-window overflow per run, inside the run.

    When the model rejects a request because it exceeds its context window, the
    capability compacts the session history through ``compact`` and asks for
    another attempt at the same request. The retry request is the compacted
    history followed by the current user turn and the request-scoped prompts
    enqueued for it, such as reminders. A second overflow in the same run is
    not recovered.

    Attributes:
        compact: Async callable returning the replacement history, or ``None``
            when compaction cannot help.
    """

    def __init__(
        self,
        compact: Callable[[], Awaitable[list[ModelMessage] | None]],
        *,
        user_turn_recorded: bool,
    ) -> None:
        self._compact = compact
        self._user_turn_recorded = user_turn_recorded
        self._recovered = False
        self._retry_messages: list[ModelMessage] | None = None
        self._failed_request: ModelRequestContext | None = None

    async def on_model_request_error(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        error: Exception,
    ) -> ModelResponse:
        """Compact the history and ask for another attempt at the request.

        Args:
            ctx: Run context of the failed request.
            request_context: Request the model rejected.
            error: Error the model call raised.

        Raises:
            RetryModelRequest: Once per run, for a context-window error that
                compaction can help with.
            Exception: The original ``error`` in every other case, so that
                the next error hook still receives it.
        """
        if self._recovered or not isinstance(error, ModelContextWindowExceededError):
            raise error
        retry = await self._build_retry(ctx)
        if retry is None:
            raise error
        self._recovered = True
        self._retry_messages = retry
        self._failed_request = request_context
        # Later request steps of this run start from the compacted history.
        ctx.messages[:] = retry
        raise RetryModelRequest()


    async def prepare_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        """Send the compacted request on every attempt of the recovered request.

        The graph restores the request as it was before each attempt, so the
        replacement has to be applied again on each one. It is applied only to
        a later attempt of the request that overflowed, never to a later
        request step of the run, which keeps its own messages.

        Args:
            ctx: Run context of the attempt.
            request_context: Request being prepared for the attempt.

        Returns:
            ``request_context``, with the compacted messages when the attempt
            retries the recovered request.
        """
        retry = self._retry_messages
        if (
            retry is not None
            and request_context is self._failed_request
            and request_context.attempt > 1
        ):
            request_context.messages[:] = retry
        return request_context

    async def _build_retry(self, ctx: RunContext[Any]) -> list[ModelMessage] | None:
        """Build the request to retry after compaction.

        Args:
            ctx: Run context of the failed request; its messages are the
                run's history as it was before the failing request.

        Returns:
            The retry request, or ``None`` when the history holds no user
            turn or compaction returned nothing.
        """
        history = ctx.messages
        turn_index = next(
            (
                index
                for index in range(len(history) - 1, -1, -1)
                if _user_prompts(history[index])
            ),
            None,
        )
        if turn_index is None:
            return None
        compacted = await self._compact()
        if compacted is None:
            return None
        # The session history already ends with the recorded user turn when
        # the harness recorded it; the retry request carries the turn itself,
        # so that copy is left out.
        if self._user_turn_recorded and _is_recorded_turn(compacted, history[turn_index]):
            compacted = compacted[:-1]
        # Only the request-scoped prompts of the overflowing request are
        # carried: those enqueued after its latest model response. Prompts
        # enqueued for earlier requests would otherwise be repeated.
        last_response = max(
            (
                index
                for index, message in enumerate(history)
                if isinstance(message, ModelResponse)
            ),
            default=turn_index,
        )
        prompts = [
            replace(part)
            for message in history[max(turn_index, last_response) + 1 :]
            if isinstance(message, ModelRequest)
            for part in message.parts
            if _is_request_scoped(part)
        ]
        retry = list(compacted)
        retry.append(
            ModelRequest(parts=[replace(part) for part in _user_prompts(history[turn_index])])
        )
        if prompts:
            retry.append(ModelRequest(parts=prompts))
        return retry


def _is_recorded_turn(compacted: list[ModelMessage], turn: ModelMessage) -> bool:
    """Whether a compacted history ends with a request holding only ``turn``."""
    if not compacted:
        return False
    recorded = _user_prompts(compacted[-1])
    return bool(recorded) and [part.content for part in recorded] == [
        part.content for part in _user_prompts(turn)
    ]



class ToolErrorGuard(AbstractCapability[Any]):
    """Turn a failure of a covered tool into a retry request for the model.

    The guard keeps the contract of the tool wrapper it replaces. A failing
    covered tool is logged by name and error, and the model is asked to redo
    the call. A tool outside ``covered`` keeps the library's handling and still
    reaches the plugin ``tool_error`` hooks, as an MCP tool always did.

    Attributes:
        covered: Names of the tools the guard applies to.
    """

    def __init__(self, covered: frozenset[str]) -> None:
        self.covered = frozenset(covered)

    async def on_tool_execute_error(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        error: Exception,
    ) -> Any:
        """Log a covered tool's failure and ask the model to redo the call.

        Args:
            ctx: Run context of the failed call.
            call: Tool call that failed.
            tool_def: Definition of the tool that failed.
            args: Arguments the tool ran with.
            error: Exception the tool raised. A retry the tool asked for
                itself never reaches this hook and is never logged.

        Raises:
            ModelRetry: When the tool is covered.
            Exception: The original ``error`` for any other tool, so that the
                next error hook still receives it.
        """
        if tool_def.name not in self.covered:
            # A returned value would become the tool result and would end the
            # chain of error hooks.
            raise error
        message = str(error) or type(error).__name__
        logger.warning("tool failed name={} error={}", tool_def.name, message)
        raise ModelRetry(f"{tool_def.name} failed: {message}") from error
