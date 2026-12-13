"""The HTTP API end to end, with a scripted model standing in for Claude."""

import json
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic_ai import FunctionToolset, Tool
from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.usage import RunUsage

from daemon.app import create_app, turn_limits
from daemon.config import Settings
from tests.fakes import FakeRun
from tools.kde_os import Desktop

deleted: list[str] = []


def get_volume() -> int:
    return 35


def delete_file(path: str) -> str:
    deleted.append(path)
    return f"Deleted {path}"


TOOLSET = FunctionToolset([Tool(get_volume), Tool(delete_file, requires_approval=True)])


async def scripted(messages, info):
    """Answers tool results with their content; otherwise picks a tool by keyword, or says hello."""
    last = messages[-1]
    returned = [p for p in last.parts if isinstance(p, ToolReturnPart)] if isinstance(last, ModelRequest) else []
    if returned:
        yield f"Result: {returned[0].content}"
        return
    prompt = next(p.content for p in reversed(last.parts) if isinstance(p, UserPromptPart))
    if "delete" in prompt:
        yield {0: DeltaToolCall(name="delete_file", json_args='{"path": "/tmp/old.txt"}', tool_call_id="call_1")}
    elif "volume" in prompt:
        yield {0: DeltaToolCall(name="get_volume", json_args="{}", tool_call_id="call_v")}
    else:
        yield "Hello "
        yield "there."


@pytest.fixture
def client(settings):
    deleted.clear()
    app = create_app(settings, models=lambda mode: FunctionModel(stream_function=scripted), toolsets=[TOOLSET])
    with TestClient(app) as test_client:
        yield test_client


def events(response) -> list[tuple[str, dict]]:
    assert response.status_code == 200, response.text
    parsed = []
    for block in response.text.strip().split("\n\n"):
        name_line, data_line = block.split("\n")
        parsed.append((name_line.removeprefix("event: "), json.loads(data_line.removeprefix("data: "))))
    return parsed


def reply_text(stream) -> str:
    return "".join(data["text"] for name, data in stream if name == "token")


def ask(client, chat_id: str, text: str, **extra):
    return client.post(f"/chats/{chat_id}/query", json={"text": text, **extra})


def new_chat(client) -> str:
    return client.post("/chats").json()["id"]


def spend_rows(settings: Settings) -> list[tuple]:
    with psycopg.connect(settings.database_url) as conn:
        return conn.execute("SELECT mode, requests FROM spend ORDER BY id").fetchall()


def test_reply_streams_and_the_chat_is_saved(client):
    chat = new_chat(client)

    stream = events(ask(client, chat, "hi"))

    assert reply_text(stream) == "Hello there."
    assert stream[-1][0] == "done"
    saved = client.get(f"/chats/{chat}").json()
    assert saved["title"] == "hi"
    assert Decimal(saved["cost_usd"]) == 0  # scripted models are free
    assert [(m["role"], m.get("text")) for m in saved["messages"]] == [("user", "hi"), ("assistant", "Hello there.")]
    assert [c["id"] for c in client.get("/chats").json()] == [chat]


def test_each_turn_logs_its_own_spend_not_the_running_total(client, settings):
    chat = new_chat(client)

    events(ask(client, chat, "hi"))
    events(ask(client, chat, "hi again", mode="normal"))

    assert spend_rows(settings) == [("quick", 1), ("normal", 1)]
    assert client.get(f"/chats/{chat}").json()["mode"] == "normal"


def test_a_tool_call_runs_and_is_reported(client):
    stream = events(ask(client, new_chat(client), "what's my volume?"))

    names = [name for name, _ in stream]
    assert names[:2] == ["tool_call", "tool_result"]
    assert reply_text(stream) == "Result: 35"


def test_a_privileged_tool_waits_for_approval_then_runs(client):
    chat = new_chat(client)

    stream = events(ask(client, chat, "delete the old file"))

    assert ("approval_required", {"approvals": [
        {"tool_call_id": "call_1", "tool_name": "delete_file", "args": {"path": "/tmp/old.txt"}},
    ]}) in stream
    assert deleted == []
    assert client.get(f"/chats/{chat}").json()["awaiting_approval"] is True
    assert ask(client, chat, "something else").status_code == 409
    assert client.post(f"/chats/{chat}/approve", json={"decisions": {"wrong": True}}).status_code == 400

    resumed = events(client.post(f"/chats/{chat}/approve", json={"decisions": {"call_1": True}}))

    assert deleted == ["/tmp/old.txt"]
    assert reply_text(resumed) == "Result: Deleted /tmp/old.txt"
    assert client.get(f"/chats/{chat}").json()["pending"] == []


def test_a_denied_tool_never_runs(client):
    chat = new_chat(client)
    events(ask(client, chat, "delete the old file"))

    resumed = events(client.post(f"/chats/{chat}/approve", json={"decisions": {"call_1": False}}))

    assert deleted == []
    assert "denied" in reply_text(resumed)
    assert ("tool_result", {"tool_call_id": "call_1", "tool_name": "delete_file", "denied": True}) in resumed
    [tool] = [m for m in client.get(f"/chats/{chat}").json()["messages"] if m["role"] == "tool"]
    assert tool["denied"] is True


def test_deep_mode_stops_at_the_daily_cap(client, settings):
    with psycopg.connect(settings.database_url) as conn:
        conn.execute(
            "INSERT INTO spend (mode, model, requests, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, cost_usd) VALUES ('deep', 'claude-sonnet-5-5', 1, 0, 0, 0, 0, %s)",
            (Decimal("1.50"),),
        )

    response = ask(client, new_chat(client), "think hard", mode="deep")

    assert response.status_code == 429
    assert ask(client, new_chat(client), "quick one").status_code == 200


def test_bad_image_paths_are_rejected(client, tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text("not an image")

    assert ask(client, new_chat(client), "what is this", image_path=str(notes)).status_code == 400
    assert ask(client, new_chat(client), "what is this", image_path=str(tmp_path / "missing.png")).status_code == 400


def test_a_deleted_chat_is_gone(client):
    chat = new_chat(client)
    events(ask(client, chat, "hi"))

    assert client.delete(f"/chats/{chat}").status_code == 204
    assert client.get(f"/chats/{chat}").status_code == 404


def test_health_reports_database_and_spend(client):
    health = client.get("/health").json()

    assert health["database"] == "up"
    assert Decimal(health["spent_today_usd"]) == 0
    assert set(health["modes"]) == {"quick", "normal", "deep"}


def test_without_the_database_health_still_answers_and_chats_say_unavailable():
    unreachable = Settings(database_url="host=127.0.0.1 port=1 dbname=x user=x", deep_daily_cap_usd=Decimal(1))
    app = create_app(unreachable, models=lambda mode: FunctionModel(stream_function=scripted))
    with TestClient(app) as client:
        assert client.get("/health").json()["database"] == "down"
        assert client.get("/chats").status_code == 503


def test_tool_limits_apply_to_each_turn_not_the_whole_conversation():
    limits = turn_limits(RunUsage(requests=10, tool_calls=7))

    assert (limits.request_limit, limits.tool_calls_limit) == (18, 13)


def test_a_common_command_skips_the_model_and_is_saved(settings):
    def no_model(mode):
        raise AssertionError("the fast path must not call a model")

    notified: list[str] = []

    async def notify(message: str) -> None:
        notified.append(message)

    run = FakeRun()
    app = create_app(settings, models=no_model, desktop=Desktop(run=run, app_dirs=[]), notify=notify)
    with TestClient(app) as client:
        chat = new_chat(client)

        stream = events(ask(client, chat, "volume 40"))

        assert reply_text(stream) == "Volume set to 40%"
        assert stream[-1] == ("done", {"usage": stream[-1][1]["usage"], "cost_usd": "0", "fast_path": True})
        assert notified == ["Volume set to 40%"]
        assert run.changes() == ["wpctl set-volume @DEFAULT_AUDIO_SINK@ 40%"]
        saved = client.get(f"/chats/{chat}").json()
        assert [(m["role"], m["text"]) for m in saved["messages"]] == [
            ("user", "volume 40"), ("assistant", "Volume set to 40%"),
        ]
    assert spend_rows(settings) == []
