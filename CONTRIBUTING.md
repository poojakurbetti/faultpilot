# Contributing

```bash
pip install -e '.[dev]' boto3 'moto[server]'
pytest
```

Tests that need k6, `aws`, `gcloud` or `az` are skipped when those are missing. No test touches a real account.

To add a fault: list it with its bounds in `config.py` or `clouds.py`, and return its `do` and `undo` steps from the
matching planner function. Read current state first, so that undo restores what was there. Add an inject-and-undo test.

Two rules hold everywhere:

1. The undo is known and saved before anything is changed.
2. AI output is data. It goes through `Config.check_experiment` and never becomes a command, a path or a verdict.

Report security problems privately through GitHub's "Report a vulnerability", not in an issue.
