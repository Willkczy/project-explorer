# Contributing

## Set up

You need Python 3.11 or later, [uv](https://docs.astral.sh/uv/), Git and ripgrep. Docker is needed only for the container checks.

```sh
uv sync
uv run python -m unittest discover -s tests
uv run ruff check
uv run ruff format --check
```

To run one test file:

```sh
uv run python -m unittest discover -s tests -p 'test_refs.py'
```

To check the image:

```sh
uv run project-explorer build
uv run project-explorer demo check --docker
uv run project-explorer demo http
```

The state directory is shared by every checkout. When you try commands from a development checkout, set `PROJECT_EXPLORER_HOME` to a scratch directory so they cannot change the projects you really serve, and set `PROJECT_EXPLORER_IMAGE` to build under another name.

## Where things go

[docs/architecture.md](docs/architecture.md) describes the layout. Three rules keep it intact:

- **`core` imports nothing from `bridge`, `launcher` or `demo`.** Only `core` is copied into the image.
- **A tool is defined once, in `core/tools.py`.** Its signature is the input schema and its docstring is the description a model reads. Add it to `TOOLS`; the stdio server and the bridge pick it up from there.
- **Nothing in `core` reads the environment at import.** Use `core/settings.py`.

## Changes that models read

Tool descriptions, parameter names, error reasons, result notes and the bridge's instructions are read by models, and small wording changes alter how they behave. When you change any of them:

- say so in the pull request, with the reason,
- say how you checked the effect, and with which client,
- add a line to the changelog, since users must refresh their client's connection to see the change.

## Changes to access rules

A change to `core/access.py`, `core/policy.py`, `core/paths.py`, `core/read.py` or the preflight needs a test that fails without it. Prefer a test that shows the closed case staying closed.

## Tests

Tests build temporary Git repositories and point the server's settings at them with the helpers in `tests/helpers.py`. They must not need Docker, a network connection or a fixed path, and must pass on macOS and Linux.

## Commits

Use a short prefix that says what kind of change it is (`feat`, `fix`, `refactor`, `docs`, `test`, `chore`), then what changed. Explain why in the body when the reason is not obvious from the change.
