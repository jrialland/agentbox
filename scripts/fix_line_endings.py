"""Normalize the line endings of tracked files to the ``.gitattributes`` rules.

The file types declared in ``.gitattributes`` are stored and checked out with LF
endings (CRLF only for Windows scripts), so one of those files that reaches a commit
with CRLF or mixed endings is a mistake. The script asks git for the effective
``text`` and ``eol`` attributes of each tracked file, rewrites the files that
disagree, and reports what it did. Types that no rule pins are left to git's
``text=auto`` detection. ``--check`` lists the offenders instead of touching the
working tree, which is what ``just lint`` runs.

Usage:
    uv run python scripts/fix_line_endings.py
    uv run python scripts/fix_line_endings.py --check
    uv run python scripts/fix_line_endings.py apps/web/src packages
"""

from __future__ import annotations

import argparse
import subprocess
from collections import Counter
from pathlib import Path

LF = b"\n"
CRLF = b"\r\n"
CR = b"\r"
NUL = b"\x00"
BINARY = b""
ENDINGS = ("crlf", "lf", "cr")


def _git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """Run a git command in ``root`` and return its standard output.

    Args:
        root: Directory the command runs in.
        *args: Git arguments, without the leading ``git``.
        stdin: Optional bytes fed to the command.

    Returns:
        The raw standard output of the command.
    """
    result = subprocess.run(["git", *args], cwd=root, input=stdin, capture_output=True, check=False)
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise SystemExit(message or f"git {args[0]} failed")
    return result.stdout


def find_root() -> Path:
    """Return the working tree root of the repository that holds this script.

    Returns:
        Absolute path of the repository root.
    """
    return Path(
        _git(Path(__file__).resolve().parent, "rev-parse", "--show-toplevel").decode().strip()
    )


def tracked_files(root: Path, pathspecs: list[str]) -> list[str]:
    """Return the repository-relative paths of the tracked files to inspect.

    Args:
        root: Repository root.
        pathspecs: Pathspecs limiting the run; empty means every tracked file.

    Returns:
        Paths relative to ``root``, as git records them.
    """
    raw = _git(root, "ls-files", "-z", "--", *pathspecs)
    return [path for path in raw.decode("utf-8").split("\0") if path]


def target_endings(root: Path, paths: list[str]) -> dict[str, bytes | None]:
    """Return the line ending every path must use according to ``.gitattributes``.

    Only file types that ``.gitattributes`` pins to an explicit ``eol`` are governed;
    everything else is left to git's ``text=auto`` detection.

    Args:
        root: Repository root.
        paths: Repository-relative paths to resolve.

    Returns:
        A mapping from path to the wanted line ending. ``BINARY`` marks files git
        treats as binary and ``None`` marks files no rule pins to a line ending:
        both are left untouched.
    """
    if not paths:
        return {}
    stdin = NUL.join(path.encode("utf-8") for path in paths) + NUL
    raw = _git(root, "check-attr", "-z", "--stdin", "text", "eol", stdin=stdin)
    fields = raw.split(NUL)
    attributes: dict[str, dict[str, str]] = {}
    for index in range(0, len(fields) - 2, 3):
        path, name, value = fields[index : index + 3]
        attributes.setdefault(path.decode("utf-8"), {})[name.decode("utf-8")] = value.decode(
            "utf-8"
        )
    targets: dict[str, bytes | None] = {}
    for path in paths:
        values = attributes.get(path, {})
        if values.get("text") == "unset":
            targets[path] = BINARY
        elif values.get("eol") == "crlf":
            targets[path] = CRLF
        elif values.get("eol") == "lf":
            targets[path] = LF
        else:
            targets[path] = None
    return targets


def line_endings(data: bytes) -> Counter[str]:
    """Count the line endings a byte string uses.

    Args:
        data: Content of a file.

    Returns:
        A counter of the non-zero line ending styles: ``crlf``, ``lf`` and ``cr``.
    """
    crlf = data.count(CRLF)
    counted = {"crlf": crlf, "lf": data.count(LF) - crlf, "cr": data.count(CR) - crlf}
    return Counter({name: count for name, count in counted.items() if count})


def describe(counts: Counter[str]) -> str:
    """Describe counted line endings in one short phrase.

    Args:
        counts: Result of :func:`line_endings`.

    Returns:
        A label such as ``lf``, ``crlf``, ``mixed (crlf + lf)`` or ``no line endings``.
    """
    names = [name for name in ENDINGS if counts[name]]
    if len(names) > 1:
        return "mixed (" + " + ".join(names) + ")"
    return names[0] if names else "no line endings"


def normalize(data: bytes, eol: bytes) -> bytes:
    """Rewrite every line ending of a byte string to ``eol``.

    Args:
        data: Content of a file.
        eol: Wanted line ending, either ``LF`` or ``CRLF``.

    Returns:
        The content with uniform line endings.
    """
    plain = data.replace(CRLF, LF).replace(CR, LF)
    return plain if eol == LF else plain.replace(LF, CRLF)


def label(eol: bytes) -> str:
    """Name a line ending marker.

    Args:
        eol: Wanted line ending, either ``LF`` or ``CRLF``.

    Returns:
        ``crlf`` or ``lf``.
    """
    return "crlf" if eol == CRLF else "lf"


def main(argv: list[str] | None = None) -> int:
    """Rewrite, or with ``--check`` only report, files with wrong line endings.

    Args:
        argv: Command line arguments, defaulting to ``sys.argv[1:]``.

    Returns:
        ``0`` when every inspected file matches ``.gitattributes``, ``1`` when
        ``--check`` found offenders.
    """
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog="Exit code is 1 when --check finds files with unexpected line endings.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="pathspecs limiting the run, e.g. apps/web; default: every tracked file",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="report the offending files and exit 1 instead of rewriting them",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="name every rewritten file",
    )
    args = parser.parse_args(argv)

    root = find_root()
    paths = tracked_files(root, args.paths)
    targets = target_endings(root, paths)

    offenders: dict[str, tuple[str, bytes]] = {}
    skipped = 0
    unruled = 0
    for path in paths:
        target = targets.get(path, BINARY)
        file = root / path
        if target == BINARY or not file.is_file():
            skipped += 1
            continue
        if target is None:
            unruled += 1
            continue
        data = file.read_bytes()
        if NUL in data:
            skipped += 1
            continue
        found = describe(line_endings(data))
        fixed = normalize(data, target)
        if fixed == data:
            continue
        offenders[path] = (found, target)
        if not args.check:
            file.write_bytes(fixed)
            if args.verbose:
                print(f"fixed {path}: {found} -> {label(target)}")

    if args.check:
        for path, (found, wanted) in offenders.items():
            print(f"{path}: {found} (expected {label(wanted)})")

    verb = "would rewrite" if args.check else "rewrote"
    print(f"scanned {len(paths)} tracked files")
    print(f"  {len(paths) - len(offenders) - skipped - unruled} already correct")
    print(f"  {len(offenders)} {verb}")
    for found, count in sorted(Counter(found for found, _ in offenders.values()).items()):
        print(f"    {count:5d} {found}")
    print(f"  {unruled} not pinned by .gitattributes (git text=auto)")
    print(f"  {skipped} skipped (binary or missing)")
    return 1 if args.check and offenders else 0


if __name__ == "__main__":
    raise SystemExit(main())
