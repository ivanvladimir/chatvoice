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
    with pytest.raises(ValueError, match="outside"):
        Conversation(str(tmp_path), user_id=1)


def test_plugin_must_be_py(tmp_path):
    # Editors can write plugins/x.txt; only .py waits for admin review.
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / "x.txt").write_text("raise SystemExit")
    (tmp_path / "main.yaml").write_text("plugins: ['x.txt']\n")
    with pytest.raises(ValueError, match=r"\.py"):
        Conversation(str(tmp_path), user_id=1)


def test_resources_cannot_leave_project(tmp_path):
    (tmp_path / "main.yaml").write_text("prompts: ['../../other/prompts.yaml']\n")
    with pytest.raises(ValueError, match="outside"):
        Conversation(str(tmp_path), user_id=1)


def _drain(gen):
    try:
        while True:
            next(gen)
    except StopIteration as stop:
        return stop.value


def test_exec_sees_value_from_listen():
    from chatvoice.core.commands import cmd_exec, cmd_listen

    ev = ExpressionEvaluator({"up": str.upper}, {})
    _drain(cmd_listen(["x"], {}, ev, lambda: "hola"))
    assert _drain(cmd_exec(["up", "x"], {}, ev, None))["value"] == "HOLA"


def test_llm_extract_with_nothing_extracted(monkeypatch):
    from chatvoice.core import commands

    monkeypatch.setattr(commands, "llm_client_response", lambda *a, **k: {"status": {}})
    ev = ExpressionEvaluator({}, {})
    ctx = {"llm_client": ("google", object())}
    assert _drain(commands.cmd_llm_extract(["p"], ctx, ev, None))["ok"] is False


def test_llm_failure_gives_empty_answer_of_right_type():
    from chatvoice.utils.llm import llm_client_response

    class Down:
        class interactions:
            @staticmethod
            def create(**kwargs):
                raise RuntimeError("429")

    assert llm_client_response(("google", Down()), "hola") == ""
    assert llm_client_response(("google", Down()), "hola", structured=True) == {}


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

    from chatvoice.api.v1.project_files import _validate_file_path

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


def test_settings_slot_has_merged_defaults(tmp_path):
    (tmp_path / "main.yaml").write_text("script: []\nsettings: {color: red}\n")
    slots = Conversation(str(tmp_path), user_id=1, settings={"x": 1}).slots
    assert slots["_settings"]["_name_system"] == "Bot"  # default
    assert slots["_settings"]["color"] == "red"  # main.yaml
    assert slots["_settings"]["x"] == 1  # caller


def test_say_after_failed_pipe_says_nothing_and_wraps_strings():
    from chatvoice.core.commands import cmd_say

    def run(prev_status):
        ctx = {"is_continuation": True, "prev_status": prev_status, "templates": {}}
        gen = cmd_say([], ctx, ExpressionEvaluator({}, {}), None)
        return next(gen)["args"]

    assert run({"command": "llm", "ok": False, "error": "no client"}) is None
    assert run({"command": "exec", "value": "hola", "ok": True}) == ["hola"]


@pytest.mark.parametrize(
    "line",
    [
        'say "unclosed',
        "if then say x",
        "while x > then say y",
        "if a == b or then say c",
        "if not then say x",
        "sayy hola",
    ],
)
def test_broken_script_line_fails_at_load(tmp_path, line):
    import yaml

    (tmp_path / "main.yaml").write_text(
        yaml.safe_dump({"script": ["say ok"], "strategies": {"s": [line]}})
    )
    with pytest.raises(ValueError, match="strategies.s, línea 1"):
        Conversation(str(tmp_path), user_id=1)


def test_regex_budget_is_shared_per_request(monkeypatch):
    import asyncio

    import regex
    from fastapi import HTTPException

    from chatvoice.api.v1 import conversation_stats as conv

    monkeypatch.setattr(conv, "REGEX_BUDGET_SECONDS", 0.3)
    slow = regex.compile(r"(a|aa)+$")  # times out in the `regex` library
    text = "a" * 40 + "b"

    async def request():  # one task == one request
        for _ in range(10):
            conv._search(slow, text)

    start = conv.time.monotonic()
    with pytest.raises(HTTPException):
        asyncio.run(request())
    assert conv.time.monotonic() - start < 0.6  # not 10 x 0.2 s

    async def fresh():  # the next request gets its own budget
        return conv._search(regex.compile("a"), "a")

    assert asyncio.run(fresh())


def test_csv_quotes_formulas_but_not_numbers():
    from chatvoice.api.v1.conversation_export import _csv_safe

    assert _csv_safe('=HYPERLINK("x")') == '\'=HYPERLINK("x")'
    assert _csv_safe("@SUM(A1)") == "'@SUM(A1)"
    assert _csv_safe("-3.5") == "-3.5"
    assert _csv_safe("hola") == "hola"


def test_empty_database_is_built_and_stamped_at_head(tmp_path):
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    from chatvoice.core.db.database_sync import ALEMBIC_INI, create_schema

    engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    with engine.begin() as conn:
        create_schema(conn)
    with engine.connect() as conn:
        head = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_current_head()
        assert MigrationContext.configure(conn).get_current_revision() == head
        assert {"users", "kb", "token_blacklist"} <= set(
            inspect(conn).get_table_names()
        )


def test_memory_writes_from_many_threads_keep_every_key():
    import threading

    import uuid6
    from sqlalchemy import insert, select

    from chatvoice.core.db.database_sync import get_db_ctx
    from chatvoice.models import KB, User
    from chatvoice.store.sql_store import SqlAlchemyMemoryStore

    with get_db_ctx() as db:
        user_id = db.execute(
            insert(User)
            .values(
                name="T",
                username="threads",
                email="t@x.org",
                hashed_password="x",
                uuid=uuid6.uuid7(),
            )
            .returning(User.id)
        ).scalar_one()

    store = SqlAlchemyMemoryStore()

    def work(t):
        for i in range(10):
            store.remember(user_id, "threads/bot", f"k{t}_{i}", i)

    threads = [threading.Thread(target=work, args=(t,)) for t in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    with get_db_ctx() as db:
        payload = db.execute(
            select(KB.payload).filter_by(user_id=user_id, project_path="threads/bot")
        ).scalar_one()
    assert len(payload) == 60


def test_finished_sessions_are_forgotten_but_not_stopped():
    from types import SimpleNamespace

    from chatvoice.sessions.manager import SessionManager

    def finished_bot():  # an interpreter whose script ends at once
        return SimpleNamespace(
            name="bot",
            run=lambda callback: iter(()),
            run_cleanup=lambda: None,
            conversation_log_id=None,
            conversation_store=SimpleNamespace(close=lambda log_id: None),
        )

    manager = SessionManager()
    done = manager.create_replacing(1, "bot", finished_bot(), session_id="done")
    done._thread.join(timeout=2)
    assert not done._thread.is_alive()

    manager.create_replacing(2, "bot", finished_bot(), session_id="new")
    assert manager.get("done") is None  # forgotten...
    assert not done._stop_event.is_set()  # ...but its socket still sends "end"


def test_logout_drops_expired_blacklist_rows():
    import asyncio
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func, insert, select

    from chatvoice.core.db.database import local_session
    from chatvoice.core.db.token_blacklist import TokenBlacklist
    from chatvoice.core.security import blacklist_token, create_access_token

    async def run():
        async with local_session() as db:
            old = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
            await db.execute(
                insert(TokenBlacklist).values(token="expired-x", expires_at=old)
            )
            await db.commit()
            await blacklist_token(await create_access_token({"sub": "ana"}), db)
            left = await db.scalar(
                select(func.count()).where(TokenBlacklist.token == "expired-x")
            )
            assert left == 0

    asyncio.run(run())


def test_conversation_summaries_tell_rows_apart():
    import asyncio

    from chatvoice.api.v1.conversations import _attach_summaries
    from chatvoice.core.db.database import local_session
    from chatvoice.core.db.database_sync import get_db_ctx
    from chatvoice.models import ConversationLog, ConversationTurn, User

    with get_db_ctx() as db:
        user = User(
            name="Leo",
            username="leo_sum",
            email="leo_sum@x.org",
            hashed_password="x",
            profile_image_url=None,
            institution=None,
            description=None,
        )
        db.add(user)
        db.flush()
        log = ConversationLog(user_id=user.id, script_name="bot", session_id="s")
        db.add(log)
        db.flush()
        for seq, (role, text) in enumerate(
            [("assistant", "Hola"), ("user", "Soy Leo"), ("user", "adiós")]
        ):
            db.add(
                ConversationTurn(
                    conversation_log_id=log.id, role=role, text=text, sequence=seq
                )
            )
        db.flush()
        row = {"id": log.id, "project_id": None, "started_at": log.started_at}

    async def run():
        async with local_session() as db:
            await _attach_summaries(db, [row])

    asyncio.run(run())
    assert row["turn_count"] == 3
    assert row["first_message"] == "Soy Leo"  # first participant turn, not the greeting
    assert row["project"] is None
    assert row["duration_minutes"] == 0


def test_duration_and_day_labels():
    from datetime import date

    from chatvoice.api.v1.conversations import _day_label, _duration_label

    assert [_duration_label(m) for m in (None, 0, 7, 60, 125, 2189)] == [
        None,
        "<1 min",
        "7 min",
        "1 h",
        "2 h 5 min",
        "2 días",
    ]
    today = date(2026, 12, 5)
    assert _day_label(today, today) == "Hoy"
    assert _day_label(date(2026, 12, 4), today) == "Ayer"
    assert _day_label(date(2026, 9, 21), today) == "21/09/2026"


def test_file_list_puts_main_yaml_first_then_bot_folders(tmp_path):
    from chatvoice.utils.project import list_project_files

    root = tmp_path / "u" / "p"
    for rel in (
        "zeta.yaml",
        "main.yaml",
        "templates/front/a.html",
        "content/x.md",
        "resources/m.yaml",
        "extra/n.txt",
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("")
    files = list_project_files("u", "p", tmp_path)
    assert [f["rel_path"] for f in files] == [
        "main.yaml",
        "zeta.yaml",
        "resources/m.yaml",
        "content/x.md",
        "templates/front/a.html",
        "extra/n.txt",
    ]
    assert files[0]["dir"] == ""
