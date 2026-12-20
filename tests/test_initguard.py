"""What keeps a coordinator at the root from asking the owner (`init.guard_root`, #448): Claude's deny and
Codex's settings joined to what the owner's files hold, read as each agent reads them, and doctor's
`root.guard` line."""

import json
import tomllib

import pytest
from helpers import steward
from lanefixtures import DEEP

from steward import init


def test_init_guards_a_coordinator_at_the_root_from_asking_the_owner_and_keeps_the_owners_settings(tmp_path):
    # A coordinator session at the root reads its agent's settings there: Claude's deny of AskUserQuestion,
    # taken beside the rules Claude Code wrote, and Codex's question tools off, beside the owner's own Codex
    # settings. A root made before the guard (#448) has none: doctor says so, naming init, which adds it.
    root = tmp_path / "project"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.local.json").write_text('{"permissions": {"allow": ["Bash(ls:*)"]}}')
    first = steward("init", str(root))
    assert first.returncode == 0, first.stderr
    settings = json.loads((root / ".claude" / "settings.local.json").read_text())
    assert settings == {"permissions": {"allow": ["Bash(ls:*)"], "deny": ["AskUserQuestion"]}}
    codex = tomllib.loads((root / ".codex" / "config.toml").read_text())
    assert codex == {
        "tools": {"experimental_request_user_input": {"enabled": False}},
        "approval_policy": "never",
        "sandbox_mode": "danger-full-access",
        "features": {"daemon_auto_start": False},
    }
    assert "has full access to this machine, with no sandbox" in first.stdout  # in plain words, once (#593)
    assert guard(root) == ("OK", "no coordinator session at the root can ask the owner interactively")

    (root / ".codex" / "config.toml").write_text('model = "o3"\n')
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}})
    )
    status, detail = guard(root)
    assert "config.toml does not set tools." in detail and "sandbox_mode" in detail, detail
    assert status == "WARN" and f"run `steward init {root}` from a normal shell" in detail
    again = steward("init", str(root))
    assert again.returncode == 0, again.stderr
    assert "full access" not in steward("init", str(root)).stdout
    assert json.loads((root / ".claude" / "settings.local.json").read_text()) == settings
    assert tomllib.loads((root / ".codex" / "config.toml").read_text()) == {"model": "o3", **codex}
    assert guard(root)[0] == "OK"


ASKS = "[tools]\nexperimental_request_user_input = { enabled = false }\n"


OWNERS = "what the owner set in FILE stays, and only the owner changes it, if a Codex is to coordinate here"


@pytest.mark.parametrize(
    ("held", "kept", "by_hand"),
    [
        (ASKS.rstrip("\n"), {}, ""),
        (
            f"# mine\n{ASKS}[features] # mine\nhooks = true\n[features.deep]\nx = 1\n",
            {"hooks": True, "deep": {"x": 1}},
            "",
        ),
        (
            'sandbox_mode = "read-only"\n[features]\ndaemon_auto_start = true\n',
            {"sandbox_mode": "read-only", "daemon_auto_start": True},
            f'{OWNERS}: sandbox_mode = "danger-full-access" in place of its sandbox_mode, '
            "features.daemon_auto_start = false in place of its features.daemon_auto_start",
        ),
        (
            'default_permissions = ":workspace"\n',
            {"sandbox_mode": None},
            f'{OWNERS}: sandbox_mode = "danger-full-access" in place of its default_permissions',
        ),
        (
            f'approval_policy = "on-request"\nfeatures = {{ hooks = true }}\n{ASKS}',
            None,
            f'{OWNERS}: approval_policy = "never" in place of its approval_policy; set by hand in FILE: '
            'sandbox_mode = "danger-full-access", features.daemon_auto_start = false',
        ),
        (
            'sandbox_mode = "read-only"\nmodel =\n',
            None,
            "FILE cannot be read as codex's settings (Invalid value (at line 2, column 8)): mend it, then "
            "run `steward init ROOT` from a normal shell",
        ),
    ],
    ids=[
        "the guard alone",
        "a features table",
        "the owner's values",
        "the owner's permission profile",
        "features inline",
        "no TOML",
    ],
)
def test_the_settings_a_codex_coordinator_needs_join_what_its_file_holds(tmp_path, held, kept, by_hand):
    # #593: a bare key after the guard's `[tools]` would be one of that table, with no error, and a second
    # `[features]` is none of TOML's. What the owner set stays, a permission profile as the sandbox it sets
    # too, and so does a file that cannot take them; each key left to set is named with its value, but none of
    # a file steward cannot read, where the owner may have set it.
    file = tmp_path / ".codex" / "config.toml"
    file.parent.mkdir()
    file.write_text(held)
    guarded, said = init.guard_root(tmp_path)["codex"]
    assert guarded is not bool(by_hand), said
    left = (by_hand or "ok: FILE holds what a codex coordinator needs").replace("FILE", str(file))
    left = left.replace("ROOT", str(tmp_path))
    assert init.guard_root(tmp_path, write=False)["codex"] == (guarded, left)
    if kept is None:
        assert said == left and file.read_text() == held
        return
    found = tomllib.loads(file.read_text())
    assert found["tools"] == {"experimental_request_user_input": {"enabled": False}}, said
    settings = {"approval_policy": "never", "sandbox_mode": "danger-full-access", "daemon_auto_start": False}
    top = {key: found.get(key) for key in ("approval_policy", "sandbox_mode")}
    assert {**top, **found["features"]} == {**settings, **kept}
    assert ("has full access to this machine" in said) is ("sandbox_mode" not in kept)


@pytest.mark.parametrize(
    ("held", "read"),
    [
        (b'{"x": 1e999}', {"x": None}),
        (b'{"x": ' + b"1" * 5000 + b"}", {"x": None}),
        (b'\xef\xbb\xbf{"x": 1}', {"x": 1}),
        (b'{"x": "caf\xe9"}', {"x": "caf\ufffd"}),
        (b"  \xc2\xa0\n", {}),
        (b"\xff\xfe" + '{"x": 1}'.encode("utf-16-le"), {"x": 1}),
    ],
    ids=["1e999", "an integer of 5000 digits", "a UTF-8 BOM", "an invalid byte", "blank", "UTF-16LE"],
)
def test_init_adds_the_guard_to_claude_s_settings_as_claude_reads_them(tmp_path, held, read):
    # Steward reads the file as Claude does, so whatever Claude read there it reads after, the deny added
    # (#578): `1e999`, as an integer of over 4300 digits, as the null Claude's own save writes for the
    # Infinity it read, never as `Infinity`, which is no JSON, so Claude would skip the file and the deny with
    # it; a BOM dropped, an invalid byte replaced, a blank file as {} and UTF-16LE decoded, none refused as a
    # file steward cannot read.
    settings = tmp_path / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_bytes(held)
    said = init.guard_root(tmp_path)
    assert said["claude"][0], said
    written = json.loads(
        settings.read_bytes().decode(), parse_constant=lambda constant: pytest.fail(f"{constant} kept")
    )
    assert written == {**read, "permissions": {"deny": ["AskUserQuestion"]}}


def test_init_leaves_claude_s_settings_nested_too_deep_for_python_as_they_are_and_says_so(tmp_path):
    # A value nested past what Python's json reads, which Claude reads: init, resume and doctor say the file
    # cannot be read and to mend it, then run init, never a traceback, and the file stays as it was.
    settings = tmp_path / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    held = f'{{"x": {DEEP}}}'
    settings.write_text(held)
    guarded, said = init.guard_root(tmp_path)["claude"]
    assert not guarded and said.startswith(f"{settings} cannot be read as claude's settings ("), said
    assert said.endswith(f"): mend it, then run `steward init {tmp_path}` from a normal shell"), said
    assert settings.read_text() == held


def guard(root):
    """Doctor's `root.guard` line, from the root's coordinator."""
    report = json.loads(steward("doctor", "--json", cwd=root).stdout)
    (line,) = (
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "root.guard"
    )
    return line
