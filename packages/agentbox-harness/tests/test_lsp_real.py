import asyncio
import os
import pathlib
import shutil
import subprocess
import sys
from dataclasses import replace
from typing import NoReturn

import pytest

from agentbox_harness.capabilities import ToolHookContext
from agentbox_harness.lsp.diagnostics import DiagnosticsService, make_lsp_notify_hook
from agentbox_harness.lsp.manager import LspManager
from agentbox_harness.lsp.stacks import DEFAULT_LSP_SERVERS

pytestmark = pytest.mark.timeout(300)

PROVISION_TIMEOUT = 60.0
SKIP_INTEGRATION_ENV = "AGENTBOX_SKIP_INTEGRATION"


def _manager(settle: float | None = None) -> LspManager:
    manager = LspManager()
    manager.initialize_timeout = PROVISION_TIMEOUT
    manager.diagnostics_timeout = PROVISION_TIMEOUT
    if settle is not None:
        manager.stacks = [replace(stack, settle=settle) for stack in DEFAULT_LSP_SERVERS]
    return manager


def _available(tool: str) -> bool:
    path = shutil.which(tool)
    if not path:
        return False
    try:
        return subprocess.run([path, "--version"], capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


def _skip_or_fail(reason: str, hint: str) -> NoReturn:
    """Skip only when integration tests are opted out, otherwise fail.

    These tests drive real language servers, the only check that proves the LSP
    stack works end to end. Reporting a missing toolchain as "skipped" hides a
    broken setup, so the default is a failure that names the fix.
    """
    if os.environ.get(SKIP_INTEGRATION_ENV) == "1":
        pytest.skip(f"{SKIP_INTEGRATION_ENV}=1: {reason}")
    pytest.fail(f"{reason}. {hint}", pytrace=False)


def _require_tool(tool: str, hint: str) -> None:
    """Require an external tool whose ``--version`` must succeed."""
    if not _available(tool):
        _skip_or_fail(f"{tool} is not available", hint)


def _require_rust_toolchain() -> None:
    """Require cargo and a working rust-analyzer binary for the Rust LSP tests."""
    _require_tool("cargo", "Install the Rust toolchain: https://rustup.rs/")
    _require_tool(
        "rust-analyzer",
        "Install the component with `rustup component add rust-analyzer`",
    )


def _install_typescript(project: pathlib.Path) -> None:
    npm = shutil.which("npm")
    if npm is None:
        _skip_or_fail("npm is not available", "Install Node.js: https://nodejs.org/")
    command = ["cmd", "/c", npm] if sys.platform == "win32" else [npm]
    try:
        result = subprocess.run(
            [*command, "install", "--no-save", "--no-package-lock", "typescript@5.9.3"],
            cwd=project,
            capture_output=True,
            timeout=180,
        )
    except Exception as exc:
        _skip_or_fail(
            f"npm install typescript failed: {exc}",
            "Check that npm can reach the registry",
        )
    if result.returncode != 0:
        _skip_or_fail(
            f"npm install typescript failed: {result.stderr[-200:]!r}",
            "Check that npm can reach the registry",
        )


def _write_hook(service: DiagnosticsService, project: pathlib.Path):
    """Build the production notify hook and the context of a write under ``project``."""
    return make_lsp_notify_hook(service, "real", str(project))


async def _analyse(
    project: pathlib.Path, filename: str, content: str, *, settle: float | None = None
):
    """Write ``content`` the way a session does and return the analysis of the file.

    The write reaches the diagnostics service through the LSP notify hook, the
    hook a session's tool calls are offered to, and the service analyses the
    file with a real language server.

    Returns:
        The snapshot the diagnostics service produced for the written file.
    """
    manager = _manager(settle)
    service = DiagnosticsService(manager)
    path = project / filename
    path.write_text(content, encoding="utf-8")
    hook = _write_hook(service, project)
    ctx = ToolHookContext(tool_name="write_file", args={"path": str(path)}, result="ok")
    try:
        await hook(ctx)
        return await service.refresh("real", str(project), str(path), timeout=PROVISION_TIMEOUT)
    finally:
        await service.shutdown()
        await manager.shutdown()


async def test_python_ty(tmp_path):
    _require_tool("uvx", "Install uv: https://docs.astral.sh/uv/")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'x'\nversion = '0.1.0'\n", encoding="utf-8"
    )
    snapshot = await _analyse(tmp_path, "a.py", 'x: int = "not an int"\n')
    assert snapshot.state == "ready", snapshot.state
    assert snapshot.errors


async def test_typescript_language_server(tmp_path):
    _require_tool("npx", "Install Node.js: https://nodejs.org/")
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"strict": true}}', encoding="utf-8"
    )
    _install_typescript(tmp_path)
    snapshot = await _analyse(tmp_path, "a.ts", 'const x: number = "no";\n')
    assert snapshot.state == "ready", snapshot.state
    assert snapshot.errors


async def test_rust_analyzer(tmp_path):
    _require_rust_toolchain()
    (tmp_path / "Cargo.toml").write_text(
        "[package]\nname = 'x'\nversion = '0.1.0'\nedition = '2021'\n",
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    snapshot = await _analyse(
        tmp_path,
        "src/main.rs",
        'fn main() { let x: i32 = "no"; }\n',
        settle=PROVISION_TIMEOUT,
    )
    assert snapshot.state == "ready", snapshot.state
    assert snapshot.errors


async def test_rust_analyzer_clean_write_returns_no_diagnostics(tmp_path):
    _require_rust_toolchain()
    (tmp_path / "Cargo.toml").write_text(
        "[package]\nname = 'x'\nversion = '0.1.0'\nedition = '2021'\n",
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    manager = _manager()
    service = DiagnosticsService(manager)
    path = tmp_path / "src" / "main.rs"
    hook = _write_hook(service, tmp_path)
    ctx = ToolHookContext(tool_name="write_file", args={"path": str(path)}, result="ok")
    try:
        path.write_text(
            'fn main() { let x: i32 = 1; println!("{}", x); }\n',
            encoding="utf-8",
        )
        await hook(ctx)
        first = await service.refresh("real", str(tmp_path), str(path), timeout=PROVISION_TIMEOUT)
        assert first.state == "ready", first.state
        assert not first.errors
        path.write_text(
            'fn main() { let x: i32 = 2; println!("{}", x); }\n',
            encoding="utf-8",
        )
        await hook(ctx)
        started = asyncio.get_running_loop().time()
        second = await service.refresh("real", str(tmp_path), str(path), timeout=PROVISION_TIMEOUT)
        elapsed = asyncio.get_running_loop().time() - started
        assert second.state == "ready", second.state
        assert not second.errors
        assert elapsed < 3.0
    finally:
        await service.shutdown()
        await manager.shutdown()
