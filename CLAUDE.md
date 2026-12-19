# Working rules for this repo

## Documentation follows every change

Any change, and above all a significant one, updates the documentation to match in the same commit or PR:

- `README.md`: overview, layout, settings, behaviour sections, privacy, and the "What has been tested" list (test count included).
- `docs/*.md`, including the vet-facing `docs/call-flow-for-review.md` whenever caller-facing behaviour, triage, red flags or wording change.
- Comments in `config/script.yaml` and `config/settings.example.yaml` for any new or changed setting.
- Shared copies outside the repo (for example the vet review guide published as a Claude Doc) are updated once the change merges.

A PR description says which docs it updated. If a change truly needs no doc update, say so there.

## Tests

`pip install -e ".[dev,web]"` then `pytest`. Edits to red flags must keep `tests/test_red_flags.py` passing, including
the labeled lines in `bench/clef/cases.jsonl`.
