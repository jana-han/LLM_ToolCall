# Contributing

You need [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-extras
uv run ruff check && uv run ruff format --check
uv run mypy
uv run pytest
```

For the TypeScript package you need Node.js 22.18 or later:

```bash
cd typescript
npm ci
npm run check
npm test
```

Set `TEST_POSTGRES_URL` to an empty test database to include the PostgreSQL tests in both.

- Make a change to a control in both languages, or say in the pull request why it applies to one.
- The two `SCHEMA` definitions must stay the same. `tests/test_interop.py` checks that they work
  together.
- Controls must fail closed. Add a test that shows the call did **not** run.
- Keep the core free of dependencies other than `pydantic`, and adapters free of provider SDKs.
- A change to a default control is a breaking change. Say so in the changelog.
