"""Questions about the machine and its apps, from Beszel (PRD FR-8.3). Read-only.

Beszel's hub is PocketBase on 127.0.0.1:8090 with AUTO_LOGIN, so every request is
signed in and no credentials are needed. One system ("cachyos"); containers carry
their app in their name (compose_* Streamcloud, infra_* Trove, kortex-* Kortex).
Field names are Beszel 0.19's (internal/entities/system/system.go): memory and disk
in GB, container memory in MB, bandwidth in bytes per second.
"""

import functools
import os
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from statistics import mean
from typing import Literal

import httpx
from pydantic_ai import RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from daemon.agent import Deps

BESZEL_URL = os.environ.get("KORTEX_BESZEL_URL", "http://127.0.0.1:8090")
TIMEOUT = 10
TOP_CONTAINERS = 5
MAX_HOURS = 24 * 30

App = Literal["streamcloud", "trove", "kortex"]
# Which app a container or service belongs to, by name prefix.
APPS: dict[str, tuple[str, ...]] = {
    "streamcloud": ("compose_", "jellyfin", "radarr", "sonarr", "prowlarr", "bazarr", "proton.VPN"),
    "trove": ("infra_", "trove-"),
    "kortex": ("kortex-",),
}
# How long Beszel keeps each resolution: (record type, hours it covers).
RESOLUTIONS = (("1m", 1), ("10m", 12), ("20m", 24), ("120m", 24 * 7), ("480m", MAX_HOURS))
SERVICE_STATES = ("active", "inactive", "failed", "activating", "deactivating", "reloading")


def beszel_toolset(base_url: str = BESZEL_URL, *, transport: httpx.AsyncBaseTransport | None = None) -> FunctionToolset[Deps]:
    """`transport` is for tests: a fake Beszel."""

    async def records(collection: str, **query) -> list[dict]:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT) as http:
            response = await http.get(f"{base_url}/api/collections/{collection}/records",
                                      params={"perPage": 500, **query})
            response.raise_for_status()
            return response.json().get("items", [])

    @answers_unavailable
    async def system_status(ctx: RunContext[Deps], app: App | None = None) -> str:
        """The computer right now: CPU, memory, disk, temperatures, battery and network, plus each
        container's and service's memory and CPU, grouped by app (Streamcloud, Trove, Kortex).

        Args:
            app: only this app's containers and services.
        """
        [system] = (await records("systems"))[:1] or [None]
        if not system:
            return "Beszel isn't monitoring any system."
        latest = await records("system_stats", filter="type='1m'", sort="-created", perPage=1)
        containers = await records("containers", sort="-memory")
        services = await records("systemd_services", sort="-memory")
        alerts = await records("alerts", filter="triggered=true")
        lines = [] if app else machine_lines(system, latest[0]["stats"] if latest else {})
        lines += group_lines(containers, services, app)
        if alerts:
            lines.append("Alerts firing: " + ", ".join(alert["name"] for alert in alerts))
        return "\n".join(lines)

    @answers_unavailable
    async def system_history(ctx: RunContext[Deps], hours: int = 24) -> str:
        """Averages and peaks over the past hours (up to 30 days), with when each peak was: CPU,
        memory, CPU temperature, network and disk growth, and the heaviest containers.

        Args:
            hours: how far back to look, e.g. 1, 24 for "today", 168 for "this week".
        """
        hours = min(max(hours, 1), MAX_HOURS)
        kind = next(kind for kind, covers in RESOLUTIONS if hours <= covers)
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        window = f"type='{kind}' && created>='{since}'"
        stats = await records("system_stats", filter=window, sort="created")
        if not stats:
            return "Beszel has no history for that period yet."
        containers = await records("container_stats", filter=window, sort="created")
        recent = [] if kind == "1m" else await records("system_stats", filter="type='1m'", sort="created")
        caveat = "" if kind == "1m" else " Temperatures are averages, so brief spikes don't show in them."
        header = (f"The past {hours} h, from {len(stats)} readings ({kind} each). CPU, memory and network"
                  f" peaks are the highest moment.{caveat}")
        return "\n".join([header, *history_lines(stats, hours), *recent_spike(recent), *container_history(containers)])

    return FunctionToolset([Tool(system_status), Tool(system_history)])


def answers_unavailable(tool):
    """Tells the model Beszel is unreachable, instead of failing the turn."""

    @functools.wraps(tool)
    async def guarded(*args, **kwargs) -> str:
        try:
            return await tool(*args, **kwargs)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            return f"Beszel is unavailable ({type(exc).__name__}). Tell the user."

    return guarded


def machine_lines(system: dict, stats: dict) -> list[str]:
    info = system.get("info", {})
    lines = [
        f"{system['name']} has been up {duration(info.get('u', 0))}." if system.get("status") == "up"
        else f"{system['name']} is {system.get('status', 'unknown')} in Beszel; these are its last readings.",
        f"CPU {stats.get('cpu', info.get('cpu', 0)):.0f}%, load {', '.join(f'{n:.2f}' for n in stats.get('la', []))}. "
        f"Memory {stats.get('mu', 0):.1f} of {stats.get('m', 0):.1f} GB used ({stats.get('mp', 0):.0f}%)"
        + (f", swap {stats['su']:.1f} of {stats['s']:.1f} GB" if stats.get("s") else "") + ". "
        f"Disk {stats.get('du', 0):.0f} of {stats.get('d', 0):.0f} GB used ({stats.get('dp', 0):.0f}%).",
    ]
    temperatures = temperature_text(stats.get("t", {}))
    if temperatures:
        lines.append(f"Temperatures: {temperatures}.")
    down, up = (stats.get("b") or [0, 0])[1], (stats.get("b") or [0, 0])[0]
    extra = f"Network: {rate(down)} down, {rate(up)} up."
    if stats.get("bat"):
        extra += f" Battery {stats['bat'][0]}%."
    lines.append(extra)
    return lines


def group_lines(containers: Sequence[dict], services: Sequence[dict], only: str | None) -> list[str]:
    """Containers and services by app, heaviest first."""
    groups: dict[str, list[tuple[str, bool]]] = {}
    for container in containers:
        running = container.get("status", "").startswith("Up")
        groups.setdefault(app_of(container["name"]), []).append((container_text(container), running))
    for service in services:
        groups.setdefault(app_of(service["name"]), []).append((service_text(service), service.get("state") == 0))
    names = [only] if only else [*APPS, "other"]
    return [group_line(name, groups[name]) for name in names if groups.get(name)] or \
        [f"Beszel sees nothing of {only}'s."]


def group_line(app: str, members: Sequence[tuple[str, bool]]) -> str:
    """e.g. "Streamcloud (11 running, 1 NOT running): ..."."""
    stopped = sum(not running for _, running in members)
    count = f"{len(members) - stopped} running" + (f", {stopped} NOT running" if stopped else "")
    return f"{app.capitalize()} ({count}): " + "; ".join(text for text, _ in members)


def container_text(container: dict) -> str:
    text = f"{container['name']} {container.get('memory', 0):.0f} MB, {container.get('cpu', 0):.1f}% CPU"
    status = container.get("status", "")
    return text if status.startswith("Up") else f"{text} ({status or 'not running'})"


def service_text(service: dict) -> str:
    state = SERVICE_STATES[service["state"]] if service.get("state", 0) < len(SERVICE_STATES) else "unknown"
    text = f"{service['name']} (service) {service.get('memory', 0) / 1e6:.0f} MB, {service.get('cpu', 0):.1f}% CPU"
    return text if state == "active" else f"{text}, {state.upper()}"


def history_lines(stats: Sequence[dict], hours: int) -> list[str]:
    rows = [(record["created"], record["stats"]) for record in stats]
    when = functools.partial(moment, days=hours > 24)
    cpu_at, cpu = peak(rows, lambda s: max(s.get("cpu", 0), s.get("cpum", 0)))
    mem_at, mem = peak(rows, lambda s: max(s.get("mu", 0), s.get("mm", 0)))
    lines = [
        f"- CPU: average {mean(s.get('cpu', 0) for _, s in rows):.0f}%, peak {cpu:.0f}% at {when(cpu_at)}",
        f"- Memory: average {mean(s.get('mp', 0) for _, s in rows):.0f}% used, peak {mem:.1f} of "
        f"{rows[-1][1].get('m', 0):.1f} GB at {when(mem_at)}",
    ]
    hot_at, hot = peak(rows, lambda s: cpu_temperature(s.get("t", {})) or 0)
    if hot:
        lines.append(f"- CPU temperature: highest {hot:.0f} °C at {when(hot_at)}")
    down_at, down = peak(rows, lambda s: max((s.get("b") or [0, 0])[1], (s.get("bm") or [0, 0])[1]))
    lines.append(f"- Network: average {rate(mean((s.get('b') or [0, 0])[1] for _, s in rows))} down, "
                 f"peak {rate(down)} at {when(down_at)}")
    used = [s.get("du", 0) for _, s in rows]
    low_at, low = min(((at, s.get("du", 0)) for at, s in rows), key=lambda row: row[1])
    high_at, high = peak(rows, lambda s: s.get("du", 0))
    lines.append(f"- Disk used: {used[0]:.0f} GB at the start, {used[-1]:.0f} GB now ({used[-1] - used[0]:+.1f} GB); "
                 f"lowest {low:.0f} GB at {when(low_at)}, highest {high:.0f} GB at {when(high_at)}")
    return lines


def recent_spike(minutes: Sequence[dict]) -> list[str]:
    """The hottest per-minute CPU reading of the past hour, which averages smooth away."""
    if not minutes:
        return []
    at, hot = peak([(r["created"], r["stats"]) for r in minutes], lambda s: cpu_temperature(s.get("t", {})) or 0)
    return [f"- CPU temperature, per minute over the last hour only: highest {hot:.0f} °C at {moment(at, False)}"] if hot else []


def container_history(records: Sequence[dict]) -> list[str]:
    """The containers with the highest average CPU and memory over the period."""
    usage: dict[str, list[tuple[float, float]]] = {}
    for record in records:
        for container in record.get("stats", []):
            usage.setdefault(container["n"], []).append((container.get("c", 0), container.get("m", 0)))
    if not usage:
        return []
    averages = {name: (mean(c for c, _ in rows), mean(m for _, m in rows), max(m for _, m in rows))
                for name, rows in usage.items()}
    by_memory = sorted(averages.items(), key=lambda item: -item[1][1])[:TOP_CONTAINERS]
    by_cpu = sorted(averages.items(), key=lambda item: -item[1][0])[:TOP_CONTAINERS]
    return [
        "- Containers by memory (average, peak): " + "; ".join(
            f"{name} ({app_of(name)}) {avg:.0f} MB, {top:.0f} MB" for name, (_, avg, top) in by_memory),
        "- Containers by CPU (average): " + "; ".join(
            f"{name} ({app_of(name)}) {cpu:.1f}%" for name, (cpu, _, _) in by_cpu),
    ]


def peak(rows: Sequence[tuple[str, dict]], value) -> tuple[str, float]:
    created, stats = max(rows, key=lambda row: value(row[1]))
    return created, value(stats)


def temperature_text(sensors: dict[str, float]) -> str:
    parts = [
        ("CPU", cpu_temperature(sensors)),
        ("GPU", max((v for k, v in sensors.items() if "gpu" in k.lower() or "geforce" in k.lower() or "radeon" in k.lower()), default=None)),
        ("SSD", max((v for k, v in sensors.items() if k.startswith("nvme")), default=None)),
    ]
    return ", ".join(f"{name} {value:.0f} °C" for name, value in parts if value is not None)


def cpu_temperature(sensors: dict[str, float]) -> float | None:
    """The CPU package, or its hottest core."""
    return max((v for k, v in sensors.items() if k.startswith(("coretemp", "k10temp"))), default=None)


def app_of(name: str) -> str:
    return next((app for app, prefixes in APPS.items() if name.startswith(prefixes)), "other")


def moment(created: str, days: bool) -> str:
    """A record's time, local: "14:20", or "Sat 14:20" when the period spans days."""
    local = datetime.fromisoformat(created.replace(" ", "T")).astimezone()
    return local.strftime("%a %H:%M" if days else "%H:%M")


def rate(bytes_per_second: float) -> str:
    return f"{bytes_per_second / 1e6:.1f} MB/s"


def duration(seconds: int) -> str:
    days, rest = divmod(int(seconds), 86_400)
    hours = rest // 3600
    return f"{days} d {hours} h" if days else f"{hours} h {rest % 3600 // 60} min"
