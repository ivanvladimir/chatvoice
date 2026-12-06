# Development

```bash
uv sync                                             # dependencies, including dev tools
uv run python -m chatvoice.main server --reload     # dev server with auto-reload
```

## Checks

```bash
uv run pytest            # tests use a temporary SQLite database (tests/conftest.py)
uv run ruff check .      # lint (E, F, I rules; line length 88)
uv run ruff format .     # format
uv run mypy chatvoice    # types
```

## Editing the bot-writing docs

The tutorial and reference are markdown in `chatvoice/content/` (`tutorial.md`, `documentation.md`), served at `/page/tutorial` and `/page/documentation`.

- Script examples go in ```` ```chatvoice ```` blocks, YAML in ```` ```yaml ````, and the one-line syntax of a command in ```` ```sintaxis ````.
- Give headings stable anchors with `{ #id }`, e.g. `### say { #say }`. The editor's help links to them.
- Pages with `toc: true` in their front matter get a contents sidebar.

`tests/test_docs.py` parses every `chatvoice` and `yaml` example against the real parser and command list, and checks that in-page links point at existing anchors. If you add a command to `commands.py`, document it in `documentation.md`. The test catches broken examples but not missing commands.

## Adding a command

1. Write `cmd_<name>(args, ctx, evaluator, callback)` in `chatvoice/core/commands.py` as a generator that yields UI messages and returns a status dict.
2. Register it in `COMMANDS`.
3. If it sends something new to the chat, handle it in `chatvoice/api/v1/ws.py`.
4. Document it in `chatvoice/content/documentation.md` (command table plus a section).
