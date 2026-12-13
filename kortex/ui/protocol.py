"""The daemon's wire format, turned into chat-window items. No Qt here, so it's
tested with the daemon's tests.

An item is a dict with a `kind`:
  user       text, has_image
  assistant  text (Markdown)
  tool       tool_call_id, tool_name, detail, status: running | done | denied
  approval   approvals [{tool_call_id, tool_name, args, can_always, summary?}], detail, can_always,
             status: pending | approved | denied
  error      text
"""

import json
import shlex

# Sent when the user presses Enter on an empty box with a screenshot attached (PRD FR-2.2).
SCREENSHOT_QUESTION = "What is this? Explain it, and search the web if that helps."


def query_body(text: str, mode: str, image_path: str = "", speak: bool = False) -> dict | None:
    """The /query request for what the user typed or said, or None if there's nothing to send.
    `speak`: it came by push-to-talk, so the reply is read aloud."""
    text = text.strip() or (SCREENSHOT_QUESTION if image_path else "")
    if not text:
        return None
    return {"text": text, "mode": mode} | ({"image_path": image_path} if image_path else {}) | (
        {"speak": True} if speak else {}
    )


def parse_event(block: bytes) -> tuple[str, dict]:
    """One server-sent event, "event: <name>\\ndata: <json>"."""
    name, data = "message", {}
    for line in block.decode().splitlines():
        if line.startswith("event: "):
            name = line.removeprefix("event: ")
        elif line.startswith("data: "):
            data = json.loads(line.removeprefix("data: "))
    return name, data


def split_events(buffer: bytes) -> tuple[list[tuple[str, dict]], bytes]:
    """The complete events in `buffer`, and the unfinished remainder."""
    *blocks, rest = buffer.split(b"\n\n")
    return [parse_event(block) for block in blocks if block.strip()], rest


def tool_detail(args: dict) -> str:
    return ", ".join(f"{key}: {value}" for key, value in args.items())


def tool_item(call: dict, status: str) -> dict:
    args = call["args"]
    return {
        "kind": "tool",
        "tool_call_id": call["tool_call_id"],
        "tool_name": call["tool_name"],
        "detail": shlex.join(args["argv"]) if call["tool_name"] == "run_command" else tool_detail(args),
        "status": status,
    }


def approval_detail(call: dict) -> str:
    """What the card shows: the exact command and why, the recipe to be saved, or the tool's own
    summary of what it will do (e.g. Seerr's title for a request)."""
    args = call["args"]
    if call.get("summary"):
        return call["summary"]
    match call["tool_name"]:
        case "run_command":
            return f"$ {shlex.join(args['argv'])}\n{args.get('reason', '')}".rstrip()
        case "save_recipe":
            return f"Save recipe: {args['title']}\nkeywords: {', '.join(args['keywords'])}\n\n{args['body']}"
        case name:
            return f"{name}({tool_detail(args)})"


def approval_item(approvals: list[dict]) -> dict:
    return {
        "kind": "approval",
        "approvals": approvals,
        "detail": "\n\n".join(map(approval_detail, approvals)),
        "can_always": all(a.get("can_always") for a in approvals),
        "status": "pending",
    }


def items_from_chat(chat: dict) -> list[dict]:
    """A saved chat (GET /chats/{id}) as items. A call still waiting for approval shows as its
    approval card, not as a tool that ran."""
    pending_ids = {call["tool_call_id"] for call in chat["pending"]}
    items = []
    for message in chat["messages"]:
        if message["role"] == "user":
            items.append({"kind": "user", "text": message["text"], "has_image": message["has_image"]})
        elif message["role"] == "assistant":
            items.append({"kind": "assistant", "text": message["text"]})
        elif message["tool_call_id"] not in pending_ids:
            items.append(tool_item(message, "denied" if message["denied"] else "done"))
    if chat["pending"]:
        items.append(approval_item(chat["pending"]))
    return items
