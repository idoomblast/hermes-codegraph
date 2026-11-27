# Contributing

## Setup

```sh
git clone https://github.com/idoomblast/hermes-codegraph.git
cd codegraph
python -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install "pytest>=8,<10" "ruff>=0.6,<1"
```

The test suite fakes the `codegraph` CLI; the real binary is not required for unit tests.

## Checks

```sh
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q
python -m ruff check .
git diff --check
hermes plugins validate .
```

`hermes plugins validate .` must pass `no core override`. The private-core-imports warning is expected because eager registration uses host internals with a documented fail-open fallback.

## Design constraints

- Do not edit the Hermes core tree.
- Do not block, rewrite, or nudge `read_file`.
- Do not add `codegraph` to `hermes-webhook`, `hermes-acp`, `hermes-api-server`, `hermes-gateway`, or unknown bundles.
- Do not add automatic index initialization or automatic synchronization.
- Keep the subprocess wrapper shell-free and resolve `codegraph` from `PATH`.
- Keep host-specific behavior fail-open and test the fallback path.

## Commits

Use focused commits with a clear prefix such as `feat:`, `fix:`, `docs:`, or `test:`. Keep generated files, local indexes, and caches out of the commit.

## Security

Do not commit secrets, tokens, credentials, private paths, session databases, or API responses. Report security issues privately through GitHub Security Advisories rather than a public issue.
