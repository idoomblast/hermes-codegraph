# Security

## Reporting a vulnerability

Report security issues privately through GitHub Security Advisories for this repository. Do not open a public issue for a vulnerability report.

Include:

- affected version or commit;
- a minimal reproduction;
- the impact and any required configuration;
- whether the issue requires a local repository, a malicious search argument, or a compromised `codegraph` binary.

## Scope

The plugin runs a local `codegraph` executable, reads local index files, and returns their output. It does not make network calls. Security-sensitive areas include:

- subprocess argument construction and shell avoidance;
- path and cwd resolution;
- the search classifier and JSON result injection;
- eager registration of private Hermes host surfaces;
- keeping the tool out of restricted toolsets such as `hermes-webhook`.

Do not include secrets, tokens, private repository contents, or personal paths in a report.
