"""Discover conversation homes without reading credentials or transcript text."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path


def printable(path: Path | str) -> str:
    """Return a path as text that can be stored, also when its name is not valid UTF-8."""
    return os.fsencode(path).decode("utf-8", "backslashreplace")


@dataclass(frozen=True)
class Source:
    tool: str
    label: str
    home: Path
    origin: str
    aliases: tuple[str, ...] = ()

    @cached_property
    def id(self) -> str:
        # Resolving the home costs a system call per path component, and capture asks for
        # the id for every stored record. Discovery builds new sources each cycle, so a
        # moved home is still noticed.
        return f"{self.tool}:{printable(self.home.resolve())}"

    @property
    def exists(self) -> bool:
        roots = ("projects",) if self.tool == "claude" else ("sessions", "archived_sessions")
        return any((self.home / root).is_dir() for root in roots)


def load_manifest(path: Path) -> list[Source]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or not isinstance(data.get("sources"), list)
    ):
        raise ValueError("unsupported source manifest")
    found = []
    for number, row in enumerate(data["sources"], start=1):
        for field in ("tool", "label", "home"):
            if not isinstance(row, dict) or not isinstance(row.get(field), str):
                raise ValueError(f"source {number} in the manifest needs a text {field}")
        tool = row["tool"]
        if tool not in {"claude", "codex"}:
            raise ValueError(f"unsupported tool: {tool}")
        found.append(Source(tool, row["label"], Path(row["home"]).expanduser(), "manifest"))
    return found


_VARIABLES = {"CLAUDE_CONFIG_DIR": "claude", "CODEX_HOME": "codex"}
_SEPARATORS = set(";&|()")
# Everything that is kept, or a comment: only an unquoted "#" at the start of a word begins one,
# not the one in $# or ${1#--}.
_COMMENT = re.compile(r"""(\\.#*|'[^']*'|"(?:\\.|[^"\\])*"|(?<=[^\s;&|()])#|[^#])|#.*""")


def _assignments(line: str) -> list[tuple[str, str]]:
    """Return the home variables a shell line sets, with their complete values.

    The line is split into words as the shell does it, so a value may be quoted in part or
    hold a space. The command text of an alias is one word and is split again. Fish writes
    "set -gx VAR value" instead of VAR=value.
    """
    if not any(variable in line for variable in _VARIABLES):
        return []
    lexer = shlex.shlex(_COMMENT.sub(r"\1", line), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    # The lexer would also start a comment in the middle of a word.
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        # A quote that ends on another line. The plain words still name most homes.
        words = [word.strip("\"'") for word in line.split()]
    found: list[tuple[str, str]] = []
    command = setting = False
    for position, word in enumerate(words):
        name, equals, value = word.partition("=")
        if set(word) <= _SEPARATORS:
            command = setting = False
        elif word in {"alias", "eval", "-c"}:
            command = True
        elif command:
            # An alias names itself first: name='command'.
            named = value and name not in _VARIABLES and not any(map(str.isspace, name))
            found += _assignments(value if named else word)
        elif word == "set":
            setting = True
        elif name in _VARIABLES:
            if equals and value:
                found.append((name, value))
            elif setting and not equals and position + 1 < len(words):
                found.append((name, words[position + 1]))
    return found


def _home(value: str) -> Path | None:
    """Expand a configured home, or return None when it names a user who does not exist."""
    try:
        return Path(os.path.expandvars(value)).expanduser()
    except RuntimeError:
        return None


def discover(manifest: Path | None = None, *, home: Path | None = None) -> list[Source]:
    """Return configured, launcher, environment and default homes, including unavailable ones."""
    home = home or Path.home()
    candidates: list[Source] = load_manifest(manifest) if manifest else []
    for variable, tool in _VARIABLES.items():
        value = os.environ.get(variable)
        if value and (path := _home(value)):
            candidates.append(Source(tool, printable(path.name), path, "environment"))
    for rc in (".zshrc", ".zshenv", ".bashrc", ".profile", ".config/fish/config.fish"):
        try:
            content = (home / rc).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            if line.lstrip().startswith("#"):
                continue
            for variable, value in _assignments(line):
                path = _home(value)
                # A value the shell computes, such as $(pwd)/x or /x-$1, stays unknown here.
                if not path or not path.is_absolute() or set("$`") & set(str(path)):
                    continue
                # The home directory itself is never meant: ~/projects would be read as
                # transcripts then, whatever it holds.
                if path.resolve() != home.resolve():
                    candidates.append(
                        Source(_VARIABLES[variable], printable(path.name), path, f"launcher:{rc}")
                    )
    for tool, name in (("claude", ".claude"), ("codex", ".codex")):
        candidates.append(Source(tool, name.lstrip("."), home / name, "default"))
    for tool, pattern in (("claude", ".claude*"), ("codex", ".codex*")):
        for path in home.glob(pattern):
            roots = ("projects",) if tool == "claude" else ("sessions", "archived_sessions")
            if any((path / root).is_dir() for root in roots):
                label = printable(path.name).lstrip(".")
                candidates.append(Source(tool, label, path, "home scan"))
    unique: dict[str, Source] = {}
    for source in candidates:
        previous = unique.get(source.id)
        if previous:
            unique[source.id] = Source(
                previous.tool,
                previous.label,
                previous.home,
                previous.origin,
                (*previous.aliases, printable(source.home)),
            )
        else:
            unique[source.id] = source
    return list(unique.values())


def conversation_files(
    source: Source, unreadable: Callable[[OSError], None] | None = None
) -> list[Path]:
    """Walk only transcript trees; do not follow directory symlinks.

    A directory that cannot be read is passed to the callback. Otherwise its files would
    look deleted.
    """

    def failed(error: OSError) -> None:
        if unreadable and not isinstance(error, FileNotFoundError):
            unreadable(error)

    roots = (
        [source.home / "projects"]
        if source.tool == "claude"
        else [source.home / "sessions", source.home / "archived_sessions"]
    )
    files: list[Path] = []
    for root in roots:
        for directory, dirs, names in os.walk(root, onerror=failed, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(directory) / name).is_symlink()]
            files.extend(
                Path(directory) / name
                for name in names
                if name.endswith(".jsonl")
                and (source.tool == "claude" or name.startswith("rollout-"))
            )
    history = source.home / "history.jsonl"
    if history.is_file():
        files.append(history)
    return files
