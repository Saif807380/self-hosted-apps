"""The daemon's wire format, turned into chat-window items. No Qt here, so it's
tested with the daemon's tests.

An item is a dict with a `kind`:
  user       text, has_image
  assistant  text (Markdown)
  tool       tool_call_id, tool_name, detail, status: running | done | denied
  approval   approvals [{tool_call_id, tool_name, args}], detail, status: pending | approved | denied
  error      text
"""

import json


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
    return {
        "kind": "tool",
        "tool_call_id": call["tool_call_id"],
        "tool_name": call["tool_name"],
        "detail": tool_detail(call["args"]),
        "status": status,
    }


def approval_item(approvals: list[dict]) -> dict:
    detail = "\n".join(f"{a['tool_name']}({tool_detail(a['args'])})" for a in approvals)
    return {"kind": "approval", "approvals": approvals, "detail": detail, "status": "pending"}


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
