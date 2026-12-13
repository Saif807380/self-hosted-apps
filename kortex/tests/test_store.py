"""PostgresConversationStore, driven through pydantic-ai's public ConversationStore API."""

import psycopg
import pytest
from pydantic_ai import Agent, DeferredToolRequests, FunctionToolset, Tool
from pydantic_ai.conversation import Conversation
from pydantic_ai.conversation_store import ConversationConflict
from pydantic_ai.models.test import TestModel

from daemon.config import KORTEX_DIR
from daemon.db import Database
from daemon.store import PostgresConversationStore

pytestmark = pytest.mark.anyio


def delete_file(path: str) -> str:
    return f"Deleted {path}"


@pytest.fixture
async def store(clean_db):
    db = Database(clean_db, KORTEX_DIR / "db" / "migrations")
    await db.open()
    await db.ready()
    yield PostgresConversationStore(db.pool)
    await db.close()


def plain_agent() -> Agent:
    return Agent(TestModel(custom_output_text="ok"))


async def test_saved_conversation_loads_back_whole(store):
    agent = plain_agent()
    first = await agent.run("hello", conversation=Conversation(conversation_id="c1"))
    await store.save(first)
    second = await agent.run("again", conversation=await store.load("c1"))
    await store.save(second)

    loaded = await store.load("c1")

    assert loaded.messages == second.all_messages()
    assert loaded.usage == second.usage


async def test_paused_run_keeps_its_pending_approval(store):
    toolset = FunctionToolset([Tool(delete_file, requires_approval=True)])
    agent = Agent(TestModel(call_tools=["delete_file"]), toolsets=[toolset],
                  output_type=[str, DeferredToolRequests])
    result = await agent.run("delete it", conversation=Conversation(conversation_id="c1"))
    await store.save(result)

    loaded = await store.load("c1")

    assert [call.tool_name for call in loaded.deferred_tool_requests.approvals] == ["delete_file"]


async def test_saving_a_stale_copy_conflicts(store):
    agent = plain_agent()
    await store.save(await agent.run("hello", conversation=Conversation(conversation_id="c1")))
    stale = await store.load("c1")
    await store.save(await agent.run("newer", conversation=await store.load("c1")))

    with pytest.raises(ConversationConflict):
        await store.save(await agent.run("from the stale copy", conversation=stale))


async def test_title_and_metadata_survive_later_saves(store):
    agent = plain_agent()
    await store.save(await agent.run("hello", conversation=Conversation(conversation_id="c1")))
    await store.update("c1", title="Greeting", metadata={"mode": "deep"})
    await store.save(await agent.run("again", conversation=await store.load("c1")))

    [record] = await store.list_conversations()

    assert (record.title, record.metadata) == ("Greeting", {"mode": "deep"})


async def test_history_can_be_limited_to_recent_messages(store):
    agent = plain_agent()
    result = await agent.run("hello", conversation=Conversation(conversation_id="c1"))
    await store.save(result)

    loaded = await store.load("c1", limit=1)

    assert loaded.messages == result.all_messages()[-1:]


async def test_delete_removes_the_conversation_and_its_messages(store, clean_db):
    agent = plain_agent()
    await store.save(await agent.run("keep", conversation=Conversation(conversation_id="kept")))
    await store.save(await agent.run("drop", conversation=Conversation(conversation_id="gone")))

    await store.delete("gone")

    assert await store.load("gone") is None
    assert (await store.load("kept")).messages
    kept_entries = len((await store.load("kept")).messages)
    with psycopg.connect(clean_db) as conn:
        (count,) = conn.execute("SELECT count(*) FROM conversation_entries").fetchone()
    assert count == kept_entries
