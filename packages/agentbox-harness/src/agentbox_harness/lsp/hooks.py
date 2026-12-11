"""Formatting of LSP diagnostics for file-writing tools.

The set of file-writing tools whose edits diagnostics are collected for, and
the rendering of the diagnostics as a compact text block. The diagnostics are
collected in the background by :mod:`agentbox_harness.lsp.diagnostics`.
"""

WRITE_TOOLS = {"write_file", "append_file", "edit_file"}


def format_diagnostics(path: str, diagnostics: list[dict]) -> str | None:
    """Render errors and warnings as a compact, capped text block.

    Args:
        path: File path shown in the header.
        diagnostics: Raw LSP diagnostics from the server.

    Returns:
        A formatted string, or ``None`` when there are no errors or warnings.
    """
    rows = []
    for diagnostic in diagnostics:
        severity = diagnostic.get("severity", 1)
        if severity not in (1, 2):
            continue
        start = diagnostic.get("range", {}).get("start", {})
        line = start.get("line", 0) + 1
        column = start.get("character", 0) + 1
        level = "error" if severity == 1 else "warning"
        source = f" ({diagnostic['source']})" if diagnostic.get("source") else ""
        rows.append(
            f"  {line}:{column} {level} {diagnostic.get('message', '')}{source}"
        )
    if not rows:
        return None
    suffix = f"\n  ... and {len(rows) - 10} more" if len(rows) > 10 else ""
    return f"LSP diagnostics for {path}:\n" + "\n".join(rows[:10]) + suffix
