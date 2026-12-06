# Administration

All commands run from the repository root: `uv run python -m chatvoice.main <command>`. Add `--help` to any of them for its options.

## Roles

| Role | Can |
|---|---|
| `user` | chat with published bots, see their own chats |
| `observer` | also see projects and conversations shared with them, and debug output in chats |
| `editor` | also create, import and edit projects, and share them with members |
| `admin` | everything, plus the admin panel |

Per project, owners add members with **Puede ver** or **Puede editar**. Members can open a project's bot even while it's a draft.

## Users

| Command | What it does |
|---|---|
| `create-user` | Asks for name, username, email, institution, password and role |
| `create-admin` | Promotes an existing user to `admin`, or creates a new admin |
| `audit-admin-users` | Lists every user who can log in to the admin panel |
| `create-batch-users PREFIX COUNT [--output FILE]` | Creates anonymous `user` accounts `PREFIX1`…`PREFIXN` with random passwords and writes the username/password pairs to a CSV (default `batch_users.csv`). Handy for handing out study logins |
| `create-tier` | Asks for a tier name (default `free`) and creates it, unless a tier with that name already exists |

The CSV holds plain-text passwords: hand it out and delete it.

## Admin panel

`/admin` (`ADMIN_MOUNT_PATH`). Only verified, non-deleted users with role `admin` can log in. Use it to edit users, projects, tiers and records directly.

## Reviewing plugins

Projects imported from git may contain Python files. They don't run until an admin reviews them:

```bash
uv run python -m chatvoice.main review-plugins
```

For each pending `.py` file you can accept or delete it. Read the code first: accepted plugins run inside the server with its full permissions.

## Database

SQLite, at `SQLITE_URI` (default `./sql_app.db`), in WAL mode.

**Backups.** While the server runs, copy with SQLite's backup command, not `cp`:

```bash
sqlite3 sql_app.db ".backup sql_app-$(date +%F).db"
```

**Migrations** (Alembic; models are the source of truth):

```bash
uv run alembic upgrade head                              # apply
uv run alembic revision --autogenerate -m "message"      # after changing a model
```

A new, empty database is created from the models and stamped at the latest revision on first start, so `upgrade head` is only needed for existing databases.

## Logs

Log files are set in `config.toml` (`logs/chatvoice.server.log` by default). Set `logging_json = "True"` for structured logs.
