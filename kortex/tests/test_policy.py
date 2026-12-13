"""Which tier a command gets from policy.toml."""

import pytest

from daemon.policy import Policy, decide, matches


@pytest.mark.parametrize(("rule", "argv", "expected"), [
    (("kreadconfig6", "**"), ["kreadconfig6"], True),
    (("kreadconfig6", "**"), ["kreadconfig6", "--file", "x"], True),
    (("kreadconfig6", "**"), ["kwriteconfig6", "--file", "x"], False),
    (("nmcli", "*", "show", "**"), ["nmcli", "connection", "show"], True),
    (("nmcli", "*", "show", "**"), ["nmcli", "connection", "delete", "x"], False),
    (("systemctl", "--user", "status", "*"), ["systemctl", "--user", "status", "a"], True),
    (("systemctl", "--user", "status", "*"), ["systemctl", "--user", "status", "a", "b"], False),
    (("systemctl", "--user", "status", "*"), ["systemctl", "--user", "status"], False),
    (("python*", "**"), ["python3.14", "-c", "x"], True),
    (("echo", "hi"), ["echo", "*"], False),  # a glob in a command is literal, not a pattern
])
def test_rules_match_argument_by_argument(rule, argv, expected):
    assert matches(rule, argv) is expected


def test_the_first_matching_tier_wins():
    policy = Policy(
        never=(("sudo", "**"),),
        always_ask=(("bash", "**"),),
        read_only=(("busctl", "--user", "introspect", "**"), ("bash", "--version")),
        safe=(("playerctl", "**"),),
    )

    assert decide(policy, ["sudo", "ls"]) == "never"
    assert decide(policy, ["bash", "--version"]) == "always_ask"  # always_ask beats read_only
    assert decide(policy, ["busctl", "--user", "introspect", "org.kde.KWin"]) == "read_only"
    assert decide(policy, ["busctl", "--user", "call", "org.kde.KWin"]) == "ask"
    assert decide(policy, ["playerctl", "next"]) == "safe"


def test_the_shipped_policy_loads_and_guards_the_dangerous_cases():
    policy = Policy.load()

    assert decide(policy, ["sudo", "pacman", "-Syu"]) == "never"
    assert decide(policy, ["mkfs.ext4", "/dev/sda"]) == "never"
    assert decide(policy, ["bash", "-c", "anything"]) == "always_ask"
    assert decide(policy, ["env", "kwriteconfig6"]) == "always_ask"
    assert decide(policy, ["kreadconfig6", "--file", "dolphinrc", "--key", "x"]) == "read_only"
    assert decide(policy, ["kwriteconfig6", "--file", "dolphinrc", "--key", "x", "y"]) == "ask"
    assert decide(policy, ["cat", ".ssh/id_ed25519"]) == "ask"


def test_an_unknown_tier_in_the_file_is_an_error(tmp_path):
    path = tmp_path / "policy.toml"
    path.write_text('readonly = [["ls"]]\n')

    with pytest.raises(ValueError, match="readonly"):
        Policy.load(path)
