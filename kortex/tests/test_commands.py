"""How run_command runs a program: no secrets in its environment, capped output, timeouts."""

from pathlib import Path

import pytest

from tools.commands import Output, execute_command, invalid

pytestmark = pytest.mark.anyio


async def test_commands_run_in_home_without_the_daemons_secrets(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("POSTGRES_PASSWORD", "secret")
    monkeypatch.setenv("KORTEX_HARMLESS", "x")

    env = await execute_command(["printenv"])
    cwd = await execute_command(["pwd"])

    assert env.exit_code == 0
    assert "secret" not in env.stdout and "KORTEX_" not in env.stdout
    assert "PATH=" in env.stdout
    assert cwd.stdout.strip() == str(Path.home())


async def test_long_output_is_capped_and_marked():
    output = await execute_command(["seq", "1", "100000"])

    assert output.exit_code == 0
    assert output.truncated
    assert len(output.stdout) == 4000
    assert output.describe().endswith("[output truncated: narrow the command]")


async def test_a_failing_command_reports_its_exit_code_and_stderr():
    output = await execute_command(["ls", "/no/such/dir"])

    assert output.exit_code != 0
    assert "No such file" in output.stderr
    assert output.describe().startswith(f"exit code {output.exit_code}\nstderr:")


async def test_a_command_that_runs_too_long_is_stopped():
    output = await execute_command(["sleep", "5"], timeout=0.3)

    assert output == Output(exit_code=None)
    assert "Timed out" in output.describe()


def test_only_installed_programs_by_name_can_run():
    assert invalid(["ls"]) is None
    assert invalid(["/tmp/kreadconfig6"]) == "Give the program's name, not a path."
    assert invalid(["./kreadconfig6"]) == "Give the program's name, not a path."
    assert invalid(["no-such-program-kortex"]) == "No program named no-such-program-kortex is installed."
