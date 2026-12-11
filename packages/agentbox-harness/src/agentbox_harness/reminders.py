"""Session reminder providers handed to the harness."""

from typing import Protocol

from agentbox_harness.session import Session


class SessionReminder(Protocol):
    """Source of optional reminder text attached to a session's requests."""

    async def reminder(self, session: Session) -> str | None: ...  # noqa: D102
