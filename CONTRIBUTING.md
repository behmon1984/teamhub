# Contributing

TeamHub is source-available under the [Elastic License 2.0](LICENSE).

## Contributor licence agreement

Read [CLA.md](CLA.md). By opening a pull request you must add this line to its description:

> I have read and agree to the CLA in CLA.md

Pull requests without it are not merged.

## Tests and lint

You need [uv](https://docs.astral.sh/uv/) and Python 3.12. CI runs the commands below
(`.github/workflows/ci.yml`).

The backend needs a PostgreSQL 16 database used only for testing. Point both variables at it:

```sh
export TEAMHUB_DATABASE_URL=postgresql+asyncpg://<user>:<password>@localhost:5432/<database>
export TEAMHUB_TEST_DATABASE_URL="$TEAMHUB_DATABASE_URL"
```

Backend:

```sh
cd backend
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run mypy app
uv run pytest -q
uv run alembic upgrade head
```

Speech-to-text worker:

```sh
cd stt-worker
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run mypy teamhub_stt
uv run pytest -q
```

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/), for example
`fix(auth): reject expired codes`.

## Pull requests

1. For a larger change, or any change to the API contract (`docs/openapi.yaml`), open an issue
   first.
2. Fork the repository and create a branch from `main`.
3. Keep the pull request to one topic and add or update tests for it.
4. Open the pull request against `main`, with the CLA line in the description.
5. CI must pass and a maintainer must approve before it is merged.

Do not report security problems in issues or pull requests; see [SECURITY.md](SECURITY.md).
