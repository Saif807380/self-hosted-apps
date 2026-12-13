"""The Streamcloud tools against a fake Seerr: search, approval-gated requests, download status."""

import json
from datetime import datetime

import httpx
import pytest
from pydantic_ai import ApprovalRequired, RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage

from daemon.agent import Deps
from tests.test_web import context
from tools.streamcloud import span, streamcloud_toolset

pytestmark = pytest.mark.anyio

DUNE = {"id": 438631, "mediaType": "movie", "title": "Dune", "releaseDate": "2021-09-15", "overview": "Paul goes to Arrakis."}
DUNE_1984 = {"id": 841, "mediaType": "movie", "title": "Dune", "releaseDate": "1984-12-14", "overview": "Spice."}
PROPHECY = {"id": 90228, "mediaType": "tv", "name": "Dune: Prophecy", "firstAirDate": "2024-11-17",
            "overview": "Sisters found an order.", "mediaInfo": {"status": 5}}
AGENT = {"id": 7, "mediaType": "person", "name": "Dune Agent"}
SEARCH = {"results": [DUNE, PROPHECY, AGENT, DUNE_1984]}

FILM = {"title": "Dune", "releaseDate": "2021-09-15", "overview": "Paul goes to Arrakis."}
SERIES = {"name": "Haikyu!!", "firstAirDate": "2014-04-06", "overview": "Volleyball.",
          "seasons": [{"seasonNumber": n} for n in range(5)],
          "mediaInfo": {"status": 3, "seasons": [{"seasonNumber": 1, "status": 3}, {"seasonNumber": 2, "status": 1}]}}


def fake_seerr(routes: dict, calls: list | None = None, api_key: str = "k"):
    """`routes` maps "METHOD /path" (query string included) to a reply: a dict, a list or an
    httpx.Response. Seerr's paths drop /api/v1; qBittorrent's keep /api/v2. A route left out
    is unreachable."""
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().removeprefix("/api/v1")
        body = json.loads(request.content) if request.content else None
        if calls is not None:
            calls.append((request.method, path, body, request.headers.get("X-Api-Key")))
        reply = routes.get(f"{request.method} {path}")
        if reply is None:
            raise httpx.ConnectError("unreachable")
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    toolset = streamcloud_toolset("http://seerr.test/api/v1", api_key, qbittorrent_url="http://qbit.test",
                                  transport=httpx.MockTransport(handler))
    return {name: tool.function for name, tool in toolset.tools.items()}


def approved() -> RunContext[Deps]:
    return RunContext(deps=Deps(pool=None), model=TestModel(), usage=RunUsage(), tool_call_approved=True)


async def test_search_drops_people_and_says_what_is_in_the_library():
    calls = []
    tools = fake_seerr({"GET /search?query=dune%20prophecy&page=1": SEARCH}, calls)

    answer = await tools["search_titles"](context([]), query="dune prophecy")

    assert calls[0][3] == "k"  # the admin key goes in X-Api-Key
    assert answer.splitlines() == [
        "- Dune (2021 film), tmdb_id 438631, kind movie: not requested. Paul goes to Arrakis.",
        "- Dune: Prophecy (2024 series), tmdb_id 90228, kind tv: in Jellyfin. Sisters found an order.",
        "- Dune (1984 film), tmdb_id 841, kind movie: not requested. Spice.",
    ]


async def test_search_filters_by_kind_and_year_or_says_none_matched():
    tools = fake_seerr({"GET /search?query=dune&page=1": SEARCH})

    assert (await tools["search_titles"](context([]), query="dune", year=1984)).startswith("- Dune (1984 film)")
    assert "Dune: Prophecy" in await tools["search_titles"](context([]), query="dune", kind="tv")
    fallback = await tools["search_titles"](context([]), query="dune", year=1999)
    assert fallback.startswith("None match that year or kind; all matches:\n- Dune (2021 film)")


async def test_a_film_request_waits_for_approval_with_seerrs_title_on_the_card():
    calls = []
    tools = fake_seerr({"GET /movie/438631": FILM}, calls)

    with pytest.raises(ApprovalRequired) as waiting:
        await tools["request_title"](context([]), tmdb_id=438631, kind="movie")

    assert waiting.value.metadata == {"summary": "Request Dune (2021 film) in Seerr?\nPaul goes to Arrakis."}
    assert [method for method, *_ in calls] == ["GET"]  # nothing requested yet


async def test_an_approved_film_request_is_sent():
    calls = []
    tools = fake_seerr({"GET /movie/438631": FILM, "POST /request": {"id": 9, "status": 2}}, calls)

    answer = await tools["request_title"](approved(), tmdb_id=438631, kind="movie")

    assert calls[-1][:3] == ("POST", "/request", {"mediaType": "movie", "mediaId": 438631})
    assert answer == "Requested Dune (2021 film): approved. It downloads into Jellyfin."


async def test_a_series_request_asks_only_for_seasons_not_already_requested():
    calls = []
    tools = fake_seerr({"GET /tv/60863": SERIES, "POST /request": {"status": 2}}, calls)

    with pytest.raises(ApprovalRequired) as waiting:
        await tools["request_title"](context([]), tmdb_id=60863, kind="tv")
    await tools["request_title"](approved(), tmdb_id=60863, kind="tv")

    assert waiting.value.metadata["summary"].startswith("Request Haikyu!! (2014 series), seasons 2–4 of 4 in Seerr?")
    assert calls[-1][:3] == ("POST", "/request", {"mediaType": "tv", "mediaId": 60863, "seasons": [2, 3, 4]})


async def test_titles_already_there_or_missing_seasons_are_never_requested():
    tools = fake_seerr({"GET /movie/1": FILM | {"mediaInfo": {"status": 5}}, "GET /tv/60863": SERIES})

    assert await tools["request_title"](context([]), tmdb_id=1, kind="movie") == \
        "Dune (2021 film) is already in Jellyfin. Nothing was requested."
    assert await tools["request_title"](context([]), tmdb_id=60863, kind="tv", seasons=[1]) == \
        "Haikyu!! (2014 series): season 1 is already requested or in Jellyfin. Nothing was requested."
    assert await tools["request_title"](context([]), tmdb_id=60863, kind="tv", seasons=[9]) == \
        "Haikyu!! (2014 series) has no such seasons. It has seasons 1 to 4."


async def test_download_status_shows_progress_and_where_each_request_stands():
    downloading = {"type": "movie", "status": 2, "createdAt": "2026-12-13T10:00:00Z", "media": {
        "tmdbId": 438631, "status": 3, "downloadStatus": [
            {"size": 4_000_000_000, "sizeLeft": 1_000_000_000, "status": "downloading", "downloadId": "ABC",
             "estimatedCompletionTime": "2026-12-13T12:30:00Z"}]}}
    stuck = {"type": "tv", "status": 2, "createdAt": "2026-10-18T19:42:15Z", "seasons": [{"seasonNumber": 1}],
             "media": {"tmdbId": 60863, "status": 3, "downloadStatus": []}}
    waiting = {"type": "movie", "status": 1, "createdAt": "2026-12-01T00:00:00Z", "media": {"tmdbId": 841, "status": 2}}
    tools = fake_seerr({
        "GET /request?take=10&skip=0&filter=all&sort=added": {"results": [downloading, stuck, waiting]},
        "GET /movie/438631": FILM, "GET /tv/60863": SERIES,
        "GET /movie/841": {"title": "Dune", "releaseDate": "1984-12-14"},
    })

    answer = await tools["download_status"](context([]))

    assert answer.splitlines() == [
        "- Dune (2021 film), requested 2026-12-13: downloading, 75% of 4.0 GB, expected done around "
        f"{datetime.fromisoformat('2026-12-13T12:30:00Z').astimezone():%H:%M}"
        " (Seerr's figures, up to two minutes old)",
        "- Haikyu!! (2014 series), season 1, requested 2026-10-18: approved, nothing downloading yet"
        " (Radarr or Sonarr hasn't grabbed a release)",
        "- Dune (1984 film), requested 2026-12-01: waiting for approval in Seerr",
    ]
    assert (await tools["download_status"](context([]), title_words="haikyu")).startswith("- Haikyu!!")


LIVE_DOWNLOAD = {"type": "movie", "status": 2, "createdAt": "2026-12-13T16:08:40Z", "media": {
    "tmdbId": 438631, "status": 3, "downloadStatus": [
        {"size": 4_000_000_000, "sizeLeft": 4_000_000_000, "status": "downloading", "downloadId": "ABC"}]}}
REQUESTS = "GET /request?take=10&skip=0&filter=all&sort=added"


def torrent(**fields) -> dict:
    return {"hash": "abc", "size": 4_000_000_000, "progress": 0.0, "dlspeed": 0, "eta": 8_640_000,
            "state": "downloading"} | fields


@pytest.mark.parametrize(("live", "says"), [
    (torrent(progress=0.152, dlspeed=2_600_000, eta=1560), "downloading, 15% of 4.0 GB at 2.6 MB/s, about 26 min left"),
    (torrent(progress=0.4, eta=7500, dlspeed=1_000_000), "downloading, 40% of 4.0 GB at 1.0 MB/s, about 2 h 5 min left"),
    (torrent(progress=0.3, state="stalledDL"), "downloading, 30% of 4.0 GB (stalled, no peers sending)"),
    (torrent(progress=1.0, state="stalledUP"), "downloaded (4.0 GB); Radarr or Sonarr moves it into Jellyfin next"),
])
async def test_progress_comes_live_from_qbittorrent_by_hash(live, says):
    """Seerr's copy lags (it still says 0% here); qBittorrent's is current."""
    calls = []
    tools = fake_seerr({REQUESTS: {"results": [LIVE_DOWNLOAD]}, "GET /movie/438631": FILM,
                        "GET /api/v2/torrents/info?hashes=abc": [live]}, calls)

    answer = await tools["download_status"](context([]))

    assert answer == f"- Dune (2021 film), requested 2026-12-13: {says}"
    assert calls[-1][3] is None  # qBittorrent gets no Seerr key


async def test_seerr_failing_once_is_retried():
    replies = iter([httpx.Response(500), httpx.Response(200, json={"results": [DUNE]})])
    toolset = streamcloud_toolset("http://seerr.test/api/v1", "k", transport=httpx.MockTransport(lambda r: next(replies)))

    answer = await toolset.tools["search_titles"].function(context([]), query="dune")

    assert answer.startswith("- Dune (2021 film)")


async def test_seerr_down_or_not_set_up_is_reported_not_raised():
    def down(request):
        raise httpx.ConnectError("refused")

    unset = fake_seerr({}, api_key="")
    toolset = streamcloud_toolset("http://seerr.test/api/v1", "k", transport=httpx.MockTransport(down))

    assert await unset["search_titles"](context([]), query="dune") == \
        "Streamcloud isn't set up: KORTEX_SEERR_API_KEY is missing. Tell the user."
    assert await toolset.tools["download_status"].function(context([])) == \
        "Seerr is unavailable (ConnectError). Tell the user."


def test_span_joins_runs_of_seasons():
    assert span([5, 1, 2, 3]) == "1–3, 5"
