import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException

from chatvoice.api.v1 import conversations as conv

CONVERSATION = {"id": 7, "user_id": 1, "project_id": 3, "tags": ["revisar"]}


class _NoMember:
    """A db whose membership lookup finds nothing."""

    async def execute(self, stmt):
        class Result:
            def scalar_one_or_none(self):
                return None

        return Result()


@pytest.fixture(autouse=True)
def _fake_rows(monkeypatch):
    async def get_conversation(db, **kw):
        return dict(CONVERSATION)

    async def get_project(db, **kw):
        return {"id": 3, "owner_id": 99}

    monkeypatch.setattr(conv.crud_conversation_logs, "get", get_conversation)
    monkeypatch.setattr(conv.crud_projects, "get", get_project)


def _status(coro) -> int:
    with pytest.raises(HTTPException) as e:
        asyncio.run(coro)
    return e.value.status_code


def test_participant_cannot_edit_research_annotations():
    me = {"id": 1, "role": "user"}  # had the conversation
    uuid = uuid4()
    assert _status(conv.delete_conversation_document_htmx(uuid, 1, None, None, me)) == 403
    assert _status(conv.remove_conversation_tag_htmx(uuid, "revisar", None, None, None, me)) == 403


def test_editor_outside_the_project_cannot_read_it():
    stranger = {"id": 2, "role": "editor"}
    assert _status(conv._check_conversation_access(_NoMember(), CONVERSATION, stranger)) == 403
