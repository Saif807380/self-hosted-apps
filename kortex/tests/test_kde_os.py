"""The desktop controls and their safety tiers, against a fake command runner."""

import pytest
from pydantic_ai import ModelRetry

from daemon.safety import DESKTOP_TIERS, desktop_toolset
from tests.fakes import FakeRun, write_app
from tools.kde_os import Desktop, parse_nmcli, parse_volume, search_apps

pytestmark = pytest.mark.anyio


@pytest.fixture
def apps(tmp_path):
    system, user = tmp_path / "system", tmp_path / "user"
    write_app(system, "firefox", "Firefox", GenericName="Web Browser")
    write_app(system, "org.kde.kate", "Kate", GenericName="Text Editor")
    write_app(system, "org.kde.plasma.emojier", "Emoji Selector", Keywords="emoji;unicode;")
    write_app(system, "codium", "VSCodium", GenericName="Code Editor")
    write_app(system, "settings-helper", "Helper", NoDisplay="true")
    write_app(system, "org.kde.konsole", "Konsole")
    write_app(user, "org.kde.konsole", "Konsole", Hidden="true")  # the user hid it
    return [system, user]


def desktop(run: FakeRun, apps=()) -> Desktop:
    return Desktop(run=run, app_dirs=apps)


async def test_status_reads_every_control():
    status = await desktop(FakeRun()).status()

    assert status["audio"] == {"volume_percent": 75, "muted": False, "output": "Speaker"}
    assert status["brightness"] == {"LG Electronics LG ULTRAGEAR": 60}
    assert status["night_color_on"] is True
    assert status["wifi"] == {"on": True, "network": "Airtel_B301"}
    assert status["bluetooth"] == {"on": True, "connected": ["Keychron K2"]}
    assert status["media"] == {"status": "Paused", "title": "Artist - Song"}


async def test_status_survives_one_control_failing():
    status = await desktop(FakeRun(fail=["bluetoothctl"])).status()

    assert status["bluetooth"] == "unavailable"
    assert status["audio"]["volume_percent"] == 75


async def test_brightness_converts_percent_to_each_displays_scale():
    run = FakeRun()

    assert await desktop(run).set_brightness(40) == "Brightness set to 40%"
    assert run.changes() == [
        "qdbus6 org.kde.ScreenBrightness /org/kde/ScreenBrightness/display3 "
        "org.kde.ScreenBrightness.Display.SetBrightness 4000 0"
    ]


async def test_brightness_for_an_unknown_display_asks_the_model_to_retry():
    run = FakeRun()

    with pytest.raises(ModelRetry, match="LG ULTRAGEAR"):
        await desktop(run).set_brightness(40, display="laptop")
    assert run.changes() == []


async def test_night_color_toggles_only_when_it_needs_to():
    run = FakeRun()

    assert await desktop(run).set_night_color(True) == "Night Color is already on"
    assert await desktop(run).set_night_color(False) == "Night Color off"
    assert run.changes() == [
        "qdbus6 org.kde.kglobalaccel /component/kwin org.kde.kglobalaccel.Component.invokeShortcut Toggle Night Color"
    ]


async def test_night_color_disabled_in_settings_cannot_be_toggled():
    run = FakeRun({"qdbus6 org.kde.KWin /org/kde/KWin/NightLight org.kde.KWin.NightLight.enabled": "false"})

    with pytest.raises(ModelRetry, match="disabled"):
        await desktop(run).set_night_color(True)


async def test_launching_needs_a_known_app_id(apps):
    run = FakeRun()

    assert await desktop(run, apps).launch_app("firefox.desktop") == "Opened Firefox"
    with pytest.raises(ModelRetry):
        await desktop(run, apps).launch_app("rm -rf ~")
    assert run.changes() == ["kstart --application firefox"]


async def test_hidden_and_no_display_apps_are_not_offered(apps):
    ids = {app.id for app in desktop(FakeRun(), apps).apps()}

    assert "settings-helper" not in ids
    assert "org.kde.konsole" not in ids
    assert "firefox" in ids


def test_app_search_matches_names_first_and_words_at_word_starts(apps):
    found = desktop(FakeRun(), apps).apps()

    assert [a.name for a in search_apps(found, "firefox")] == ["Firefox"]
    assert [a.name for a in search_apps(found, "code")] == ["VSCodium"]  # not "unicode"
    assert [a.name for a in search_apps(found, "text editor")] == ["Kate"]


async def test_bluetooth_only_connects_paired_devices():
    run = FakeRun()

    assert await desktop(run).connect_bluetooth_device("2C:FD:B4:69:61:D6") == "Connected to JBL FLIP 6"
    with pytest.raises(ModelRetry):
        await desktop(run).connect_bluetooth_device("not; a mac")
    with pytest.raises(ModelRetry):
        await desktop(run).connect_bluetooth_device("AA:BB:CC:DD:EE:FF")
    assert run.changes() == ["bluetoothctl connect 2C:FD:B4:69:61:D6"]


def test_parsers_handle_real_output():
    assert parse_volume("Volume: 0.40 [MUTED]\n") == (40, True)
    assert parse_nmcli("Cafe\\: Guest:802-11-wireless\n") == [["Cafe: Guest", "802-11-wireless"]]


async def test_every_tier_is_enforced_where_tools_are_registered():
    notified: list[str] = []

    async def notify(message: str) -> None:
        notified.append(message)

    tools = desktop_toolset(desktop(FakeRun()), notify).tools

    assert set(tools) == {name for names in DESKTOP_TIERS.values() for name in names}
    assert [name for name, tool in tools.items() if tool.requires_approval] == ["suspend"]
    assert await tools["set_volume"].function(percent=30) == "Volume set to 30%"
    await tools["status"].function()
    assert notified == ["Volume set to 30%"]  # safe actions notify; read-only ones don't
    assert tools["set_volume"].function_schema.json_schema["properties"]["percent"]["maximum"] == 100
