"""The three safety tiers (PRD FR-4.3), applied where tools are registered.

  read_only   runs silently
  safe        runs, then shows a desktop notification saying what it did
  privileged  pauses the run until the user approves it in the chat window

DESKTOP_TIERS is the whole policy for the desktop tools: one place to check
what can run without asking.
"""

import functools
import logging
from collections.abc import Awaitable, Callable

from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from tools.kde_os import Desktop, run

log = logging.getLogger(__name__)

Notify = Callable[[str], Awaitable[None]]

DESKTOP_TIERS: dict[str, tuple[str, ...]] = {
    "read_only": ("status", "list_audio_outputs", "find_apps", "list_bluetooth_devices"),
    "safe": (
        "set_volume", "change_volume", "set_muted", "set_audio_output", "set_brightness",
        "set_night_color", "set_color_scheme", "launch_app", "set_wifi", "set_bluetooth",
        "connect_bluetooth_device", "control_media", "block_sleep", "allow_sleep", "lock_screen",
    ),
    "privileged": ("suspend",),
}


async def notify_send(message: str) -> None:
    """A desktop notification. Failing to show one never fails the action it reports."""
    try:
        await run(["notify-send", "--app-name=Kortex", "--icon=dialog-information",
                   "--expire-time=3000", "Kortex", message])
    except Exception:
        log.warning("notification failed: %s", message, exc_info=True)


def read_only(fn: Callable) -> Tool:
    return Tool(fn)


def safe(fn: Callable[..., Awaitable[str]], notify: Notify) -> Tool:
    @functools.wraps(fn)  # keeps the signature and docstring the tool schema is built from
    async def notifying(*args, **kwargs) -> str:
        message = await fn(*args, **kwargs)
        await notify(message)
        return message

    return Tool(notifying)


def privileged(fn: Callable) -> Tool:
    return Tool(fn, requires_approval=True)


def desktop_toolset(desktop: Desktop, notify: Notify = notify_send) -> FunctionToolset:
    wrap = {
        "read_only": read_only,
        "safe": lambda fn: safe(fn, notify),
        "privileged": privileged,
    }
    return FunctionToolset([
        wrap[tier](getattr(desktop, name)) for tier, names in DESKTOP_TIERS.items() for name in names
    ])
