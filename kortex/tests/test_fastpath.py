"""Commands handled without a model call, and the ones that must go to the agent."""

import pytest

from daemon.fastpath import FastReply, fast_path
from tests.fakes import FakeRun, write_app
from tools.kde_os import Desktop

pytestmark = pytest.mark.anyio


@pytest.fixture
def run():
    return FakeRun()


@pytest.fixture
def desktop(run, tmp_path):
    write_app(tmp_path, "firefox", "Firefox", GenericName="Web Browser")
    write_app(tmp_path, "org.kde.kate", "Kate", GenericName="Text Editor")
    return Desktop(run=run, app_dirs=[tmp_path])


@pytest.mark.parametrize(("said", "command"), [
    ("Volume 40", "wpctl set-volume @DEFAULT_AUDIO_SINK@ 40%"),
    ("please set the volume to 40%.", "wpctl set-volume @DEFAULT_AUDIO_SINK@ 40%"),
    ("mute", "wpctl set-mute @DEFAULT_AUDIO_SINK@ 1"),
    ("set brightness to 30 percent", "qdbus6 org.kde.ScreenBrightness /org/kde/ScreenBrightness/display3 "
                                     "org.kde.ScreenBrightness.Display.SetBrightness 3000 0"),
    ("dark mode", "plasma-apply-colorscheme BreezeDark"),
    ("Switch to light theme", "plasma-apply-colorscheme BreezeLight"),
    ("turn off night color", "qdbus6 org.kde.kglobalaccel /component/kwin "
                             "org.kde.kglobalaccel.Component.invokeShortcut Toggle Night Color"),
    ("wifi off", "nmcli radio wifi off"),
    ("open Firefox", "kstart --application firefox"),
    ("next track", "playerctl next"),
    ("lock the screen", "qdbus6 org.freedesktop.ScreenSaver /ScreenSaver org.freedesktop.ScreenSaver.Lock"),
])
async def test_common_commands_run_directly(desktop, run, said, command):
    reply = await fast_path(desktop, said)

    assert reply is not None and reply.ok
    assert run.changes()[-1] == command


@pytest.mark.parametrize("said", [
    "set brightness to 40%, enable dark mode, and open Firefox",  # several commands: the agent
    "open something to edit text",                                # not an app's name
    "set the volume to 400",                                      # out of range
    "what's my volume?",                                          # a question
    "suspend",                                                    # privileged: needs approval
])
async def test_everything_else_goes_to_the_agent(desktop, run, said):
    assert await fast_path(desktop, said) is None
    assert run.changes() == []


async def test_a_failed_command_is_reported_not_retried_by_a_model(tmp_path):
    desktop = Desktop(run=FakeRun(fail=["wpctl set-volume"]), app_dirs=[tmp_path])

    reply = await fast_path(desktop, "volume 50")

    assert reply == FastReply("That didn't work: wpctl set-volume @DEFAULT_AUDIO_SINK@ 50%: failed", ok=False)
