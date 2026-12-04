# Contributing

## Setup

```sh
git clone https://github.com/idoomblast/hermes-codegraph.git
cd codegraph
python -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install "pytest>=8,<10" "ruff>=0.6,<1" "markdown-it-py>=3,<5"
```

The test suite fakes the `codegraph` CLI; the real binary is not required for unit tests. `markdown-it-py` is a test-only dependency: the release checks read the docs as a CommonMark renderer does. The plugin itself has no runtime dependencies.

## Checks

Writable worker checks (cache-free, isolated basetemp):

```sh
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q -p no:cacheprovider --basetemp=/tmp/pytest-codegraph
PYTHONDONTWRITEBYTECODE=1 python -m ruff check --no-cache .
git diff --check
PYTHONDONTWRITEBYTECODE=1 hermes plugins validate .
```

Sealed read-only reviewer checks (no workspace writes, `__pycache__`, or pytest/ruff caches):

```sh
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q -p no:cacheprovider -o cache_dir=/tmp/pytest-cache --basetemp=/tmp/pytest-ro
PYTHONDONTWRITEBYTECODE=1 python -m ruff check --no-cache .
git diff --check
PYTHONDONTWRITEBYTECODE=1 hermes plugins validate .
```

`hermes plugins validate .` must pass `no core override`. The private-core-imports warning is expected because eager registration uses host internals with a documented fail-open fallback.

## Design constraints

- Do not edit the Hermes core tree.
- CodeGraph never blocks `read_file`, changes its content, or spends a symbol tier on it; it may insert one additive passive `_codegraph_hint` JSON member per session and canonical indexed repo on an eligible first touch from outside the repo's root, excluding config/docs; all other results are byte-identical, including relative paths without a verified effective native base.
- Do not add `codegraph` to `hermes-webhook`, `hermes-acp`, `hermes-api-server`, `hermes-gateway`, or unknown bundles.
- Do not add automatic index initialization or automatic synchronization: `init` and `sync` run only when an agent calls them.
- Keep the subprocess wrapper shell-free and resolve `codegraph` from `PATH`.
- Keep host-specific behavior fail-open and test the fallback path.

## Commits

Use focused commits with a clear prefix such as `feat:`, `fix:`, `docs:`, or `test:`. Keep generated files, local indexes, and caches out of the commit.

## Security

Do not commit secrets, tokens, credentials, private paths, session databases, or API responses. Report security issues privately through GitHub Security Advisories rather than a public issue.
