"""`@file`, `@@file` and `START file` in a release file.

The runner puts the text of the named file in place of the line, before anything reads the release file. So the checks,
the hash that decides whether a step is unchanged, `--resume`, drift detection and the applied script all see one text,
and an include cannot bring in a command that a release file may not hold. SQLcl itself never loads a nested script.
Whether a release may use includes at all is SQLCL_RESTRICTED (release_manifest._check_bundle_contents).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import PurePosixPath

from .release_base import ReleaseError

# The line written before the text of an included file.
MARK = "-- release include: "
_MAYBE_RE = re.compile(r"(?im)^[ \t]*(?:@|STA(?:R|RT)?[ \t]+(?!WITH\b))")
_INCLUDE_RE = re.compile(r"(?i)(?:@@?|STA(?:R|RT)?(?=\s|\Z))\s*(.*?)\s*;?")


def included_files(text: str) -> list[str]:
    return [line[len(MARK):] for line in text.split("\n") if line.startswith(MARK)]


def _target_names(rel_file: str, where: str, argument: str) -> list[str]:
    """The bundle paths an include may mean: beside the file that holds the line, then from the release folder."""
    if argument.startswith('"'):
        name, sep, extra = argument[1:].partition('"')
        if not sep:
            raise ReleaseError(f"{where}: unterminated quoted file name in include")
    else:
        parts = argument.split(None, 1)
        name = parts[0] if parts else ""
        extra = parts[1] if len(parts) > 1 else ""
    if not name.strip():
        raise ReleaseError(f"{where}: the include names no file")
    if extra.strip():
        raise ReleaseError(f"{where}: arguments after the file name are not supported in an include")
    stripped = name.strip()
    path = PurePosixPath(stripped)
    if "\\" in name or ":" in name or path.is_absolute() or ".." in path.parts:
        raise ReleaseError(f"{where}: an include must name a file inside the release folder, with '/' and without '..'")
    if stripped.endswith("/") or not path.name:
        raise ReleaseError(f"{where}: the include must name a file, not a directory")
    if not path.suffix:
        path = path.with_name(path.name + ".sql")
    return list(dict.fromkeys(((PurePosixPath(rel_file).parent / path).as_posix(), path.as_posix())))


def _check_ends_cleanly(rel_file: str, text: str) -> None:
    """The next line of the including file must start a new statement."""
    from .release_manifest import _scan_sql_text, _split_sqlcl_script

    segments = _split_sqlcl_script(rel_file, text)
    if not segments or segments[-1][0] == "command":
        return
    masked = [line.strip() for line in _scan_sql_text(text)[1].split("\n") if line.strip()]
    last = masked[-1] if masked else ""
    if last == "/" or (segments[-1][0] == "sql" and last.endswith(";")):
        return
    raise ReleaseError(f"{rel_file}: its last statement is not terminated (';' for SQL, a '/' line for PL/SQL), so it cannot be included")


def expand(rel_file: str, text: str, read: Callable[[str], str | None], _open: tuple[str, ...] = ()) -> str:
    """`text` with every include line replaced; `read` returns the text of a bundle path, or None when there is none."""
    if _MAYBE_RE.search(text) is None:
        return text
    # release_manifest reads release files through this function, so it cannot be imported at the top.
    from .release_manifest import _split_sqlcl_script

    unix_text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = unix_text.split("\n")
    out: list[str] = []
    copied = 0
    for kind, line, _head, command in _split_sqlcl_script(rel_file, unix_text):
        match = _INCLUDE_RE.fullmatch(command) if kind == "command" else None
        if match is None:
            continue
        where = f"{rel_file} line {line}"
        if lines[line - 1].strip() != command:
            raise ReleaseError(f"{where}: an include needs a line of its own")
        names = _target_names(rel_file, where, match.group(1))
        name, content = next(((name, found) for name in names if (found := read(name)) is not None), (names[0], None))
        if content is None:
            raise ReleaseError(f"{where}: included file {' or '.join(names)} not found in the release folder")
        if name in (rel_file, *_open):
            raise ReleaseError(f"{where}: {name} includes itself")
        if content.startswith("\ufeff"):
            raise ReleaseError(f"{name} starts with a byte order mark (BOM); save the file as UTF-8 without BOM")
        content = expand(name, content.replace("\r\n", "\n").replace("\r", "\n"), read, (*_open, rel_file))
        _check_ends_cleanly(name, content)
        expanded_lines = content.removesuffix("\n").split("\n")
        if expanded_lines and expanded_lines[-1].rstrip(" \t").endswith("-"):
            # SQLcl joins the next line to a command that ends with '-'; an empty line takes that join.
            expanded_lines.append("")
        out += [*lines[copied:line - 1], MARK + name, *expanded_lines]
        copied = line
    return "\n".join([*out, *lines[copied:]]) if copied else text
