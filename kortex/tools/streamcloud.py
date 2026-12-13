"""Films and series through Streamcloud's Seerr (PRD FR-8.2): search, request, follow downloads.

Seerr is the one door: it searches TMDB, sends requests to Radarr and Sonarr, follows
their download queues and sees what Jellyfin has, so one admin API key covers it all.
Download progress is the exception: Seerr copies it from Radarr, which copies it from
qBittorrent, each about once a minute, so it runs up to two minutes behind (0% for a
download that's well under way). Progress is read from qBittorrent itself, whose WebUI
lets localhost in without a login, by the torrent hash Seerr gives; Seerr's copy is the
fallback.

A request always waits for the user's approval. Its card is written from Seerr's own
details for the chosen TMDB id, not from the model's words, so a wrong pick shows
before anything downloads.
"""

import asyncio
import difflib
import functools
import logging
import os
from datetime import datetime
from collections.abc import Sequence
from typing import Literal
from urllib.parse import quote

import httpx
from pydantic_ai import ApprovalRequired, RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from daemon.agent import Deps

log = logging.getLogger(__name__)

SEERR_URL = os.environ.get("KORTEX_SEERR_URL", "http://127.0.0.1:5055/api/v1")
QBITTORRENT_URL = os.environ.get("KORTEX_QBITTORRENT_URL", "http://127.0.0.1:8080")
QBITTORRENT_TIMEOUT = 5
NO_ETA = 8_640_000  # qBittorrent's "unknown" time left
TIMEOUT = 15
MAX_RESULTS = 5
MAX_REQUESTS = 10
OVERVIEW_CHARS = 160
CLOSE_MATCH = 0.5

# Seerr's media status: where a title stands in the library.
LIBRARY = {
    2: "requested, waiting",
    3: "requested, being downloaded or searched for",
    4: "partly in Jellyfin",
    5: "in Jellyfin",
    6: "blocklisted",
    7: "was in Jellyfin, since deleted",
}
TAKEN = {2, 3, 4, 5}  # already requested or in the library: don't request again
# qBittorrent's torrent states, in words; any state not here is a downloading one.
TORRENT_STATES = {
    "stalledDL": "stalled, no peers sending",
    "metaDL": "fetching the torrent's details",
    "pausedDL": "paused", "stoppedDL": "paused",
    "queuedDL": "queued in qBittorrent",
    "checkingDL": "being checked", "checkingResumeData": "being checked",
    "error": "failed in qBittorrent", "missingFiles": "missing its files in qBittorrent",
}
SEEDING = {"uploading", "stalledUP", "pausedUP", "stoppedUP", "queuedUP", "forcedUP", "checkingUP"}
# Seerr's request status.
REQUEST = {1: "waiting for approval in Seerr", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}

Kind = Literal["movie", "tv"]


def streamcloud_toolset(
    base_url: str = SEERR_URL,
    api_key: str | None = None,
    *,
    qbittorrent_url: str = QBITTORRENT_URL,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FunctionToolset[Deps]:
    """`api_key` defaults to KORTEX_SEERR_API_KEY; `transport` is for tests: a fake Seerr and qBittorrent."""
    api_key = api_key if api_key is not None else os.environ.get("KORTEX_SEERR_API_KEY", "")

    async def call(method: str, path: str, body: dict | None = None) -> dict:
        if not api_key:
            raise NotSetUp
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT, headers={"X-Api-Key": api_key}) as http:
            for attempt in (1, 2):  # Seerr's own TMDB lookups fail now and then; once more usually works
                response = await http.request(method, f"{base_url}{path}", json=body)
                if response.status_code < 500 or attempt == 2:
                    response.raise_for_status()
                    return response.json()
        raise AssertionError("unreachable")

    async def details(tmdb_id: int, kind: Kind) -> dict:
        return await call("GET", f"/{kind}/{tmdb_id}")

    async def torrents(hashes: set[str]) -> dict[str, dict]:
        """qBittorrent's live view of these torrents by hash; empty if it can't be reached."""
        if not hashes:
            return {}
        try:
            async with httpx.AsyncClient(transport=transport, timeout=QBITTORRENT_TIMEOUT) as http:
                response = await http.get(f"{qbittorrent_url}/api/v2/torrents/info",
                                          params={"hashes": "|".join(sorted(h.lower() for h in hashes))})
                response.raise_for_status()
                return {torrent["hash"].upper(): torrent for torrent in response.json()}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("qBittorrent unavailable (%s); using Seerr's download progress", type(exc).__name__)
            return {}

    @answers_unavailable
    async def search_titles(
        ctx: RunContext[Deps], query: str, kind: Kind | None = None, year: int | None = None
    ) -> str:
        """Find a film or series, and whether it's already in the library or requested.

        Returns up to 5 matches, most relevant first, each with its tmdb_id.

        Args:
            query: the title, as the user said it, without words like "the film".
            kind: "movie" or "tv", if the user said which.
            year: the release year, if the user said it.
        """
        found = await call("GET", f"/search?query={quote(query, safe='')}&page=1")
        titles = [item for item in found.get("results", []) if item["mediaType"] in ("movie", "tv")]
        if not titles:
            return f"Nothing called {query!r} found."
        chosen = [item for item in titles
                  if (not kind or item["mediaType"] == kind) and (not year or released(item) == str(year))]
        note = "" if chosen else "None match that year or kind; all matches:\n"
        return note + "\n".join(f"- {search_line(item)}" for item in (chosen or titles)[:MAX_RESULTS])

    @answers_unavailable
    async def request_title(
        ctx: RunContext[Deps], tmdb_id: int, kind: Kind, seasons: list[int] | None = None
    ) -> str:
        """Request a film or series in Seerr, which downloads it into Jellyfin. The user approves
        each request on a card that shows Seerr's title for this tmdb_id.

        Args:
            tmdb_id: from search_titles.
            kind: "movie" or "tv", as search_titles gave it.
            seasons: for a series, the season numbers the user asked for; leave out for all.
        """
        item = await details(tmdb_id, kind)
        name = f"{title(item)} ({describe(item)})"
        media = item.get("mediaInfo") or {}
        if kind == "movie":
            if media.get("status") in TAKEN:
                return f"{name} is already {LIBRARY[media['status']]}. Nothing was requested."
            body = {"mediaType": "movie", "mediaId": tmdb_id}
            what = name
        else:
            wanted = wanted_seasons(item, seasons)
            if not wanted:
                return f"{name} has no such seasons. It has seasons 1 to {last_season(item)}."
            missing = [n for n in wanted if season_status(media, n) not in TAKEN]
            if not missing:
                return f"{name}: {seasons_text(wanted)} {'is' if len(wanted) == 1 else 'are'} already requested or in Jellyfin. Nothing was requested."
            body = {"mediaType": "tv", "mediaId": tmdb_id, "seasons": missing}
            what = f"{name}, {seasons_text(missing)} of {last_season(item)}"
        if not ctx.tool_call_approved:
            raise ApprovalRequired(metadata={"summary": f"Request {what} in Seerr?\n{overview(item)}"})
        request = await call("POST", "/request", body)
        return f"Requested {what}: {REQUEST.get(request.get('status'), 'sent')}. It downloads into Jellyfin."

    @answers_unavailable
    async def download_status(ctx: RunContext[Deps], title_words: str | None = None) -> str:
        """How the user's recent Seerr requests are going: waiting, downloading (with progress and
        time left), or in Jellyfin.

        Args:
            title_words: only requests for this title; leave out for all recent ones.
        """
        requests = (await call("GET", f"/request?take={MAX_REQUESTS}&skip=0&filter=all&sort=added")).get("results", [])
        if not requests:
            return "There are no requests in Seerr."
        items = await asyncio.gather(*(details(r["media"]["tmdbId"], r["type"]) for r in requests))
        live = await torrents({d["downloadId"].upper() for r in requests
                               for d in r["media"].get("downloadStatus") or [] if d.get("downloadId")})
        lines = [request_line(r, item, live) for r, item in zip(requests, items)]
        if title_words:
            lines = [line for line, item in zip(lines, items) if matches(title_words, title(item))]
            if not lines:
                return f"No recent request matches {title_words!r}."
        return "\n".join(f"- {line}" for line in lines)

    return FunctionToolset([
        Tool(search_titles), Tool(request_title), Tool(download_status),
    ])


class NotSetUp(Exception):
    """KORTEX_SEERR_API_KEY isn't set."""


def answers_unavailable(tool):
    """Tells the model Seerr is unreachable or not set up, instead of failing the turn."""

    @functools.wraps(tool)
    async def guarded(*args, **kwargs) -> str:
        try:
            return await tool(*args, **kwargs)
        except NotSetUp:
            return "Streamcloud isn't set up: KORTEX_SEERR_API_KEY is missing. Tell the user."
        except httpx.HTTPStatusError as exc:
            return f"Seerr answered {exc.response.status_code}. Tell the user it failed; don't retry."
        except (httpx.HTTPError, ValueError) as exc:
            return f"Seerr is unavailable ({type(exc).__name__}). Tell the user."

    return guarded


def search_line(item: dict) -> str:
    media = item.get("mediaInfo") or {}
    standing = LIBRARY.get(media.get("status"), "not requested")
    return (f"{title(item)} ({describe(item)}), tmdb_id {item['id']}, kind {item['mediaType']}: {standing}. "
            f"{overview(item)}")


def request_line(request: dict, item: dict, live: dict[str, dict]) -> str:
    """One request: where it stands, with progress while it downloads."""
    media = request["media"]
    name = f"{title(item)} ({describe(item)})"
    if request["type"] == "tv" and request.get("seasons"):
        name += ", " + seasons_text([s["seasonNumber"] for s in request["seasons"]])
    asked = f"requested {request['createdAt'][:10]}"
    downloads = media.get("downloadStatus") or []
    if downloads:
        return f"{name}, {asked}: {progress(downloads, live)}"
    if request["status"] in (1, 3, 4):
        return f"{name}, {asked}: {REQUEST[request['status']]}"
    standing = LIBRARY.get(media.get("status"), "approved")
    if media.get("status") in (2, 3):
        standing = "approved, nothing downloading yet (Radarr or Sonarr hasn't grabbed a release)"
    return f"{name}, {asked}: {standing}"


def progress(downloads: Sequence[dict], live: dict[str, dict]) -> str:
    """Live from qBittorrent when it has every torrent; otherwise Seerr's copy."""
    hashes = {d["downloadId"].upper() for d in downloads if d.get("downloadId")}
    if hashes and hashes <= live.keys():
        return torrent_progress([live[h] for h in hashes])
    return seerr_progress(downloads) + " (Seerr's figures, up to two minutes old)"


def torrent_progress(torrents: Sequence[dict]) -> str:
    """qBittorrent's view; a season pack is one torrent for many episodes."""
    size = sum(t["size"] for t in torrents)
    done = sum(t["progress"] * t["size"] for t in torrents)
    if all(t["state"] in SEEDING for t in torrents):
        return f"downloaded ({gigabytes(size)}); Radarr or Sonarr moves it into Jellyfin next"
    text = f"downloading, {percent(done, size)} of {gigabytes(size)}"
    speed = sum(t.get("dlspeed", 0) for t in torrents)
    if speed:
        text += f" at {speed / 1e6:.1f} MB/s"
    etas = [t["eta"] for t in torrents if 0 < t.get("eta", NO_ETA) < NO_ETA]
    if etas and speed:
        text += f", about {duration(max(etas))} left"
    states = sorted({TORRENT_STATES[t["state"]] for t in torrents if t["state"] in TORRENT_STATES})
    return text + (f" ({', '.join(states)})" if states else "")


def seerr_progress(downloads: Sequence[dict]) -> str:
    """Seerr's copy of the Radarr or Sonarr queue: one entry per file (per episode for series)."""
    size = sum(d.get("size", 0) for d in downloads)
    left = sum(d.get("sizeLeft", 0) for d in downloads)
    text = f"downloading, {percent(size - left, size)} of {gigabytes(size)}"
    if len(downloads) > 1:
        text += f" across {len(downloads)} files"
    finishing = [d["estimatedCompletionTime"] for d in downloads if d.get("estimatedCompletionTime")]
    if finishing:
        text += f", expected done around {datetime.fromisoformat(max(finishing)).astimezone():%H:%M}"
    stuck = {d["status"] for d in downloads if d.get("status") not in (None, "downloading", "queued", "completed")}
    if stuck:
        text += f" (status: {', '.join(sorted(stuck))})"
    return text


def wanted_seasons(item: dict, seasons: list[int] | None) -> list[int]:
    """The seasons asked for that exist; all of them (without specials) when none were named."""
    exist = [s["seasonNumber"] for s in item.get("seasons", []) if s["seasonNumber"] > 0]
    return [n for n in (seasons or exist) if n in exist]


def season_status(media: dict, number: int) -> int | None:
    return next((s["status"] for s in media.get("seasons", []) if s["seasonNumber"] == number), None)


def last_season(item: dict) -> int:
    return max((s["seasonNumber"] for s in item.get("seasons", [])), default=0)


def title(item: dict) -> str:
    return item.get("title") or item.get("name") or "Untitled"


def released(item: dict) -> str:
    return (item.get("releaseDate") or item.get("firstAirDate") or "")[:4]


def describe(item: dict) -> str:
    """e.g. "2021 film" or "2024 series"."""
    # Search results carry mediaType; details don't, but only films have a "title".
    is_film = item.get("mediaType", "movie" if "title" in item else "tv") == "movie"
    return f"{released(item) or 'unreleased'} {'film' if is_film else 'series'}"


def overview(item: dict) -> str:
    text = " ".join((item.get("overview") or "").split())
    return text if len(text) <= OVERVIEW_CHARS else text[:OVERVIEW_CHARS].rsplit(" ", 1)[0] + "…"


def seasons_text(numbers: Sequence[int]) -> str:
    return ("season " if len(numbers) == 1 else "seasons ") + span(numbers)


def span(numbers: Sequence[int]) -> str:
    """Season numbers, with runs joined: [1, 2, 3, 5] → "1–3, 5"."""
    runs: list[list[int]] = []
    for n in sorted(numbers):
        if runs and n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    return ", ".join(f"{run[0]}–{run[-1]}" if len(run) > 1 else str(run[0]) for run in runs)


def percent(done: float, size: float) -> str:
    return f"{100 * done / size:.0f}%" if size else "0%"


def duration(seconds: int) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


def gigabytes(size: int) -> str:
    return f"{size / 1e9:.1f} GB"


def matches(words: str, name: str) -> bool:
    words, name = words.casefold(), name.casefold()
    return words in name or difflib.SequenceMatcher(None, words, name).ratio() >= CLOSE_MATCH
