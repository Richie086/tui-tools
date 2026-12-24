# Contributing

- Open an issue first for anything bigger than a typo, then a pull request that says `Closes #N`.
- Standard library only. A new dependency needs a reason in the issue: public source, compatible licence, maintained, no telemetry.
- `uv run pytest -q` and `uv run ruff check` must pass. A feature needs tests that cover bad input and failure, not only the happy path.
- No real hostnames, domains, addresses, names or credentials anywhere, including tests and docs. Use `192.168.1.0/24`, `example.com` and placeholders.
- Add a line to `CHANGELOG.md` under `## [Unreleased]`. Security fixes are marked **Security**.
- A step that differs by operating system is written down in `docs/platforms.md`.
