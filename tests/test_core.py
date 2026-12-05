import pytest

from chatvoice.core.commands import _resolve_prompt_text
from chatvoice.core.conversation import Conversation
from chatvoice.core.expresion_evaluator import ExpressionEvaluator


def test_prompt_fills_slots_with_quotes_and_never_evaluates_them():
    ev = ExpressionEvaluator(
        {"secret_fn": lambda: "LEAK"}, {"answer": 'I said "hi" {secret_fn()}'}
    )
    out = _resolve_prompt_text("p", {"p": "User wrote: {answer}"}, ev)
    assert out == 'User wrote: I said "hi" {secret_fn()}'


def test_bad_yaml_raises_instead_of_exiting(tmp_path):
    (tmp_path / "main.yaml").write_text("script: [unclosed\n")
    with pytest.raises(ValueError, match="Invalid YAML"):
        Conversation(str(tmp_path), user_id=1)


def test_plugin_path_cannot_leave_plugins_dir(tmp_path):
    (tmp_path / "main.yaml").write_text("plugins: ['../../other/plugins/x.py']\n")
    with pytest.raises(ValueError, match="Plugin outside"):
        Conversation(str(tmp_path), user_id=1)


def test_python_files_finds_code_but_skips_git(tmp_path):
    from chatvoice.utils.project import python_files

    for rel in ("plugins/a.py", "lib/b.py", ".git/hooks/c.py", "main.yaml"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    assert [p.relative_to(tmp_path).as_posix() for p in python_files(tmp_path)] == [
        "lib/b.py",
        "plugins/a.py",
    ]


def test_parse_line_guard_and_pipe():
    from chatvoice.core.parser import Clause, parse_line

    say, set_ = parse_line('if x == 1 or not b then say "hi there" | set y').commands
    assert (say.name, say.args, say.condition_type) == ("say", ("hi there",), "if")
    assert say.condition.clauses == (
        Clause(left="x", op="==", right="1"),
        Clause(left="b", negate=True),
    )
    assert (set_.name, set_.args, set_.condition) == ("set", ("y",), None)


def _run(tmp_path, main_yaml, answers=()):
    from chatvoice.core.interpreter import Interpreter

    (tmp_path / "main.yaml").write_text(main_yaml)
    answers = iter(answers)
    interp = Interpreter(tmp_path, user_id=1)
    said = [m["args"] for m in interp.run(lambda: next(answers)) if m["cmd"] == "say"]
    return said, interp


def test_strategy_ending_in_solve_resumes_main_script(tmp_path):
    said, _ = _run(
        tmp_path,
        """
script:
  - solve a
  - say "end {n}{m}"
strategies:
  a:
    - set n 1
    - solve b
  b:
    - set m 2
""",
    )
    assert said == [["end 12"]]


def test_while_repeats_until_condition_false(tmp_path):
    said, _ = _run(
        tmp_path,
        """
script:
  - while not done then listen done
  - say "got {done}"
""",
        answers=["", "", "yes"],
    )
    assert said == [["got yes"]]


def test_sub_conversation_returns_slot_to_parent(tmp_path):
    (tmp_path / "ask.yaml").write_text("script:\n  - listen name\n  - return name\n")
    said, _ = _run(
        tmp_path,
        """
conversations:
  - ask.yaml
script:
  - solve ask
  - say "hola {name}"
""",
        answers=["Ana"],
    )
    assert said == [["hola Ana"]]


def test_say_with_unset_slot_shows_raw_text(tmp_path):
    said, _ = _run(tmp_path, 'script:\n  - say "hola {nadie}"\n')
    assert said == [["hola {nadie}"]]


def test_debug_data_only_for_owner_and_staff():
    from chatvoice.api.v1.ws import can_see_debug

    assert can_see_debug({"username": "ana", "role": "user"}, "ana")
    assert can_see_debug({"username": "bob", "role": "editor"}, "ana")
    assert can_see_debug({"username": "bob", "role": "admin"}, None)
    assert not can_see_debug({"username": "bob", "role": "user"}, "ana")
    assert not can_see_debug({"username": "bob", "role": "user"}, None)


def test_project_templates_fall_back_to_core():
    from chatvoice.core.dependencies.paths import get_project_context

    ctx = get_project_context(None, "hello_world")
    # hello_world has no chat templates of its own: core fills in...
    assert ctx.templates_api.env.get_template("user/chatbot_interface.html")
    # ...while its own base.html still wins over core's.
    base = ctx.templates_front.env.loader.get_source(
        ctx.templates_front.env, "base.html"
    )
    assert "conversations/hello_world" in base[1]


def test_bot_html_is_sanitized():
    from chatvoice.utils.markdown import render_markdown

    html = render_markdown(
        "hola <img src=x onerror=alert(1)><script>x()</script> **ok**"
    )[1]
    assert "onerror" not in html and "<script" not in html
    assert "<strong>ok</strong>" in html


def test_project_chat_settings_come_from_config(tmp_path, monkeypatch):
    from chatvoice.core.dependencies import paths

    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "config.toml").write_text(
        '[chat]\ntyping_animation = false\nnotice = "Aviso del estudio"\n'
    )
    import types

    real = paths.settings
    fake = types.SimpleNamespace(
        resolved_conversation_dir=lambda: tmp_path,
        CONTENT_DIR_PATH=real.CONTENT_DIR_PATH,
        TEMPLATES_FRONT_PATH=real.TEMPLATES_FRONT_PATH,
        TEMPLATES_API_PATH=real.TEMPLATES_API_PATH,
    )
    monkeypatch.setattr(paths, "settings", fake)
    assert paths.get_project_context(None, "demo").chat == {
        "typing_animation": False,
        "notice": "Aviso del estudio",
    }
    assert paths.default_runtime_context.chat == {}


def test_condition_compares_bare_word_as_text_and_unset_slot_is_false():
    from chatvoice.core.parser import parse_line

    ev = ExpressionEvaluator({}, {"color": "red"})

    def holds(line):
        return ev.evaluate_condition(parse_line(line).commands[0].condition)

    assert holds("if color == red then say ok")
    assert not holds("if color == blue then say ok")
    assert holds('if color == "red" then say ok')
    assert not holds("if unset_flag then say ok")


def test_template_with_quotes_and_newlines_renders():
    from chatvoice.core.commands import resolve_template

    text = 'Dime "hola", {name}\ny luego """adiós"""'
    ctx = {"templates": {"t": [{"MSG": [{"TEXT": text}]}]}}
    ev = ExpressionEvaluator({}, {"name": "Ana"})
    assert resolve_template("t", ctx, ev) == ['Dime "hola", Ana\ny luego """adiós"""']


def test_llm_provider_none_needs_no_key(monkeypatch):
    from chatvoice.core.config import LLMProvider, Settings

    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert Settings().LLM_PROVIDER == LLMProvider.NONE


def test_file_path_cannot_escape_project(tmp_path):
    from fastapi import HTTPException

    from chatvoice.api.v1.project import _validate_file_path

    base = tmp_path.resolve()
    assert _validate_file_path(base, "resources/a.yaml") == base / "resources/a.yaml"
    for bad in ("../other/main.yaml", "/etc/passwd", "a/../../x.md"):
        with pytest.raises(HTTPException) as e:
            _validate_file_path(base, bad)
        assert e.value.status_code == 403


def test_stranger_cannot_open_someone_elses_conversation():
    import asyncio

    from fastapi import HTTPException

    from chatvoice.api.v1.conversations import _check_conversation_access

    conversation = {"user_id": 1, "project_id": 7}
    stranger = {"id": 2, "role": "user"}
    with pytest.raises(HTTPException) as e:
        asyncio.run(_check_conversation_access(None, conversation, stranger))
    assert e.value.status_code == 403
    # The participant themself is let through without a DB lookup.
    asyncio.run(
        _check_conversation_access(None, conversation, {"id": 1, "role": "user"})
    )


def test_logout_revokes_refresh_token():
    import asyncio

    from chatvoice.core.db.database import local_session
    from chatvoice.core.security import (
        TokenType,
        blacklist_token,
        create_refresh_token,
        verify_token,
    )

    async def run():
        token = await create_refresh_token({"sub": "ana"})
        async with local_session() as db:
            assert await verify_token(token, TokenType.REFRESH, db)
            await blacklist_token(token, db)
            await blacklist_token(token, db)  # second logout is harmless
            assert await verify_token(token, TokenType.REFRESH, db) is None

    asyncio.run(run())


def test_memory_key_is_relative_and_one_row_per_user_project():
    from sqlalchemy import select

    from chatvoice.core.config import settings
    from chatvoice.core.conversation import kb_key
    from chatvoice.core.db.database_sync import get_db_ctx
    from chatvoice.models import KB, User
    from chatvoice.store.sql_store import SqlAlchemyMemoryStore

    key = kb_key(settings.resolved_conversation_dir() / "ana" / "bot")
    assert key == "ana/bot"

    with get_db_ctx() as db:
        user = User(
            name="Ana",
            username="ana_kb",
            email="ana_kb@x.org",
            hashed_password="x",
            profile_image_url=None,
            institution=None,
            description=None,
        )
        db.add(user)
        db.flush()
        user_id = user.id

    store = SqlAlchemyMemoryStore()
    store.remember(user_id, key, "a", 1)
    store.remember(user_id, key, "b", 2)
    with get_db_ctx() as db:
        rows = db.execute(select(KB).filter_by(user_id=user_id)).scalars().all()
        assert [r.payload for r in rows] == [{"a": 1, "b": 2}]


def test_idle_chat_stops_waiting(monkeypatch):
    from chatvoice.core.interpreter import InterpreterStop
    from chatvoice.sessions import session as session_mod

    monkeypatch.setattr(session_mod, "IDLE_TIMEOUT_SECONDS", 0)
    s = session_mod.ChatSession.__new__(session_mod.ChatSession)
    s._stop_event = session_mod.threading.Event()
    s._inbox = session_mod.queue.Queue()
    with pytest.raises(InterpreterStop):
        s._recv_from_user()


def test_file_list_shows_config_toml(tmp_path):
    from chatvoice.api.v1.project import ALLOWED_EXTENSIONS
    from chatvoice.utils.project import list_project_files

    (tmp_path / "u" / "p").mkdir(parents=True)
    for name in ("config.toml", "main.yaml", "plugins.py"):
        (tmp_path / "u" / "p" / name).write_text("")
    files = list_project_files(
        "u", "p", tmp_path, allowed_extensions=ALLOWED_EXTENSIONS
    )
    assert sorted(f["name"] for f in files) == ["config.toml", "main.yaml"]
