import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from chatvoice.api import router as api_router
from chatvoice.core.config import Settings, get_settings
from chatvoice.core.conversation import Conversation
from chatvoice.core.db.database_sync import get_db_ctx
from chatvoice.core.dependencies.paths import (
    default_runtime_context,
    get_project_context,
)
from chatvoice.core.expresion_evaluator import ExpressionEvaluator
from chatvoice.core.interpreter import Interpreter
from chatvoice.core.security import get_password_hash
from chatvoice.core.setup import create_application, lifespan_factory
from chatvoice.core.types import UserRole
from chatvoice.front import router as front_router
from chatvoice.models import ConversationDocument, ConversationLog, Project, User
from chatvoice.store.conversation_store import ConversationLogStore
from chatvoice.store.sql_store import SqlAlchemyMemoryStore


@pytest.fixture(scope="module")
def client():
    settings = get_settings()
    app = create_application(
        api_router=api_router,
        front_router=front_router,
        settings=settings,
        lifespan=lifespan_factory(settings, create_tables_on_start=False),
    )
    with TestClient(app) as c:
        yield c


def _make_user(username: str, password: str = "Str1ngst!", role: UserRole = UserRole.user) -> int:
    with get_db_ctx() as db:
        user = User(
            name=username.title(),
            username=username,
            email=f"{username}@example.org",
            hashed_password=get_password_hash(password),
            profile_image_url=None,
            institution=None,
            description=None,
            role=role,
            is_verified=True,
        )
        db.add(user)
        db.flush()
        return user.id


def _login(client: TestClient, username: str, password: str = "Str1ngst!") -> str:
    res = client.post(
        "/api/v1/auth/login/json",
        json={"username": username, "password": password},
    )
    assert res.status_code == 200
    return res.json()["access_token"]


def test_cache_control_is_private_for_api_and_public_for_static(client):
    api_res = client.get("/api/v1/health")
    assert api_res.status_code == 200
    assert api_res.headers["cache-control"] == "private, no-store"

    static_res = client.get("/static/js/chatbot.js")
    assert static_res.status_code == 200
    assert static_res.headers["cache-control"].startswith("public, max-age=")


def test_cors_blocks_wildcard_and_does_not_echo_evil_origin(client, monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", '["*"]')
    with pytest.raises(ValidationError):
        Settings()

    res = client.get("/api/v1/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in res.headers
    assert "access-control-allow-credentials" not in res.headers


def test_positional_llm_extract_works_with_and_without_output_var(monkeypatch):
    from chatvoice.core import commands

    monkeypatch.setattr(
        commands, "llm_client_response", lambda *a, **k: {"status": {"mood": "happy"}}
    )
    ctx = {"llm_client": ("google", object())}

    ev1 = ExpressionEvaluator({}, {})
    gen1 = commands.cmd_llm_extract(["my_prompt"], ctx, ev1, None)
    list(gen1)
    assert ev1.slots["mood"] == "happy"

    ev2 = ExpressionEvaluator({}, {})
    gen2 = commands.cmd_llm_extract(["my_prompt", "result"], ctx, ev2, None)
    list(gen2)
    assert ev2.slots["result"] == "happy"


def test_remembered_kb_slots_override_main_yaml_defaults(tmp_path):
    user_id = _make_user("kboverride")
    (tmp_path / "main.yaml").write_text(
        'slots:\n  nombre: ""\n  color: azul\nscript:\n  - say "{nombre} {color}"\n'
    )
    from chatvoice.core.conversation import kb_key

    SqlAlchemyMemoryStore().remember(user_id, kb_key(tmp_path), "nombre", "Ana")
    conv = Conversation(str(tmp_path), user_id=user_id)
    assert conv.slots["nombre"] == "Ana"
    assert conv.slots["color"] == "azul"
    assert "_settings" in conv.slots


def test_sub_conversation_uses_own_resources_and_isolates_slots(tmp_path):
    (tmp_path / "resources").mkdir()
    (tmp_path / "plugins").mkdir()
    (tmp_path / "resources" / "sub_msg.yaml").write_text(
        'SUB_GREET:\n  - MSG:\n      - TEXT: "Hola sub"\n'
    )
    (tmp_path / "plugins" / "sub_plug.py").write_text("def shout(x):\n    return x.upper()\n")
    (tmp_path / "sub.yaml").write_text(
        "templates:\n  - sub_msg.yaml\n"
        "plugins:\n  - sub_plug.py\n"
        "script:\n"
        "  - say SUB_GREET\n"
        "  - set private_var secret\n"
        "  - set word ok\n"
        "  - .shout word | set ret_val\n"
        "  - return ret_val\n"
    )
    (tmp_path / "main.yaml").write_text(
        "conversations:\n  - sub.yaml\n"
        "script:\n"
        "  - solve sub\n"
        '  - say "{ret_val}"\n'
    )
    interp = Interpreter(tmp_path, user_id=1)
    said = [m["args"] for m in interp.run(lambda: "") if m["cmd"] == "say"]
    assert said == [["Hola sub"], ["OK"]]
    assert "private_var" not in interp.conversation.slots


def test_path_traversal_cannot_escape_conversations_dir(client):
    assert get_project_context(None, "..") is default_runtime_context
    assert get_project_context("..", "chatvoice") is default_runtime_context

    _make_user("travuser")
    token = _login(client, "travuser")
    res = client.post(
        "/api/v1/ws-session/%2e%2e",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 404


def test_say_only_bot_and_draft_review_gating_over_http_ws(client, tmp_path, monkeypatch):
    from chatvoice.api.v1 import ws as ws_api
    from chatvoice.core.dependencies import paths as paths_mod

    owner_id = _make_user("wsowner", role=UserRole.editor)
    _make_user("wsother", role=UserRole.user)

    real_settings = get_settings()
    fake_settings = SimpleNamespace(
        resolved_conversation_dir=lambda: tmp_path,
        CONTENT_DIR_PATH=real_settings.CONTENT_DIR_PATH,
        TEMPLATES_FRONT_PATH=real_settings.TEMPLATES_FRONT_PATH,
        TEMPLATES_API_PATH=real_settings.TEMPLATES_API_PATH,
        FORCE_HTTPS=False,
        ENVIRONMENT=real_settings.ENVIRONMENT,
    )
    monkeypatch.setattr(paths_mod, "settings", fake_settings)
    monkeypatch.setattr(ws_api, "settings", fake_settings)

    # 1. Fast-finishing say-only active bot
    bot_dir = tmp_path / "wsowner" / "sayonly"
    bot_dir.mkdir(parents=True)
    (bot_dir / "main.yaml").write_text('script:\n  - say "Solo saludo"\n')
    draft_dir = tmp_path / "wsowner" / "draftbot"
    draft_dir.mkdir(parents=True)
    (draft_dir / "main.yaml").write_text('script:\n  - say "Borrador"\n')
    review_dir = tmp_path / "wsowner" / "reviewbot"
    review_dir.mkdir(parents=True)
    (review_dir / "main.yaml").write_text('script:\n  - say "Pendiente"\n')

    with get_db_ctx() as db:
        db.add(Project(name="SayOnly", project_name="sayonly", owner_id=owner_id, is_active=True, import_status="ready"))
        db.add(Project(name="Draft", project_name="draftbot", owner_id=owner_id, is_active=False, import_status="ready"))
        db.add(Project(name="Review", project_name="reviewbot", owner_id=owner_id, is_active=True, import_status="review"))

    owner_token = _login(client, "wsowner")
    other_token = _login(client, "wsother")

    # Draft is blocked for non-team, review is blocked even for owner
    assert client.post("/api/v1/ws-session/wsowner/draftbot", headers={"Authorization": f"Bearer {other_token}"}).status_code == 409
    assert client.post("/api/v1/ws-session/wsowner/reviewbot", headers={"Authorization": f"Bearer {owner_token}"}).status_code == 409

    # Fast-finishing say-only bot still delivers its message after thread exits
    res = client.post(
        "/api/v1/ws-session/wsowner/sayonly",
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert res.status_code == 200
    time.sleep(0.05)  # let interpreter thread finish before WS connects
    with client.websocket_connect("/api/v1/ws/wsowner/sayonly") as sock:
        msg1 = sock.receive_json()
        msg2 = sock.receive_json()
    assert msg1["type"] == "message" and "Solo saludo" in msg1["message"]
    assert msg2 == {"type": "end"}


def test_restore_does_not_collide_with_prefixed_project_name(client, tmp_path, monkeypatch):
    from chatvoice.api.v1 import project as project_api
    from chatvoice.utils import project as project_utils

    owner_id = _make_user("restowner", role=UserRole.editor)
    monkeypatch.setattr(project_api, "CONVERSATIONS_DIR", tmp_path)
    monkeypatch.setattr(project_utils, "CONVERSATIONS_DIR", tmp_path)

    for slug, text in (("bot", "BOT_ONE"), ("bot-v2", "BOT_TWO")):
        d = tmp_path / "restowner" / slug
        d.mkdir(parents=True)
        (d / "main.yaml").write_text(f'script:\n  - say "{text}"\n')

    with get_db_ctx() as db:
        p1 = Project(name="Bot", project_name="bot", owner_id=owner_id)
        p2 = Project(name="Bot V2", project_name="bot-v2", owner_id=owner_id)
        db.add_all([p1, p2])
        db.flush()
        u1, u2 = p1.uuid, p2.uuid

    token = _login(client, "restowner")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.delete(f"/api/v1/projects/{u1}", headers=headers).status_code == 200
    assert client.delete(f"/api/v1/projects/{u2}", headers=headers).status_code == 200
    assert client.post(f"/api/v1/projects/{u1}/restore", headers=headers).status_code == 200

    restored_text = (tmp_path / "restowner" / "bot" / "main.yaml").read_text()
    assert "BOT_ONE" in restored_text and "BOT_TWO" not in restored_text


def test_create_project_cleans_up_dir_on_db_failure(client, tmp_path, monkeypatch):
    from chatvoice.api.v1 import project as project_api
    from chatvoice.utils import project as project_utils

    _make_user("cleanowner", role=UserRole.editor)
    monkeypatch.setattr(project_api, "CONVERSATIONS_DIR", tmp_path)
    monkeypatch.setattr(project_utils, "CONVERSATIONS_DIR", tmp_path)

    async def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(project_api.crud_projects, "create", boom)
    token = _login(client, "cleanowner")
    res = client.post(
        "/api/v1/projects/create",
        headers={"Authorization": f"Bearer {token}"},
        data={"name": "Fail Bot", "project_name": "fail-bot"},
    )
    assert res.status_code == 200
    assert not (tmp_path / "cleanowner" / "fail-bot").exists()


def test_documents_are_isolated_across_projects_sharing_script_name():
    user_id = _make_user("docpart")
    alice_id = _make_user("docalice", role=UserRole.editor)
    bob_id = _make_user("docbob", role=UserRole.editor)

    with get_db_ctx() as db:
        pa = Project(name="Encuesta A", project_name="encuesta", owner_id=alice_id)
        pb = Project(name="Encuesta B", project_name="encuesta", owner_id=bob_id)
        db.add_all([pa, pb])
        db.flush()
        la = ConversationLog(user_id=user_id, project_id=pa.id, script_name="encuesta", session_id="sa")
        lb = ConversationLog(user_id=user_id, project_id=pb.id, script_name="encuesta", session_id="sb")
        db.add_all([la, lb])
        db.flush()
        db.add(ConversationDocument(conversation_log_id=la.id, title="Resumen", kind="resumen", content="Solo Alice"))
        db.add(ConversationDocument(conversation_log_id=lb.id, title="Resumen", kind="resumen", content="Solo Bob"))
        pa_id, pb_id = pa.id, pb.id

    store = ConversationLogStore()
    docs_a = store.list_documents(user_id, "encuesta", project_id=pa_id)
    assert [d["content"] for d in docs_a] == ["Solo Alice"]
    doc_b = store.get_latest_document_by_title(user_id, "encuesta", "Resumen", project_id=pb_id)
    assert doc_b is not None and doc_b["content"] == "Solo Bob"


def test_project_repr_and_duplicate_subconversation_do_not_crash(tmp_path):
    p = Project(name="Demo", project_name="demo", owner_id=1)
    assert "demo" in repr(p)

    (tmp_path / "sub.yaml").write_text("script:\n  - say ok\n")
    (tmp_path / "main.yaml").write_text(
        "conversations:\n  - sub.yaml\n  - sub.yaml\nscript:\n  - say ok\n"
    )
    conv = Conversation(str(tmp_path), user_id=1)
    assert "sub" in conv.conversations


def test_auth_lifecycle_sessions_status_and_shared_project_forms(client):
    _make_user("admincheck", role=UserRole.admin)
    token = _login(client, "admincheck")
    headers = {"Authorization": f"Bearer {token}"}

    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200 and me.json()["username"] == "admincheck"

    status = client.post("/api/v1/sessions_status", headers=headers)
    assert status.status_code == 200
    assert status.json()["status"] == "healthy"

    # Shared forms render on the /projects/ page after deduplication
    page = client.get("/projects/")
    assert page.status_code == 200
    assert 'id="create-form-container"' in page.text
    assert 'id="import-form-container"' in page.text

    refreshed = client.post("/api/v1/auth/refresh")
    assert refreshed.status_code == 200 and refreshed.json()["access_token"]

    logout = client.post("/api/v1/auth/logout", headers=headers)
    assert logout.status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401


def test_verify_token_skips_db_for_invalid_jwt():
    from chatvoice.core.security import TokenType, verify_token

    class FailDB:
        async def execute(self, *a, **k):
            raise AssertionError("DB should not be queried for invalid JWT")

    assert asyncio.run(verify_token("not-a-jwt", TokenType.ACCESS, FailDB())) is None


def test_update_branch_slots_rebuilds_context():
    ev = ExpressionEvaluator({}, {})
    ev.update_branch_slots({"score": 7}, "nested")
    assert ev.eval_expression("nested['score']") == 7
