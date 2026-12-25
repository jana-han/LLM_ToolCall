# Contributing

You need [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-extras
uv run ruff check && uv run ruff format --check
uv run mypy
uv run pytest
```

- Controls must fail closed. Add a test that shows the call did **not** run.
- Keep the core free of dependencies other than `pydantic`, and adapters free of provider SDKs.
- A change to a default control is a breaking change. Say so in the changelog.
