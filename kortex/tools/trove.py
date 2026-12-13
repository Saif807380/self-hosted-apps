"""Trove, the user's games and books tracker (PRD FR-8.1).

Trove's API is ConnectRPC with JSON: one POST per call, through the web app's proxy,
with no login. The only write is adding a game to the wishlist, which runs at the safe
tier: it's easy to undo in Trove, and a notification says what was added.
"""

import difflib
import functools
import os
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

import httpx
from pydantic_ai import RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from daemon.agent import Deps
from daemon.safety import Notify, notify_send

TROVE_URL = os.environ.get("KORTEX_TROVE_URL", "http://127.0.0.1:3000/api")
TIMEOUT = 10
MAX_ITEMS = 30
MAX_PICKS = 8
MAX_CANDIDATES = 6
REVIEW_CHARS = 300
REVIEWS_UP_TO = 5  # reviews are shown only when this few books match
CLOSE_MATCH = 0.6

LIST_GAMES = "games.GameService/ListGames"
CREATE_GAME = "games.GameService/CreateGame"
SEARCH_CATALOG = "gaming.GamingService/SearchCatalog"
LINK_GAME = "gaming.GamingService/LinkGame"
GAME_INSIGHTS = "gaming.GamingService/GetGameInsights"
LIST_DEALS = "gaming.GamingService/ListDeals"
LIST_PICKS = "gaming.GamingService/ListPicks"
LIST_BOOKS = "books.BookService/ListBooks"
LIST_TAGS = "books.BookService/ListTags"

STORES = {"steam": "Steam", "eshop": "Nintendo eShop", "psn": "PS Store"}
DEVICES = {"pc": "PC", "ps4": "PS4", "ps5": "PS5", "switch": "Switch", "switch2": "Switch 2"}

Status = Literal["wishlist", "owned", "played", "dropped"]
Device = Literal["pc", "ps5", "switch2"]
Call = Callable[[str, dict], Awaitable[dict]]


def trove_toolset(
    base_url: str = TROVE_URL, *, notify: Notify = notify_send, transport: httpx.AsyncBaseTransport | None = None
) -> FunctionToolset[Deps]:
    """`transport` is for tests: a fake Trove."""

    async def call(method: str, body: dict) -> dict:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT) as http:
            response = await http.post(f"{base_url}/trove.v1.{method}", json=body)
            response.raise_for_status()
            return response.json()

    @answers_unavailable
    async def list_games(
        ctx: RunContext[Deps], search: str | None = None, status: Status | None = None, device: Device | None = None
    ) -> str:
        """The user's games in Trove, each with its status (wishlist, owned, played or dropped).

        Use it to check whether a game is on the wishlist, or to list games by status.

        Args:
            search: words from the title or studio.
            status: only games with this status.
            device: only games the user plays, or wants to play, on this device.
        """
        games = await find_games(call, search, status)
        games = [game for game in games if not device or game.get("platform") == device]
        if games:
            return f"{count(games, 'game')}:\n" + format_list([game_line(game) for game in games])
        return await nothing_found(call, search, "games")

    @answers_unavailable
    async def game_deals(ctx: RunContext[Deps]) -> str:
        """Wishlisted games that are discounted right now, biggest discount first."""
        deals, games = await call(LIST_DEALS, {}), await find_games(call, status="wishlist")
        if not deals.get("deals"):
            return "None of the wishlisted games is on sale right now."
        titles = {game["id"]: game["title"] for game in games}
        rate = deals.get("usdToInr", 0)
        return format_list([
            f"{titles.get(deal['videoGameId'], 'A wishlisted game')} on {store(deal)}: {sale(deal, deal['currency'], rate)} {deal['url']}"
            for deal in deals["deals"]
        ])

    @answers_unavailable
    async def game_picks(ctx: RunContext[Deps]) -> str:
        """This week's picks: games on sale that Trove expects the user to like (not on the wishlist)."""
        picks = await call(LIST_PICKS, {})
        if not picks.get("picks"):
            return "There are no picks this week."
        lines = [
            f"{pick['title']}{year(pick)} on {store(pick)}: {sale(pick, pick['currency'], 0)} {pick.get('pitch', '')} {pick['url']}"
            for pick in picks["picks"][:MAX_PICKS]
        ]
        return f"Picks made {picks.get('week', 'this week')}:\n" + format_list(lines)

    @answers_unavailable
    async def game_details(ctx: RunContext[Deps], title: str) -> str:
        """One game's status, current prices in each store, and which device to play it on.

        Args:
            title: the game's title, as the user said it.
        """
        games = await find_games(call, title)
        game = only_match(games, title)
        if not game:
            if games:
                return "Several games match; ask which one:\n" + format_list([game_line(g) for g in games])
            return await nothing_found(call, title, "games")
        insights = await call(GAME_INSIGHTS, {"videoGameId": game["id"]})
        return "\n".join([game_line(game), *prices(insights), *verdict(insights)])

    @answers_unavailable
    async def list_books(
        ctx: RunContext[Deps],
        search: str | None = None,
        tag: str | None = None,
        year_read: int | None = None,
        min_rating: int | None = None,
    ) -> str:
        """Books the user has read, from Trove: author, rating out of 5, years read and tags.

        The user's review is included when only a few books match.

        Args:
            search: words from the title or author.
            tag: only books with this tag (e.g. "Fiction").
            year_read: only books read in this year.
            min_rating: only books rated at least this, out of 5.
        """
        body = {"search": search, "yearRead": year_read}
        if tag:
            tags = (await call(LIST_TAGS, {})).get("tags", [])
            tag_id = next((t["id"] for t in tags if same_name(t["name"], tag)), None)
            if not tag_id:
                return f"No tag named {tag!r}. The tags are: " + ", ".join(t["name"] for t in tags)
            body["tagId"] = tag_id
        books = (await call(LIST_BOOKS, without_empty(body))).get("books", [])
        books = [book for book in books if not min_rating or book.get("rating", 0) >= min_rating]
        if not books:
            return await nothing_found(call, search, "books")
        with_review = len(books) <= REVIEWS_UP_TO
        return f"{count(books, 'book')}:\n" + format_list([book_line(book, with_review) for book in books])

    @answers_unavailable
    async def add_to_wishlist(
        ctx: RunContext[Deps], title: str, igdb_id: int | None = None, device: Device | None = None
    ) -> str:
        """Add a game to the user's Trove wishlist, matched to its IGDB entry.

        Call it with the title. If several games could be meant (remakes, editions), it lists
        them and adds nothing: unless the user's words already settle it (a year, "the remake"),
        ask which, then call again with that game's igdb_id. A game already in Trove isn't added.

        Args:
            title: the game's title, as the user said it.
            igdb_id: the game chosen from a list this tool returned.
            device: the device the user wants it for (pc, ps5 or switch2), only if they said.
        """
        candidates = (await call(SEARCH_CATALOG, {"query": title})).get("games", [])
        chosen = choose(candidates, title, igdb_id)
        if not chosen:
            if not candidates:
                return f"IGDB has no game called {title!r}. Check the title with the user."
            in_trove = {game["title"].casefold(): game for game in await find_games(call)}
            lines = [catalog_line(game, in_trove.get(game["title"].casefold())) for game in candidates[:MAX_CANDIDATES]]
            return ("Several games could be meant; nothing was added. Ask the user which (without the igdb_ids),"
                    " then call again with its igdb_id:\n" + format_list(lines))
        existing = exact_title(await find_games(call, chosen["title"]), chosen["title"])
        if existing:
            return f"{existing['title']} is already in Trove ({existing.get('status', 'played')}). Nothing was added."
        body = without_empty({"title": chosen["title"], "status": "wishlist", "platform": device})
        game = (await call(CREATE_GAME, body))["game"]
        message = f"Added {chosen['title']}{year(chosen)} to your Trove wishlist."
        try:
            await call(LINK_GAME, {"videoGameId": game["id"], "igdbId": chosen["igdbId"]})
        except httpx.HTTPError:
            message += " Trove will match it to IGDB itself on its next check."
        await notify(message)
        return message

    return FunctionToolset([
        Tool(list_games), Tool(game_deals), Tool(game_picks), Tool(game_details), Tool(list_books),
        Tool(add_to_wishlist),
    ])


def answers_unavailable(tool):
    """Tells the model Trove is unreachable, instead of failing the turn."""

    @functools.wraps(tool)
    async def guarded(*args, **kwargs) -> str:
        try:
            return await tool(*args, **kwargs)
        except (httpx.HTTPError, ValueError) as exc:
            return f"Trove is unavailable ({type(exc).__name__}). Tell the user."

    return guarded


async def find_games(call: Call, search: str | None = None, status: str | None = None) -> list[dict]:
    response = await call(LIST_GAMES, without_empty({"search": search, "status": status}))
    return response.get("games", [])


def only_match(games: Sequence[dict], title: str) -> dict | None:
    """The game meant: the only result, or the one whose title is exactly what was said."""
    if len(games) == 1:
        return games[0]
    return exact_title(games, title)


def exact_title(items: Sequence[dict], title: str) -> dict | None:
    return next((item for item in items if item["title"].casefold() == title.casefold()), None)


def choose(candidates: Sequence[dict], title: str, igdb_id: int | None) -> dict | None:
    """The IGDB game meant: the one picked, the only one, or the only one with exactly that title."""
    if igdb_id is not None:
        return next((game for game in candidates if int(game["igdbId"]) == igdb_id), None)
    exact = [game for game in candidates if game["title"].casefold() == title.casefold()]
    if len(exact) == 1:
        return exact[0]
    return candidates[0] if len(candidates) == 1 else None


def catalog_line(game: dict, in_trove: dict | None = None) -> str:
    """An IGDB game to choose from, noting a game of that title already in Trove."""
    platforms = ", ".join(DEVICES.get(p, p) for p in game.get("platforms", []))
    details = "; ".join(filter(None, [str(game["year"]) if game.get("year") else "unreleased", platforms]))
    line = f"{game['title']} ({details}), igdb_id {game['igdbId']}"
    return line + (f", already in Trove ({in_trove.get('status', 'played')})" if in_trove else "")


async def nothing_found(call: Call, search: str | None, kind: str) -> str:
    """No results; suggest close titles, since a spoken or misspelt title misses a substring search."""
    if not search:
        return f"No {kind} match."
    method = LIST_GAMES if kind == "games" else LIST_BOOKS
    items = (await call(method, {})).get(kind, [])
    titles = {item["title"].casefold(): item for item in items}
    close = difflib.get_close_matches(search.casefold(), titles, n=3, cutoff=CLOSE_MATCH)
    if not close:
        return f"No {kind} match {search!r} in Trove."
    line = game_line if kind == "games" else book_line
    return f"Nothing matches {search!r} exactly. Closest:\n" + format_list([line(titles[t]) for t in close])


def game_line(game: dict) -> str:
    details = [
        game.get("status", "played"),
        DEVICES.get(game.get("platform", "")),
        f"rated {game['rating']}/5" if game.get("rating") else None,
        "played " + ", ".join(map(str, game["yearsPlayed"])) if game.get("yearsPlayed") else None,
        f"sale alert below ₹{game['targetPriceInr']:,}" if game.get("targetPriceInr") else None,
    ]
    studio = f" ({game['studio']})" if game.get("studio") else ""
    return f"{game['title']}{studio}: " + ", ".join(filter(None, details))


def book_line(book: dict, with_review: bool = False) -> str:
    details = [
        f"rated {book['rating']}/5" if book.get("rating") else None,
        "read " + ", ".join(map(str, book["yearsRead"])) if book.get("yearsRead") else None,
        ", ".join(tag["name"] for tag in book.get("tags", [])) or None,
    ]
    line = f"{book['title']} by {book['author']}: " + ", ".join(filter(None, details))
    review = (book.get("review") or "").strip()
    if with_review and review:
        line += f'. Review: "{review[:REVIEW_CHARS]}"'
    return line


def prices(insights: dict) -> list[str]:
    """The current price in each store; the last price run is today's."""
    rate = insights.get("usdToInr", 0)
    lines = []
    for listing in insights.get("listings", []):
        if listing.get("isSearchLink") or not listing.get("history"):
            lines.append(f"- {store(listing)}: no price yet")
            continue
        now = listing["history"][-1]
        lowest = listing.get("lowestMinor")
        line = f"- {store(listing)}: {sale(now, listing['currency'], rate)}"
        if lowest and int(lowest) < int(now["finalMinor"]):
            line += f"; lowest seen {money(lowest, listing['currency'], rate)}"
        lines.append(line)
    return ["Prices now:", *lines] if lines else ["No store prices yet."]


def verdict(insights: dict) -> list[str]:
    found = insights.get("verdict")
    if not found:
        return []
    devices = [
        f"- {DEVICES.get(d['device'], d['device'])}: {d['rating']}" + (f" ({d['expect']})" if d.get("expect") else "")
        for d in found.get("devices", [])
    ]
    return [f"Where to play: {found['summary']}", *devices]


def sale(price: dict, currency: str, rate: float) -> str:
    """A price, with the discount and end date when it's on sale."""
    now = money(price["finalMinor"], currency, rate)
    if not price.get("discountPct"):
        return now
    text = f"{now}, {price['discountPct']}% off (was {money(price['baseMinor'], currency, 0)})"
    if price.get("lowest"):
        text += ", the lowest Trove has seen"
    if price.get("saleEndsAt"):
        text += f", until {price['saleEndsAt'][:10]}"
    return text


def money(minor: str | int, currency: str, usd_to_inr: float) -> str:
    """Prices come in minor units; US eShop prices also get a rupee estimate."""
    amount = int(minor) / 100
    if currency == "INR":
        return f"₹{amount:,.0f}"
    if currency == "USD":
        return f"${amount:,.2f}" + (f" (about ₹{amount * usd_to_inr:,.0f})" if usd_to_inr else "")
    return f"{amount:,.2f} {currency}"


def store(listing: dict) -> str:
    name = STORES.get(listing["store"], listing["store"])
    return f"{name} ({listing['edition']})" if listing.get("edition") else name


def year(pick: dict) -> str:
    return f" ({pick['year']})" if pick.get("year") else ""


def format_list(lines: Sequence[str]) -> str:
    shown = "\n".join(f"- {line}" for line in lines[:MAX_ITEMS])
    more = len(lines) - MAX_ITEMS
    return shown + (f"\n…and {more} more; narrow it down." if more > 0 else "")


def same_name(a: str, b: str) -> bool:
    """Tag names compared loosely: "scifi" is "Sci-fi"."""
    return [c for c in a.casefold() if c.isalnum()] == [c for c in b.casefold() if c.isalnum()]


def count(items: Sequence, noun: str) -> str:
    return f"{len(items)} {noun}" + ("" if len(items) == 1 else "s")


def without_empty(body: dict) -> dict:
    return {key: value for key, value in body.items() if value is not None}
