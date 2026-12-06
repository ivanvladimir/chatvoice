# Configuration

Chatvoice has two configuration systems. They don't share values.

| | `config.toml` + `CHATVOICE_*` | `.env` |
|---|---|---|
| Read by | the CLI (`chatvoice/main.py`, cyclopts) | the app settings (`chatvoice/core/config.py`, pydantic-settings) |
| Holds | how a command runs: host, port, paths, logging | secrets and app behaviour: keys, LLM, database, environment |

## `config.toml`

Keys cascade from the most specific section to `[chatvoice]`. For `server`, values come from `[chatvoice.server]`, then `[chatvoice]`.

```toml
[chatvoice]
logging_level = "info"            # debug, info, warning, error, critical
logging_file = "logs/chatvoice.log"
logging_json = "False"

[chatvoice.console]
logging_file = "logs/chatvoice.console.log"

[chatvoice.server]
host = "0.0.0.0"
port = 9000
```

`server` options (also flags, e.g. `--port 9001`):

| Key | Default | |
|---|---|---|
| `host` | `0.0.0.0` | |
| `port` | `9000` | |
| `reload` | `false` | auto-reload on code changes; use `--reload` when developing |
| `workers` | `1` | keep at 1: sessions live in the server process |
| `logging_level`, `logging_file`, `logging_json` | | |

Use another file with `--config path/to/config.toml`.

### Environment overrides

`CHATVOICE_<COMMAND>_<OPTION>` overrides `config.toml`:

```bash
CHATVOICE_SERVER_PORT=9001 uv run python -m chatvoice.main server
```

### Per-project settings

Each bot can have its own `config.toml` in its folder to point at its own content, templates and static files, and to set up its chat page (`[chat]`). See [Writing bots](writing-bots.md#project-configtoml).

## `.env`

Start from [`.env.example`](../.env.example).

| Variable | Default | |
|---|---|---|
| `ENVIRONMENT` | `local` | `local`, `staging` or `production`. Outside `local`, `SECRET_KEY` is required and `/docs` needs an admin login; in `production`, `/docs` is off |
| `SECRET_KEY` | insecure placeholder | JWT signing key |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `60` | |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `7` | |
| `WS_SESSION_EXPIRE_MINUTES` | `120` | lifetime of a chat session token |
| `LLM_PROVIDER` | `none` | `google` or `none` |
| `GOOGLE_API_KEY` | | required when `LLM_PROVIDER=google` |
| `SQLITE_URI` | `./sql_app.db` | database file |
| `CONVERSATIONS_DIR_PATH` | `conversations` | where bot projects live |
| `ADMIN_ENABLED` | `true` | mount the admin panel |
| `ADMIN_MOUNT_PATH` | `/admin` | |
| `ADMIN_SESSION_TIMEOUT` | `1440` | minutes |
| `SESSION_SECURE_COOKIES` | `true` | set `false` only for plain-HTTP local testing of the admin panel |
| `FORCE_HTTPS` | `false` | |
| `CORS_ORIGINS` | `["*"]` | restrict in production |
| `CLIENT_CACHE_MAX_AGE` | `60` | seconds |
