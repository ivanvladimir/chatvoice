# Installation

## Requirements

- Python 3.12 or newer
- [uv](https://docs.astral.sh/uv/)
- git (for importing bots from repositories)

## Local setup

```bash
git clone git@github.com:ivanvladimir/chatvoice.git
cd chatvoice
uv sync
cp .env.example .env
```

Edit `.env`:

- To enable LLM calls, set `LLM_PROVIDER=google` and `GOOGLE_API_KEY`. With `LLM_PROVIDER=none`, `llm` and `llm_extract` return nothing and the script moves on to the next line.
- Outside local development, set `ENVIRONMENT=production` and a real `SECRET_KEY`; the server refuses to start with the default key.

Create an admin account and start the server:

```bash
uv run python -m chatvoice.main create-admin
uv run python -m chatvoice.main server
```

The server listens on `0.0.0.0:9000` (see `config.toml`). On startup it creates the database if it doesn't exist and compiles the Tailwind stylesheet.

> Always start the app with `python -m chatvoice.main <command>`. The `chatvoice` console script in the installed metadata points at a module that no longer exists.

## Docker

```bash
cp .env.example .env
docker compose up --build
```

`docker-compose.yml`:

- publishes port 9000;
- bind-mounts `conversations/` (edit bots without rebuilding) and `config.toml` (read-only);
- keeps the database on the `chatvoice-data` volume (`SQLITE_URI=/app/data/sql_app.db`) and logs in `./logs`.

Create the first admin inside the container:

```bash
docker compose exec chatvoice python -m chatvoice.main create-admin
```

For production, uncomment `ENVIRONMENT: production` in `docker-compose.yml` and set `SECRET_KEY` in `.env`.

## Next steps

- [Configuration](configuration.md)
- [Administration](administration.md): more users, roles, backups
- [Writing bots](writing-bots.md)
