"""The Beszel tools against a fake hub: what they ask PocketBase for and what the model reads."""

from datetime import datetime

import httpx
import pytest

from tests.test_web import context
from tools.beszel import app_of, beszel_toolset, duration

pytestmark = pytest.mark.anyio

SYSTEM = {"name": "cachyos", "status": "up", "info": {"u": 119_065, "cpu": 3.7}}
NOW = {"cpu": 3.7, "la": [0.89, 0.9, 0.84], "m": 15.3, "mu": 11.3, "mp": 74, "s": 15.3, "su": 8, "d": 462, "du": 212,
       "dp": 46, "b": [200_000, 2_600_000], "bat": [100, 2],
       "t": {"coretemp_package_id_0": 60, "coretemp_core_0": 55, "GeForce RTX 3050 Ti": 50.3, "nvme_composite": 38.9}}
CONTAINERS = [
    {"name": "compose_romm_1", "memory": 177.9, "cpu": 0.09, "status": "Up 28 hours"},
    {"name": "infra_backend_1", "memory": 15, "cpu": 0, "status": "Exited (1) 2 hours ago"},
    {"name": "kortex-postgres", "memory": 55.3, "cpu": 0.01, "status": "Up 2 days"},
]
SERVICES = [{"name": "jellyfin", "memory": 678_000_000, "cpu": 0.1, "state": 0},
            {"name": "radarr", "memory": 0, "cpu": 0, "state": 2}]


def fake_beszel(collections: dict, queries: list | None = None):
    """Each collection answers with its items; `queries` records the filter and sort asked for."""
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.split("/")[3]
        if queries is not None:
            queries.append((name, request.url.params.get("filter"), request.url.params.get("sort")))
        return httpx.Response(200, json={"items": collections.get(name, [])})

    toolset = beszel_toolset("http://beszel.test", transport=httpx.MockTransport(handler))
    return {name: tool.function for name, tool in toolset.tools.items()}


async def test_status_summarises_the_machine_and_groups_containers_and_services_by_app():
    tools = fake_beszel({"systems": [SYSTEM], "system_stats": [{"stats": NOW}], "containers": CONTAINERS,
                         "systemd_services": SERVICES, "alerts": [{"name": "SystemdFailed"}]})

    answer = await tools["system_status"](context([]))

    assert answer.splitlines() == [
        "cachyos has been up 1 d 9 h.",
        "CPU 4%, load 0.89, 0.90, 0.84. Memory 11.3 of 15.3 GB used (74%), swap 8.0 of 15.3 GB. "
        "Disk 212 of 462 GB used (46%).",
        "Temperatures: CPU 60 °C, GPU 50 °C, SSD 39 °C.",
        "Network: 2.6 MB/s down, 0.2 MB/s up. Battery 100%.",
        "Streamcloud (2 running, 1 NOT running): compose_romm_1 178 MB, 0.1% CPU; jellyfin (service) 678 MB, 0.1% CPU; "
        "radarr (service) 0 MB, 0.0% CPU, FAILED",
        "Trove (0 running, 1 NOT running): infra_backend_1 15 MB, 0.0% CPU (Exited (1) 2 hours ago)",
        "Kortex (1 running): kortex-postgres 55 MB, 0.0% CPU",
        "Alerts firing: SystemdFailed",
    ]


async def test_status_for_one_app_leaves_out_the_rest():
    tools = fake_beszel({"systems": [SYSTEM], "system_stats": [{"stats": NOW}], "containers": CONTAINERS})

    assert await tools["system_status"](context([]), app="kortex") == "Kortex (1 running): kortex-postgres 55 MB, 0.0% CPU"


@pytest.mark.parametrize(("hours", "kind"), [(1, "1m"), (6, "10m"), (24, "20m"), (72, "120m"), (9999, "480m")])
async def test_history_reads_the_finest_resolution_that_covers_the_period(hours, kind):
    queries = []
    tools = fake_beszel({}, queries)

    answer = await tools["system_history"](context([]), hours=hours)

    assert answer == "Beszel has no history for that period yet."
    name, query, sort = queries[0]
    assert name == "system_stats" and sort == "created"
    assert query.startswith(f"type='{kind}' && created>='")


async def test_history_gives_averages_peaks_and_when_they_were():
    stats = [
        {"created": "2026-12-13 08:00:00.000Z", "stats": {"cpu": 2, "cpum": 40, "mu": 9, "mm": 12.5, "mp": 60, "m": 15.3,
                                                         "du": 195, "b": [0, 1_000_000], "t": {"coretemp_package_id_0": 70}}},
        {"created": "2026-12-13 09:00:00.000Z", "stats": {"cpu": 4, "mu": 10, "mp": 70, "m": 15.3, "du": 211,
                                                         "b": [0, 3_000_000], "bm": [0, 9_000_000],
                                                         "t": {"coretemp_package_id_0": 55}}},
    ]
    containers = [{"stats": [{"n": "compose_romm_1", "c": 0.2, "m": 900}, {"n": "infra_redis_1", "c": 0.4, "m": 16}]},
                  {"stats": [{"n": "compose_romm_1", "c": 0.0, "m": 1300}]}]
    tools = fake_beszel({"system_stats": stats, "container_stats": containers})

    answer = (await tools["system_history"](context([]), hours=24)).splitlines()

    at = lambda created: f"{datetime.fromisoformat(created).astimezone():%H:%M}"
    assert answer[0].startswith("The past 24 h, from 2 readings (20m each).")
    assert answer[1:] == [
        f"- CPU: average 3%, peak 40% at {at('2026-12-13T08:00:00Z')}",
        f"- Memory: average 65% used, peak 12.5 of 15.3 GB at {at('2026-12-13T08:00:00Z')}",
        f"- CPU temperature: highest 70 °C at {at('2026-12-13T08:00:00Z')}",
        f"- Network: average 2.0 MB/s down, peak 9.0 MB/s at {at('2026-12-13T09:00:00Z')}",
        f"- Disk used: 195 GB at the start, 211 GB now (+16.0 GB); lowest 195 GB at {at('2026-12-13T08:00:00Z')}, "
        f"highest 211 GB at {at('2026-12-13T09:00:00Z')}",
        # The fake answers the per-minute query with the same two readings.
        f"- CPU temperature, per minute over the last hour only: highest 70 °C at {at('2026-12-13T08:00:00Z')}",
        "- Containers by memory (average, peak): compose_romm_1 (streamcloud) 1100 MB, 1300 MB; "
        "infra_redis_1 (trove) 16 MB, 16 MB",
        "- Containers by CPU (average): infra_redis_1 (trove) 0.4%; compose_romm_1 (streamcloud) 0.1%",
    ]


async def test_beszel_down_is_reported_not_raised():
    def down(request):
        raise httpx.ConnectError("refused")

    toolset = beszel_toolset("http://beszel.test", transport=httpx.MockTransport(down))

    assert await toolset.tools["system_status"].function(context([])) == \
        "Beszel is unavailable (ConnectError). Tell the user."


def test_names_belong_to_apps_and_durations_read_naturally():
    assert [app_of(n) for n in ("compose_seerr_1", "sonarr", "infra_ui_1", "kortex-searxng", "tailscaled")] == \
        ["streamcloud", "streamcloud", "trove", "kortex", "other"]
    assert duration(119_065) == "1 d 9 h"
    assert duration(3_900) == "1 h 5 min"
