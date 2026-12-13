"""The HTTP API end to end, with a scripted model standing in for Claude."""

import json
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic_ai import ApprovalRequired, FunctionToolset, RunContext, Tool
from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.usage import RunUsage

from daemon.app import create_app, turn_limits
from daemon.config import Settings
from daemon.policy import Policy
from tests.fakes import FakeRun
from tools.commands import Output
from tools.kde_os import Desktop

deleted: list[str] = []


def get_volume() -> int:
    return 35


def delete_file(path: str) -> str:
    deleted.append(path)
    return f"Deleted {path}"


def request_film(ctx: RunContext, tmdb_id: int) -> str:
    """Asks for approval itself, with a summary of what it looked up."""
    if not ctx.tool_call_approved:
        raise ApprovalRequired(metadata={"summary": "Request Dune (2021 film) in Seerr?"})
    return f"Requested {tmdb_id}"


TOOLSET = FunctionToolset([Tool(get_volume), Tool(delete_file, requires_approval=True), Tool(request_film)])


async def scripted(messages, info):
    """Answers tool results with their content; otherwise picks a tool by keyword, or says hello."""
    last = messages[-1]
    returned = [p for p in last.parts if isinstance(p, ToolReturnPart)] if isinstance(last, ModelRequest) else []
    if returned:
        yield f"Result: {returned[0].content}"
        return
    prompt = next(p.content for p in reversed(last.parts) if isinstance(p, UserPromptPart))
    if prompt.startswith("run "):
        args = json.dumps({"argv": prompt.removeprefix("run ").split(), "reason": "testing"})
        yield {0: DeltaToolCall(name="run_command", json_args=args, tool_call_id=f"cmd_{len(messages)}")}
    elif "delete" in prompt:
        yield {0: DeltaToolCall(name="delete_file", json_args='{"path": "/tmp/old.txt"}', tool_call_id="call_1")}
    elif "request" in prompt:
        yield {0: DeltaToolCall(name="request_film", json_args='{"tmdb_id": 438631}', tool_call_id="call_r")}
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
        {"tool_call_id": "call_1", "tool_name": "delete_file", "args": {"path": "/tmp/old.txt"}, "can_always": False},
    ]}) in stream
    assert deleted == []
    assert client.get(f"/chats/{chat}").json()["awaiting_approval"] is True
    assert ask(client, chat, "something else").status_code == 409
    assert client.post(f"/chats/{chat}/approve", json={"decisions": {"wrong": "once"}}).status_code == 400

    resumed = events(client.post(f"/chats/{chat}/approve", json={"decisions": {"call_1": "once"}}))

    assert deleted == ["/tmp/old.txt"]
    assert reply_text(resumed) == "Result: Deleted /tmp/old.txt"
    assert client.get(f"/chats/{chat}").json()["pending"] == []


def test_a_tool_that_asks_for_approval_puts_its_summary_on_the_card(client):
    chat = new_chat(client)

    [card] = approvals(events(ask(client, chat, "request dune")))

    assert card["summary"] == "Request Dune (2021 film) in Seerr?"
    assert client.get(f"/chats/{chat}").json()["pending"][0]["summary"] == card["summary"]

    resumed = events(client.post(f"/chats/{chat}/approve", json={"decisions": {"call_r": "once"}}))

    assert reply_text(resumed) == "Result: Requested 438631"


def test_a_denied_tool_never_runs(client):
    chat = new_chat(client)
    events(ask(client, chat, "delete the old file"))

    resumed = events(client.post(f"/chats/{chat}/approve", json={"decisions": {"call_1": "deny"}}))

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


POLICY = Policy(never=(("sudo", "**"),), always_ask=(("bash", "**"),), read_only=(("echo", "**"),))


@pytest.fixture
def commands(settings):
    """A client whose agent has run_command, with commands recorded instead of run."""
    ran: list[list[str]] = []
    notified: list[str] = []

    async def execute(argv):
        ran.append(list(argv))
        return Output(exit_code=0, stdout="ok")

    async def notify(message: str) -> None:
        notified.append(message)

    app = create_app(settings, models=lambda mode: FunctionModel(stream_function=scripted),
                     policy=POLICY, execute=execute, notify=notify)
    with TestClient(app) as client:
        yield client, ran, notified


def approvals(stream) -> list[dict]:
    return next(data["approvals"] for name, data in stream if name == "approval_required")


def test_a_read_only_command_runs_without_asking(commands):
    client, ran, notified = commands

    stream = events(ask(client, new_chat(client), "run echo hi"))

    assert ran == [["echo", "hi"]]
    assert notified == []
    assert reply_text(stream) == "Result: exit code 0\nok"


def test_a_never_command_is_refused_without_a_card(commands):
    client, ran, _ = commands

    stream = events(ask(client, new_chat(client), "run sudo ls"))

    assert ran == []
    assert "never allowed" in reply_text(stream)


def test_always_allow_stores_the_exact_command_and_it_runs_without_asking_after(commands, settings):
    client, ran, notified = commands
    chat = new_chat(client)

    [card] = approvals(events(ask(client, chat, "run date +%Y")))
    assert card["can_always"] is True
    assert client.get(f"/chats/{chat}").json()["pending"][0]["can_always"] is True
    assert ran == []

    events(client.post(f"/chats/{chat}/approve", json={"decisions": {card["tool_call_id"]: "always"}}))
    assert ran == [["date", "+%Y"]]
    with psycopg.connect(settings.database_url) as conn:
        assert conn.execute("SELECT argv, from_chat FROM allowed_commands").fetchall() == [(["date", "+%Y"], chat)]

    again = events(ask(client, chat, "run date +%Y"))
    assert "approval_required" not in [name for name, _ in again]
    assert ran == [["date", "+%Y"]] * 2
    assert notified[-1] == "Ran date +%Y"

    other = events(ask(client, chat, "run date +%m"))  # a different command still asks
    assert approvals(other)[0]["can_always"] is True


def test_allow_once_runs_it_once_and_stores_nothing(commands, settings):
    client, ran, _ = commands
    chat = new_chat(client)
    [card] = approvals(events(ask(client, chat, "run date")))

    events(client.post(f"/chats/{chat}/approve", json={"decisions": {card["tool_call_id"]: "once"}}))
    second = events(ask(client, chat, "run date"))

    assert ran == [["date"]]
    assert approvals(second)
    with psycopg.connect(settings.database_url) as conn:
        assert conn.execute("SELECT count(*) FROM allowed_commands").fetchone() == (0,)


def test_an_always_ask_command_cant_be_always_allowed(commands):
    client, ran, _ = commands
    chat = new_chat(client)
    [card] = approvals(events(ask(client, chat, "run bash -c true")))
    decide = lambda decision: client.post(f"/chats/{chat}/approve", json={"decisions": {card["tool_call_id"]: decision}})

    assert card["can_always"] is False
    assert decide("always").status_code == 400
    assert ran == []
    events(decide("once"))
    assert ran == [["bash", "-c", "true"]]


def test_without_the_database_desktop_commands_still_run_unsaved():
    unreachable = Settings(database_url="host=127.0.0.1 port=1 dbname=x user=x", deep_daily_cap_usd=Decimal(1))
    notified: list[str] = []

    async def notify(message: str) -> None:
        notified.append(message)

    run = FakeRun()
    app = create_app(unreachable, models=lambda mode: FunctionModel(stream_function=scripted),
                     desktop=Desktop(run=run, app_dirs=[]), notify=notify)
    with TestClient(app) as client:
        stream = events(ask(client, "any-chat", "volume 40"))
        other = ask(client, "any-chat", "hi")

    assert reply_text(stream) == "Volume set to 40%"
    assert run.changes() == ["wpctl set-volume @DEFAULT_AUDIO_SINK@ 40%"]
    assert notified == ["Volume set to 40%"]
    assert (other.status_code, other.json()["detail"]) == (503, "The database is unavailable.")


def test_losing_the_database_after_startup_is_a_503_not_a_server_error(client):
    async def gone(*args, **kwargs):
        raise psycopg.errors.AdminShutdown("terminating connection due to administrator command")

    client.app.state.store.list_conversations = gone
    client.app.state.store.load = gone

    listing = client.get("/chats")
    asking = ask(client, new_chat(client), "hi")

    assert (listing.status_code, listing.json()["detail"]) == (503, "The database is unavailable.")
    assert asking.status_code == 503
