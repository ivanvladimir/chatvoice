# Architecture

```
 browser ──HTTP──▶ FastAPI app ──▶ front/ (pages)   api/ (JSON + HTMX)
    │                                     │
    └──WebSocket /ws/{user}/{script}──▶ SessionManager ──▶ ChatSession (thread)
                                                              │
                                                         Interpreter
                                                    parser · commands · evaluator
                                                              │
                                             Conversation (main.yaml, resources, plugins)
                                                              │
                                                SQLite: KB · conversation logs · documents
```

## Script engine (`chatvoice/core/`)

| Module | Role |
|---|---|
| `parser.py` | Turns one script line into a `Chain` of `Command`s: `[if\|while <cond> then] name args…`, with `\|` pipes and `or`-joined conditions. YAML mapping entries become structured commands |
| `commands.py` | One generator per command (`cmd_say`, `cmd_listen`, `cmd_llm`, …), registered in `COMMANDS` |
| `expresion_evaluator.py` | Evaluates conditions and `exec` arguments with `simpleeval` over the conversation's slots plus plugin functions |
| `conversation.py` | Loads a project: `main.yaml`, templates, prompts, plugins, strategies, sub-conversations. Seeds slots from the `KB` table for this user and project |
| `interpreter.py` | Runs lines one by one and keeps a stack for `solve`/`return`. `while` loops stop after 1000 iterations. Runs `cleanup` when the session ends |

The interpreter doesn't know about the UI: it yields dicts such as `{"cmd": "say", "args": [...]}` and calls a `callback()` for `listen`.

## Transports

- **Console** (`transport/console.py`): runs a conversation in the terminal.
- **WebSocket** (`transport/ws.py`, `sessions/`): each conversation runs in its own thread with inbox/outbox queues.
  1. `POST /api/v1/ws-session/{username}/{script}` creates the interpreter and session, ends any earlier session for that user and bot, and returns a short-lived JWT in the `ws_session` cookie.
  2. The client opens `/ws/{username}/{script}`. The endpoint checks the cookie and relays messages, rendering `say` output from Markdown to sanitized HTML.

Sessions live in the server process, so run a single worker.

## Multi-project resolution

`core/dependencies/paths.py` resolves a request's `username`/`script` to a `RuntimeContext`: the project's content directory and Jinja loaders (project templates first, the app's as fallback, sandboxed). A project with no `config.toml` uses the app defaults.

## Web app

`chatvoice.asgi:create_app` builds the FastAPI app (`core/setup.py`) and mounts the starlette-admin panel. Startup (`lifespan_factory`) sets up the LLM client, the WebSocket transport and the database tables, and compiles Tailwind CSS.

## Persistence

- **`KB`**: one JSON payload of remembered slots per user and project. Written by `remember`, read when a conversation loads.
- **Conversation logs**: turns, tags and documents (`store/`), written from the interpreter thread.
- `User`, `Project`, `ProjectMember`, `Tier`: accounts and permissions.

SQLite only, through SQLAlchemy (async for the web app, sync for the interpreter thread).

## Auth

JWT (`python-jose`) with distinct token types: access, refresh, and the short-lived WebSocket session token. Admin login uses the same `User` table, restricted to role `admin`.
