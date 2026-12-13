"""Common one-step desktop commands, handled without calling a model (PRD guardrail 1).

Only exact, unambiguous phrasings match; anything else, including several
commands in one sentence, goes to the agent. Every command here is a safe-tier
action, so the caller shows the same notification a tool call would.
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic_ai import ModelRetry

from tools.kde_os import CommandFailed, Desktop, search_apps

Action = Callable[[Desktop, re.Match], Awaitable[str | None]]

PERCENT = r"(\d{1,3})(?: ?%| percent)?"
ON_OFF = {"on": True, "off": False}


async def _volume(d: Desktop, m: re.Match) -> str | None:
    percent = int(m[1])
    return await d.set_volume(percent) if percent <= 100 else None


async def _volume_step(d: Desktop, m: re.Match) -> str:
    return await d.change_volume(10 if m[1] == "up" else -10)


async def _mute(d: Desktop, m: re.Match) -> str:
    return await d.set_muted(m[1] == "mute")


async def _brightness(d: Desktop, m: re.Match) -> str | None:
    percent = int(m[1])
    return await d.set_brightness(percent) if percent <= 100 else None


async def _scheme(d: Desktop, m: re.Match) -> str:
    return await d.set_color_scheme(m[1])


async def _night_color(d: Desktop, m: re.Match) -> str:
    return await d.set_night_color(ON_OFF[m["state"]])


async def _radio(d: Desktop, m: re.Match) -> str:
    on = ON_OFF[m["state"]]
    return await (d.set_bluetooth(on) if m["radio"] == "bluetooth" else d.set_wifi(on))


async def _open(d: Desktop, m: re.Match) -> str | None:
    """Only a match on the app's own name; "open something to edit text" is for the agent."""
    name = m[1]
    best = next(iter(search_apps(d.apps(), name)), None)
    if best is None or (name not in best.name.lower() and name != best.id.lower()):
        return None
    return await d.launch_app(best.id)


async def _media(d: Desktop, m: re.Match) -> str:
    action = {"resume": "play", "skip": "next"}.get(m[1], m[1])
    return await d.control_media(action)


async def _keep_awake(d: Desktop, m: re.Match) -> str:
    return await d.block_sleep()


async def _allow_sleep(d: Desktop, m: re.Match) -> str:
    return await d.allow_sleep()


async def _lock(d: Desktop, m: re.Match) -> str:
    return await d.lock_screen()


COMMANDS: list[tuple[re.Pattern, Action]] = [(re.compile(p), a) for p, a in [
    (rf"(?:set )?(?:the )?volume (?:to )?{PERCENT}", _volume),
    (r"(?:turn )?(?:the )?volume (up|down)", _volume_step),
    (r"(mute|unmute)(?: (?:the )?(?:sound|audio|volume))?", _mute),
    (rf"(?:set )?(?:the )?brightness (?:to )?{PERCENT}", _brightness),
    (r"(?:switch to |enable |turn on )?(dark|light) (?:mode|theme)(?: on)?", _scheme),
    (r"(?:turn )?night (?:colou?r|light) (?P<state>on|off)", _night_color),
    (r"turn (?P<state>on|off) (?:the )?night (?:colou?r|light)", _night_color),
    (r"(?:turn )?(?P<radio>wi-?fi|bluetooth) (?P<state>on|off)", _radio),
    (r"turn (?P<state>on|off) (?:the )?(?P<radio>wi-?fi|bluetooth)", _radio),
    (r"(?:open|launch|start) (?:the )?(.+?)(?: app)?", _open),
    (r"(play|pause|resume|next|previous|skip)(?: (?:the )?(?:track|song|music|media))?", _media),
    (r"lock (?:the |my )?(?:screen|computer|pc)", _lock),
    (r"keep (?:the |my )?(?:computer|pc|screen|laptop) awake|block sleep(?: and (?:screen )?lock(?:ing)?)?|caffeine on",
     _keep_awake),
    (r"allow sleep(?: and (?:screen )?lock(?:ing)?)?|caffeine off|stop keeping (?:it|the computer|the screen) awake",
     _allow_sleep),
]]


@dataclass(frozen=True)
class FastReply:
    text: str
    ok: bool


def normalize(text: str) -> str:
    text = re.sub(r"\s+", " ", text.lower()).strip().rstrip(".!")
    text = re.sub(r"^(?:please |hey kortex,? |kortex,? )", "", text)
    return re.sub(r",? please$", "", text)


async def fast_path(desktop: Desktop, text: str) -> FastReply | None:
    """The reply if `text` is a command handled here, or None to send it to the agent."""
    command = normalize(text)
    for pattern, action in COMMANDS:
        match = pattern.fullmatch(command)
        if match is None:
            continue
        try:
            reply = await action(desktop, match)
        except CommandFailed as exc:
            return FastReply(f"That didn't work: {exc}", ok=False)
        except ModelRetry as exc:  # a refusal meant for the model, e.g. Night Color disabled
            return FastReply(exc.message, ok=False)
        return None if reply is None else FastReply(reply, ok=True)
    return None
