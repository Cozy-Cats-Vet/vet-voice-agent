"""Bring settings added to settings.example.yaml into the clinic's own settings.yaml (`merge-settings`).

settings.yaml is git-ignored, so a new version of the code never touches it. This inserts the lines the example has
and settings.yaml lacks, comments included, next to the settings they sit beside in the example. It works on the
text, because loading and dumping YAML would drop every comment: existing lines are never changed, moved or removed.
The result is parsed and compared before it is offered, so a file it can't merge cleanly is left alone.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from .config import _ENV_RE, Settings, _interpolate, load_dotenv
from .script_edit import UniqueKeyLoader, unknown_keys, write_atomic

PLACEHOLDER = "CHANGE ME"  # marks a value in settings.example.yaml that is made up and must be replaced
HISTORY_DIR = "settings-history"  # next to settings.yaml; git-ignored


class MergeError(Exception):
    """The files can't be merged; the message says why, for the person running the command."""


@dataclass
class Added:
    path: tuple[str, ...]  # ("sip", "transfer_mode"), or a whole section such as ("clef",)
    value: object
    text: str  # the lines being inserted
    line: int  # the line in the current file they go after


@dataclass
class Merge:
    old: str
    new: str
    added: list[Added] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # things to check by hand


@dataclass
class _Edit:
    offset: int
    depth: int
    text: str


def _name(path: tuple[str, ...]) -> str:
    return ".".join(path)


def _load(text: str, name: str) -> tuple[dict, yaml.MappingNode]:
    try:
        data = yaml.load(text, Loader=UniqueKeyLoader)  # noqa: S506 - a SafeLoader subclass
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        where = f" (line {mark.line + 1})" if mark else ""
        raise MergeError(f"{name} is not valid YAML{where}: {exc.problem or exc.context}") from None
    except yaml.YAMLError as exc:
        raise MergeError(f"{name} is not valid YAML: {exc}") from None
    if not isinstance(data, dict) or not data:
        raise MergeError(f"{name} has no settings in it. To start from the example, copy settings.example.yaml over it.")
    return data, node


class _Text:
    """A YAML file's lines, and which of them (comments included) belong to each key."""

    def __init__(self, text: str):
        self.lines = [line + "\n" for line in text.removesuffix("\n").split("\n")]
        self.starts = [0]
        for line in self.lines:
            self.starts.append(self.starts[-1] + len(line))

    def _blank(self, i: int) -> bool:
        return not self.lines[i].strip()

    def _indent(self, i: int) -> int:
        return len(self.lines[i]) - len(self.lines[i].lstrip(" "))

    def _comment(self, i: int) -> bool:
        return self.lines[i].lstrip().startswith("#")

    def _last_line(self, key: yaml.Node, value: yaml.Node) -> int:
        """Last line of the value itself. (PyYAML ends a block only at the next key, after any comments.)"""
        if isinstance(value, yaml.CollectionNode) and not value.flow_style and value.value:
            tail = value.value[-1]
            return self._last_line(*tail) if isinstance(tail, tuple) else self._last_line(key, tail)
        last = value.end_mark.line
        if isinstance(value, yaml.ScalarNode) and value.style in ("|", ">"):
            while last > key.start_mark.line and (last >= len(self.lines) or self._blank(last)
                                                  or self._indent(last) <= key.start_mark.column):
                last -= 1
        return max(last, key.start_mark.line)

    def end(self, key: yaml.Node, value: yaml.Node) -> int:
        """The line after this key's last one, counting the comments below it that are indented deeper than the key."""
        end = self._last_line(key, value) + 1
        i = end
        while i < len(self.lines) and (self._blank(i) or (self._comment(i)
                                                          and self._indent(i) > key.start_mark.column)):
            i += 1
            if not self._blank(i - 1):
                end = i
        return end

    def start(self, key: yaml.Node) -> int:
        """The first of the comment lines directly above this key, or the key's own line."""
        i = key.start_mark.line
        while i > 0 and self._comment(i - 1) and self._indent(i - 1) == key.start_mark.column:
            i -= 1
        return i

    def block(self, first: int, end: int, shift: int) -> str:
        out = []
        for line in self.lines[first:end]:
            line = line.rstrip("\r\n")
            if shift > 0 and line.strip():
                line = " " * shift + line
            elif shift < 0:
                line = line[min(-shift, len(line) - len(line.lstrip(" "))):]
            out.append(line + "\n")
        return "".join(out)


def merge(old: str, example: str) -> Merge:
    """The current settings text with everything only the example has inserted. Raises MergeError if it can't."""
    crlf = "\r\n" in old
    mine = old.replace("\r\n", "\n")
    if not mine.endswith("\n"):
        mine += "\n"
    example = example.replace("\r\n", "\n").rstrip("\n") + "\n"
    data, node = _load(mine, "settings.yaml")
    ex_data, ex_node = _load(example, "settings.example.yaml")
    out = Merge(old=old, new=old)
    edits: list[_Edit] = []
    _merge_mapping((), _Text(mine), node, data, _Text(example), ex_node, ex_data, edits, out)
    if not out.added:
        return out

    new = mine
    # From the end backwards, so earlier offsets stay right. At one offset the deeper block goes first: it closes
    # the section above before the next section starts.
    for e in reversed(sorted(edits, key=lambda e: (e.offset, -e.depth))):
        new = new[:e.offset] + e.text + new[e.offset:]
    try:
        result = yaml.load(new, Loader=UniqueKeyLoader)  # noqa: S506
    except yaml.YAMLError:
        result = None
    if result != _expected(data, ex_data):
        raise MergeError("settings.yaml is laid out in a way this command can't merge safely, so nothing was changed. "
                         "Add these by hand from settings.example.yaml: " + ", ".join(_name(a.path) for a in out.added))
    out.new = new.replace("\n", "\r\n") if crlf else new
    return out


def _expected(mine, example):
    """What the merged file must load as: every value already set, plus whatever only the example has."""
    if isinstance(mine, dict) and isinstance(example, dict):
        return mine | {k: _expected(mine[k], v) if k in mine else v for k, v in example.items()}
    return example if mine is None and isinstance(example, dict) else mine


def _merge_mapping(path, text: _Text, node, data: dict, ex_text: _Text, ex_node, ex_data: dict,
                   edits: list[_Edit], out: Merge) -> None:
    mine = {k.value: (k, v) for k, v in node.value}
    after = None  # the setting above this one in the example, if settings.yaml has it
    for ex_key, ex_value in ex_node.value:
        key = ex_key.value
        here = (*path, key)
        if key in mine:
            my_key, my_value = after = mine[key]
            if not isinstance(ex_value, yaml.MappingNode):
                continue
            if isinstance(my_value, yaml.MappingNode):
                _merge_mapping(here, text, my_value, data[key], ex_text, ex_value, ex_data[key], edits, out)
            elif data[key] is None and not ex_value.flow_style:  # "clef:" with nothing under it
                line = my_key.start_mark.line + 1
                block = ex_text.block(ex_key.start_mark.line + 1, ex_text.end(ex_key, ex_value),
                                      my_key.start_mark.column - ex_key.start_mark.column)
                edits.append(_Edit(text.starts[line], len(here), block))
                out.added.append(Added(here, ex_data[key], block, line))
            else:
                out.notes.append(f"{_name(here)}: the example has a group of settings here, yours has a single value. "
                                 "Left as it is; compare it with the example.")
            continue

        if node.flow_style:  # {input: 2.0, output: 10.0} on one line
            pair = yaml.safe_dump({key: ex_data[key]}, default_flow_style=True, width=10**9, allow_unicode=True,
                                  sort_keys=False).strip()[1:-1]
            offset = node.value[-1][1].end_mark.index if node.value else node.start_mark.index + 1
            comma = ", " if node.value or (edits and edits[-1].offset == offset) else ""
            edits.append(_Edit(offset, len(here), comma + pair))
            out.added.append(Added(here, ex_data[key], pair + "\n", node.start_mark.line + 1))
            continue

        first, end = ex_text.start(ex_key), ex_text.end(ex_key, ex_value)
        block = ex_text.block(first, end, node.value[0][0].start_mark.column - ex_key.start_mark.column)
        line = text.end(*(after or node.value[-1]))
        # Keep the blank lines that set a section apart in the example.
        shown = block
        if first > 0 and ex_text._blank(first - 1):
            block = "\n" + block
        if end < len(ex_text.lines) and ex_text._blank(end) and line < len(text.lines) and not text._blank(line):
            block += "\n"
        edits.append(_Edit(text.starts[line], len(here), block))
        out.added.append(Added(here, ex_data[key], shown, line))


# What to tell the person about a merge


def _leaves(value, path: tuple[str, ...]):
    if isinstance(value, dict) and value:
        for k, v in value.items():
            yield from _leaves(v, (*path, str(k)))
    else:
        yield path, value


def _validate(text: str) -> tuple[Settings | None, list[str]]:
    try:
        return Settings.model_validate(_interpolate(yaml.safe_load(text))), []
    except ValidationError as exc:
        # The message only, never the value: it could be a password.
        return None, [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]


def _current(settings: Settings, path: tuple[str, ...]):
    """The value in effect now for a setting the file leaves out: the built-in default. (found, value)"""
    value = settings
    for part in path:
        if isinstance(value, BaseModel) and part in type(value).model_fields:
            value = getattr(value, part)
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return False, None
    return True, value


def _show(value) -> str:
    text = yaml.safe_dump(value, default_flow_style=True, width=10**9, allow_unicode=True).strip()
    text = text.removesuffix("...").strip()
    return text if len(text) <= 80 else text[:77] + "..."


def advice(m: Merge) -> list[str]:
    """Lines to print under the change: made-up values, missing secrets, changed behaviour, unknown settings."""
    out: list[str] = []
    before, _ = _validate(m.old)
    placeholders, secrets, changes = [], [], []
    for a in m.added:
        for path, value in _leaves(a.value, a.path):
            names = _ENV_RE.findall(value) if isinstance(value, str) else []
            if names:
                secrets += [f"{n} (for {_name(path)})" for n in names if not os.environ.get(n)]
                continue
            found, now = _current(before, path) if before else (False, None)
            if found and now != value:
                changes.append(f"{_name(path)}: {_show(now)} now, {_show(value)} after this")
        # A marked line reads `registrar: "192.168.1.10"  # CHANGE ME: ...`
        for line in a.text.splitlines():
            if PLACEHOLDER in line and not line.lstrip().startswith("#"):
                placeholders.append(" ".join(line.split()))
    if placeholders:
        out += ["Made-up values, to replace with your own:", *(f"  - {p}" for p in placeholders)]
    if changes:
        out += ["These change how the system behaves (it uses the built-in value while a setting is missing):",
                *(f"  - {c}" for c in changes)]
    if secrets:
        out += ["Not set in .env (needed only if you use the feature):", *(f"  - {s}" for s in secrets)]
    if m.notes:
        out += ["Check by hand:", *(f"  - {n}" for n in m.notes)]
    unknown: list[str] = []
    unknown_keys(Settings, yaml.safe_load(m.old), [], unknown)
    if unknown:
        out += ["In your file, but not settings the system knows (removed, renamed or misspelled). They have no effect "
                "and were left in place:", *(f"  - {u.replace(' > ', '.')}" for u in unknown)]
    _, errors = _validate(m.new)
    if errors:
        out += ["The system would not start with this file:", *(f"  - {e}" for e in errors)]
    return out


def save(path: Path, m: Merge) -> Path:
    """Keep a copy of the current file, then replace it. Returns the copy's path."""
    folder = path.parent / HISTORY_DIR
    owner = path.stat()
    if not folder.is_dir():
        folder.mkdir(mode=0o700)
        if os.geteuid() == 0:  # in the container: the folder belongs to whoever owns settings.yaml
            os.chown(folder, owner.st_uid, owner.st_gid)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup, n = folder / f"settings-{stamp}.yaml", 1
    while backup.exists():
        backup, n = folder / f"settings-{stamp}-{n}.yaml", n + 1
    write_atomic(backup, m.old, like=path)
    write_atomic(path, m.new)
    return backup


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")  # not read_text(): it would hide Windows line endings


def run(settings_path: str | Path, example_path: str | Path | None = None, *, check: bool = False,
        yes: bool = False, ask=None) -> int:
    """The merge-settings command. Returns 0 when settings.yaml has everything, 1 when it still lacks something."""
    path = Path(settings_path).resolve()
    example = Path(example_path).resolve() if example_path else path.parent / "settings.example.yaml"
    for p in (path, example):
        if not p.is_file():
            hint = f" To start, copy {example.name} to {path.name} and edit it." if p == path else ""
            print(f"{p} not found.{hint}")
            return 2
    load_dotenv((path.parent.parent if path.parent.name == "config" else path.parent) / ".env")
    try:
        m = merge(_read(path), _read(example))
    except (MergeError, UnicodeDecodeError) as exc:
        print(f"Nothing changed. {exc}")
        return 2

    for a in m.added:
        where = f"in {_name(a.path[:-1])}, " if len(a.path) > 1 else ""
        print(f"\nNew: {_name(a.path)} ({where}after line {a.line})")
        print("".join(f"  + {line}\n" if line else "  +\n" for line in a.text.splitlines()), end="")
    if not m.added:
        print(f"{path.name} already has every setting in {example.name}.")
    notes = advice(m)
    if notes:
        print("\n" + "\n".join(notes))
    if not m.added:
        return 0
    count = f"{len(m.added)} addition{'s' if len(m.added) != 1 else ''}"
    print(f"\n{count}. Nothing already in {path.name} is changed.")
    if check:
        return 1
    if not yes:
        try:
            answer = (ask or input)(f"Write to {path.name}? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing written.")
            return 1
    if _read(path) != m.old:
        print(f"Nothing written: {path.name} was edited in the meantime. Run the command again.")
        return 1
    try:
        backup = save(path, m)
    except OSError as exc:
        print(f"Nothing written: {exc.strerror or exc}. In Docker, use the portal service (the agent's copy of config/ "
              "is read-only): docker compose run --rm --build portal merge-settings")
        return 2
    print(f"Done. The previous version is {backup.parent.name}/{backup.name}.\nCheck the new values, then restart "
          "to use them: docker compose up -d --build --force-recreate")
    return 0
