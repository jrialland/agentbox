"""Convert session turns into pydantic-ai model messages."""

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)

from agentbox_harness.session import Turn


def drop_trailing_turn(messages: list[ModelMessage], prompt: str) -> list[ModelMessage]:
    """Drop the trailing history request when it repeats a run's prompt.

    A run sends its current user turn as the prompt. The session history holds
    that same turn when the harness recorded it, or when a retry replays it,
    so keeping the trailing request would send the turn to the model twice in
    the first request of the run.

    Args:
        messages: Model messages built from the session history.
        prompt: Plain user prompt of the run.

    Returns:
        ``messages`` without its last message when that message is a request
        whose only part holds ``prompt`` as its user prompt.
    """
    if not messages:
        return messages
    last = messages[-1]
    if not isinstance(last, ModelRequest) or len(last.parts) != 1:
        return messages
    part = last.parts[0]
    if isinstance(part, UserPromptPart) and part.content == prompt:
        return messages[:-1]
    return messages


def turns_to_messages(turns: list[Turn]) -> list[ModelMessage]:
    """Convert session turns into pydantic-ai model messages.

    Summary turns become a user prompt prefixed with an "Earlier conversation
    summary" heading; other roles map to request or response messages.

    Args:
        turns: Turns from a session history in chronological order.

    Returns:
        Model messages suitable for a pydantic-ai run.
    """
    messages: list[ModelMessage] = []
    for turn in turns:
        if turn.role == "user":
            messages.append(ModelRequest(parts=[UserPromptPart(content=turn.content)]))
        elif turn.role == "assistant":
            messages.append(ModelResponse(parts=[TextPart(content=turn.content)]))
        elif turn.role == "summary":
            messages.append(
                ModelRequest(
                    parts=[
                        UserPromptPart(
                            content=(
                                "Earlier conversation summary:\n\n"
                                f"{turn.content}"
                            )
                        )
                    ]
                )
            )
    return messages
