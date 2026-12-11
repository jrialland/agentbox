from agentbox_harness.spec import Mode
from agentbox_harness.tools.registry import ToolRegistry


async def read_file(path: str) -> str:
    return "data"


async def write_file(path: str, content: str) -> str:
    return "ok"


def test_select_tools_filters_by_flags():
    reg = ToolRegistry()
    reg.register_native("read_file", read_file, required_flags=("read",))
    reg.register_native("write_file", write_file, required_flags=("write",))

    ask = Mode(name="ask", flags={"write": False})
    agent = Mode(name="agent", flags={"write": True})

    assert reg.select_tools(ask) == [read_file]
    assert set(reg.select_tools(agent)) == {read_file, write_file}


def test_select_tools_filters_by_names():
    reg = ToolRegistry()
    reg.register_native("read_file", read_file, required_flags=("read",))
    reg.register_native("write_file", write_file, required_flags=("write",))

    agent = Mode(name="agent", flags={"write": True})
    assert reg.select_tools(agent, names={"write_file"}) == [write_file]
    assert reg.select_tools(agent, names=set()) == []


def test_get_native_raw_returns_unwrapped_callable():
    async def original(path: str) -> str:
        return "raw"

    reg = ToolRegistry()
    reg.register_native("read_file", original)

    assert reg.get_native_raw("read_file") is original
    assert reg.get_native_raw("missing") is None


async def test_override_native_preserves_flags():
    async def original(path: str) -> str:
        return "raw"

    async def replacement(path: str) -> str:
        return "new"

    reg = ToolRegistry()
    reg.register_native("read_file", original, required_flags=("read",))

    assert reg.override_native("read_file", replacement) is True
    assert reg.get_native_raw("read_file") is replacement
    assert reg.override_native("missing", replacement) is False
    # The selected tool is the registered callable itself, not a wrapper.
    tool = reg.select_tools(Mode(name="ask", flags={}), names={"read_file"})[0]
    assert tool is replacement
    assert await tool("a.txt") == "new"
