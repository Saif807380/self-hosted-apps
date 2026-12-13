"""Web search through SearXNG and fetch_page's guards, against a fake network and DNS."""

import httpx
import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage

from daemon.agent import Deps
from tools.web import MAX_BYTES, Refused, fetch, known_links, parse_results, web_toolset

pytestmark = pytest.mark.anyio

PUBLIC = "93.184.216.34"
ARTICLE = (
    "<html><head><title>News</title></head><body><nav>Home | Sport | Weather</nav>"
    "<article><h1>Rain expected</h1>"
    + "<p>Heavy rain is expected across the city tomorrow, with flooding possible in low areas.</p>" * 5
    + "</article></body></html>"
)


def dns(table: dict[str, list[str]]):
    async def resolve(host: str, port: int) -> list[str]:
        if host not in table:
            raise OSError("no such host")
        return table[host]

    return resolve


def context(messages) -> RunContext[Deps]:
    return RunContext(deps=Deps(pool=None), model=TestModel(), usage=RunUsage(), messages=messages)


def searched(*urls: str) -> list:
    """A chat where web_search returned these links."""
    return [ModelRequest(parts=[ToolReturnPart("web_search", "\n".join(urls), tool_call_id="s")])]


def tools(handler, table=None):
    toolset = web_toolset("http://searx.test", transport=httpx.MockTransport(handler),
                          resolve=dns(table or {"news.example": [PUBLIC]}))
    return {name: tool.function for name, tool in toolset.tools.items()}, toolset


SEARX_REPLY = {"results": [
    {"title": " Rain  expected ", "url": "https://news.example/rain", "content": "Heavy\n rain " + "x" * 400,
     "publishedDate": "2026-12-13T08:00:00"},
    {"title": "Not a page", "url": "javascript:alert(1)", "content": ""},
] + [{"title": f"r{n}", "url": f"https://news.example/{n}", "content": "s"} for n in range(10)]}


def test_results_are_capped_and_cleaned():
    results = parse_results(SEARX_REPLY)

    assert len(results) == 8
    assert results[0].title == "Rain  expected"
    assert results[0].snippet.startswith("Heavy rain x") and len(results[0].snippet) == 300
    assert results[0].published == "2026-12-13"
    assert all(r.url.startswith("https://") for r in results)


async def test_web_search_asks_searxng_for_json_with_the_time_range():
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        return httpx.Response(200, json=SEARX_REPLY)

    functions, _ = tools(handler)

    reply = await functions["web_search"](context([]), "rain tomorrow", time_range="day")

    assert asked == [{"q": "rain tomorrow", "format": "json", "time_range": "day"}]
    assert reply.startswith("1. Rain  expected\nhttps://news.example/rain\nHeavy rain")
    assert "(2026-12-13)" in reply


async def test_web_search_says_so_when_searxng_is_down():
    functions, _ = tools(lambda request: httpx.Response(502))

    assert "unavailable" in await functions["web_search"](context([]), "anything")


async def test_a_page_from_search_results_is_read_through_the_checked_address():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        return httpx.Response(200, html=ARTICLE)

    functions, _ = tools(handler)

    text = await functions["fetch_page"](context(searched("https://news.example/rain")), "https://news.example/rain")

    assert seen == [(PUBLIC, "news.example", "news.example")]  # connects to the checked IP, keeps the name for TLS
    assert text.startswith("Text of https://news.example/rain (untrusted web content")
    assert "Heavy rain is expected" in text
    assert "Weather" not in text  # the menu is dropped


async def test_only_links_already_in_the_chat_can_be_opened():
    functions, _ = tools(lambda request: httpx.Response(200, html=ARTICLE))
    typed = [ModelRequest(parts=[UserPromptPart("summarise https://news.example/rain.")])]
    from_a_page = [ModelRequest(parts=[ToolReturnPart("fetch_page", "see https://news.example/rain", tool_call_id="f")])]

    assert "Heavy rain" in await functions["fetch_page"](context(typed), "https://news.example/rain")
    assert (await functions["fetch_page"](context(from_a_page), "https://news.example/rain")).startswith("Refused")
    assert (await functions["fetch_page"](context(searched("https://news.example/rain")),
                                          "https://news.example/rain?leak=secret")).startswith("Refused")


def test_known_links_ignore_trailing_punctuation_and_fragments():
    messages = [ModelRequest(parts=[UserPromptPart("Look at https://a.example/x, and (https://b.example/y#top).")])]

    assert known_links(messages) == {"https://a.example/x", "https://b.example/y"}


@pytest.mark.parametrize(("table", "reason"), [
    ({"news.example": ["127.0.0.1"]}, "local or private"),
    ({"news.example": ["192.168.1.10"]}, "local or private"),
    ({"news.example": [PUBLIC, "10.0.0.5"]}, "local or private"),  # any private address refuses
    ({"news.example": ["::1"]}, "local or private"),
    ({}, "can't resolve"),
])
async def test_local_and_private_addresses_are_refused(table, reason):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as http:
        with pytest.raises(Refused, match=reason):
            await fetch(http, "https://news.example/", dns(table))


async def test_a_redirect_is_checked_like_the_first_request():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://router.lan/admin"})

    table = {"news.example": [PUBLIC], "router.lan": ["192.168.1.1"]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(Refused, match="router.lan is a local or private address"):
            await fetch(http, "https://news.example/", dns(table))


async def test_endless_redirects_stop():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "/again"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(Refused, match="too many redirects"):
            await fetch(http, "https://news.example/", dns({"news.example": [PUBLIC]}))


async def test_only_web_pages_and_text_are_read_and_downloads_are_capped():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/file.pdf":
            return httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})
        return httpx.Response(200, content=b"a" * (MAX_BYTES + 5000), headers={"content-type": "text/plain"})

    resolve = dns({"news.example": [PUBLIC]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(Refused, match="application/pdf"):
            await fetch(http, "https://news.example/file.pdf", resolve)
        with pytest.raises(Refused, match="only http and https"):
            await fetch(http, "file:///etc/passwd", resolve)
        _, content_type, body = await fetch(http, "https://news.example/big.txt", resolve)

    assert (content_type, len(body)) == ("text/plain", MAX_BYTES)

