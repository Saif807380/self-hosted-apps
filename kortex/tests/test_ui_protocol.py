"""How the chat window reads the daemon's streams and saved chats (ui/protocol.py, no Qt)."""

from ui.protocol import SCREENSHOT_QUESTION, approval_item, items_from_chat, query_body, split_events, tool_item


def test_events_split_across_network_chunks_are_reassembled():
    first, rest = split_events(b'event: token\ndata: {"text": "Hel')
    assert first == []

    events, rest = split_events(rest + b'lo", "new_part": false}\n\nevent: done\ndata: {"cost_usd": "0"}\n\nevent: tok')

    assert events == [("token", {"text": "Hello", "new_part": False}), ("done", {"cost_usd": "0"})]
    assert rest == b"event: tok"


def test_a_saved_chat_becomes_window_items():
    chat = {
        "messages": [
            {"role": "user", "text": "what's this?", "has_image": True},
            {"role": "tool", "tool_call_id": "a", "tool_name": "status", "args": {}, "denied": False},
            {"role": "tool", "tool_call_id": "b", "tool_name": "suspend", "args": {}, "denied": True},
            {"role": "assistant", "text": "**Done**"},
            {"role": "tool", "tool_call_id": "c", "tool_name": "delete_file", "args": {"path": "/x"}, "denied": False},
        ],
        "pending": [{"tool_call_id": "c", "tool_name": "delete_file", "args": {"path": "/x"}}],
    }

    items = items_from_chat(chat)

    assert [(i["kind"], i.get("status")) for i in items] == [
        ("user", None), ("tool", "done"), ("tool", "denied"), ("assistant", None), ("approval", "pending"),
    ]
    assert items[-1]["detail"] == "delete_file(path: /x)"  # the waiting call shows only as its approval card


def test_a_command_card_shows_the_exact_command_and_offers_always_only_if_every_call_can():
    command = {"tool_call_id": "a", "tool_name": "run_command", "can_always": True,
               "args": {"argv": ["kwriteconfig6", "--key", "Two words", "true"], "reason": "Shows the tab bar."}}
    shell = {"tool_call_id": "b", "tool_name": "run_command", "can_always": False,
             "args": {"argv": ["bash", "-c", "true"], "reason": "Checks bash."}}

    card = approval_item([command])

    assert card["detail"] == "$ kwriteconfig6 --key 'Two words' true\nShows the tab bar."
    assert card["can_always"] is True
    assert approval_item([command, shell])["can_always"] is False
    assert tool_item(command, "done")["detail"] == "kwriteconfig6 --key 'Two words' true"


def test_a_card_with_a_summary_shows_it_instead_of_the_arguments():
    request = {"tool_call_id": "r", "tool_name": "request_title", "can_always": False,
               "args": {"tmdb_id": 438631, "kind": "movie"}, "summary": "Request Dune (2021 film) in Seerr?"}

    assert approval_item([request])["detail"] == "Request Dune (2021 film) in Seerr?"


def test_a_screenshot_goes_with_the_question_or_the_default_one():
    shot = "/run/user/1000/kortex/capture-1.png"

    assert query_body("  translate this ", "quick", shot) == {"text": "translate this", "mode": "quick", "image_path": shot}
    assert query_body("", "deep", shot) == {"text": SCREENSHOT_QUESTION, "mode": "deep", "image_path": shot}
    assert query_body("hi", "quick") == {"text": "hi", "mode": "quick"}
    assert query_body("   ", "quick") is None


def test_a_spoken_question_asks_for_a_spoken_reply():
    assert query_body("what's the volume", "quick", speak=True) == {"text": "what's the volume", "mode": "quick", "speak": True}
    assert "speak" not in query_body("what's the volume", "quick")
