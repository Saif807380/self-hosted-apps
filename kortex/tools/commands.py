"""run_command: any installed program, under the rules in policy.toml (PRD FR-7).

The typed tools in kde_os.py cover common actions; this covers the rest, such as
other apps' settings (kwriteconfig6) and D-Bus (busctl). A command is one program
and its arguments, run without a shell (asyncio's subprocess *exec*), so pipes,
redirects and `$(...)` don't exist. Each call's tier comes from its arguments, so
the tool checks the policy itself and raises ApprovalRequired when the user must
decide.
"""

import asyncio
import os
import shlex
import shutil
import signal
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated

from pydantic import Field
from pydantic_ai import ApprovalRequired, RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from daemon.agent import Deps
from daemon.policy import Policy, decide
from daemon.safety import Notify
from daemon.store import allowed_commands, forget_allowed_command, use_allowed_command

TIMEOUT = 15
STDOUT_CAP = 4000
STDERR_CAP = 1000
# Removed from a command's environment, so no command can reveal the API key or
# the database password.
SECRET_PREFIXES = ("ANTHROPIC_", "KORTEX_", "PG", "POSTGRES_")
NOTIFY_LENGTH = 120

Argv = Annotated[list[str], Field(min_length=1, max_length=64)]


@dataclass(frozen=True)
class Output:
    exit_code: int | None  # None: timed out and stopped
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False

    def describe(self) -> str:
        if self.exit_code is None:
            return f"Timed out after {TIMEOUT} s and was stopped."
        lines = [f"exit code {self.exit_code}"]
        if self.stdout:
            lines.append(self.stdout.rstrip())
        if self.stderr:
            lines += ["stderr:", self.stderr.rstrip()]
        if self.truncated:
            lines.append("[output truncated: narrow the command]")
        return "\n".join(lines)


Execute = Callable[[Sequence[str]], Awaitable[Output]]


def command_toolset(policy: Policy, notify: Notify, execute: Execute | None = None) -> FunctionToolset[Deps]:
    execute = execute or execute_command

    async def run_command(ctx: RunContext[Deps], argv: Argv, reason: str) -> str:
        """Run one installed program with arguments, when no other tool does the job.

        There is no shell: no pipes, redirects, globs, `~`, variables or `&&`. Relative
        paths start in the home folder. Output is capped. Don't start GUI apps here (use
        launch_app); it times out after 15 seconds.

        Args:
            argv: the program name, then each argument as its own item, e.g.
                ["kreadconfig6", "--file", "dolphinrc", "--group", "General", "--key", "ShowHiddenFiles"].
            reason: one short sentence for the user saying what this does and why.
        """
        if problem := invalid(argv):
            return problem
        tier = decide(policy, argv)
        if tier == "never":
            return f"Refused: {argv[0]} is never allowed. Don't try another way; tell the user."
        if tier == "ask" and await use_allowed_command(ctx.deps.pool, argv):
            tier = "safe"
        if tier in ("ask", "always_ask") and not ctx.tool_call_approved:
            raise ApprovalRequired()
        output = await execute(argv)
        if tier == "safe":
            await notify(f"Ran {shorten(shlex.join(argv))}")
        return output.describe()

    async def list_allowed_commands(ctx: RunContext[Deps]) -> str:
        """The commands the user always-allowed, with their ids."""
        rules = await allowed_commands(ctx.deps.pool)
        if not rules:
            return "No commands are always-allowed."
        return "\n".join(
            f"{r['id']}: {shlex.join(r['argv'])} (allowed {day(r['created_at'])}, last used {day(r['last_used'])})"
            for r in rules
        )

    async def forget_allowed_command(ctx: RunContext[Deps], rule_id: int) -> str:
        """Stop always-allowing a command, by its id from list_allowed_commands."""
        if await forget_allowed_command(ctx.deps.pool, rule_id):
            return f"Forgot rule {rule_id}; that command asks again from now on."
        return f"No rule {rule_id}."

    return FunctionToolset([Tool(run_command), Tool(list_allowed_commands), Tool(forget_allowed_command)])


def invalid(argv: Sequence[str]) -> str | None:
    """Why argv can't run, or None. A bare program name only, so a rule for
    `kreadconfig6` can't match `/tmp/kreadconfig6`."""
    program = argv[0]
    if "/" in program:
        return "Give the program's name, not a path."
    if shutil.which(program) is None:
        return f"No program named {program} is installed."
    return None


async def execute_command(argv: Sequence[str], timeout: float = TIMEOUT) -> Output:
    """Run argv in the home folder with no stdin and a scrubbed environment. The command
    gets its own process group, so a timeout stops anything it started too."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=Path.home(),
            env=scrubbed_env(),
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        return Output(exit_code=127, stderr=str(exc))
    reading = asyncio.gather(read_capped(proc.stdout, STDOUT_CAP), read_capped(proc.stderr, STDERR_CAP), proc.wait())
    try:
        (out, out_cut), (err, err_cut), code = await asyncio.wait_for(reading, timeout)
    except TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        return Output(exit_code=None)
    return Output(code, out.decode(errors="replace"), err.decode(errors="replace"), out_cut or err_cut)


async def read_capped(stream: asyncio.StreamReader, limit: int) -> tuple[bytes, bool]:
    """Up to `limit` bytes, and whether there was more. Reads to the end so the
    command never blocks on a full pipe; the rest is discarded."""
    kept = bytearray()
    truncated = False
    while chunk := await stream.read(65536):
        room = limit - len(kept)
        truncated = truncated or len(chunk) > room
        kept += chunk[: max(room, 0)]
    return bytes(kept), truncated


def scrubbed_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith(SECRET_PREFIXES)}


def day(moment: datetime | None) -> str:
    return f"{moment:%Y-%m-%d}" if moment else "never"


def shorten(text: str) -> str:
    return text if len(text) <= NOTIFY_LENGTH else text[: NOTIFY_LENGTH - 1] + "…"
