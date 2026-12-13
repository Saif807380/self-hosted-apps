"""The Kortex daemon's HTTP API, served on 127.0.0.1:8765.

A turn streams back as server-sent events:
  token             {"text", "new_part"}   reply text as it arrives
  tool_call         {"tool_call_id", "tool_name", "args"}
  tool_result       {"tool_call_id", "tool_name", "denied"}
  approval_required {"approvals": [{"tool_call_id", "tool_name", "args", "can_always", "summary"?}]}
  done              {"usage", "cost_usd"}
  error             {"message"}

Run:  uv run --env-file .env.kortex --env-file .env.postgres \
        uvicorn daemon.app:app --host 127.0.0.1 --port 8765
"""

import asyncio
import json
import logging
import mimetypes
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from pydantic_ai import (
    AgentRunResultEvent,
    BinaryContent,
    DeferredToolRequests,
    DeferredToolResults,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    PartDeltaEvent,
    PartStartEvent,
    TextPartDelta,
    ToolDenied,
    UsageLimitExceeded,
)
from pydantic_ai.conversation import Conversation
from pydantic_ai.conversation_store import ConversationRecord
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.usage import RunUsage

from .agent import (
    DEFAULT_MODE, MODES, USAGE_LIMITS, VOICE_INSTRUCTIONS, Deps, anthropic_model, build_agent, cost_usd, model_settings,
)
from tools.beszel import beszel_toolset
from tools.commands import Execute, command_toolset
from tools.documents import Library, documents_toolset
from tools.files import Catalogue, files_toolset
from tools.inhibit import STATE_FILE, SleepBlocker
from tools.kde_os import Desktop
from tools.recipes import RECIPES_DIR, recipe_toolset
from tools.streamcloud import streamcloud_toolset
from tools.trove import trove_toolset
from tools.web import web_toolset
from voice import drop_idle
from voice.listen import Listener
from voice.speak import Sentences, Speaker

from .config import Settings
from .db import DATABASE_DOWN, Database
from .fastpath import FastReply, fast_path
from .policy import Policy, decide
from .safety import Notify, desktop_toolset, notify_send
from .store import PostgresConversationStore, allow_command, record_spend, spent_on_chat, spent_since

log = logging.getLogger(__name__)
# Kortex's own informational lines (extraction counts, voice timings) reach the journal;
# libraries stay at warnings.
logging.basicConfig(format="%(levelname)s %(name)s: %(message)s", level=logging.WARNING)
for _name in ("daemon", "tools", "voice"):
    logging.getLogger(_name).setLevel(logging.INFO)

ModeName = Literal["quick", "normal", "deep"]
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
TITLE_LENGTH = 60
DENIED = "The user denied this action."
FAST_PATH_MODEL = "fast-path"
DATABASE_UNAVAILABLE = "The database is unavailable."
NEEDS_APPROVAL = "That needs your approval in the chat window."

Event = tuple[str, dict]


class QueryBody(BaseModel):
    text: str
    mode: ModeName = DEFAULT_MODE
    image_path: str | None = None
    speak: bool = False  # a push-to-talk question: speak the reply aloud


class ApproveBody(BaseModel):
    # "always" only where the card offered it (can_always)
    decisions: dict[str, Literal["once", "always", "deny"]]


def create_app(
    settings: Settings | None = None,
    *,
    models: Callable[[str], Model] = anthropic_model,
    toolsets: Sequence[AbstractToolset] = (),
    desktop: Desktop | None = None,
    notify: Notify = notify_send,
    policy: Policy | None = None,
    execute: Execute | None = None,
    recipes_dir: Path | None = None,
    workers: Sequence[Callable[[Database], Awaitable[None]]] = (),
    listener: Listener | None = None,
    speaker: Speaker | None = None,
) -> FastAPI:
    """`models` maps a mode to the model to run; tests pass a scripted one. With a `desktop`, the
    agent gets the desktop tools and common commands skip the model (fastpath.py). With a
    `policy`, it gets run_command (FR-7), which runs commands through `execute`. With a
    `recipes_dir`, it gets find_recipe and save_recipe. `workers` run in the background for
    the daemon's lifetime, each given the database (the file catalogue, document text). A
    `listener` and `speaker` give push-to-talk (/voice/*) and spoken replies."""
    if desktop is not None:
        toolsets = [*toolsets, desktop_toolset(desktop, notify)]
    if policy is not None:
        toolsets = [*toolsets, command_toolset(policy, notify, execute)]
    if recipes_dir is not None:
        toolsets = [*toolsets, recipe_toolset(recipes_dir)]
    agent = build_agent(toolsets)

    def can_always(call: ToolCallPart) -> bool:
        """Whether the approval card offers "Always allow": only for a command the policy
        would ask about, never for one it always asks about."""
        return policy is not None and call.tool_name == "run_command" and decide(policy, command(call)) == "ask"

    def approvals_json(requests: DeferredToolRequests | None) -> list[dict]:
        """The cards to show. A tool that looked up what it's about to do (request_title) gives
        a summary to show in place of its arguments."""
        if not requests:
            return []
        return [
            {**call_json(call), "can_always": can_always(call)} | card_summary(requests.metadata.get(call.tool_call_id))
            for call in requests.approvals
        ]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        resolved = settings or Settings.from_env()
        db = Database(resolved.database_url, resolved.migrations_dir)
        await db.open()
        try:
            await db.ready()
        except Exception:
            log.warning("database unavailable at startup; migrations will run on first use", exc_info=True)
        app.state.settings = resolved
        app.state.db = db
        app.state.store = PostgresConversationStore(db.pool)
        running = [asyncio.create_task(work(db)) for work in workers]
        try:
            yield
        finally:
            for task in running:
                task.cancel()
            await db.close()

    app = FastAPI(title="kortex", lifespan=lifespan)

    async def ready_store(request: Request) -> PostgresConversationStore:
        try:
            await request.app.state.db.ready()
        except DATABASE_DOWN as exc:
            raise HTTPException(503, DATABASE_UNAVAILABLE) from exc
        return request.app.state.store

    async def handle_database_down(request: Request, exc: Exception) -> JSONResponse:
        """Postgres went away after startup: say so (503), not a server error (500)."""
        log.warning("database unavailable during %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse({"detail": DATABASE_UNAVAILABLE}, status_code=503)

    for error in DATABASE_DOWN:
        app.add_exception_handler(error, handle_database_down)

    Store = Annotated[PostgresConversationStore, Depends(ready_store)]

    @app.get("/health")
    async def health(request: Request) -> dict:
        db: Database = request.app.state.db
        up = await db.is_up()
        spent = await spent_since(db.pool, local_midnight()) if up else None
        return {
            "database": "up" if up else "down",
            "spent_today_usd": None if spent is None else str(spent),
            "modes": {name: asdict(mode) for name, mode in MODES.items()},
        }

    @app.get("/chats")
    async def list_chats(store: Store) -> list[dict]:
        return [summary(record) for record in await store.list_conversations(limit=50)]

    @app.post("/chats", status_code=201)
    async def new_chat() -> dict:
        # Nothing is stored until the first message.
        return {"id": str(uuid.uuid7())}

    @app.get("/chats/{chat_id}")
    async def get_chat(chat_id: str, request: Request, store: Store) -> dict:
        record = await store.read_record(chat_id)
        conversation = await store.load(chat_id)
        if record is None or conversation is None:
            raise HTTPException(404, "No such chat.")
        return {
            **summary(record),
            "cost_usd": str(await spent_on_chat(request.app.state.db.pool, chat_id)),
            "messages": display_messages(conversation.messages),
            "pending": approvals_json(conversation.deferred_tool_requests),
        }

    @app.delete("/chats/{chat_id}", status_code=204)
    async def delete_chat(chat_id: str, store: Store) -> None:
        await store.delete(chat_id)

    @app.post("/chats/{chat_id}/query")
    async def query(chat_id: str, body: QueryBody, request: Request) -> StreamingResponse:
        try:
            store = await ready_store(request)
            conversation = await store.load(chat_id) or Conversation(conversation_id=chat_id)
        except (HTTPException, *DATABASE_DOWN):
            # Desktop commands need no database: while it's down they still run, unsaved.
            reply = await try_fast_path(body)
            if reply is None:
                raise HTTPException(503, DATABASE_UNAVAILABLE) from None
            return sse(maybe_spoken(body, fast_reply(body, reply)))
        if pending_approvals(conversation):
            raise HTTPException(409, "Approve or deny the pending action first.")
        title = body.text[:TITLE_LENGTH] if not conversation.messages else None
        if (reply := await try_fast_path(body)) is not None:
            return sse(maybe_spoken(body, fast_reply(body, reply, store, conversation, title)))
        await check_deep_cap(request, body.mode)
        turn = run_turn(store, conversation, body.mode, prompt=build_prompt(body), title=title, speak=body.speak)
        return sse(maybe_spoken(body, turn))

    @app.post("/voice/listen", status_code=204)
    async def listen() -> None:
        """Push-to-talk pressed: stop any speech and start recording."""
        if listener is None:
            raise HTTPException(404, "Voice isn't set up.")
        if speaker is not None:
            await speaker.stop()
        await listener.start()

    @app.post("/voice/transcribe")
    async def transcribe() -> dict:
        """Push-to-talk released: what was said ("" for nothing)."""
        if listener is None:
            raise HTTPException(404, "Voice isn't set up.")
        return {"text": await listener.stop()}

    @app.post("/voice/quiet", status_code=204)
    async def quiet() -> None:
        if speaker is not None:
            await speaker.stop()

    def maybe_spoken(body: QueryBody, events: AsyncIterator[Event]) -> AsyncIterator[Event]:
        return spoken(events) if body.speak and speaker is not None else events

    async def spoken(events: AsyncIterator[Event]) -> AsyncIterator[Event]:
        """A reply's events, passed through unchanged while its text is spoken sentence by sentence."""
        await speaker.start()
        sentences = Sentences()
        try:
            async for name, data in events:
                if name == "token":
                    for sentence in sentences.add(("\n" if data["new_part"] else "") + data["text"]):
                        speaker.say(sentence)
                elif name in ("approval_required", "error"):
                    for sentence in sentences.rest():
                        speaker.say(sentence)
                    speaker.say(NEEDS_APPROVAL if name == "approval_required" else data["message"])
                yield name, data
        finally:
            for sentence in sentences.rest():
                speaker.say(sentence)
            speaker.finish()

    @app.post("/chats/{chat_id}/approve")
    async def approve(chat_id: str, body: ApproveBody, request: Request, store: Store) -> StreamingResponse:
        record = await store.read_record(chat_id)
        conversation = await store.load(chat_id)
        if record is None or conversation is None:
            raise HTTPException(404, "No such chat.")
        pending = {call.tool_call_id: call for call in pending_approvals(conversation)}
        if not pending:
            raise HTTPException(409, "Nothing is waiting for approval.")
        if set(body.decisions) != set(pending):
            raise HTTPException(400, f"Decide every pending action: {sorted(pending)}")
        always = [pending[call_id] for call_id, decision in body.decisions.items() if decision == "always"]
        if not all(map(can_always, always)):
            raise HTTPException(400, "Only commands the card offered it for can be always allowed.")
        mode = summary(record)["mode"]
        await check_deep_cap(request, mode)
        for call in always:
            # The command comes from the paused call itself, never from the client.
            await allow_command(request.app.state.db.pool, command(call), from_chat=chat_id)
        results = DeferredToolResults(approvals={
            call_id: ToolDenied(DENIED) if decision == "deny" else True
            for call_id, decision in body.decisions.items()
        })
        return sse(run_turn(store, conversation, mode, deferred=results))

    async def try_fast_path(body: QueryBody) -> FastReply | None:
        if desktop is None or body.image_path is not None:
            return None
        return await fast_path(desktop, body.text)

    async def fast_reply(
        body: QueryBody,
        reply: FastReply,
        store: PostgresConversationStore | None = None,
        conversation: Conversation | None = None,
        title: str | None = None,
    ) -> AsyncIterator[Event]:
        """A fast-path command's reply, saved as an ordinary exchange so later turns see it,
        unless there's no store (the database is down)."""
        if reply.ok:
            await notify(reply.text)
        if store is not None and conversation is not None:
            conversation.messages.extend([
                ModelRequest(parts=[UserPromptPart(body.text)]),
                ModelResponse(parts=[TextPart(reply.text)], model_name=FAST_PATH_MODEL),
            ])
            try:
                await store.save(conversation)
                details = {"metadata": {"mode": body.mode}} | ({"title": title} if title is not None else {})
                await store.update(conversation.conversation_id, **details)
            except Exception:
                log.exception("saving fast-path reply failed")
        yield sse_event("token", {"text": reply.text, "new_part": False})
        yield sse_event("done", {"usage": usage_json(RunUsage()), "cost_usd": "0", "fast_path": True})

    async def check_deep_cap(request: Request, mode: str) -> None:
        if mode != "deep":
            return
        cap = request.app.state.settings.deep_daily_cap_usd
        spent = await spent_since(request.app.state.db.pool, local_midnight(), mode="deep")
        if spent >= cap:
            raise HTTPException(
                429, f"Deep mode's daily cap of ${cap} is used up (${spent} today). Use Quick or Normal."
            )

    async def run_turn(
        store: PostgresConversationStore,
        conversation: Conversation,
        mode: str,
        *,
        prompt: str | list | None = None,
        deferred: DeferredToolResults | None = None,
        title: str | None = None,
        speak: bool = False,
    ) -> AsyncIterator[Event]:
        model = models(mode)
        start = conversation.usage
        result = None
        in_text = False
        try:
            async with agent.run_stream_events(
                prompt,
                conversation=conversation,
                deferred_tool_results=deferred,
                instructions=VOICE_INSTRUCTIONS if speak else None,
                deps=Deps(app.state.db.pool),
                model=model,
                model_settings=model_settings(mode),
                usage_limits=turn_limits(start),
            ) as events:
                async for event in events:
                    match event:
                        case PartStartEvent(part=TextPart(content=text)):
                            yield sse_event("token", {"text": text, "new_part": in_text})
                            in_text = True
                        case PartDeltaEvent(delta=TextPartDelta(content_delta=text)) if text:
                            yield sse_event("token", {"text": text, "new_part": False})
                        case FunctionToolCallEvent(part=part):
                            yield sse_event("tool_call", call_json(part))
                        case FunctionToolResultEvent() as done_tool:
                            yield sse_event("tool_result", {
                                "tool_call_id": done_tool.tool_call_id, "tool_name": done_tool.part.tool_name,
                                "denied": done_tool.part.content == DENIED,
                            })
                        case AgentRunResultEvent(result=final):
                            result = final
        except UsageLimitExceeded:
            yield sse_event("error", {"message": "Stopped: this turn needed more tool calls than allowed. "
                                                 "Ask again more narrowly."})
            return
        except Exception:
            log.exception("turn failed")
            yield sse_event("error", {"message": "The request failed. See the daemon log."})
            return

        chat_id = conversation.conversation_id
        usage = result.usage - start
        cost = cost_usd(model.model_name, usage)
        try:
            # Spend first: the money is spent even if saving the conversation then fails.
            await record_spend(app.state.db.pool, conversation_id=chat_id, mode=mode,
                               model=model.model_name, usage=usage, cost_usd=cost)
            await store.save(result)
            details = {"metadata": {"mode": mode}} | ({"title": title} if title is not None else {})
            await store.update(chat_id, **details)
        except Exception:
            log.exception("saving turn failed")
            yield sse_event("error", {"message": "The reply couldn't be saved. See the daemon log."})
            return

        if isinstance(result.output, DeferredToolRequests):
            yield sse_event("approval_required", {"approvals": approvals_json(result.output)})
        yield sse_event("done", {"usage": usage_json(usage), "cost_usd": str(cost)})

    return app


def turn_limits(start: RunUsage):
    """The limits count on from the conversation's running usage, so offset them to cap this turn alone."""
    return replace(
        USAGE_LIMITS,
        request_limit=start.requests + USAGE_LIMITS.request_limit,
        tool_calls_limit=start.tool_calls + USAGE_LIMITS.tool_calls_limit,
    )


def build_prompt(body: QueryBody) -> str | list:
    if body.image_path is None:
        return body.text
    path = Path(body.image_path)
    media_type = mimetypes.guess_type(path.name)[0]
    if media_type not in IMAGE_TYPES:
        raise HTTPException(400, f"Not a supported image type: {path.name}")
    if not path.is_file():
        raise HTTPException(400, f"No such file: {path}")
    if path.stat().st_size > MAX_IMAGE_BYTES:
        raise HTTPException(400, "Image is larger than 5 MB.")
    return [body.text, BinaryContent(data=path.read_bytes(), media_type=media_type)]


def pending_approvals(conversation: Conversation) -> list[ToolCallPart]:
    requests = conversation.deferred_tool_requests
    return list(requests.approvals) if requests else []


def summary(record: ConversationRecord) -> dict:
    return {
        "id": record.conversation_id,
        "title": record.title,
        "mode": (record.metadata or {}).get("mode", DEFAULT_MODE),
        "updated_at": record.updated_at.isoformat(),
        "awaiting_approval": bool(record.deferred_tool_requests and record.deferred_tool_requests.approvals),
    }


def display_messages(messages: Sequence[ModelMessage]) -> list[dict]:
    """The conversation as the chat window shows it: user text, assistant text, and tool calls,
    each marked if the user denied it."""
    denied = {
        part.tool_call_id
        for message in messages if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, ToolReturnPart) and part.content == DENIED
    }
    shown: list[dict] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            shown += [prompt_json(part) for part in message.parts if isinstance(part, UserPromptPart)]
        elif isinstance(message, ModelResponse):
            for part in message.parts:
                if isinstance(part, TextPart) and part.content:
                    shown.append({"role": "assistant", "text": part.content})
                elif isinstance(part, ToolCallPart):
                    shown.append({"role": "tool", **call_json(part), "denied": part.tool_call_id in denied})
    return shown


def prompt_json(part: UserPromptPart) -> dict:
    content = [part.content] if isinstance(part.content, str) else list(part.content)
    return {
        "role": "user",
        "text": "\n".join(item for item in content if isinstance(item, str)),
        "has_image": any(isinstance(item, BinaryContent) and item.is_image for item in content),
    }


def command(call: ToolCallPart) -> list[str]:
    return call.args_as_dict().get("argv", [])


def card_summary(metadata: dict | None) -> dict:
    text = (metadata or {}).get("summary")
    return {"summary": text} if text else {}


def call_json(part: ToolCallPart) -> dict:
    return {"tool_call_id": part.tool_call_id, "tool_name": part.tool_name, "args": part.args_as_dict()}


def usage_json(usage: RunUsage) -> dict:
    return {
        "requests": usage.requests,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
    }


def local_midnight() -> datetime:
    return datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)


def sse_event(name: str, data: dict) -> Event:
    return name, data


def sse(events: AsyncIterator[Event]) -> StreamingResponse:
    async def body() -> AsyncIterator[str]:
        async for name, data in events:
            yield f"event: {name}\ndata: {json.dumps(data)}\n\n"

    return StreamingResponse(body(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


listener, speaker = Listener(), Speaker()
desktop = Desktop(blocker=SleepBlocker(state_file=STATE_FILE))  # remembers a block across restarts
app = create_app(
    desktop=desktop,
    policy=Policy.load(),
    recipes_dir=RECIPES_DIR,
    toolsets=[web_toolset(), files_toolset(), documents_toolset(), trove_toolset(), streamcloud_toolset(), beszel_toolset()],
    workers=[
        Catalogue().keep_fresh,
        Library().keep_extracted,
        lambda db: drop_idle([listener.transcriber, speaker.synthesizer]),
        lambda db: desktop.restore_sleep_block(),
    ],
    listener=listener,
    speaker=speaker,
)
