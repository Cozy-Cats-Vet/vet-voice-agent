# Working rules for this repo

## Documentation follows every change

Any change, and above all a significant one, updates the documentation to match in the same commit or PR:

- `README.md`: the short overview (what it does, what staff get, the docs map). Keep details out of it.
- `docs/technical.md`: architecture, call path, cloud connections, layout, settings, setup, portal, privacy and retention,
  and the "What has been tested" list (test count included).
- `docs/call-handling.md` (for the vet and practice manager) whenever caller-facing behaviour, triage, red flags,
  wording or the test calls change.
- Other `docs/*.md` (calllog, callpop) when their part changes.
- Comments in `config/script.yaml` and `config/settings.example.yaml` for any new or changed setting.
- Shared copies outside the repo (for example the vet review guide published as a Claude Doc) are updated once the change merges.

A PR description says which docs it updated. If a change truly needs no doc update, say so there.

## The agent's name

The name lives only in `config/script.yaml` (`clinic.agent_name`, `clinic.agent_name_say`). Anything callers or staff hear
or see reads it from there. Everywhere else (docs, comments, help text, tests) say "the agent"; write "[agent's name]" when
quoting a line that contains it.

## Git workflow: no merge commits

- Branch from `development` and open the PR against `development`. PRs are squash-merged (the repository allows
  nothing else) and the branch is deleted on merge.
- Release by fast-forwarding `main` to `development`: `git fetch origin && git push origin origin/development:main`.
  Never open or merge a `development` -> `main` PR, never force-push `main`, and never rewrite existing history.
- If the fast-forward is refused, `main` has commits `development` lacks: fast-forward `development` to `main`
  first and tell the person what was on `main`.
- The cloud session's GitHub proxy may refuse pushes to `main`/`development`; run them from the person's computer
  (Remote Control) instead.

## Tests

`pip install -e ".[dev,web]"` then `pytest`. Edits to red flags must keep `tests/test_red_flags.py` passing, including
the labeled lines in `bench/clef/cases.jsonl`.
