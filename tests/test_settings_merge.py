"""merge-settings: bring what is new in settings.example.yaml into the clinic's settings.yaml, touching nothing else."""

import random
import re
from pathlib import Path

import pytest
import yaml

from vetagent import settings_merge
from vetagent.__main__ import main
from vetagent.config import Settings
from vetagent.script_edit import unknown_keys
from vetagent.settings_merge import MergeError, _Text, advice, merge

EXAMPLE = (Path(__file__).parent.parent / "config" / "settings.example.yaml").read_text()

OLD = """\
# Our clinic
sip:
  registrar: "10.0.0.5"   # the UCM in the closet
  domain: "10.0.0.5"
  password: "hunter2"
  transfer_target: "sip:6400@10.0.0.5"

web:
  port: 9090      # moved, 8080 was taken
  host: "127.0.0.1"
"""
NEW = """\
sip:
  registrar: "192.168.1.10"  # CHANGE ME: PBX address
  password: "${SIP_PASSWORD}"
  # Rings first, then
  # hands over.
  transfer_mode: "blind"     # blind or attended
                             # (see the docs)
  username: "6100"           # CHANGE ME: extension
  transfer_target: "sip:6000@192.168.1.10"

clef:
  # Second check.
  enabled: false
  api_token: "${CLEF_TEST_TOKEN}"
  # api_base: "https://example"

web:
  host: "127.0.0.1"
  port: 8080
"""


def kept_in_order(old: str, new: str) -> bool:
    lines = iter(new.splitlines())
    return all(line in lines for line in old.splitlines())


def test_adds_missing_settings_with_comments_beside_their_neighbours():
    m = merge(OLD, NEW)
    assert m.new == """\
# Our clinic
sip:
  registrar: "10.0.0.5"   # the UCM in the closet
  domain: "10.0.0.5"
  password: "hunter2"
  # Rings first, then
  # hands over.
  transfer_mode: "blind"     # blind or attended
                             # (see the docs)
  username: "6100"           # CHANGE ME: extension
  transfer_target: "sip:6400@10.0.0.5"

clef:
  # Second check.
  enabled: false
  api_token: "${CLEF_TEST_TOKEN}"
  # api_base: "https://example"

web:
  port: 9090      # moved, 8080 was taken
  host: "127.0.0.1"
"""
    assert [".".join(a.path) for a in m.added] == ["sip.transfer_mode", "sip.username", "clef"]
    assert merge(m.new, NEW).added == []  # running it again finds nothing


def test_advice_points_out_what_needs_a_look(monkeypatch):
    monkeypatch.delenv("CLEF_TEST_TOKEN", raising=False)
    old = OLD.replace("web:\n", "web:\n  prot: 1\n").replace('  password: "hunter2"\n', '  username: "6101"\n')
    text = "\n".join(advice(merge(old, NEW)))
    assert "CLEF_TEST_TOKEN (for clef.api_token)" in text
    assert "sip.transfer_mode: attended now, blind after this" in text
    assert "web.prot" in text
    text = "\n".join(advice(merge(OLD, NEW)))
    assert 'username: "6100" # CHANGE ME: extension' in text
    assert "192.168.1.10" not in text  # the registrar is already set
    assert "hunter2" not in text


def test_an_invalid_value_is_reported_without_printing_it():
    m = merge(OLD.replace("port: 9090", 'port: "s3cret"'), NEW)
    text = "\n".join(advice(m))
    assert "would not start" in text and "web.port" in text and "s3cret" not in text


@pytest.mark.parametrize("old, expect", [
    ("sip:\n    registrar: a\n", "sip:\n    registrar: a\n    port: 1  # p\nx: 2\n"),   # deeper indentation
    ("sip:\nx: 5\n", "sip:\n  registrar: b\n  port: 1  # p\nx: 5\n"),                    # an empty section
    ("sip: {registrar: a}  # one line\nx: 5\n", "sip: {registrar: a, port: 1}  # one line\nx: 5\n"),
    ("sip: {}\nx: 5\n", "sip: {registrar: b, port: 1}\nx: 5\n"),
    ("x: 5", "x: 5\nsip:\n  registrar: b\n  port: 1  # p\n"),                            # no newline at the end
    ("sip:\r\n  registrar: a\r\nx: 5\r\n", "sip:\r\n  registrar: a\r\n  port: 1  # p\r\nx: 5\r\n"),
    ("sip:\n  registrar: |\n    a\n\n    b\n\nx: 5\n", "sip:\n  registrar: |\n    a\n\n    b\n  port: 1  # p\n\nx: 5\n"),
    ("sip:\n  registrar:\n  - a\n  - b\nx: 5\n", "sip:\n  registrar:\n  - a\n  - b\n  port: 1  # p\nx: 5\n"),
    ("sip:\n  registrar: a\n  # port: 9\nx: 5\n", "sip:\n  registrar: a\n  port: 1  # p\n  # port: 9\nx: 5\n"),
])
def test_layouts(old, expect):
    assert merge(old, "sip:\n  registrar: b\n  port: 1  # p\nx: 2\n").new == expect


def test_a_single_value_where_the_example_has_a_section_is_left_alone():
    m = merge("sip: off\n", "sip:\n  a: 1\n")
    assert m.new == "sip: off\n" and "sip" in m.notes[0]


@pytest.mark.parametrize("bad", ["", "# nothing\n", "- a\n", "sip: [\n", "a: 1\na: 2\n"])
def test_unusable_files_are_refused(bad):
    with pytest.raises(MergeError):
        merge(bad, NEW)


def test_a_result_that_would_change_a_setting_is_refused():
    # The alias shares one block: adding to it would change `b` too.
    with pytest.raises(MergeError, match="by hand"):
        merge("a: &x\n  p: 1\nb: *x\n", "a:\n  p: 1\n  q: 2\nb:\n  p: 1\n")


def _paths(node, prefix=()):
    for k, v in node.value:
        yield (*prefix, k.value), k, v
        if isinstance(v, yaml.MappingNode) and not v.flow_style:
            yield from _paths(v, (*prefix, k.value))


def test_any_settings_missing_from_the_real_example_come_back():
    text = _Text(EXAMPLE)
    entries = list(_paths(yaml.compose(EXAMPLE)))
    want = yaml.safe_load(EXAMPLE)
    rng = random.Random(1)
    choices = [rng.sample(entries, n) for n in (30, 60, 90)]
    for size in (1, 8):  # every setting goes missing: with nothing else gone (a few), and in groups (all)
        order = rng.sample(entries, len(entries))
        groups = [order[i:i + size] for i in range(0, len(order), size)]
        choices += groups[:10] if size == 1 else groups
    for gone in choices:
        drop = {i for _, k, v in gone for i in range(text.start(k), text.end(k, v))}
        old = "".join(line for i, line in enumerate(text.lines) if i not in drop)
        new = merge(old, EXAMPLE).new
        assert yaml.safe_load(new) == want, [p for p, *_ in gone]
        assert kept_in_order(old, new)
        assert merge(new, EXAMPLE).added == []


def test_the_example_itself_is_complete():
    data = yaml.safe_load(EXAMPLE)
    unknown = []
    unknown_keys(Settings, data, [], unknown)
    assert unknown == []
    # A setting that is only in the code would never reach anyone's settings.yaml (a commented-out line counts).
    names = set(re.findall(r"^[ #]*(\w+):|[{,] *(\w+):", EXAMPLE, re.M))
    names = {name for pair in names for name in pair}

    def walk(model):
        for name, f in model.model_fields.items():
            assert name in names or name == "base_dir", f"{name} is not in settings.example.yaml"
            if hasattr(f.annotation, "model_fields"):
                walk(f.annotation)
    walk(Settings)


@pytest.fixture
def files(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.example.yaml").write_text(NEW)
    path = config / "settings.yaml"
    path.write_text(OLD)
    path.chmod(0o600)
    return path


def test_command_asks_then_writes_and_keeps_a_copy(files, monkeypatch, capsys):
    cmd = ["--settings", str(files), "merge-settings"]
    assert main([*cmd, "--check"]) == 1
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert main(cmd) == 1
    assert files.read_text() == OLD and not (files.parent / "settings-history").exists()

    assert main([*cmd, "--yes"]) == 0
    assert files.read_text() == merge(OLD, NEW).new
    assert files.stat().st_mode & 0o777 == 0o600
    [copy] = (files.parent / "settings-history").iterdir()
    assert copy.read_text() == OLD and copy.stat().st_mode & 0o777 == 0o600
    assert "hunter2" not in capsys.readouterr().out
    assert main([*cmd, "--check"]) == 0


def test_no_terminal_means_no_write(files):
    def closed(_):
        raise EOFError
    assert settings_merge.run(files, ask=closed) == 1
    assert files.read_text() == OLD


def test_an_edit_made_while_it_asks_is_not_overwritten(files):
    def edit(_):
        files.write_text(OLD + "script: mine.yaml\n")
        return "y"
    assert settings_merge.run(files, ask=edit) == 1
    assert files.read_text() == OLD + "script: mine.yaml\n"


def test_read_only_config_says_which_service_to_use(files, monkeypatch, capsys):
    def refuse(*_a, **_k):
        raise OSError(30, "Read-only file system")
    monkeypatch.setattr(settings_merge, "save", refuse)
    assert settings_merge.run(files, yes=True) == 2
    assert "portal merge-settings" in capsys.readouterr().out


def test_missing_settings_file(files, capsys):
    files.unlink()
    assert settings_merge.run(files, yes=True) == 2
    assert "copy settings.example.yaml" in capsys.readouterr().out
