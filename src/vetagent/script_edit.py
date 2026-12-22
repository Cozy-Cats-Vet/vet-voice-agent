"""Checking and saving script.yaml edits (used by the web page's Script section and `check-script`).

A save only happens if the text is valid YAML, has no repeated keys, passes the script's own model, compiles
every red-flag pattern and renders a prompt. The old file is copied to a history folder first, and the new one
is written atomically, so a running agent never reads a half-written script.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import os
import re
import tempfile
import typing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from .safety import RedFlagDetector
from .script import Script

log = logging.getLogger(__name__)

MAX_BYTES = 512_000
HISTORY_RE = re.compile(r"^script-\d{8}T\d{6}(?:-\d+)?\.yaml$")


class UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a key repeated in the same mapping (YAML would silently keep the last one)."""


def _no_duplicates(loader: UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False):
    seen: dict = {}
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f'"{key}" appears twice (first on line {seen[key] + 1})', key_node.start_mark)
        seen[key] = key_node.start_mark.line
    return loader.construct_mapping(node, deep)


UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)


@dataclass
class CheckResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    script: Script | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


def normalize(text: str) -> str:
    """Browsers send CRLF line endings; keep the file in Unix style and ending with one newline."""
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def check(text: str) -> CheckResult:
    r = CheckResult()
    if len(text.encode()) > MAX_BYTES:
        r.errors.append(f"The script is too large (over {MAX_BYTES // 1000} KB).")
        return r
    try:
        data = yaml.load(text, Loader=UniqueKeyLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        where = f"Line {mark.line + 1}, column {mark.column + 1}: " if mark else ""
        r.errors.append(f"Not valid YAML. {where}{exc.problem or exc.context or exc}")
        return r
    except yaml.YAMLError as exc:
        r.errors.append(f"Not valid YAML: {exc}")
        return r
    if not isinstance(data, dict):
        r.errors.append("The script must be a set of sections (clinic:, greeting:, flows: and so on).")
        return r
    unknown: list[str] = []
    unknown_keys(Script, data, [], unknown)
    for key in unknown:
        r.errors.append(f"{key}: not a setting the agent knows (check the spelling and indentation)")
    if unknown:
        return r
    try:
        script = Script.model_validate(data)
    except ValidationError as exc:
        for e in exc.errors():
            where = " > ".join(str(p) for p in e["loc"]) or "script"
            r.errors.append(f"{where}: {e['msg']}")
        return r
    try:
        RedFlagDetector(script.red_flags)
    except re.error:
        for flag in script.red_flags:
            for p in flag.patterns:
                try:
                    re.compile(p)
                except re.error as exc:
                    r.errors.append(f"red_flags > {flag.id}: pattern {p!r} is not a valid pattern ({exc})")
        return r
    try:
        script.render_system_prompt()
        er = script.emergency_response
        for line in (er.say_when_open, er.say_when_closed, er.say_when_transfer_fails):
            script.say(line)
        script.say(script.messages.callback_at_lunch)
        if script.clinic.lunch_break:
            script.say(script.clinic.lunch_break.say_when_transfer_requested)
    except Exception as exc:  # a placeholder or section the code can't use
        r.errors.append(f"The script loads but can't be used: {exc}")
        return r
    if not script.flows:
        r.errors.append("flows: at least one flow is needed.")
        return r
    r.warnings = script.placeholder_warnings()
    r.script = script
    return r


def unknown_keys(model: type[BaseModel], data, path: list[str], out: list[str]) -> None:
    """Keys the model (the script's or the settings') would silently ignore, such as a misspelled setting."""
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        if key not in model.model_fields:
            out.append(" > ".join([*path, str(key)]))
            continue
        ann = model.model_fields[key].annotation
        for t in (ann, *typing.get_args(ann)):
            for sub in (t, *typing.get_args(t)):
                if isinstance(sub, type) and issubclass(sub, BaseModel):
                    if typing.get_origin(ann) is dict:  # names chosen by the clinic, each holding a sub
                        for name, item in (value.items() if isinstance(value, dict) else ()):
                            unknown_keys(sub, item, [*path, str(key), str(name)], out)
                    elif isinstance(value, list):
                        for i, item in enumerate(value):
                            unknown_keys(sub, item, [*path, str(key), str(i + 1)], out)
                    else:
                        unknown_keys(sub, value, [*path, str(key)], out)


def diff(old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                        "current", "edited", n=2))


def history(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if HISTORY_RE.match(p.name)), reverse=True)


def write_atomic(path: Path, text: str, like: Path | None = None) -> None:
    """Replace a file in one step, keeping its permissions and owner (or taking them from `like`)."""
    like = like or path
    st = like.stat() if like.exists() else None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if st and os.geteuid() == 0:  # in the container: don't leave the clinic's file owned by root
            os.chown(tmp, st.st_uid, st.st_gid)
        os.chmod(tmp, st.st_mode & 0o777 if st else 0o640)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save(path: Path, text: str, history_dir: Path, keep: int = 100, who: str = "") -> Path | None:
    """Copy the current file into history_dir, then replace it atomically. Returns the backup's path."""
    backup = None
    old = path.read_text() if path.exists() else ""
    if old:
        history_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        backup = history_dir / f"script-{stamp}.yaml"
        n = 1
        while backup.exists():
            backup = history_dir / f"script-{stamp}-{n}.yaml"
            n += 1
        backup.write_text(old)
    write_atomic(path, text)
    for old_copy in history(history_dir)[keep:]:
        old_copy.unlink(missing_ok=True)
    with (history_dir / "changes.log").open("a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')}\t{who or '-'}\t{fingerprint(old)} -> "
                f"{fingerprint(text)}\t{backup.name if backup else '-'}\n")
    log.warning("script.yaml changed from the web page by %s (previous version kept as %s)",
                who or "unknown", backup.name if backup else "none")
    return backup
