"""The Trove tools against a fake Trove: what they ask for and what the model reads."""

import json

import httpx
import pytest

from tests.test_web import context
from tools.trove import money, trove_toolset

pytestmark = pytest.mark.anyio

HOLLOW = {"id": "g1", "title": "Hollow Knight", "studio": "Team Cherry", "status": "wishlist"}
SILKSONG = {"id": "g2", "title": "Hollow Knight: Silksong", "studio": "Team Cherry", "status": "wishlist"}
CELESTE = {"id": "g3", "title": "Celeste", "status": "owned", "platform": "switch2", "rating": 4,
           "yearsPlayed": [2025, 2026]}
GAMES = [HOLLOW, SILKSONG, CELESTE]
DUNE = {"id": "b1", "title": "Dune", "author": "Frank Herbert", "rating": 5, "yearsRead": [2025],
        "tags": [{"id": "t1", "name": "Sci-fi"}], "review": "Spice. " * 100}
HOBBIT = {"id": "b2", "title": "The Hobbit", "author": "J.R.R. Tolkien", "rating": 3, "yearsRead": [2024], "tags": []}
BOOKS = [DUNE, HOBBIT]


def fake_trove(replies: dict, calls: list | None = None, notes: list | None = None):
    """Each method answers from `replies`: a dict, a function of the request body, or an
    httpx.Response. Notifications go to `notes`."""
    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.removeprefix("/api/trove.v1.")
        body = json.loads(request.content)
        if calls is not None:
            calls.append((method, body))
        reply = replies[method]
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply(body) if callable(reply) else reply)

    async def notify(message: str) -> None:
        if notes is not None:
            notes.append(message)

    toolset = trove_toolset("http://trove.test/api", notify=notify, transport=httpx.MockTransport(handler))
    return {name: tool.function for name, tool in toolset.tools.items()}


def list_games(body: dict) -> dict:
    words = body.get("search", "").casefold()
    return {"games": [g for g in GAMES if words in g["title"].casefold()
                      and body.get("status", g["status"]) == g["status"]]}


def list_books(body: dict) -> dict:
    words = body.get("search", "").casefold()
    found = [b for b in BOOKS if words in b["title"].casefold() and body.get("tagId") in (None, *[t["id"] for t in b["tags"]])]
    return {"books": found} if found else {}  # ConnectRPC leaves out empty lists


async def test_wishlist_check_sends_the_search_and_shows_each_status():
    calls = []
    tools = fake_trove({"games.GameService/ListGames": list_games}, calls)

    answer = await tools["list_games"](context([]), search="hollow")

    assert calls == [("games.GameService/ListGames", {"search": "hollow"})]
    assert answer.startswith("2 games:")
    assert "- Hollow Knight (Team Cherry): wishlist" in answer


async def test_a_misspelt_title_suggests_the_closest_games():
    tools = fake_trove({"games.GameService/ListGames": list_games})

    answer = await tools["list_games"](context([]), search="selest")

    assert "Nothing matches 'selest' exactly" in answer
    assert "Celeste: owned, Switch 2, rated 4/5, played 2025, 2026" in answer


async def test_deals_are_named_and_priced():
    deal = {"videoGameId": "g1", "store": "steam", "url": "https://store.example/1", "currency": "INR",
            "baseMinor": "69000", "finalMinor": "34500", "discountPct": 50, "lowest": True}
    tools = fake_trove({"games.GameService/ListGames": list_games,
                        "gaming.GamingService/ListDeals": {"deals": [deal], "usdToInr": 92.4}})

    answer = await tools["game_deals"](context([]))

    assert answer == ("- Hollow Knight on Steam: ₹345, 50% off (was ₹690), the lowest Trove has seen "
                      "https://store.example/1")


async def test_no_deals_says_so():
    tools = fake_trove({"games.GameService/ListGames": list_games, "gaming.GamingService/ListDeals": {}})

    assert "None of the wishlisted games" in await tools["game_deals"](context([]))


async def test_game_details_show_current_prices_and_the_device_verdict():
    insights = {
        "usdToInr": 90,
        "listings": [
            {"store": "steam", "currency": "INR", "lowestMinor": "30000", "history": [
                {"baseMinor": "69000", "finalMinor": "69000"},
                {"baseMinor": "69000", "finalMinor": "34500", "discountPct": 50}]},
            {"store": "eshop", "edition": "Switch 2", "currency": "USD", "history": [
                {"baseMinor": "1500", "finalMinor": "1500"}]},
            {"store": "psn", "currency": "INR", "isSearchLink": True},
        ],
        "verdict": {"summary": "Play it on PC.", "devices": [{"device": "pc", "rating": "great", "expect": "60 fps"}]},
    }
    calls = []
    tools = fake_trove({"games.GameService/ListGames": list_games,
                        "gaming.GamingService/GetGameInsights": insights}, calls)

    answer = await tools["game_details"](context([]), title="hollow knight")

    assert calls[-1] == ("gaming.GamingService/GetGameInsights", {"videoGameId": "g1"})
    assert answer.splitlines() == [
        "Hollow Knight (Team Cherry): wishlist",
        "Prices now:",
        "- Steam: ₹345, 50% off (was ₹690); lowest seen ₹300",
        "- Nintendo eShop (Switch 2): $15.00 (about ₹1,350)",
        "- PS Store: no price yet",
        "Where to play: Play it on PC.",
        "- PC: great (60 fps)",
    ]


async def test_game_details_asks_which_game_when_several_match():
    tools = fake_trove({"games.GameService/ListGames": list_games})

    answer = await tools["game_details"](context([]), title="hollow")

    assert answer.startswith("Several games match; ask which one:")
    assert "Silksong" in answer


async def test_books_by_tag_resolve_the_tag_loosely_and_show_reviews_for_few_results():
    calls = []
    tools = fake_trove({"books.BookService/ListTags": {"tags": [{"id": "t1", "name": "Sci-fi"}]},
                        "books.BookService/ListBooks": list_books}, calls)

    answer = await tools["list_books"](context([]), tag="scifi")

    assert calls[-1] == ("books.BookService/ListBooks", {"tagId": "t1"})
    assert answer.startswith("1 book:\n- Dune by Frank Herbert: rated 5/5, read 2025, Sci-fi. Review: \"Spice.")
    assert len(answer) < 400  # the review is cut


async def test_an_unknown_tag_lists_the_real_ones():
    tools = fake_trove({"books.BookService/ListTags": {"tags": [{"id": "t1", "name": "Sci-fi"}]}})

    answer = await tools["list_books"](context([]), tag="romance")

    assert answer == "No tag named 'romance'. The tags are: Sci-fi"


async def test_min_rating_filters_books():
    tools = fake_trove({"books.BookService/ListBooks": list_books})

    answer = await tools["list_books"](context([]), min_rating=4)

    assert "Dune" in answer and "Hobbit" not in answer


async def test_trove_being_down_is_reported_not_raised():
    def down(request):
        raise httpx.ConnectError("refused")

    toolset = trove_toolset("http://trove.test/api", transport=httpx.MockTransport(down))

    answer = await toolset.tools["list_books"].function(context([]))

    assert answer == "Trove is unavailable (ConnectError). Tell the user."


def test_money_formats_rupees_and_dollars():
    assert money("12345600", "INR", 0) == "₹123,456"
    assert money(1999, "USD", 0) == "$19.99"
    assert money(1999, "EUR", 90) == "19.99 EUR"


ELDEN = {"igdbId": "119133", "title": "Elden Ring", "year": 2022, "platforms": ["pc", "ps5"]}
NIGHTREIGN = {"igdbId": "325591", "title": "Elden Ring Nightreign", "year": 2025, "platforms": ["pc", "ps5"]}
RE4 = [{"igdbId": "974", "title": "Resident Evil 4", "year": 2005},
       {"igdbId": "132181", "title": "Resident Evil 4", "year": 2023, "platforms": ["pc", "ps5", "switch2"]}]


def catalog(*games: dict):
    return {"gaming.GamingService/SearchCatalog": {"games": list(games)},
            "games.GameService/ListGames": list_games,
            "games.GameService/CreateGame": lambda body: {"game": {"id": "new", **body}},
            "gaming.GamingService/LinkGame": {}}


async def test_one_clear_match_is_added_linked_and_notified():
    calls, notes = [], []
    tools = fake_trove(catalog(ELDEN, NIGHTREIGN), calls, notes)

    answer = await tools["add_to_wishlist"](context([]), title="elden ring", device="ps5")

    assert calls == [
        ("gaming.GamingService/SearchCatalog", {"query": "elden ring"}),
        ("games.GameService/ListGames", {"search": "Elden Ring"}),
        ("games.GameService/CreateGame", {"title": "Elden Ring", "status": "wishlist", "platform": "ps5"}),
        ("gaming.GamingService/LinkGame", {"videoGameId": "new", "igdbId": "119133"}),
    ]
    assert answer == "Added Elden Ring (2022) to your Trove wishlist."
    assert notes == [answer]


async def test_several_matches_are_listed_and_nothing_is_added():
    calls, notes = [], []
    tools = fake_trove(catalog(*RE4), calls, notes)

    answer = await tools["add_to_wishlist"](context([]), title="Resident Evil 4")

    assert answer.startswith("Several games could be meant; nothing was added.")
    assert "- Resident Evil 4 (2023; PC, PS5, Switch 2), igdb_id 132181" in answer
    assert "- Resident Evil 4 (2005), igdb_id 974" in answer
    assert "games.GameService/CreateGame" not in [method for method, _ in calls]
    assert notes == []


async def test_listed_matches_note_a_game_already_in_trove():
    tools = fake_trove(catalog({"igdbId": "1", "title": "Hollow Knight: Silksong", "year": 2025},
                               {"igdbId": "2", "title": "Hollow Knight Silksong", "year": 2021}))

    answer = await tools["add_to_wishlist"](context([]), title="silksong")

    assert "- Hollow Knight: Silksong (2025), igdb_id 1, already in Trove (wishlist)" in answer
    assert "- Hollow Knight Silksong (2021), igdb_id 2\n" in answer + "\n"


async def test_the_chosen_igdb_id_is_added():
    calls = []
    tools = fake_trove(catalog(*RE4), calls)

    answer = await tools["add_to_wishlist"](context([]), title="Resident Evil 4", igdb_id=132181)

    assert answer == "Added Resident Evil 4 (2023) to your Trove wishlist."
    assert calls[-1] == ("gaming.GamingService/LinkGame", {"videoGameId": "new", "igdbId": "132181"})


async def test_a_game_already_in_trove_is_not_added_again():
    calls, notes = [], []
    tools = fake_trove(catalog({"igdbId": "1", "title": "Celeste", "year": 2018}), calls, notes)

    answer = await tools["add_to_wishlist"](context([]), title="celeste")

    assert answer == "Celeste is already in Trove (owned). Nothing was added."
    assert "games.GameService/CreateGame" not in [method for method, _ in calls]
    assert notes == []


async def test_an_unknown_title_adds_nothing():
    tools = fake_trove(catalog())

    answer = await tools["add_to_wishlist"](context([]), title="Elden Rong")

    assert answer == "IGDB has no game called 'Elden Rong'. Check the title with the user."


async def test_a_failed_link_still_reports_the_added_game():
    replies = catalog(ELDEN) | {"gaming.GamingService/LinkGame": httpx.Response(500)}
    tools = fake_trove(replies)

    answer = await tools["add_to_wishlist"](context([]), title="Elden Ring")

    assert answer == "Added Elden Ring (2022) to your Trove wishlist. Trove will match it to IGDB itself on its next check."
