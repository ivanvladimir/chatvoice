<div align="center">

```
  ____ _           _              _
 / ___| |__   __ _| |___   _____ (_) ___ ___
| |   | '_ \ / _` | __\ \ / / _ \| |/ __/ _ \
| |___| | | | (_| | |_ \ V / (_) | | (__  __/
 \____|_| |_|\__,_|\__| \_/ \___/|_|\___\___|

     scripted + LLM dialogue agents for research
```

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![uv](https://img.shields.io/badge/deps-uv-DE5FE9?logo=uv&logoColor=white)](https://docs.astral.sh/uv/)
[![Ruff](https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black)](https://docs.astral.sh/ruff/)
[![SQLite](https://img.shields.io/badge/db-SQLite-003B57?logo=sqlite&logoColor=white)](https://sqlite.org/)
[![License: GPL v3](https://img.shields.io/badge/license-GPLv3-blue.svg)](LICENSE)

</div>

Chatvoice lets researchers build and run conversational bots without writing an app. A bot is a folder with a YAML script written in a small dialogue language (`say`, `listen`, `solve`, `llm`, `remember`…). The platform serves it on the web, remembers each participant across sessions, and logs every turn for analysis.

## Features

- **A small, readable script language.** Scripted turns and LLM calls mix in one flow, with conditions, loops, strategies and sub-conversations.
- **Many bots, one server.** Each project lives in `conversations/` and can override its own templates, content pages and static files.
- **Per-participant memory.** `remember` keeps values across sessions for each user and project.
- **Built-in logging and analysis.** Every turn is stored. Authors browse transcripts, tags, documents and stats in the web UI, and a `cleanup` script can summarise or tag each conversation when it ends.
- **Web editor.** Edit project files in the browser; scripts are checked on save.
- **Git import.** Pull a bot from a repository; Python plugins wait for an admin's review before they run.
- **Admin panel.** Manage users and records at `/admin`.

## Quick start

```bash
git clone git@github.com:ivanvladimir/chatvoice.git
cd chatvoice
uv sync
cp .env.example .env          # set LLM_PROVIDER / GOOGLE_API_KEY if you want LLM calls

uv run python -m chatvoice.main create-admin
uv run python -m chatvoice.main server
```

Open <http://localhost:9000>, log in, and try the demo bot at <http://localhost:9000/chat/hello_world>.

To chat in the terminal instead:

```bash
uv run python -m chatvoice.main console conversations/hello_world
```

With Docker: `docker compose up --build` (see [installation](docs/installation.md#docker)).

## A bot in ten lines

`conversations/my_bot/main.yaml`:

```yaml
settings:
  _name_system: "Ana"

strategies:
  ask_name:
    - say "¿Cómo te llamas?"
    - listen nombre | remember

script:
  - if not nombre then solve ask_name
  - say "¡Hola, {nombre}! ¿Cómo estás hoy?"
  - listen estado
  - llm "Responde con empatía, en una frase, a alguien que está {estado}" | say
```

The full language guide is served by the app: **Tu primer bot** at `/page/tutorial` and the **Referencia** at `/page/documentation`. See [Writing bots](docs/writing-bots.md).

## Documentation

| Guide | What's in it |
|---|---|
| [Installation](docs/installation.md) | Local setup with uv, Docker, first admin user |
| [Configuration](docs/configuration.md) | `config.toml`, `CHATVOICE_*` variables, `.env` secrets |
| [Writing bots](docs/writing-bots.md) | Project layout and where the language docs live |
| [Administration](docs/administration.md) | CLI commands, users, plugin review, backups, migrations |
| [Architecture](docs/architecture.md) | How the interpreter, sessions and web app fit together |
| [Development](docs/development.md) | Tests, lint, type checks, editing the docs |

## Project layout

```
chatvoice/
├── core/          # parser, interpreter, commands, config, DB
├── api/           # JSON + HTMX endpoints, WebSocket chat
├── front/         # page routes and Jinja templates
├── sessions/      # one thread per running conversation
├── transport/     # console and WebSocket drivers
├── admin/         # starlette-admin panel
├── content/       # markdown pages, including the bot-writing docs
└── main.py        # CLI entry point
conversations/     # bot projects (hello_world is the example)
alembic/           # database migrations
tests/
```

## License

[GNU GPL v3](LICENSE).
