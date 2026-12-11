"""Registry of native tools and mode filtering."""

from collections.abc import Callable
from dataclasses import dataclass

from agentbox_harness.spec import Mode


@dataclass
class _Entry:
    callable: Callable
    raw: Callable
    required_flags: tuple[str, ...] = ()


class ToolRegistry:
    """Store native tool callables and select them for a mode.

    The registry stores tool definitions only. Behaviour around a tool call,
    such as post-success hooks, belongs to the capabilities the agent factory
    attaches (see :mod:`agentbox_harness.capabilities`).
    """

    def __init__(self) -> None:
        self._native: dict[str, _Entry] = {}

    def register_native(
        self,
        name: str,
        callable: Callable,
        required_flags: tuple[str, ...] = (),
    ) -> None:
        """Register a native tool callable under a name.

        Args:
            name: Tool name exposed to the model.
            callable: Async tool callable to register.
            required_flags: Mode flags that must all be allowed for selection.
        """
        self._native[name] = _Entry(callable, callable, required_flags)

    def get_native_raw(self, name: str) -> Callable | None:
        """Return the unwrapped callable registered for a name, if any."""
        entry = self._native.get(name)
        return entry.raw if entry is not None else None

    def override_native(self, name: str, callable: Callable) -> bool:
        """Replace a registered tool while preserving its required flags.

        Args:
            name: Tool name to replace.
            callable: Replacement callable.

        Returns:
            ``True`` when a tool was replaced, ``False`` when the name is
            unknown.
        """
        entry = self._native.get(name)
        if entry is None:
            return False
        self.register_native(name, callable, required_flags=entry.required_flags)
        return True

    def select_tools(
        self, mode: Mode, names: set[str] | None = None
    ) -> list[Callable]:
        """Return callables allowed by a mode, optionally filtered to names.

        Args:
            mode: Session mode whose flags gate tool availability.
            names: Optional explicit allowlist of tool names.

        Returns:
            Registered callables whose required flags the mode allows.
        """
        result = []
        for name, entry in self._native.items():
            if names is not None and name not in names:
                continue
            if all(mode.allows(f) for f in entry.required_flags):
                result.append(entry.callable)
        return result
