"""Command-line entry point."""

from vetagent.__main__ import main
from vetagent.script import load_script

from .conftest import ROOT


def test_prompt_command_prints_the_system_prompt(capsys):
    # A local import inside main() once shadowed load_script, which broke prompt, test-alert, web and run.
    assert main(["--settings", str(ROOT / "config" / "settings.example.yaml"), "prompt"]) == 0
    assert capsys.readouterr().out.strip() == load_script(ROOT / "config" / "script.yaml").render_system_prompt().strip()
