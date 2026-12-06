# Writing bots

The script language is documented inside the app, in Spanish, for the researchers who write bots:

| Page | URL | Source |
|---|---|---|
| Tu primer bot (tutorial) | `/page/tutorial` | [`chatvoice/content/tutorial.md`](../chatvoice/content/tutorial.md) |
| Referencia (every command, templates, `cleanup`, common errors) | `/page/documentation` | [`chatvoice/content/documentation.md`](../chatvoice/content/documentation.md) |

Those two files are the source of truth for the language. This page covers how a project is laid out on the server.

## Where projects live

Bots live under `conversations/` (`CONVERSATIONS_DIR_PATH`):

- `conversations/<project>/`, chatted at `/chat/<project>`
- `conversations/<username>/<project>/`, chatted at `/chat/<username>/<project>`

Authors usually create projects from **Mis proyectos** in the web UI (an empty project from a template, or **Importar desde git**). You can also put a folder there by hand.

## Project layout

```
my_bot/
├── main.yaml          # the script (required)
├── resources/         # templates (say) and prompts (llm)
│   ├── messages.yaml
│   └── prompts.yaml
├── plugins/           # Python functions for exec / .name
│   └── utils.py
├── other_flow.yaml    # sub-conversation, run with `solve other_flow`
├── content/           # markdown pages: /page/<project>/<page>
├── templates/         # Jinja overrides
│   ├── front/
│   └── api/
└── config.toml        # see below
```

`conversations/hello_world/` uses most of these and is a good starting point.

## Project `config.toml`

Optional. Without it, the project uses the app's default content and templates.

```toml
content_dir = "content"          # markdown pages for /page/<project>/<page>
templates_front = "templates/front"
templates_api = "templates/api"

[chat]
room_name = "Estudio de bienestar"
notice = "Esta conversación se guarda para fines de investigación."
typing_animation = true
typing_speed = 30
emoji_picker = true
presence = true
export = false
```

Project templates are looked up first, then the app's, so a project overrides only the files it changes. Project Jinja runs sandboxed. HTML in project templates and pages is still trusted: it runs in the visitor's browser, so give edit access only to people you trust.

## Plugins

Plugins are ordinary Python files that run inside the server. They are trusted code, not a sandbox. When a project is imported from git, its `.py` files wait for an admin's review before they can run (`review-plugins`, see [Administration](administration.md#reviewing-plugins)).

## Checking a script

- The web editor checks YAML and command names when you save.
- To run a bot in the terminal: `uv run python -m chatvoice.main console conversations/<project>`.
- `info slots` and `tag` show debugging output in the web chat for the project team and staff only.
