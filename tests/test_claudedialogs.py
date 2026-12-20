"""Whether Claude would stop an Orca lane at its Bypass Permissions warning
(`claudedialogs.bypass_unaccepted`), from the files of Claude's it decides by, each read as Claude reads it
(`environment.claude_json`), and a Claude lane's start refused while it would."""

import os
import unicodedata
from pathlib import Path

import orcafixtures
import pytest
from faketools import DEEP
from orcafixtures import author_set, commands
from systemfixtures import needs

from steward import claudedialogs, dispatch, environment, safefiles

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


# What Claude 2.1.346 did in a scratch HOME holding each case's files (under the test's tmp dir, `managed/`
# for its managed settings), with each case's variables (CLAUDE_CONFIG_DIR under the tmp dir), the folder
# trusted, run as an Orca lane runs it, `--dangerously-skip-permissions --setting-sources user` (#572): it
# showed its Bypass Permissions warning ("warned"), reached its prompt (None), or stopped first at a dialog,
# with the file steward names and why. Managed files sat in a private overlay of /etc. A fourth item names
# the folders no one can search (mode 000).
ACCEPTED = '{"skipDangerousModePermissionPrompt": true}'
OLDER = '{"bypassPermissionsModeAccepted": true}'
IN_CONFIG_DIR = {"CLAUDE_CONFIG_DIR": "claude"}
NOT_NFC = {"CLAUDE_CONFIG_DIR": "claude-e\u0301"}  # e and a combining acute, whose NFC is one letter
NFC = unicodedata.normalize("NFC", NOT_NFC["CLAUDE_CONFIG_DIR"])
COWORK = {"CLAUDE_CODE_USE_COWORK_PLUGINS": "1"}
BYPASS = {
    "never accepted": ({}, {}, "warned"),
    "accepted": ({"home/.claude/settings.json": ACCEPTED}, {}, None),
    "accepted before 2.0, in its config": ({"home/.claude.json": OLDER}, {}, None),
    "accepted in CLAUDE_CONFIG_DIR": ({"claude/settings.json": ACCEPTED}, IN_CONFIG_DIR, None),
    "accepted in HOME, not CLAUDE_CONFIG_DIR": (
        {"home/.claude/settings.json": ACCEPTED},
        IN_CONFIG_DIR,
        "warned",
    ),
    "accepted under cowork": ({"home/.claude/cowork_settings.json": ACCEPTED}, COWORK, None),
    "accepted in settings.json, not cowork's": ({"home/.claude/settings.json": ACCEPTED}, COWORK, "warned"),
    "accepted in managed settings": ({"managed/managed-settings.json": ACCEPTED}, {}, None),
    "accepted in a managed drop-in": ({"managed/managed-settings.d/10-bypass.json": ACCEPTED}, {}, None),
    "refused in managed settings, accepted by the user": (
        {
            "managed/managed-settings.json": '{"skipDangerousModePermissionPrompt": false}',
            "home/.claude/settings.json": ACCEPTED,
        },
        {},
        None,
    ),
    "a string true": (
        {"home/.claude/settings.json": '{"skipDangerousModePermissionPrompt": "true"}'},
        {},
        "warned",
    ),
    "a file that is no JSON": ({"home/.claude/settings.json": ACCEPTED[:-1] + ",}"}, {}, "warned"),
    "NaN beside it": ({"home/.claude/settings.json": ACCEPTED[:-1] + ', "x": NaN}'}, {}, "warned"),
    "accepted in CLAUDE_CONFIG_DIR's NFC form": ({f"{NFC}/settings.json": ACCEPTED}, NOT_NFC, None),
    "accepted in CLAUDE_CONFIG_DIR as given, not in NFC": (
        {f"{NOT_NFC['CLAUDE_CONFIG_DIR']}/settings.json": ACCEPTED},
        NOT_NFC,
        "warned",
    ),
    "the older key in .config.json in CLAUDE_CONFIG_DIR's NFC form": (
        {f"{NFC}/.config.json": OLDER},
        NOT_NFC,
        None,
    ),
    "the older key in .claude.json in CLAUDE_CONFIG_DIR as given": (
        {f"{NOT_NFC['CLAUDE_CONFIG_DIR']}/.claude.json": OLDER},
        NOT_NFC,
        None,
    ),
    "accepted in a hidden managed drop-in": (
        {"managed/managed-settings.d/.bypass.json": ACCEPTED},
        {},
        "warned",
    ),
    "UTF-8 with its BOM": ({"home/.claude/settings.json": b"\xef\xbb\xbf" + ACCEPTED.encode()}, {}, None),
    "UTF-16LE with its BOM": (
        {"home/.claude/settings.json": b"\xff\xfe" + ACCEPTED.encode("utf-16-le")},
        {},
        None,
    ),
    "UTF-16LE without a BOM": ({"home/.claude/settings.json": ACCEPTED.encode("utf-16-le")}, {}, "warned"),
    "an invalid UTF-8 byte beside it": (
        {"home/.claude/settings.json": (ACCEPTED[:-1] + ', "x": "caf\xe9"}').encode("latin-1")},
        {},
        None,
    ),
    "the older key in a UTF-16LE config": (
        {"home/.claude.json": b"\xff\xfe" + OLDER.encode("utf-16-le")},
        {},
        ("Configuration error", "home/.claude.json", "does not parse as JSON"),
    ),
    "accepted, nested past Python's limit": (
        {"home/.claude/settings.json": f'{ACCEPTED[:-1]}, "x": {DEEP}}}'},
        {},
        (
            "Settings Warning",
            "home/.claude/settings.json",
            "is nested deeper than steward's JSON parser reads",
        ),
    ),
    "the older key, beside an empty settings.json": (
        {"home/.claude.json": OLDER, "home/.claude/settings.json": ""},
        {},
        None,
    ),
    "the older key, beside a settings.json that is no JSON": (
        {"home/.claude.json": OLDER, "home/.claude/settings.json": "{,}"},
        {},
        "warned",
    ),
    "the older key, beside a ~/.claude no one can search": (
        {"home/.claude.json": OLDER, "home/.claude/settings.json": ACCEPTED},
        {},
        "warned",
        "home/.claude",
    ),
    "accepted, beside a managed folder no one can search": (
        {"managed/managed-settings.d/10-other.json": "{}", "home/.claude/settings.json": ACCEPTED},
        {},
        ("Settings Error", "managed/managed-settings.json", "cannot be read: Permission denied"),
        "managed",
    ),
    "accepted, beside a drop-in folder no one can list": (
        {"managed/managed-settings.d/10-other.json": "{}", "home/.claude/settings.json": ACCEPTED},
        {},
        ("Settings Error", "managed/managed-settings.d", "cannot be read: Permission denied"),
        "managed/managed-settings.d",
    ),
}


@pytest.mark.parametrize("case", BYPASS)
def test_steward_tells_whether_claude_would_stop_a_lane_at_its_bypass_warning(tmp_path, monkeypatch, case):
    # Steward reads each settings file it mirrors of those Claude 2.1.346 decides on its warning by (not the
    # managed sources `environment.claude_settings` names as unread), and its config, as Claude
    # parses them, and names the owner's one-time step while it would show, with the file accepting it
    # writes, writing nothing: it never accepts it for the owner.
    files, variables, warned, *locked = BYPASS[case]
    if locked and os.geteuid() == 0:
        pytest.skip("root searches a mode-000 folder")
    if case.endswith("as given, not in NFC"):
        needs("names apart by normal form")
    monkeypatch.setattr(environment, "MANAGED", tmp_path / "managed")
    home = tmp_path / "home"
    environ = {"HOME": str(home), **variables}
    if "CLAUDE_CONFIG_DIR" in environ:
        environ["CLAUDE_CONFIG_DIR"] = str(tmp_path / environ["CLAUDE_CONFIG_DIR"])
    home.mkdir(exist_ok=True)  # the suite's isolated HOME, made already
    for name, held in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(held if isinstance(held, bytes) else held.encode())
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    for name in locked:
        (tmp_path / name).chmod(0)
    try:
        said = claudedialogs.bypass_unaccepted(environ)
    finally:
        for name in locked:
            (tmp_path / name).chmod(0o700)
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
    if warned is None:
        assert said is None
        return
    if isinstance(warned, tuple):
        dialog, name, why = warned
        assert said == (
            f'Claude would stop each Orca lane at its "{dialog}" dialog, which no one answers there: '
            f"{tmp_path / name} {why}. Fix that file or remove it"
        )
        return
    where = Path(unicodedata.normalize("NFC", environ.get("CLAUDE_CONFIG_DIR") or str(home / ".claude")))
    user = where / ("cowork_settings.json" if variables == COWORK else "settings.json")
    config = Path(environ.get("CLAUDE_CONFIG_DIR") or home, ".claude.json")
    assert said == (
        'Claude would stop each Orca lane at its one-time "Bypass Permissions mode" warning, which steward '
        f"never accepts for the owner: neither {user} nor a managed settings file in {tmp_path / 'managed'} "
        f'holds "skipDangerousModePermissionPrompt": true, nor {config} the older '
        '"bypassPermissionsModeAccepted": true. Accept it once yourself: run `claude '
        '--dangerously-skip-permissions` in a terminal, choose "Yes, I accept", which writes that setting to '
        f"{user}, and quit it. If it shows no such warning, a source steward does not read (your "
        "organization's server-managed settings or a device profile) accepts it already: add "
        f'"skipDangerousModePermissionPrompt": true to {user} yourself'
    )


@pytest.mark.parametrize("case", ["gone", "a FIFO"])
def test_a_drop_in_gone_or_turned_into_a_fifo_after_its_listing_is_read_as_it_then_is(
    tmp_path, monkeypatch, case
):
    # A managed drop-in that vanishes after Claude's folder is listed is missing, so no dialog, and one that
    # turned into a FIFO is unreadable, Claude's "Settings Error", and neither blocks nor raises (#572).
    monkeypatch.setattr(environment, "MANAGED", tmp_path / "managed")
    (tmp_path / "managed" / "managed-settings.d").mkdir(parents=True)
    drop_in = tmp_path / "managed" / "managed-settings.d" / "10-bypass.json"
    monkeypatch.setattr(environment.os, "listdir", lambda folder: [drop_in.name])
    if case == "a FIFO":
        os.mkfifo(drop_in)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(ACCEPTED)
    said = claudedialogs.bypass_unaccepted({"HOME": str(tmp_path)})
    assert said == (
        None
        if case == "gone"
        else 'Claude would stop each Orca lane at its "Settings Error" dialog, which no one answers there: '
        f"{drop_in} cannot be read: not a regular file. Fix that file or remove it"
    )


def _sparse(path):
    with path.open("wb") as file:
        file.truncate(safefiles.MAX_FILE + 1)
    return path


# One row per kind of input a file of Claude's may be (`environment.claude_json`): its bytes, or a maker of
# what is at the path that returns the path to read, or None for nothing there; whether it is Claude's
# config; and the value read, or the kind and words of steward's own error, which names the file.
UNREADABLE = "cannot be read: not a regular file"
CLAUDE_FILES = {
    "an object": (b'{"a": 1}', False, {"a": 1}),
    "UTF-8 with its BOM": (b'\xef\xbb\xbf{"a": 1}', False, {"a": 1}),
    "an invalid UTF-8 byte": (b'{"a": "caf\xe9"}', False, {"a": "caf\ufffd"}),
    "UTF-16LE with its BOM and a lone surrogate": (
        b"\xff\xfe" + '{"a": "'.encode("utf-16-le") + b"\x00\xd8" + '"}'.encode("utf-16-le"),
        False,
        {"a": "\ufffd"},
    ),
    "UTF-16LE with its BOM and an odd last byte": (
        b"\xff\xfe" + '{"a": 1}'.encode("utf-16-le") + b"x",
        False,
        {"a": 1},
    ),
    "only what JavaScript's trim() strips": ("\ufeff \t\n\v\f\r\xa0\u3000\ufeff".encode(), False, {}),
    "a config that holds nothing": (b"", True, ("no JSON", "does not parse as JSON")),
    "a config in UTF-16LE": (
        b"\xff\xfe" + '{"a": 1}'.encode("utf-16-le"),
        True,
        ("no JSON", "does not parse as JSON"),
    ),
    "no JSON": (b"{,}", False, ("no JSON", "does not parse as JSON")),
    "NaN": (b'{"a": NaN}', False, ("no JSON", "does not parse as JSON")),
    "a number of 5000 digits": (b"1" * 5000, False, None),  # Claude reads Infinity, its save writes null
    "nested past Python's limit": (
        DEEP.encode(),
        False,
        ("too deep", "is nested deeper than steward's JSON parser reads"),
    ),
    "missing": (None, False, ("missing", "cannot be read: No such file or directory")),
    "over safefiles.MAX_FILE": (
        _sparse,
        False,
        ("unreadable", f"cannot be read: over {safefiles.MAX_FILE} bytes"),
    ),
    "no permission": (
        lambda path: path.touch(0) or path,
        False,
        ("unreadable", "cannot be read: Permission denied"),
    ),
    "a folder": (lambda path: path.mkdir() or path, False, ("unreadable", UNREADABLE)),
    "a FIFO": (lambda path: os.mkfifo(path) or path, False, ("unreadable", UNREADABLE)),
    "a device": (lambda path: path.symlink_to(os.devnull) or path, False, ("unreadable", UNREADABLE)),
    "a link loop": (
        lambda path: path.symlink_to(path) or path,
        False,
        ("unreadable", "cannot be read: Too many levels of symbolic links"),
    ),
    "a name too long": (
        lambda path: path.with_name("x" * 256),
        False,
        ("unreadable", "cannot be read: File name too long"),
    ),
    "under a file": (
        lambda path: path.touch() or path / "settings.json",
        False,
        ("unreadable", "cannot be read: Not a directory"),
    ),
}


@pytest.mark.parametrize("case", CLAUDE_FILES)
def test_a_file_of_claude_s_reads_as_its_value_or_as_steward_s_error_naming_it(tmp_path, case):
    # Whatever bytes or filesystem state a file of Claude's has, its one reader returns the value Claude
    # reads, or raises steward's own error naming the file, of the kind its callers decide by; nothing else
    # leaves it, and a FIFO never blocks it (#572).
    held, config, read = CLAUDE_FILES[case]
    if case == "no permission" and os.geteuid() == 0:
        pytest.skip("root reads a mode-000 file")
    path = tmp_path / "settings.json"
    if callable(held):
        path = held(path)
    elif held is not None:
        path.write_bytes(held)
    if not isinstance(read, tuple):
        assert environment.claude_json(path, config) == (read, held)
        return
    with pytest.raises(environment.ClaudeFileError) as raised:
        environment.claude_json(path, config)
    assert (raised.value.kind, str(raised.value)) == (read[0], f"{path} {read[1]}")


def test_a_claude_lane_start_refuses_at_once_while_claude_would_stop_at_its_bypass_warning(lab):
    # A Claude lane's start refuses before it binds a Run or makes anything, with steward's cause and the
    # owner's step, rather than a minute later at the prompt wait (#572), and changes neither file Claude
    # decides by. A Codex lane, which no such warning stops, starts.
    home = Path(os.environ["HOME"])
    (home / ".claude" / "settings.json").unlink()
    before = (home / ".claude.json").read_bytes()
    refused = lab.start("--kind", "author")
    assert refused.returncode == 1
    assert refused.stderr.strip() == f"steward lane start: {claudedialogs.bypass_unaccepted(os.environ)}"
    assert not {"orchestration run-current", "orchestration run-create", "terminal create"} & set(
        commands(lab)
    )
    assert not dispatch.worktrees_dir(lab.root).exists()
    assert not [event for event in lab.events() if event["kind"].startswith("lane.")]
    assert (home / ".claude.json").read_bytes() == before and not (
        home / ".claude" / "settings.json"
    ).exists()
    author_set(lab)
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "author", "--agent", "codex")
