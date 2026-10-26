# Contributing

## Before opening a change

Open an issue for architecture, data model, API contract, directory, permission, or cross-module changes. Describe the goal, alternatives, migration impact, rollback, and completion criteria before implementation.

Avoid unrelated refactors in the same pull request.

## Development

```bash
uv sync --all-extras --frozen
uv run pytest
uv run ruff check .
```

When dependencies change, update both reproducibility files:

```bash
uv lock
uv export --extra all --no-dev --no-emit-project --format requirements-txt \
  --locked --no-header --no-annotate --output-file requirements.lock
```

`uv.lock` drives development; `requirements.lock` is the hash-checked all-features Docker install. Do not add the `dev` extra to the Docker export.

## Requirements

- Add tests for behavior changes and every new permission boundary.
- Keep secrets and real account/group/server identifiers out of fixtures.
- Keep costly, externally transmitting, and state-changing features disabled by default.
- Add concise comments for data sources, non-obvious mappings, and important side effects.
- Update README/configuration/privacy documentation when adding environment variables or data flows.
- Do not vendor NapCat state, QQ binaries, cookies, generated databases, or unlicensed datasets.


## Pull requests

Target `main` and include the relevant tests. Use synthetic IDs and redact logs before sharing.
