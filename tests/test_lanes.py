import argparse
import contextlib
import errno
import functools
import hashlib
import json
import locale
import os
import re
import resource
import select
import selectors
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import tomllib
import types
import uuid
import zlib
from pathlib import Path

import pytest
from helpers import (
    CHECKOUT,
    GITHUB_TOKEN,
    TIMEOUT,
    WITHHELD,
    bounded_call,
    chained,
    codex_root_env,
    fed_after,
    forge,
    limit_lanes,
    needs,
    old_host_id,
    set_memory,
    signal_self,
    skill,
    soon,
    steward,
    write_script,
)
from lanefixtures import GIT_ENV, HAS_TMUX, RULE, UNCARRIED, WAIT, git, plain_lab

from steward import (
    agenttmp,
    bitcheck,
    blobs,
    cache,
    changes,
    children,
    cli,
    codexhome,
    config,
    dispatch,
    doctor,
    events,
    expect,
    filesystem,
    gitdirs,
    gitfetch,
    gitrun,
    laneaction,
    lanebrief,
    lanecmd,
    lanelive,
    lanelock,
    lanerecord,
    laneremove,
    laneretire,
    lanes,
    lanetree,
    lanewatch,
    lanework,
    linkcheck,
    locks,
    log,
    now,
    orca,
    owngit,
    plain,
    plainargv,
    plainrelaunch,
    plainspawn,
    plainsupervise,
    plaintmux,
    process,
    refusals,
    scrub,
    startchecks,
    submodules,
    watch,
)
from steward.eventread import log_files
from steward.project import ProjectError, register, registry_path, remote_slug
from steward.safefiles import CACHE_REMEDY, REMEDY
from steward.shapes import fits
from steward.syncblock import BEGIN, END, OTHERS

APP = "https://github.com/kulmin/app.git"  # origin's URL, as `gitfetch.origin_url` gives it
CODEX = shutil.which("codex")  # the real one, found before the fixtures put the fake first on PATH


# A root's bytes, so its plain lane's own temporary directory, `<root>/local/t/<8 characters>`, is 47, 58 (the
# bound, `agenttmp.TMP_MOST`) or 59 bytes; and steward's tmux server's socket, `<root>/local/tmux/steward`,
# 103 (the bound, `plaintmux.SOCKET_MOST`) or 104
BOUNDS = {"owner": 30, "at the bound": 41, "past the bound": 42, "socket at the bound": 84, "socket past": 85}
TMP_NAMES = ("CLAUDE_CODE_TMPDIR", "TMPDIR", "TMP", "TEMP")  # what an agent's temporary roots come from


@pytest.fixture
def lab(request, project, tmp_path, fake_bin, monkeypatch, made):
    """The plain lab; at a root as deep as the test names (`indirect`, BOUNDS), in the test's own short
    directory, where steward's tmux server's socket fits under any basetemp: `owner`, 30 bytes, as the
    owner's is; `at the bound`, where a plain lane's agent's own temporary directory inside it is as long as
    `agenttmp.TMP_MOST` lets it be; `past the bound`, a byte longer; and so for the socket
    (`plaintmux.SOCKET_MOST`)."""
    if bound := getattr(request, "param", None):
        base, length = os.path.realpath(os.environ["TMUX_TMPDIR"]), BOUNDS[bound]
        root = Path(base, "p" * (length - 1 - len(base)))
        assert len(os.fsencode(root)) == length
        shutil.copytree(project, root, symlinks=True)
        register(root, os.environ)
        project = root
    yield from plain_lab(project, tmp_path, fake_bin, monkeypatch, made)


def use_tmux(monkeypatch, lab, server_env=None):
    """Lanes go through tmux; the test's own server starts first, at steward's socket, with `server_env` in
    its global environment."""
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    monkeypatch.delenv("STEWARD_TMUX")
    env = {**os.environ, **(server_env or {})}
    lab.tmux_socket.parent.mkdir(mode=0o700)
    subprocess.run(
        ["tmux", "-S", lab.tmux_socket, "new-session", "-d", "-s", "keepalive"], env=env, check=True
    )


def codex_profile(argv):
    """What a Codex launch's permission profile grants of the filesystem, path by path, as Codex reads it;
    none in a launch without one."""
    values = [arg.split("=", 1)[1] for arg in argv if arg.startswith("permissions.steward.filesystem=")]
    return tomllib.loads(f"table = {values[0]}")["table"] if values else {}


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("launch", ["background", "tmux"])
def test_a_lane_round_trip(lab, monkeypatch, launch):
    # Inherited Orca and agent variables never reach the agent, whether steward or the tmux server has them.
    lab.configure(author=["touch-it-move-it", "second"], backend="plain")
    (lab.root / "rules" / "second.md").write_text("Second rule, verbatim.\n  ")
    if launch == "tmux":
        use_tmux(monkeypatch, lab, {"ORCA_FROM_SERVER": "1"})
    go = lab.tmp / "go"
    lab.set_behaviour(
        f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        steward lane heartbeat --phase implementing
        steward lane escalate --body "need a token"
        steward lane ask --question "Which way?" --options left,right --wait 30 > {lab.tmp}/answer
        steward lane done --outcome succeeded --body "did it"
        """
    )
    orca = {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "pane_1", "CLAUDECODE": "1"}
    spec = (
        "Build\tthe thing,\r\nnaïvely.\r\n"  # a tab, CRLF and letters past ASCII reach the agent as they are
    )
    lane = lab.started("--kind", "author", "--issue", "4", spec=spec, env=orca)
    assert lane.startswith("lane_")
    assert lab.status(lane) == "starting"

    go.touch()
    lab.wait_kind(lane, "lane.ask")
    assert lab.status(lane) == "asked"
    reply = steward("lane", "reply", lane, "--body", "left", cwd=lab.root)
    assert reply.returncode == 0, reply.stderr
    lab.wait_kind(lane, "lane.done")
    assert lab.status(lane) == "done"

    kinds = [
        kind
        for kind in lab.kinds(lane)
        if kind
        in ("lane.started", "lane.heartbeat", "lane.escalation", "lane.ask", "lane.reply", "lane.done")
    ]
    assert kinds == [
        "lane.started",
        "lane.heartbeat",
        "lane.escalation",
        "lane.ask",
        "lane.reply",
        "lane.done",
    ]
    ask_id = next(event["id"] for event in lab.events(lane) if event["kind"] == "lane.ask")
    assert (lab.tmp / "answer").read_text() == f"{ask_id}\nleft\n"

    call = lab.call(1)
    assert not [name for name in call["env"] if name.startswith("ORCA_") or name == "CLAUDECODE"]
    assert (call["env"]["STEWARD_LANE"], call["env"]["STEWARD_PROJECT"]) == (lane, str(lab.root))
    started = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.started")
    supervisor = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor")
    assert supervisor["via"] == launch
    worktree = started["worktree"]
    assert call["cwd"] == worktree
    argv = call["argv"]
    assert argv[:3] == ["-p", "--permission-mode", "dontAsk"] and "bypassPermissions" not in argv
    assert argv[argv.index("--setting-sources") + 1] == ""  # a checkout's .claude/settings.json never loads
    assert argv[argv.index("--allowedTools") + 1] == "Bash,Read,Edit,Write,Glob,Grep"
    # No interactive question to the owner (#448)
    assert json.loads(argv[argv.index("--settings") + 1])["permissions"] == {"deny": ["AskUserQuestion"]}
    assert argv[argv.index("--session-id") + 1] == started["session"]
    assert str(uuid.UUID(started["session"], version=4)) == started["session"]  # a UUID, as Claude takes one
    mcp = argv[argv.index("--mcp-config") + 1]
    assert "--strict-mcp-config" in argv and json.loads(Path(mcp).read_text()) == {"mcpServers": {}}
    assert "--no-chrome" in argv  # whose server ~/.claude.json or the environment can turn on past the flag
    # An empty set: no server, none allowed and none recorded (DESIGN §7)
    assert json.loads(argv[argv.index("--settings") + 1])["allowedMcpServers"] == [] and started["mcp"] == []
    assert git("status", "--porcelain", cwd=worktree) == ""  # the repo's own .steward/mcp.json untouched

    # The brief: the preamble, the contract, the brief and the author's snippets, verbatim and in order.
    stdin = call["stdin"]
    assert stdin.startswith(f"# Steward lane {lane}\n")
    parts = [skill("steward-lane"), spec, RULE, "Second rule, verbatim.\n  "]
    positions = [stdin.index(part) for part in parts]
    assert positions == sorted(positions) and stdin.endswith(parts[-1])
    assert [rule["name"] for rule in started["rules"]] == ["touch-it-move-it", "second"]
    # Every blob it names holds what it should: `lane start` names them, and the append stores them (#379).
    assert [blobs.get(lab.root, rule["blob"]).decode() for rule in started["rules"]] == parts[2:]
    assert blobs.get(lab.root, started["spec"]).decode() == spec
    assert json.loads(blobs.get(lab.root, started["argv"])) == lanerecord.owned(lab.root, lane)["argv"]
    assert blobs.get(lab.root, started["brief"]).decode() == stdin


def test_a_missing_snippet_refuses_before_any_worktree_process_or_event(lab):
    lab.configure(author=["touch-it-move-it", "absent"])
    result = lab.start("--kind", "author")
    assert result.returncode == 1 and "absent" in result.stderr
    assert lab.events() == []
    assert not dispatch.worktrees_dir(lab.root).exists()
    assert lab.call(1) is None


def test_a_brief_that_is_not_utf8_refuses_before_any_worktree_process_or_event(lab):
    # On stdin, which steward reads as UTF-8 with surrogate escapes under any locale (here one whose stdin
    # Python reads strictly), as no event can hold.
    start = ["lane", "start", "--kind", "author", "--spec", "-"]
    env = {"LC_ALL": "en_US.UTF-8"}
    result = steward(*start, cwd=lab.root, stdin=b"Do th\xe9 thing.\n", text=False, env=env)
    assert result.returncode == 1 and b"surrogates not allowed" in result.stderr
    assert lab.events() == []
    assert not dispatch.worktrees_dir(lab.root).exists()
    assert lab.call(1) is None


@pytest.mark.parametrize(("spec", "rule", "setup", "refused"), UNCARRIED.values(), ids=UNCARRIED)
def test_a_control_character_in_the_agents_input_refuses_the_start_in_one_line_before_anything_runs(
    lab, spec, rule, setup, refused
):
    # Orca's worker start fails on one with no word of why; the plain backend refuses it the same.
    (lab.root / "rules" / "touch-it-move-it.md").write_text(rule)
    lab.configure(setup=setup)
    result = lab.start("--kind", "author", spec=spec)
    assert result.returncode == 1 and result.stderr.count("\n") == 1 and refused in result.stderr
    assert lab.events() == [] and not dispatch.worktrees_dir(lab.root).exists() and lab.call(1) is None


@pytest.mark.parametrize("project", ["pro" + chr(0x202E) + "ject"], indirect=True)
def test_a_project_root_the_agents_input_cannot_carry_refuses_the_start(lab):
    # The preamble names the root, which steward takes as any UTF-8 path.
    result = lab.start("--kind", "author", spec="Do the thing.\n")
    assert result.returncode == 1 and "the project root holds U+202E" in result.stderr
    assert lab.events() == [] and lab.call(1) is None


def test_a_body_on_stdin_is_read_as_utf8_under_any_locale(lab):
    # The C locale with UTF-8 mode off, where Python reads stdin as ASCII, as the brief is (above).
    go = lab.tmp / "go"
    lab.set_behaviour(f"while [ ! -e {go} ]; do sleep 0.05; done\n")
    lane = lab.started("--kind", "author")
    send, env = ["lane", "send", lane, "--body", "-"], {"LC_ALL": "C", "PYTHONUTF8": "0"}
    sent = steward(*send, cwd=lab.root, stdin="Résumé ✓\n".encode(), text=False, env=env)
    assert sent.returncode == 0, sent.stderr
    messages = [event["data"]["text"] for event in lab.events(lane) if event["kind"] == "lane.message"]
    assert messages == ["Résumé ✓\n"]
    go.touch()
    lab.wait_kind(lane, "lane.exited")


def test_a_root_that_is_not_utf8_is_refused_in_one_line_before_init_or_a_start_writes(lab, tmp_path):
    # A line break and ESC in the root too, which the one line shows as escapes.
    needs("names of any bytes", tmp_path)
    registry = Path(os.environ["XDG_CONFIG_HOME"], "steward")
    kept = {path.name: path.read_bytes() for path in registry.iterdir()}
    fresh = tmp_path / "fresh\n\x1b[31m\udcff"
    result = steward("init", str(fresh))
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == (
        f"steward init: {tmp_path}/fresh\\n\\x1b[31m\\xff is not UTF-8, as a project root must be\n"
    )
    assert not fresh.exists()
    assert {path.name: path.read_bytes() for path in registry.iterdir()} == kept

    local = sorted(path.relative_to(lab.root) for path in (lab.root / "local").rglob("*"))  # init's host id
    moved = lab.root.rename(tmp_path / "project\n\x1b[31m\udcff")  # a project moved under such a path
    result = steward("lane", "start", "--kind", "author", "--spec", "-", cwd=moved, stdin="Do the thing.")
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == (
        f"steward lane start: {tmp_path}/project\\n\\x1b[31m\\xff is not UTF-8, as a project root must be\n"
    )
    assert list((moved / "state" / "log").iterdir()) == []
    assert sorted(path.relative_to(moved) for path in (moved / "local").rglob("*")) == local
    assert lab.call(1) is None
    moved.rename(lab.root)


WRITES = [
    ["lane", "start", "--kind", "author", "--spec", "-"],
    ["lane", "start", "--kind", "author", "--pr", "7", "--resume", "lane_01X", "--spec", "-"],
    ["lane", "retire", "lane_01X"],
    ["lane", "send", "lane_01X", "--body", "go"],
    ["lane", "reply", "lane_01X", "--body", "yes"],
    ["expect", "add", "--what", "a verdict", "--due", "1h"],
    ["expect", "close", "exp_x"],
    ["pin", "the demo"],
    ["unpin", "pin_x"],
    ["inbox", "drain"],
    ["blob", "put"],
    ["watch", "inbox"],
]
SEED = b"a blob a lane reads"
READS = [
    ["now"],
    ["log"],
    ["view", "--port", "0"],
    ["lane", "list"],
    ["lane", "show", "lane_01X"],
    ["expect", "list"],
    ["blob", "cat", f"blob:{hashlib.sha256(SEED).hexdigest()}"],
    ["cache", "rebuild"],
]


def tree(lab):
    """Every path under the lab and each file's bytes, but the host-local, derived cache a read refreshes."""
    caches = cache.path(lab.root).parent
    paths = [path for path in lab.tmp.rglob("*") if not path.is_relative_to(caches)]
    return {path: path.read_bytes() if path.is_file() else None for path in paths}


@pytest.mark.parametrize("command", WRITES + READS, ids=" ".join)
def test_only_the_coordinator_writes_to_the_project_and_anyone_reads_it(lab, command):
    # A lane's demo with its cwd outside the project still inherits STEWARD_PROJECT, a lane may cd into the
    # root, an Orca worker or a coordinator names the project from outside its root, a plain lane's command
    # without STEWARD_LANE finds the root above its worktree, and an Orca lane, which has no STEWARD_LANE, may
    # cd up out of its worktree to local/ or the root, where only its ORCA_WORKTREE_ID tells (#124): none may
    # write to the project, and each may read it.
    # The timeout bounds a watcher that is let through.
    scratch = lab.tmp / "scratch"
    scratch.mkdir()
    # A start cut off before lane.started: `now` reads it as unfinished, and `lane retire` would remove it.
    lanerecord.write_record(lab.root, "lane_01X", {"backend": "plain", "kind": "author"})
    worktree = dispatch.worktrees_dir(lab.root) / "lane_01W"
    (worktree / "src").mkdir(parents=True)
    lanerecord.write_record(
        lab.root, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(worktree)}
    )
    blobs.put(lab.root, SEED)
    before = tree(lab)
    lane = lab.lane_env("lane_01X")
    above = [lab.root / "local", dispatch.worktrees_dir(lab.root)]  # under the root, in no lane's worktree
    for cwd, flag, env in [
        (scratch, [], lane),
        (lab.root, [], lane),
        (lab.root, [], {"ORCA_WORKTREE_ID": f"repo_app::{worktree}"}),
        (scratch, ["--project", str(lab.root)], {}),
        (worktree / "src", [], {}),
        *[(cwd, [], {}) for cwd in above],
    ]:
        if command[0] == "view":  # it serves until stopped, once it prints its URL
            with subprocess.Popen(
                [CHECKOUT / "bin" / "steward", *command, *flag],
                cwd=cwd,
                env={**os.environ, **env},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as served:
                url = served.stdout.readline() if select.select([served.stdout], [], [], 20)[0] else ""
                served.kill()  # before any assert: the with's exit waits for it, which serves until stopped
                assert url.startswith("http://127.0.0.1:"), f"no URL within 20 s: {served.stderr.read()}"
            continue
        result = steward(*command, *flag, cwd=cwd, stdin="Do the thing.", env=env, timeout=10)
        if command in WRITES:
            assert result.returncode == 1
            where = "only its coordinator runs it, at or below its root but outside its local/"
            assert f"refused: this command writes to {lab.root}, so {where}" in result.stderr
            # Role unknown may be an Orca lane, under local/ or outside the root: the hint names its place.
            unknown = f"from {lab.root} or below, outside {lab.root / 'local'}. A lane runs steward from its"
            hinted = bool(flag) or cwd in above
            assert (unknown in result.stderr) == hinted and "env -i" in result.stderr, result.stderr
        else:  # `lane show` of a lane the lab lacks fails, but on its own error
            assert "refused" not in result.stderr, result.stderr
            assert result.returncode == 0 or (
                command[:2] == ["lane", "show"] and "no lane" in result.stderr
            ), result.stderr
            assert command != ["now"] or "lane_01X  author  -" in result.stdout
            assert command[:2] != ["blob", "cat"] or result.stdout == SEED.decode()
    assert tree(lab) == before


def supervise(lab, lane, *args, cwd=None, env=None):
    """`steward lane supervise` with `args`, run as `plainspawn.spawn` runs it, which holds the lane's lock
    until the launch record names it: a supervisor no record names starts no agent (#489)."""
    with lanelock.locked(lab.root, lane):
        argv = [CHECKOUT / "bin" / "steward", "lane", "supervise", *args]
        child = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            env={**os.environ, **(env or {})},
        )
        lanerecord.update_record(lab.root, lane, supervisor=plainspawn._identified(child.pid))
    out, err = child.communicate(timeout=TIMEOUT)
    return subprocess.CompletedProcess(argv, child.returncode, out, err)


LANE_COMMANDS = [
    ["lane", "done", "--outcome", "succeeded", "--body", "did it"],
    ["lane", "ask", "--question", "Which way?", "--wait", "0"],
    ["lane", "heartbeat", "--phase", "demo"],
    ["lane", "escalate", "--body", "need a token"],
    ["lane", "check"],
    ["lane", "supervise"],
    ["note", "a demo's note"],
]


@pytest.mark.parametrize("command", LANE_COMMANDS, ids=" ".join)
def test_a_lane_command_writes_only_as_a_live_lane_of_the_project(lab, command):
    # A lane's scratch demo whose fake agent inherits the owner's STEWARD_PROJECT names a lane that is not
    # the project's, or a lane retired there: neither writes to the project. Which lanes are the project's
    # live ones rests on the launch records alone, so a lane.started the log holds makes none. A lane
    # supervises only itself, and only the coordinator any lane of its project, but never a retired one: role
    # unknown, which an Orca lane under local/ or outside the root is too, is no coordinator.
    lanes.append(lab.root, "lane_01FOREIGN", "lane.started", {"backend": "plain"}, os.environ, by="root")
    lanerecord.write_record(lab.root, "lane_01R", {"backend": "plain", "kind": "author", "retired": True})
    for live in ["lane_01A", "lane_01B"]:
        lanerecord.write_record(lab.root, live, {"backend": "plain", "kind": "author"})
    scratch = lab.tmp / "scratch"
    scratch.mkdir()
    before = tree(lab)
    rows = [
        (lab.lane_env(lane), scratch, lane, f"{lane} is {status} in {lab.root}")
        for lane, status in [("lane_01FOREIGN", "no lane"), ("lane_01R", "retired")]
    ]
    if command == ["lane", "supervise"]:
        only = f"a lane supervises only itself, and only the coordinator of {lab.root} another lane; the role"
        rows += [
            (lab.lane_env("lane_01A"), scratch, "lane_01B", f"{only} here is lane (STEWARD_LANE=lane_01A)"),
            ({}, lab.root, "lane_01R", f"lane_01R is retired in {lab.root}"),
            ({}, scratch, "lane_01B", f"{only} here is unknown"),
            ({}, scratch, "", f"{only} here is unknown"),
        ]
    for env, cwd, lane, says in rows:  # the lanes' STEWARD_PROJECT names the same root as --project
        argv = [*command, lane, "--project", str(lab.root)] if command == ["lane", "supervise"] else command
        result = steward(*argv, cwd=cwd, env=env, timeout=10)
        assert result.returncode == 1
        assert f"refused: {says}" in result.stderr, result.stderr
    assert tree(lab) == before


def test_a_codex_lane_a_codex_root_starts_runs_on_the_owner_s_login(either_lab, monkeypatch):
    # A Codex root runs on a home of steward's in the root (C3, #516), whose login is a link to the owner's;
    # a Codex lane it starts runs on the owner's login all the same (#517): a plain one on the owner's home,
    # an Orca one on a home of its own whose link is to the owner's file, never to the root's link.
    lab, owner = either_lab, either_lab.tmp / "owner-codex"
    owner.mkdir()
    (owner / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(owner))
    inside = codex_root_env(lab.root, lab.tmp / "root-bin")
    lane = lab.started("--kind", "investigate", "--agent", "codex", env=inside)
    call = lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    if hasattr(lab, "orca"):
        home = codexhome.codex_home(lab.root, lane)
        assert call["env"]["CODEX_HOME"] == str(home)
        assert os.readlink(home / "auth.json") == str(owner / "auth.json")
    else:
        assert call["env"]["CODEX_HOME"] == str(owner)


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_plain_codex_lane_runs_on_the_home_its_start_gives_whoever_started_tmux(lab, monkeypatch):
    # Every plain lane of a project runs on one tmux server, whose sessions inherit the environment of the
    # command that started it: a Codex root's, with the root's home and the owner's (#517). A lane started
    # later from the owner's shell runs on the home that shell gives, or on the default where it gives none.
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    monkeypatch.delenv("STEWARD_TMUX")
    first, given = lab.tmp / "first-codex", lab.tmp / "given-codex"
    first.mkdir()
    (first / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(first))
    inside = codex_root_env(lab.root, lab.tmp / "root-bin")
    lab.set_behaviour('[ "$1" = 1 ] && exec sleep 60; exit 0')  # the first lane keeps the server
    lab.started("--kind", "investigate", "--agent", "codex", env=inside)
    lab.wait(lambda: lab.call(1), what="the first agent")
    lab.started("--kind", "investigate", "--agent", "codex", env={"CODEX_HOME": str(given)})
    assert lab.wait(lambda: lab.call(2), what="the second agent")["env"]["CODEX_HOME"] == str(given)
    monkeypatch.delenv("CODEX_HOME")
    lab.started("--kind", "investigate", "--agent", "codex")
    assert "CODEX_HOME" not in lab.wait(lambda: lab.call(3), what="the third agent")["env"]


def test_every_lane_verb_logs_its_lane_and_makes_no_host_id(either_lab):
    # The actor decides whether a write may make the host id (#400): every event a lane's own command writes,
    # on either backend, its supervisor's included (a Claude session, a Codex one, a relaunch, each exit, a
    # log it cannot open), is the lane's, so none of them makes local/host-id. Orca's reply and message, sent
    # with Orca alone, are the lane's to log when it reads them.
    lab, host_id, orca = either_lab, either_lab.root / "local" / "host-id", hasattr(either_lab, "orca")
    go, replied, asked = lab.tmp / "go", lab.tmp / "replied", lab.tmp / "asked"
    verbs = f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        [ "$2" = codex ] && echo '{{"type":"thread.started","thread_id":"thread-42"}}'
        steward lane heartbeat --phase testing
        steward lane escalate --body "need a token"
        steward lane ask --question "Which way?" --wait 0 > {asked}.tmp; mv {asked}.tmp {asked}
        while [ ! -e {replied} ]; do sleep 0.05; done
        steward lane ask --resume "$(cat {asked})" --wait 0
        steward lane check
        steward lane done --outcome succeeded --body "did it"
        """
    if not orca:  # each lane's first launch exits at once; the test supervises its second itself
        agents = ["claude", "codex", "claude"]  # the second Claude's own session is the one it resumes
        started = [lab.started("--kind", "author", "--agent", agent) for agent in agents]
        for lane in started:
            lab.wait_unlocked(lane, "lane.exited")
            lanes.append(lab.root, lane, "lane.message", {"text": "steer left"}, os.environ, by="root")
        replied.touch()  # the coordinator's message is the one the lane reads
    lab.set_behaviour(verbs)
    if orca:  # its worker reads the behaviour as it starts, and waits
        started = [lab.started("--kind", "author")]
    before = {event["id"] for event in lab.events()}
    host_id.unlink()
    old_host_id()
    go.touch()
    expected = ["lane.heartbeat", "lane.escalation", "lane.ask", "lane.read", "lane.done"]
    if not orca:  # the last lane's supervisor relaunches it with the coordinator's message still unread
        claude, codex, relaunched = started
        for lane, relaunch in [(claude, []), (codex, []), (relaunched, ["--relaunch"])]:
            supervised = supervise(lab, lane, lane, *relaunch, env=lab.lane_env(lane))
            assert supervised.returncode == 0, supervised.stderr
        log = dispatch.worktrees_dir(lab.root) / f"{codex}.log"
        log.unlink()
        log.symlink_to(lab.tmp / "elsewhere")  # a lane replaced it: its supervisor cannot start
        assert steward("lane", "supervise", codex, env=lab.lane_env(codex)).returncode == 1
        written = {claude: [*expected, "lane.session", "lane.exited"]}
        written[codex] = [*expected, "lane.session", "lane.exited", "lane.exited"]
        resumed = [kind for kind in expected if kind != "lane.read"]  # its stdin delivered the message
        written[relaunched] = [*resumed, "lane.resumed", "lane.exited"]
    else:
        [lane] = started
        lab.wait(asked.exists, what="the lane's ask", lane=lane)  # replied after it, the reply stays unread
        dispatched = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.dispatched")
        ask = next(event["data"]["message"] for event in lab.events(lane) if event["kind"] == "lane.ask")
        for argv in [
            ["reply", "--id", ask],
            ["send", "--to", f"dispatch:{dispatched['dispatch']}", "--type", "status", "--subject", "s"],
        ]:
            sent = subprocess.run(
                ["orca-ide", "orchestration", *argv, "--body", "left", "--json"], capture_output=True
            )
            assert sent.returncode == 0, sent.stderr
        replied.touch()
        lab.wait_kind(lane, "lane.done")
        written = {lane: [*expected, "lane.reply", "lane.read", "lane.message"]}
    logged = [
        (event["subject"], event["kind"], event["actor"])
        for event in lab.events()
        if event["id"] not in before
    ]
    rows = [
        (lanes.subject(lane), kind, lanes.actor(lane)) for lane, kinds in written.items() for kind in kinds
    ]
    assert (sorted(logged), host_id.exists()) == (sorted(rows), False)


@pytest.mark.parametrize("tamper", ["forged lane.started", "cache update", "unreadable cache"])
def test_which_lane_a_cwd_is_rests_on_the_launch_records_alone(lab, tamper):
    # A lane may write the log and the cache, never the launch records: what it writes there never makes the
    # root a lane's or its worktree the coordinator's, for the write gate, `doctor` or a lane's own commands,
    # and an unreadable cache crashes none of them.
    worktree = dispatch.worktrees_dir(lab.root) / "lane_01W"
    (worktree / "src").mkdir(parents=True)
    lanerecord.write_record(
        lab.root, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(worktree)}
    )
    started = {"kind": "author", "worktree": str(worktree)}
    lanes.append(lab.root, "lane_01W", "lane.started", started, os.environ, by="root")
    if tamper == "forged lane.started":
        forged = {"kind": "author", "worktree": str(lab.root)}
        lanes.append(lab.root, "lane_01W", "lane.started", forged, os.environ, by=lanes.actor("lane_01W"))
    elif tamper == "cache update":
        connection = cache.refresh(lab.root)
        connection.execute("UPDATE lanes SET worktree_path = ? WHERE id = 'lane_01W'", (str(lab.root),))
        connection.close()
    else:
        cache.path(lab.root).parent.mkdir(parents=True)
        cache.path(lab.root).write_bytes(b"not a database\n" * 512)
    for cwd, role, terminal in [(lab.root, "coordinator", lab.root), (worktree / "src", "lane", worktree)]:
        added = steward("expect", "add", "--what", "a verdict", "--due", "1h", cwd=cwd)
        orca = {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "1"}
        doctor = steward("doctor", "--json", cwd=cwd, env={**orca, "ORCA_WORKTREE_ID": f"repo::{terminal}"})
        assert "Traceback" not in added.stderr + doctor.stderr
        assert added.returncode == (0 if role == "coordinator" else 1), added.stderr
        checks = {check["name"]: check["detail"] for check in json.loads(doctor.stdout)["checks"]}
        assert checks["role"].startswith(role), checks["role"]
        assert checks["orca.in_terminal"].startswith("yes"), checks["orca.in_terminal"]  # its lane's worktree
    beat = steward("lane", "heartbeat", "--phase", "testing", cwd=worktree / "src")
    if tamper == "unreadable cache":  # the heartbeat folds the lane from the cache: one line, no traceback
        said = f"{cache.path(lab.root)} is no database SQLite can read (file is not a database)"
        remedy = f"while no steward process or lane runs, {CACHE_REMEDY}"
        assert beat.stderr == f"steward lane heartbeat: {said}, so steward does not use it: {remedy}\n"
        cache.path(lab.root).unlink()  # derived, so the lab's own reads rebuild it from the log
    else:
        assert beat.returncode == 0, beat.stderr
        assert lab.kinds("lane_01W")[-1] == "lane.heartbeat"
    for cwd, actor in [(lab.root, "root"), (worktree / "src", "lane:lane_01W")]:  # who the note says wrote it
        noted = steward("note", "who wrote this", cwd=cwd)
        assert noted.returncode == 0, noted.stderr
        assert [event["actor"] for event in lab.events() if event["id"] == noted.stdout.strip()] == [actor]


def test_ask_prints_its_id_before_waiting_and_is_resumed_without_a_second_ask(lab):
    lane = lab.started("--kind", "investigate")
    lab.wait_kind(lane, "lane.exited")
    asking = subprocess.Popen(
        ["steward", "lane", "ask", "--question", "ok?", "--wait", "60"],
        stdout=subprocess.PIPE,
        text=True,
        env=lab.agent_env(lane),
    )
    assert select.select([asking.stdout], [], [], 10)[0], "no ask id before the wait"
    ask_id = asking.stdout.readline().strip()
    asking.kill()  # the agent's harness kills the tool call during the wait
    asking.wait()
    assert [event["id"] for event in lab.events(lane) if event["kind"] == "lane.ask"] == [ask_id]

    waited = steward("lane", "ask", "--resume", ask_id, "--wait", "0", env=lab.lane_env(lane))
    assert (waited.returncode, waited.stdout) == (3, "")
    assert steward("lane", "reply", lane, "--body", "yes", cwd=lab.root).returncode == 0
    assert steward("lane", "check", env=lab.lane_env(lane)).stdout == f"reply to {ask_id}: yes\n"
    assert steward("lane", "check", env=lab.lane_env(lane)).stdout == ""  # read once
    resumed = steward("lane", "ask", "--resume", ask_id, env=lab.lane_env(lane))
    assert (resumed.returncode, resumed.stdout) == (0, "yes\n")
    assert lab.kinds(lane).count("lane.ask") == 1
    again = steward("lane", "reply", lane, "--ask", ask_id, "--body", "no", cwd=lab.root)
    assert again.returncode == 1 and lab.kinds(lane).count("lane.reply") == 1


def test_check_shows_the_messages_here_and_holds_the_rest_from_one_whose_blob_has_not_synced(lab):
    # A long message's text is a blob, which syncs apart from its event (#259): `lane check` shows the ones
    # before it and marks only those read, says once that it waits, and shows it once it arrives. A blob that
    # is here but refused still refuses the whole check, marking nothing read, and so does a link at its
    # fan-out directory or the store, which refuses as an OSError, not a BlobError (#261).
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    first = lanes.append(lab.root, lane, "lane.message", {"text": "steer left"}, os.environ, by="root")
    text = "and then " * 1000 + "stop"
    held = lanes.append(lab.root, lane, "lane.message", {"text": text}, os.environ, by="root")
    last = lanes.append(lab.root, lane, "lane.message", {"text": "and stop"}, os.environ, by="root")
    sha = held["data"]["text"].removeprefix(blobs.PREFIX)
    store, blob, moved = lab.root / "state" / "blobs", blobs.path(lab.root, sha), lab.tmp / "moved"
    for linked in [blob, blob.parent, store]:  # each a link to the real one, so the blob is there through it
        linked.rename(moved)
        linked.symlink_to(moved)
        refused = steward("lane", "check", env=lab.lane_env(lane))
        said = f"{linked} is a link, so steward does not use it: {REMEDY}. It leads to: {moved}"
        if linked == blob:
            said = (
                f"blob {sha} in {store} is a symlink or not a regular file, so it is refused: {blobs.FOREIGN}"
            )
        assert (refused.returncode, refused.stdout) == (1, "")
        assert refused.stderr == f"steward lane check: {said}\n"
        assert lanes.read(lab.root, lane).read == set()
        linked.unlink()
        moved.rename(linked)
    blob.unlink()
    waits = f"message {held['id']} waits for its blob to sync here, and every later one with it (check again)"
    for shown in [f"message {first['id']}: steer left\n", ""]:
        checked = steward("lane", "check", env=lab.lane_env(lane))
        assert (checked.returncode, checked.stdout) == (0, shown)
        assert checked.stderr == f"steward lane check: {waits}: no blob {sha} in {store}\n"
    assert lanes.read(lab.root, lane).read == {first["id"]}
    blobs.put(lab.root, text.encode())
    checked = steward("lane", "check", env=lab.lane_env(lane))
    assert checked.stdout == f"message {held['id']}: {text}\nmessage {last['id']}: and stop\n"
    assert checked.stderr == ""


def test_ask_resume_waits_for_a_reply_whose_blob_has_not_synced_and_then_prints_it(lab):
    # The reply is here but its text is a blob not synced yet (#259): no reply yet, as the lane is told, kept
    # unread, never a failure; once it arrives the resume prints it. `lane ask` and `lane check` name it by
    # its ask, the id the lane resumes it with.
    lane = lab.started("--kind", "investigate")
    lab.wait_kind(lane, "lane.exited")
    asked = steward("lane", "ask", "--question", "ok?", "--wait", "0", env=lab.lane_env(lane))
    ask_id = asked.stdout.strip()
    text = "yes, and " * 1000 + "go"
    reply = lanes.append(lab.root, lane, "lane.reply", {"ask": ask_id, "text": text}, os.environ, by="root")
    sha = reply["data"]["text"].removeprefix(blobs.PREFIX)
    blobs.path(lab.root, sha).unlink()
    checked = steward("lane", "check", env=lab.lane_env(lane))
    named = checked.stderr.partition(" waits ")[0].rpartition(" ")[2]  # the id the lane acts on
    assert (checked.returncode, checked.stdout) == (0, "")
    waited = steward("lane", "ask", "--resume", named, "--wait", "0", env=lab.lane_env(lane))
    get = f"get it with `steward lane ask --resume {ask_id}` or `steward lane check`"
    missing = f"no blob {sha} in {lab.root / 'state' / 'blobs'}"
    said = f"steward lane ask: reply to {ask_id} waits for its blob to sync here; {get}: {missing}\n"
    assert (waited.returncode, waited.stdout, waited.stderr) == (3, "", said)
    assert lanes.read(lab.root, lane).read == set()
    blobs.put(lab.root, text.encode())
    resumed = steward("lane", "ask", "--resume", ask_id, "--wait", "0", env=lab.lane_env(lane))
    assert (resumed.returncode, resumed.stdout) == (0, text + "\n")
    assert lanes.read(lab.root, lane).read == {reply["id"]}


def test_the_default_wait_is_per_agent(lab):
    # Below each agent's tool timeout: 5 s for Codex, 90 s for Claude (DESIGN §2).
    codex, claude = (
        lab.started("--kind", "investigate", "--agent", "codex"),
        lab.started("--kind", "investigate"),
    )
    for lane in (codex, claude):
        lab.wait_kind(lane, "lane.exited")
    waiting = {
        lane: subprocess.Popen(
            ["steward", "lane", "ask", "--question", "q"],
            stdout=subprocess.PIPE,
            text=True,
            env=lab.agent_env(lane),
        )
        for lane in (codex, claude)
    }
    assert waiting[codex].wait(timeout=20) == 3
    assert waiting[claude].poll() is None  # still waiting, past Codex's 5 s
    assert steward("lane", "reply", claude, "--body", "late", cwd=lab.root).returncode == 0
    assert waiting[claude].wait(timeout=20) == 0
    assert waiting[claude].stdout.read().splitlines()[1:] == ["late"]


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_lane_that_exited_after_ask_is_resumed_in_its_session_by_the_reply(lab, monkeypatch, agent):
    if agent == "codex":
        use_tmux(monkeypatch, lab)  # only the supervisor sees Codex's thread id on the tmux path
    lab.set_behaviour(
        """
        if [ "$1" = 1 ]; then
            [ "$2" = codex ] && echo '{"type":"thread.started","thread_id":"thread-42"}'
            steward lane ask --question "ok?" --wait 0
            exit 0
        fi
        steward lane heartbeat --phase resumed
        """
    )
    lane = lab.started("--kind", "author", "--agent", agent)
    lab.wait_kind(lane, "lane.exited")
    assert lab.status(lane) == "asked"
    assert steward("lane", "reply", lane, "--body", "go ahead", cwd=lab.root).returncode == 0
    lab.wait_kind(lane, "lane.heartbeat")

    kinds = lab.kinds(lane)
    assert kinds.count("lane.ask") == 1
    tail = [kind for kind in kinds if kind in ("lane.ask", "lane.exited", "lane.reply", "lane.resumed")]
    assert tail[:4] == ["lane.ask", "lane.exited", "lane.reply", "lane.resumed"]
    session = [event["data"]["session"] for event in lab.events(lane) if event["kind"] == "lane.session"]
    launch, relaunch = lab.call(1)["argv"], lab.call(2)["argv"]
    if agent == "claude":
        index = launch.index("--session-id")
        assert session == [launch[index + 1]]
        assert relaunch == launch[:index] + launch[index + 2 :] + ["--resume", session[0]]
    else:
        assert session == ["thread-42"]
        assert "--ignore-user-config" in launch and not [arg for arg in launch if "mcp_servers" in arg]
        # Nor the servers Codex's default features bring in: a ChatGPT login's apps and plugins, a skill's
        # dependencies; a relaunch keeps the switches.
        switches = [f"features.{name}=false" for name in ("apps", "plugins", "skill_mcp_dependency_install")]
        assert all(launch[launch.index(switch) - 1] == "-c" for switch in switches)
        assert relaunch[: len(launch)] == launch
        # The shared repo's config and hooks are never writable to the lane, only what a commit writes, and
        # of steward's root the state and the cache's own directory, never one holding the launch records or
        # the watchers' check copies.
        writable = {
            path for path, access in codex_profile(launch).items() if access == "write" and path[0] == "/"
        }
        common = lab.source / ".git"
        gitdir = lanerecord.owned(lab.root, lane)["gitdir"]
        shared = [str(common / name) for name in ("objects", "refs", "logs", "lfs")]
        assert writable == {str(lab.root / "state"), str(lab.root / "local" / "cache"), *shared, gitdir}
        assert relaunch == [*launch, "resume", "thread-42", "-"]
    assert "go ahead" in lab.call(2)["stdin"]


def test_a_reply_written_while_the_agent_is_still_exiting_is_delivered_by_its_supervisor(lab):
    release, asked = lab.tmp / "release", lab.tmp / "asked"
    lab.set_behaviour(
        f"""
        if [ "$1" = 1 ]; then
            steward lane ask --question "ok?" --wait 0
            touch {asked}
            while [ ! -e {release} ]; do sleep 0.05; done
            exit 0
        fi
        steward lane heartbeat --phase resumed
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait(asked.exists, what="the lane's ask", lane=lane)  # replied after it, the reply stays unread
    assert steward("lane", "reply", lane, "--body", "while exiting", cwd=lab.root).returncode == 0
    release.touch()
    lab.wait_kind(lane, "lane.heartbeat")
    kinds = lab.kinds(lane)
    assert "lane.exited" not in kinds[: kinds.index("lane.resumed")]
    assert "while exiting" in lab.call(2)["stdin"]


def test_a_message_to_an_exited_lane_relaunches_it_and_a_settled_lane_refuses_one(lab):
    lab.set_behaviour(
        """
        [ "$1" = 2 ] && steward lane done --outcome succeeded --body "read it"
        exit 0
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    # Its supervisor recorded its exit but has not ended yet (#232): the send stops it before it relaunches.
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", lane]
    ending = subprocess.Popen(sleeping, start_new_session=True)
    try:
        stand_in = {"pid": ending.pid, "pid_start": process.start_time(ending.pid), "via": "background"}
        lanerecord.update_record(lab.root, lane, supervisor=stand_in)
        sent = steward("lane", "send", lane, "--body", "also do this", cwd=lab.root)
        assert sent.returncode == 0, sent.stderr
        assert ending.poll() is not None
    finally:
        ending.kill()
        ending.wait()
    lab.wait_kind(lane, "lane.exited", count=2)
    assert "also do this" in lab.call(2)["stdin"]
    assert lab.status(lane) == "done"

    late = steward("lane", "send", lane, "--body", "one more", cwd=lab.root)
    assert late.returncode == 1 and "done" in late.stderr
    assert lab.kinds(lane).count("lane.message") == 1
    assert lab.call(3) is None
    retried = steward("lane", "done", "--outcome", "failed", "--body", "retry", env=lab.lane_env(lane))
    assert retried.returncode == 1 and lab.kinds(lane).count("lane.done") == 1


def test_a_relaunch_stops_the_last_supervisor_before_it_starts_the_next(lab, monkeypatch):
    # The last supervisor recorded its exit but has not ended yet (#232): the relaunch's start finds it
    # already gone, never beside the next one for a moment (#270).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", lane]
    ending = subprocess.Popen(sleeping, start_new_session=True)
    gone, popen = [], subprocess.Popen

    def started(argv, *args, **kwargs):
        if "supervise" in argv:
            gone.append(ending.poll() is not None)
        return popen(argv, *args, **kwargs)

    try:
        stand_in = {"pid": ending.pid, "pid_start": process.start_time(ending.pid), "via": "background"}
        lanerecord.update_record(lab.root, lane, supervisor=stand_in)
        monkeypatch.setattr(subprocess, "Popen", started)
        with lanelock.locked(lab.root, lane):
            plainspawn.spawn(lab.root, lane, dict(os.environ), relaunch=True)
    finally:
        ending.kill()
        ending.wait()
    assert gone == [True]
    lab.wait_kind(lane, "lane.exited", count=2)


def test_a_lane_that_reported_done_is_not_relaunched_for_a_message_it_left_unread(lab):
    go = lab.tmp / "go"
    lab.set_behaviour(
        f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        steward lane done --outcome succeeded --body "finished without checking"
        """
    )
    lane = lab.started("--kind", "author")
    # Nor while its supervisor runs, though the lane wrote a lane.exited: never two agents in one tree.
    lanes.append(lab.root, lane, "lane.exited", {}, os.environ, by=lanes.actor(lane))
    assert steward("lane", "send", lane, "--body", "too late", cwd=lab.root).returncode == 0
    assert lab.kinds(lane).count("lane.supervisor") == 1
    go.touch()
    lab.wait_kind(lane, "lane.exited", count=2)
    assert lab.call(2) is None and "lane.resumed" not in lab.kinds(lane)


def test_a_delivery_the_relaunched_agent_never_acted_on_is_delivered_again(lab):
    # The relaunch crashes before any lane command, so the reply on its stdin may be lost: deliver it again.
    lab.set_behaviour(
        """
        case "$1" in
            1) steward lane ask --question "ok?" --wait 0 ;;
            2) exit 1 ;;
            *) steward lane heartbeat --phase resumed ;;
        esac
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    assert steward("lane", "reply", lane, "--body", "again", cwd=lab.root).returncode == 0
    lab.wait_kind(lane, "lane.heartbeat")
    assert "again" in lab.call(2)["stdin"] and "again" in lab.call(3)["stdin"]
    lab.wait_kind(lane, "lane.exited", count=2)
    assert lab.call(4) is None


def test_an_agent_that_crashes_on_every_relaunch_is_relaunched_at_most_three_times(lab):
    lab.set_behaviour(
        """
        [ "$1" = 1 ] && steward lane ask --question "ok?" --wait 0 && exit 0
        exit 1
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    assert steward("lane", "reply", lane, "--body", "again", cwd=lab.root).returncode == 0
    lab.wait_kind(lane, "lane.exited", count=2)
    assert all("again" in lab.call(number)["stdin"] for number in (2, 3, 4)) and lab.call(5) is None
    exited = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1]
    assert exited["code"] == 1 and "did not act on its unread messages" in exited["reason"]


def test_an_agent_whose_last_line_holds_a_secret_still_exits_without_it(lab):
    # The error's cut keeps the line's first `head` bytes, which end in the token's first 19 characters, a
    # prefix too short for its pattern, and its last: the line is withheld by the whole.
    head = (log.ERROR_BYTES - len(log.CUT.encode())) // 2
    lab.set_behaviour(f"printf '%0{head - 20}d {GITHUB_TOKEN} %0{log.ERROR_BYTES}d\\n' 0 0; exit 1")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    exited = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited")
    assert "GitHub token" in exited["error"] and "ghp_" not in exited["error"]
    assert lab.status(lane) == "exited"


# Lines from 2 up and `the end`, as many as the pipe on its stdout holds (a page where its size is unknown),
# so it never blocks; the last number goes to the file it names.
FILLS_ITS_PIPE = """python3 -c 'import fcntl, sys
room = (fcntl.fcntl(1, fcntl.F_GETPIPE_SZ) if hasattr(fcntl, "F_GETPIPE_SZ") else 4096) - len("the end")
said = "".join(f"{n}\\n" for n in range(2, 20000))
said = said[: said.rindex("\\n", 0, room) + 1]
open(sys.argv[1], "w").write(said.split()[-1])
sys.stdout.write(said + "the end")'"""


def test_a_child_the_agent_left_holding_its_output_neither_holds_back_its_exit_nor_outlives_a_retire(lab):
    # The supervisor waited for the pipe's end, which a child the agent left (`server &`) holds (#330). It
    # stops while the agent writes and exits, so every line is still in the pipe when it reads again: on a
    # 64 KiB pipe, more than its one read before it sees the exit takes (32 KiB), which ends inside a line,
    # so the drain carries that line's head.
    needs("/proc")
    go, agent, leftover, last = lab.tmp / "go", lab.tmp / "agent", lab.tmp / "leftover", lab.tmp / "last"
    lab.set_behaviour(
        f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        sleep 600 &
        echo $! > {leftover}
        {FILLS_ITS_PIPE} {last}
        echo $PPID > {agent}
        exit 1
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    (supervisor,) = [event["data"]["pid"] for event in lab.events(lane) if event["kind"] == "lane.supervisor"]
    os.kill(supervisor, signal.SIGSTOP)
    try:
        go.touch()
        pid = int(lab.wait(lambda: agent.exists() and agent.read_text().strip(), what="the agent's pid"))
        lab.wait(lambda: process.start_time(pid) is None, what="the agent's exit")
    finally:
        os.kill(supervisor, signal.SIGCONT)
    lab.wait_kind(lane, "lane.exited")
    sleep = int(leftover.read_text())
    assert process.start_time(sleep) is not None  # the exit never waited for it
    log = (dispatch.worktrees_dir(lab.root) / f"{lane}.log").read_text()
    assert "".join(f"{number}\n" for number in range(2, int(last.read_text()) + 1)) + "the end" in log
    exited = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited")
    assert exited["code"] == 1 and exited["error"] == "the end"
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    lab.wait(lambda: process.start_time(sleep) is None, what="the leftover's end")


CUT_KEEPS = (log.ERROR_BYTES - 30) // 2  # of a line's start and of its end, beside a 27-byte cause and CUT


@pytest.mark.parametrize(
    "line",
    [
        # Its first and last ERROR_BYTES characters, joined, would make a GitHub token of two harmless words.
        "x" * 1991 + " ghp_A1b2" + " " * 1000 + "A1b2" * 8 + " " + "y" * 1967,
        # The start the cut keeps would end in AKIA and 16, the mark meeting the pattern's right guard.
        "a" * (CUT_KEEPS - 21) + " AKIAABCDEFGHIJKLMNOPQRST " + "a" * log.ERROR_BYTES,
        # The same right after a byte that is not UTF-8, whose escape is 5 bytes in JSON.
        os.fsdecode(b"a" * (CUT_KEEPS - 25) + b"\xffAKIAABCDEFGHIJKLMNOPQ" + b"a" * log.ERROR_BYTES),
        # The end the cut keeps would start a GitHub token, the mark meeting its left guard.
        "b" * log.ERROR_BYTES + "a" + GITHUB_TOKEN + "c" * (CUT_KEEPS - len(GITHUB_TOKEN)),
    ],
    ids=["first-and-last", "start-ends-a-token", "after-an-escape", "end-starts-a-token"],
)
def test_the_cut_of_a_harmless_line_makes_no_secret_and_withholds_nothing(line):
    cause = "the agent could not start: "
    said = log.fitted(cause, refusals.Written(line))
    assert log.unrecordable(line) is None and log.unrecordable(said) is None
    assert said.startswith(cause + line[:9]) and log.CUT in said and said.endswith(line[-9:])


def test_the_cut_of_a_line_withholds_a_secret_where_it_cuts_the_line():
    line = "x" * log.ERROR_BYTES + " " + GITHUB_TOKEN + " " + "y" * log.ERROR_BYTES
    said = "the agent could not start: "
    assert log.fitted(said, refusals.Written(line)) == WITHHELD + said + "withheld"


MIDDLE_KEEPS = ((log.ERROR_BYTES - 33) // 2 - 3) // 2  # of each of two lines' start and end, by " then "


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # The end the cut keeps of the first would start a GitHub token right after the mark.
        ("b" * log.ERROR_BYTES + "a" + GITHUB_TOKEN + "c" * (MIDDLE_KEEPS - len(GITHUB_TOKEN)), "d" * 3000),
        # The start the cut keeps of the second would end in AKIA and 16 right before the mark.
        ("b" * 3000, "a" * (MIDDLE_KEEPS - 21) + " AKIAABCDEFGHIJKLMNOPQRST " + "a" * log.ERROR_BYTES),
    ],
    ids=["middle-starts-a-token", "middle-ends-a-token"],
)
def test_the_cut_of_two_harmless_lines_keeps_the_text_between_their_cuts(first, second):
    cause, between = "the agent could not start: ", " then "
    said = log.fitted(cause, refusals.Written(first), between, refusals.Written(second))
    assert log.unrecordable(first + between + second) is None and log.unrecordable(said) is None
    assert said.startswith(cause + first[:9]) and said.endswith(second[-9:])
    assert first[-9:] + between + second[:9] in said


def test_lane_list_and_now_show_a_lane_whose_started_event_lacks_its_fields(lab, capsys):
    # A lane.started synced in without kind, repo or agent (a Codex lane's write to state/, a corrupt line)
    # is still listed, each missing field as a placeholder, rather than failing every later list (#483); and
    # `steward now` (the viewer's overview too) shows its kind as that placeholder, never as `None`.
    lanes.append(lab.root, "lane_01BARE", "lane.started", {"backend": "plain"}, os.environ, by="root")
    assert lanecmd.list_lanes(lab.root, argparse.Namespace(all=False, json=False), {}) == 0
    assert capsys.readouterr().out == "lane_01BARE  -            starting  -  -  -\n"
    assert "\nLive lanes\n  lane_01BARE  -  starting  -  " in steward("now", cwd=lab.root).stdout


def test_status_runs_on_a_heartbeat_and_the_exit_shown_is_the_exited_status_own():
    # `lane list` shows a heartbeating lane as running; `now` and DEAD show an exited lane's exit until its
    # agent runs again, through a relaunch that starts and one that finds nothing to resume.
    events = [
        ("lane.started", {}),
        ("lane.supervisor", {}),
        ("lane.heartbeat", {}),
        ("lane.exited", {"code": 1, "reason": "nothing unread", "error": "Not logged in"}),
        ("lane.supervisor", {}),
        ("lane.exited", {"code": None, "reason": "no session to resume"}),
        ("lane.heartbeat", {}),
    ]
    rows = [
        {"id": f"e{index}", "kind": kind, "subject": "lane:lane_1", "data": json.dumps(data)}
        for index, (kind, data) in enumerate(events)
    ]
    shown = [(lane.status, lane.exited) for lane in (lanes.fold(rows[:end]) for end in range(3, 8))]
    agent = "its agent exited 1: Not logged in"
    assert shown == [
        ("running", None),
        ("exited", agent),
        ("exited", agent),  # the relaunch is starting
        ("exited", f"{agent}; not relaunched: no session to resume"),
        ("running", None),
    ]


def worktree_of(lab, lane):
    return next(event["data"]["worktree"] for event in lab.events(lane) if event["kind"] == "lane.started")


@pytest.mark.parametrize("project", ["home/Projects/café"], indirect=True)
def test_a_lane_starts_only_once_the_synced_folder_excludes_what_steward_makes_in_its_root(lab):
    # The root synced in a moment ago, before `steward watch sync` saw it (#669)
    projects, path = lab.root.parent, lab.root.parent / ".stignore"
    (projects / ".stfolder").mkdir()
    path.unlink(missing_ok=True)
    own = "\n/café/src/app\n/café/src/.app.clone\n/café/local\n".encode()
    lab.started("--kind", "investigate")
    assert own in path.read_bytes()
    # Another project's link and another's broken project.toml stop no lane of this root, whatever follows the
    # block, nor where there is none yet; a fault of its own does, before anything is made
    with path.open("ab") as file:
        file.write(b"!keep.md\n#include more\n/mine/\xff\n")
    for name, text in (("linked", ""), ("broken", "[[repos]\n")):
        (projects / name).mkdir()
        (projects / name / "project.toml").write_text(text)
    (projects / "linked" / "local").symlink_to(projects)
    lab.started("--kind", "investigate")
    path.unlink()
    lab.started("--kind", "investigate")
    written = path.read_bytes()
    assert own in written and b"/linked/" not in written
    made = sorted((lab.root / "local" / "worktrees").iterdir())
    path.write_bytes("!/café/local\n".encode() + written)
    refused = lab.start("--kind", "investigate")
    assert refused.returncode == 1
    assert f"may let {lab.root / 'local'} back into the sync" in refused.stderr
    # So does any line that may let in what it makes, also where the block names the root whole; no other does
    whole = b"\n".join([BEGIN, OTHERS.encode(), "/café".encode(), END, b""])
    at = "!/café"
    for line in (at, f"{at}/**", f"{at}/local", f"{at}/src/app", "!/cafe\u0301", "!/", "!café", "!local"):
        path.write_bytes(f"{line}\n".encode() + whole)
        refused = lab.start("--kind", "investigate")
        assert refused.returncode == 1 and "into the sync, as Syncthing's first matching" in refused.stderr
        assert refused.stderr.endswith(f"The line: {line}\n")
    assert sorted((lab.root / "local" / "worktrees").iterdir()) == made
    for block in (whole, written):
        path.write_bytes("!/café/notes\n!/linked\n".encode() + block)
        lab.started("--kind", "investigate")
    made = sorted((lab.root / "local" / "worktrees").iterdir())
    path.write_bytes(written)
    if os.geteuid():  # a folder above it that steward cannot list, where its project.toml may list more now
        projects.chmod(0o311)
        refused = lab.start("--kind", "investigate")
        projects.chmod(0o755)
        assert refused.returncode == 1 and f"steward cannot look at {projects} (" in refused.stderr
    assert sorted((lab.root / "local" / "worktrees").iterdir()) == made


def test_a_refused_start_leaves_only_its_branch_which_the_next_start_reuses(lab, monkeypatch):
    lab.configure(backend="plain")
    tmux_gone(lab, monkeypatch)
    result = lab.start("--kind", "author", "--branch", "steward/fix-it")
    assert result.returncode == 1
    *_, refused, retired = lab.events()
    lane = refused["subject"].removeprefix("lane:")
    assert lane.startswith("lane_") and lane in result.stderr and refused["kind"] == "lane.refused"
    assert retired["kind"] == "lane.retired"  # nothing is left, so nothing waits for `lane retire`
    assert not (dispatch.worktrees_dir(lab.root) / lane).exists()
    # Steward never deletes a lane's branch: it names it, and one holding nothing the base lacks is reused.
    assert retired["data"]["branch"] == "steward/fix-it" and git(
        "branch", "--list", "steward/fix-it", cwd=lab.source
    )
    assert lab.call(1) is None
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    lab.configure()
    lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == "steward/fix-it"
    # Held by that lane, it is neither reused nor moved, though the base moved on.
    tip = git("rev-parse", "steward/fix-it", cwd=lab.source)
    git("push", "--quiet", "origin", "feature:main", cwd=lab.seed)
    held = lab.start("--kind", "author", "--branch", "steward/fix-it")
    assert held.returncode == 1 and worktree_of(lab, lane) in held.stderr
    assert git("rev-parse", "steward/fix-it", cwd=lab.source) == tip


@pytest.mark.parametrize(
    ("cause", "said"),
    [
        pytest.param(
            "a worktree path",
            "the lane's branch is checked out in a worktree. The branch: withheld. The worktree: withheld",
            id="path",
        ),
        # A base origin lacks, refused before any fetch, as a fetch's refspec would take another ref
        pytest.param(
            "git",
            "origin has no ref of the exact name steward fetches; push it, or name one origin has. The ref: "
            "refs/heads/withheld",
            id="git",
        ),
        # A lane's ref below the PR's branch, which git names when it refuses to make the branch.
        pytest.param(
            "a lane's ref",
            "git worktree add failed. The command: git worktree add --quiet --no-checkout -b withheld "
            "{worktree} {sha}. Git said: withheld",
            id="ref",
        ),
        pytest.param("tmux", "tmux new-session failed. Tmux said: withheld", id="tmux"),
        pytest.param(
            "tmux, not UTF-8", "tmux new-session failed. Tmux said: withheld", id="tmux-bytes"
        ),  # #169
        # The OSError of a tmux that cannot run, which names it (#273).
        pytest.param(
            "tmux cannot run", "tmux new-session could not run. The system said: withheld", id="tmux-gone"
        ),
    ],
)
def test_a_refused_start_is_recorded_and_printed_without_a_token_its_cause_holds(
    lab, monkeypatch, cause, said
):
    # A source repository's worktree path, git's stderr and tmux's, before the launch record and after it: the
    # refusal is still recorded, and neither the record nor the print holds the token (#105), only what
    # steward did not write is withheld, in place, and no other command's remedy stands in for it.
    lab.configure(backend="plain")
    args = ["--kind", "author"]
    if cause == "a worktree path":
        held = str(lab.tmp / GITHUB_TOKEN)
        git("worktree", "add", "--quiet", "-b", "steward/fix-it", held, "main", cwd=lab.source)
        args += ["--branch", "steward/fix-it"]
    elif cause == "git":
        args += ["--base", GITHUB_TOKEN]  # which origin lacks
    elif cause == "a lane's ref":
        git("branch", f"feature/{GITHUB_TOKEN}", "main", cwd=lab.source)
        args += ["--pr", "7"]
    elif cause == "tmux cannot run":
        tmux_gone(lab, monkeypatch, GITHUB_TOKEN)
    else:
        stderr = GITHUB_TOKEN + ("\\377" if cause == "tmux, not UTF-8" else "")  # printf's octal escape
        tmux = write_script(lab.bin / "tmux-says", f"printf '{stderr}\\n' >&2; exit 1")
        monkeypatch.setenv("STEWARD_TMUX", tmux.name)
    result = lab.start(*args)
    refused = next(event for event in lab.events() if event["kind"] == "lane.refused")
    lane, reason = refused["subject"].removeprefix("lane:"), refused["data"]["reason"]
    said = said.format(
        url="https://github.com/kulmin/app.git",
        worktree=dispatch.worktrees_dir(lab.root) / lane,
        sha=git("rev-parse", "feature", cwd=lab.origin),
    )
    assert result.returncode == 1 and reason == WITHHELD + said and f"{lane}: {reason}" in result.stderr
    assert GITHUB_TOKEN not in result.stderr + json.dumps(lab.events())
    assert lab.kinds(lane)[-1] == ("lane.refused" if cause in ("a worktree path", "git") else "lane.retired")


def test_stewards_git_directory_that_cannot_be_made_withholds_only_the_os_errors_text(tmp_path):
    # The OSError names a path the source's `.git` leads to, which steward did not write: a secret-shaped
    # string there withholds that text alone, never the directory steward names or its cause (#273).
    real = Path(os.path.realpath(tmp_path))
    source, common = real / "src" / "app", real / GITHUB_TOKEN / "git"
    common.parent.mkdir()
    git("init", "--quiet", f"--separate-git-dir={common}", str(source), cwd=real)
    shutil.rmtree(common / "logs", ignore_errors=True)
    (common / "logs").write_text("")  # where git's directory goes, so steward cannot make it
    with pytest.raises(refusals.Refused) as refused:
        owngit.own_common(source)
    said = f"steward's git directory {real / 'local' / 'git' / 'app'} could not be made: withheld"
    assert lanecmd.recordable(*refusals.parts(refused.value)) == WITHHELD + said


def test_a_launch_record_change_it_cannot_hold_withholds_only_the_value(tmp_path):
    # An id from Orca or a session from an agent that UTF-8 cannot take is refused, naming the field it was
    # for; a secret-shaped one withholds that value alone (#273).
    with pytest.raises(refusals.Refused) as refused:
        lanerecord.update_record(tmp_path, "lane_1", run=GITHUB_TOKEN + chr(0xDC80))
    said = "lane lane_1's launch record cannot hold its run withheld"
    assert lanecmd.recordable(*refusals.parts(refused.value)) == WITHHELD + said


def test_a_start_refused_for_long_with_the_blob_store_planted_is_recorded_and_printed_whole(lab, monkeypatch):
    # What tmux says may run past an event line; the refusal is still recorded, cut to fit with no blob,
    # while the start prints it whole (#274).
    lab.configure(backend="plain")
    said = "no server here " * 400
    store = lab.root / "state" / "blobs"
    plant = f"[ -L {store} ] || {{ mv {store} {store}-elsewhere && ln -s {store}-elsewhere {store}; }}"
    tmux = write_script(lab.bin / "tmux-says", f"{plant}\nprintf '{said}' >&2; exit 1")
    monkeypatch.setenv("STEWARD_TMUX", tmux.name)
    result = lab.start("--kind", "author")
    assert result.returncode == 1 and store.is_symlink()
    refused = next(event for event in lab.events() if event["kind"] == "lane.refused")
    lane, reason = refused["subject"].removeprefix("lane:"), refused["data"]["reason"]
    assert f"{lane}: tmux new-session failed. Tmux said: {said.strip()}\n" in result.stderr
    assert reason == log.fitted("tmux new-session failed. Tmux said: ", refusals.Written(said.strip()))
    assert log.CUT in reason and lab.kinds(lane)[-1] == "lane.retired"


@pytest.mark.parametrize("by", ["retire", "resume"])
def test_a_stop_for_long_with_the_blob_store_planted_is_recorded_and_its_refusal_printed_whole(lab, by):
    # A link at the end of a long path a lane made in its git directory keeps the tree, the store a link to a
    # directory of the lane's: the stop is still recorded, cut to fit with no blob, while the retire, or the
    # resume, prints its own refusal whole (#274).
    needs("paths past 1024 bytes")
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_unlocked(lane, "lane.exited")
    deep = Path(*["d" * 250] * 14)
    (gitdir := Path(lanerecord.owned(lab.root, lane)["gitdir"]) / deep).mkdir(parents=True)
    (gitdir / "HEAD").symlink_to(lab.tmp)
    store = lab.root / "state" / "blobs"
    store.rename(store.with_name("elsewhere"))
    store.symlink_to("elsewhere")
    if by == "retire":
        kept = steward("lane", "retire", lane, cwd=lab.root)
        told, stop = f"steward lane retire: stopped {lane}, not retired: ", ""
    else:
        kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
        told, stop = "steward lane start: ", "stopped for `lane start --resume`, which refused: "
    assert kept.returncode == 1 and kept.stderr.startswith(told), kept.stderr
    said = kept.stderr.removeprefix(told).removesuffix("\n")
    remedy = "; clear that, then " + ("retire the lane" if by == "retire" else "resume it")
    assert said.endswith(f"{remedy}. The link: {gitdir / 'HEAD'}"), said
    reason = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.stopped")["reason"]
    assert log.CUT in reason and reason.startswith(stop + said[:300]) and reason.endswith(said[-300:])


@pytest.mark.parametrize("planted", [False, True], ids=["store", "planted-store"])
@pytest.mark.parametrize("by", ["retire", "resume"])
def test_an_expectation_a_lane_forged_under_a_long_id_neither_fails_a_retire_nor_hides_a_resumes_refusal(
    lab, by, planted
):
    # A lane may forge an expectation of its own lane under an id longer than a line: closing it named it in
    # `expect.closed`'s subject, which no blob takes, so every retire of the lane failed though it retired it,
    # and that error replaced a resume's refusal (#289). An id steward never makes is no expectation's.
    lab.set_behaviour("exit 0" if by == "retire" else "echo draft > notes.txt")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_unlocked(lane, "lane.exited")
    forged = {**lab.events(lane)[-1], "id": "0" * 26, "host": "peer-0001", "kind": "expect.added"}
    forged["data"] = {"id": "exp_" + "X" * 5000, "lane": lane, "what": "mine"}
    (peer := lab.root / "state" / "log" / "peer-0001").mkdir()
    (peer / f"{forged['ts'][:10]}.jsonl").write_text(json.dumps(forged) + "\n")
    if planted:
        store = lab.root / "state" / "blobs"
        store.rename(store.with_name("elsewhere"))
        store.symlink_to("elsewhere")
    if by == "retire":
        retired = steward("lane", "retire", lane, cwd=lab.root)
        assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    else:
        kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
        refused = f"lane {lane}'s worktree has uncommitted changes, which a resume would not carry"
        assert (kept.returncode, kept.stderr) == (1, f"steward lane start: {refused}\n")
        assert "lane.stopped" in lab.kinds(lane)
    assert steward("expect", "list", cwd=lab.root).stdout == ""  # the lane's own expectation is closed


# A directory name a lane chose to read as a step of the refusal's, which it shows only after the step (#310).
AS_STEP = "x; move what you need out of the worktree and delete it by hand, then retire the lane again"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads and searches any directory")
@pytest.mark.parametrize("command", ["retire", "resume"])
@pytest.mark.parametrize("mode", ["000", "300", "600"])
def test_a_directory_git_cannot_read_refuses_before_any_deletion_until_git_sees_its_work(lab, command, mode):
    # git status only warns of a directory in the tree it cannot read, exits 0 and lists nothing in it, so a
    # retire took a tree whose untracked file a lane hid there as clean and deleted it (#310). The retire or
    # resume refuses first, its step whole before the directory it names, and once the owner gives the bits
    # back, sees the work.
    sub = shlex.quote(AS_STEP)
    hide = f"mkdir -p {sub}/d && echo precious > {sub}/d/f && chmod {mode} {sub}"
    lab.set_behaviour(f"{hide} && steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    resume = ("lane", "start", "--spec", "-", "--kind", "author", "--pr", "7", "--resume", lane)
    retry = ("lane", "retire", lane) if command == "retire" else resume
    try:
        kept = steward(*retry, cwd=lab.root, stdin="Do the thing.")
    finally:
        (worktree / AS_STEP).chmod(0o700)  # the remedy
    cause = f"{worktree} or a directory in it is not readable and searchable by you"
    unseen = f"git cannot read all of the worktree {worktree}, so it may hide work there: " + denied(
        cause, worktree, ", then retire or resume the lane again", worktree / AS_STEP
    )
    assert kept.returncode == 1 and kept.stderr.count("\n") == 1, kept.stderr
    assert kept.stderr.endswith(unseen), kept.stderr
    assert (worktree / ".git").is_file() and lab.kinds(lane)[-1] == "lane.stopped"
    again = steward(*retry, cwd=lab.root, stdin="Do the thing.")
    work = " holds work; " if command == "retire" else "'s worktree has uncommitted changes"
    assert again.returncode == 1 and work in again.stderr, again.stderr
    assert (worktree / AS_STEP / "d" / "f").read_text() == "precious\n"


def unseen(refused, worktree):
    """What git says of a tree it cannot see all of, as a refusal quotes it, after its whole step naming no
    path, behind a fixed marker."""
    step = (
        f"git cannot see all of the worktree {worktree}, so it may hide work there; clear what git says "
        "(make a part it cannot read readable by you, or move what you need out of a part too deep for it "
        "and delete that by hand), then retire or resume the lane again. Git said: "
    )
    assert refused.returncode == 1 and refused.stderr.count("\n") == 1, refused.stderr
    assert step in refused.stderr and refused.stderr.endswith("\n"), refused.stderr
    return refused.stderr.partition(step)[2].removesuffix("\n")


@pytest.mark.parametrize("command", ["retire", "resume"])
@pytest.mark.parametrize(
    ("name", "depth", "files"),
    [("dddddddddd", 420, None), ("a", 300, 256)],
    ids=["a path past PATH_MAX", "a chain past the open-file limit"],
)
def test_a_directory_git_cannot_open_whatever_the_reason_refuses_first_until_the_owner_deletes_it(
    lab, command, name, depth, files
):
    # git status only warns of a directory it cannot open, exits 0 and lists nothing in it, for reasons no
    # chmod clears too: a relative path past PATH_MAX, or a chain deeper than its open files reach, under a
    # limit as low as macOS's default (#310). The retire or resume refuses before any deletion, in git's
    # words, even when a staged change would answer first, and once the owner moves the work out and deletes
    # the chain, it sees the work.
    lab.set_behaviour(
        "echo staged > staged && git add staged && steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    limit = f"ulimit -n {files} && " if files else ""
    resume = ("lane", "start", "--spec", "-", "--kind", "author", "--pr", "7", "--resume", lane)
    argv = ["sh", "-c", limit + 'exec "$0" "$@"', CHECKOUT / "bin" / "steward"]
    argv += ["lane", "retire", lane] if command == "retire" else resume
    run = {"cwd": lab.root, "capture_output": True, "text": True, "input": "Do the thing."}
    fd = os.open(worktree, os.O_RDONLY)
    try:
        for _ in range(depth):  # by descriptor, two at a time, so neither PATH_MAX nor the fds bound it
            os.mkdir(name, dir_fd=fd)
            fd, above = os.open(name, os.O_RDONLY, dir_fd=fd), fd
            os.close(above)
        precious = os.open("precious", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
        os.write(precious, b"precious\n")
        os.close(precious)
        kept = subprocess.run(argv, **run, timeout=TIMEOUT)
        assert f"'{name}/{name}/" in unseen(kept, worktree), kept.stderr  # git names the chain
        assert (worktree / ".git").is_file() and lab.kinds(lane)[-1] == "lane.stopped"
        os.rename("precious", lab.tmp / "precious", src_dir_fd=fd)  # the work moved out
        for _ in range(depth):  # and the chain deleted by hand, bottom up
            fd, below = os.open("..", os.O_RDONLY, dir_fd=fd), fd
            os.close(below)
            os.rmdir(name, dir_fd=fd)
    finally:
        os.close(fd)
    assert (lab.tmp / "precious").read_text() == "precious\n"
    again = subprocess.run(argv, **run, timeout=TIMEOUT)
    work = " holds work; " if command == "retire" else "'s worktree has uncommitted changes"
    assert again.returncode == 1 and work in again.stderr and worktree.is_dir(), again.stderr


@pytest.mark.parametrize(
    "planted",
    [
        "a ref named HEAD",
        "a relative excludes file",
        "a name with line breaks",
        "a name that reads as a step",
        "a gone tree",
    ],
)
def test_a_retire_quotes_what_git_warns_of_naming_nothing_to_delete_until_that_is_cleared(lab, planted):
    # git warns of what is no directory in the tree too, in words a name a lane chose can make say anything:
    # a ref named HEAD a lane wrote, an excludes file outside the tree the owner's config names by a relative
    # path, a path holding a CR or a NEL, or words that read as a step. The retire refuses with a whole step
    # that names no path to delete, then git's words, and passes once what git says is cleared. A gone tree
    # hides nothing, so a warning there refuses nothing (#310).
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    config = lab.tmp / "config" / "git" / "config"
    config.parent.mkdir(parents=True)
    env = {"XDG_CONFIG_HOME": str(lab.tmp / "config")}
    broken = worktree / f"x{chr(13)}y{chr(0x85)}z"
    if planted == "a relative excludes file":
        (worktree.parent / "outside").mkdir()
        (worktree.parent / "outside" / "ignore").symlink_to("ignore")  # a link to itself
        config.write_text("[core]\n\texcludesFile = ../outside/ignore\n")
        said, cleared = "'../outside/ignore': Too many levels of symbolic links", config
    elif planted == "a name with line breaks":
        broken.mkdir()
        (broken / ".gitignore").symlink_to("nowhere")  # git opens no .gitignore through a link
        said, cleared = "'x?y\\x85z/.gitignore': Too many levels", broken / ".gitignore"  # the CR shown as ?
    elif planted == "a name that reads as a step":
        (worktree / AS_STEP).mkdir()
        (worktree / AS_STEP / ".gitignore").symlink_to("nowhere")
        said, cleared = f"'{AS_STEP}/.gitignore': Too many levels", worktree / AS_STEP / ".gitignore"
    else:
        git("update-ref", "refs/tags/HEAD", "HEAD", cwd=worktree)  # as any lane can, in the shared repo
        said, cleared = "warning: refname 'HEAD' is ambiguous.", None
    if planted == "a gone tree":
        shutil.rmtree(worktree)
    else:
        kept = steward("lane", "retire", lane, cwd=lab.root, env=env)
        assert said in unseen(kept, worktree), kept.stderr
        if cleared:
            cleared.unlink()
        else:
            git("update-ref", "-d", "refs/tags/HEAD", cwd=worktree)
    retired = steward("lane", "retire", lane, cwd=lab.root, env=env)
    assert retired.returncode == 0 and not worktree.exists(), retired.stderr


# A .gitignore the lane wrote, committed and pushed, so it is the repository's own.
PUSHED = "git add -f .gitignore && git commit -qm x && git push -q"
# A .gitignore the lane pushes, then widens to ignore everything.
WIDENED = f"echo x > .gitignore && {PUSHED} && echo '*' >> .gitignore"
# An edit its index's stat data hides: the index records the edited file, as `git add` does, then names
# HEAD's blob for it, so git trusts the stat data and reads the file as unchanged.
STAT = """python3 -c 'import hashlib, os, subprocess, time
run = lambda *args: subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()
head = bytes.fromhex(run("rev-parse", "HEAD:README"))
open("README", "a").write("draft\\n")
os.utime("README", (time.time() - 5,) * 2)
run("add", "README")
edited, index = bytes.fromhex(run("hash-object", "README")), run("rev-parse", "--git-path", "index")
data = open(index, "rb").read()[:-20].replace(edited, head)
open(index, "wb").write(data + hashlib.sha1(data).digest())'"""
# A change only its index stages, below the top, behind a cache-tree that names HEAD's directory, by which
# git takes the directory's entries as HEAD's: the index is HEAD's, but for the entry's blob, the staged one.
TREE = """mkdir d && echo x > d/f && git add d && git commit -qm x && git push -q && echo draft >> d/f && \\
git add d/f && git show HEAD:d/f > d/f && python3 -c 'import hashlib, subprocess
run = lambda *args: subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()
staged = bytes.fromhex(run("rev-parse", ":d/f"))
run("read-tree", "HEAD")
head, index = bytes.fromhex(run("rev-parse", "HEAD:d/f")), run("rev-parse", "--git-path", "index")
data = open(index, "rb").read()[:-20].replace(head, staged)
open(index, "wb").write(data + hashlib.sha1(data).digest())'"""
# The owner's global config names an excludes file a lane writes (the test's lane shares its HOME).
EXCLUDES = "git config --global core.excludesFile"
IGNORED = "ignored files that no tracked .gitignore nor the owner's excludes file ignores"
# What a lane writes that `git status` never shows as a change, and how a retire names it (#121).
UNSHOWN = {
    "a file marked skip-worktree": (
        "git update-index --skip-worktree README && echo draft >> README",
        "uncommitted changes",
    ),
    "a file marked assume-unchanged": (
        "git update-index --assume-unchanged README && echo draft >> README",
        "uncommitted changes",
    ),
    "an edit its index's stat data hides": (STAT, "uncommitted changes"),
    "a change only its index stages": (
        "echo draft >> README && git add README && git show HEAD:README > README",
        "uncommitted changes",
    ),
    "a change its index's cache-tree hides": (TREE, "uncommitted changes"),
    "a .gitignore of its own": (
        "mkdir d && printf '*\\n' > d/.gitignore && echo draft > d/notes",
        f"2 {IGNORED}",
    ),
    "a line in info/exclude": (
        'echo notes >> "$(git rev-parse --git-common-dir)/info/exclude" && echo draft > notes',
        f"1 {IGNORED}",
    ),
    # A name that starts with `:`, which check-ignore would read as pathspec magic, and so as `x`.
    "a name check-ignore reads as magic": (
        f"echo x > .gitignore && {PUSHED} && echo ':x' >> \"$(git rev-parse --git-common-dir)/info/exclude\" "
        "&& echo draft > ':x'",
        f"1 {IGNORED}",
    ),
    "a .git directory at the top": (
        "rm .git && git init --quiet . && git commit --quiet --allow-empty -m draft",
        "a .git directory in place of the tree's git link",
    ),
    "a .git directory below": (
        "mkdir d d/.git && echo draft > d/.git/notes",
        "1 entries named .git below the tree's top",
    ),
    "a file named .git below": (
        "mkdir d && echo draft > d/.git",
        "1 entries named .git below the tree's top",
    ),
    # A pushed .gitignore whose last rule takes every directory back in, which ignores nothing.
    "a .git a negated rule takes back in": (
        f"printf '*\\n!*/\\n' > .gitignore && {PUSHED} && mkdir d d/.git && echo draft > d/.git/notes",
        "1 entries named .git below the tree's top",
    ),
    # A tracked .gitignore the lane widened: a change, whose rules then keep nothing out (staged too).
    "a tracked .gitignore it widened": (
        f"{WIDENED} && echo draft > notes",
        f"uncommitted changes, 1 {IGNORED}",
    ),
    "a tracked .gitignore it widened and staged": (
        f"{WIDENED} && git add .gitignore && echo draft > notes",
        f"uncommitted changes, 1 {IGNORED}",
    ),
    # Pushed attributes by which git takes a file's other text for HEAD's: `ident`, which reads `$Id: … $` as
    # `$Id$`, and an encoding by which a .gitignore's bytes, the rules git reads, are not HEAD's blob.
    "an edit an ident attribute hides": (
        "printf 'README ident\\n' > .gitattributes && printf '$Id$\\n' > README && git add .gitattributes "
        "README && git commit -qm x && git push -q && printf '$Id: draft $\\n' > README",
        "uncommitted changes",
    ),
    "a rule an encoding hides": (
        "printf '.gitignore working-tree-encoding=UTF-16LE\\n' > .gitattributes && "
        "printf 'notes\\n' > .gitignore && git add .gitattributes .gitignore && git commit -qm x && "
        "git push -q && echo draft > notes",
        f"1 {IGNORED}",
    ),
    # Which git reads from the tree's top.
    "an owner's excludes file named relative to the tree": (
        f"{EXCLUDES} .mine && echo '*' > .mine && echo draft > notes",
        f"2 {IGNORED}",
    ),
    "an owner's excludes file in the tree": (
        f'{EXCLUDES} "$PWD/.mine" && echo "*" > .mine && echo draft > notes',
        f"2 {IGNORED}",
    ),
    "an owner's excludes file in the shared git directory": (
        'mine="$(git rev-parse --path-format=absolute --git-common-dir)/info/mine" && '
        f'{EXCLUDES} "$mine" && echo notes > "$mine" && echo draft > notes',
        f"1 {IGNORED}",
    ),
    # Settings in the shared config steward's git never reads (`owngit.own_common`).
    "a mode core.fileMode hides": (
        "git config core.fileMode false && chmod +x README",
        "uncommitted changes",
    ),
    "a file core.excludesFile hides": (
        'mine="$(git rev-parse --path-format=absolute --git-common-dir)/ignore" && echo notes > "$mine" && '
        'git config core.excludesFile "$mine" && echo draft > notes',
        "uncommitted changes",
    ),
}


@pytest.mark.parametrize(
    "hidden, command", [*((each, "retire") for each in UNSHOWN), ("a file marked skip-worktree", "resume")]
)
def test_what_a_lane_hides_from_git_status_counts_as_work(lab, hidden, command):
    # A lane can keep a change out of `git status` with what it writes: flags in its index, an ignore file
    # of its own or in the shared repository, a .git that git never looks into, a setting in the shared
    # config. A retire counts each as work its removal deletes, and a resume as what it would not carry, so
    # neither deletes nor drops it unnamed (#121).
    plant, named = UNSHOWN[hidden]
    lab.set_behaviour(f"{plant}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    if command == "retire":
        kept = steward("lane", "retire", lane, cwd=lab.root)
        said = f"; otherwise, its removal deletes the work there ({named}); "
    else:
        kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
        said = f"lane {lane}'s worktree has {named}, which a resume would not carry"
    assert kept.returncode == 1 and said in kept.stderr and worktree.is_dir(), kept.stderr


@pytest.mark.parametrize("named", ["by default, XDG_CONFIG_HOME ending in /", "by core.excludesFile"])
def test_a_retire_counts_no_file_a_tracked_gitignore_or_the_owners_excludes_file_ignores(lab, named):
    # What the repository's .gitignore files ignore, as pushed, the top one's and one below, and what the
    # owner's own excludes file does, where git finds it (named with a doubled slash, as git builds it), a
    # .git in either too (an editable install's clone in a venv) and a name that is not UTF-8, is no work: the
    # retire removes the tree, a tracked top-level file named HEAD too, which no revision git names may take
    # for a path (#144).
    needs("names of any bytes", lab.tmp)
    home, xdg = os.environ["HOME"], os.environ["XDG_CONFIG_HOME"]
    if named == "by core.excludesFile":
        with open(f"{home}/.gitconfig", "a") as config:
            config.write("[core]\n\texcludesFile = ~/owned\n")
        owned, env = Path(home, "owned"), {"HOME": f"{home}/"}
    else:
        owned, env = Path(xdg, "git", "ignore"), {"XDG_CONFIG_HOME": f"{xdg}/"}
        owned.parent.mkdir(parents=True)
    owned.write_text("*.swp\n.venv/\n")
    lab.set_behaviour(
        "printf '/build/\\n*.log\\n' > .gitignore && mkdir sub && printf 'out/\\n' > sub/.gitignore\n"
        "echo x > i.log && echo x > HEAD && git add .gitignore sub HEAD && git add -f i.log && "
        "git commit --quiet -m ignore\n"
        "git push --quiet\n"
        "mkdir -p build sub/out .venv/src/x && echo out > build/out && echo out > sub/out/x\n"
        "echo x > notes.swp && echo x > '[id].log'\n"
        "echo gitdir: x > build/.git && echo gitdir: x > .venv/src/x/.git\n"
        "printf '*\\n' > .venv/.gitignore && echo x > \"$(printf '\\377').swp\"\n"
        "steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    assert (worktree / "build" / ".git").is_file() and os.path.isfile(os.fsencode(worktree) + b"/\xff.swp")
    retired = steward("lane", "retire", lane, cwd=lab.root, env=env)
    assert retired.returncode == 0 and not worktree.exists(), retired.stderr


# Claude's lock for its scheduled tasks as Claude Code writes it into its session's tree, and the rules it
# adds to the repository's `info/exclude` when it can (#508)
LOCK = (
    """mkdir -p .claude && echo '{"sessionId":"s","pid":1,"procStart":"1","acquiredAt":1}' """
    "> .claude/scheduled_tasks.lock"
)
# 2.1.346's adds the hash of the machine it runs on (#570)
HASHED = LOCK.replace('"acquiredAt"', f'"machineHash":"{"0" * 64}","acquiredAt"')
RUNTIME = (
    'printf "# claude-code-runtime\\n**/.claude/scheduled_tasks.lock\\n" >> '
    '"$(git rev-parse --git-common-dir)/info/exclude"'
)


@pytest.mark.parametrize(
    "plant, refusal",
    [
        (f"{RUNTIME} && {LOCK}", None),
        (LOCK, None),
        (f"{RUNTIME} && {LOCK} && echo draft > .claude/notes", "uncommitted changes"),
        (
            f"{RUNTIME} && mkdir -p .claude && echo draft > .claude/scheduled_tasks.lock",
            "uncommitted changes",
        ),
        (f"{RUNTIME} && {HASHED}", None),
        (f"{RUNTIME} && " + LOCK.replace("}", ',"notes":"draft"}'), "uncommitted changes"),
        (f"{RUNTIME} && " + HASHED.replace(f'"{"0" * 64}"', '{"notes":"draft"}'), "uncommitted changes"),
        (f"{RUNTIME} && " + LOCK.replace('"s"', f'"{"draft " * 100}"'), "uncommitted changes"),
        (f"{RUNTIME} && mkdir -p .claude && ln -s draft .claude/scheduled_tasks.lock", "uncommitted changes"),
        (
            "mkdir -p .claude/scheduled_tasks.lock && echo draft > .claude/scheduled_tasks.lock/notes",
            "uncommitted changes",
        ),
        (
            f"{LOCK} && git add -f .claude && git commit -qm x && git push -q && echo draft >> "
            ".claude/scheduled_tasks.lock",
            "uncommitted changes",
        ),
    ],
    ids=[
        "ignored",
        "untracked",
        "beside it",
        "lane text",
        "2.1.346",
        "more than the record",
        "nested",
        "over 512 bytes",
        "a link",
        "a directory in its place",
        "tracked",
    ],
)
def test_a_retire_counts_claudes_lock_as_no_work_and_the_lanes_own_files_as_work(lab, plant, refusal):
    # Claude Code writes the lock into a lane's tree while it runs scheduled tasks, ignored by its own rules
    # or not: none of the lane's work, so the retire removes the tree. A file of the lane's own beside it,
    # anything but Claude's record alone at its path, as 2.1.322 or 2.1.346 writes it (the lane's text, a
    # record with more keys, an object nested in it or over 512 bytes, a dangling link, a directory, which
    # may hold the lane's files) and the lock HEAD tracks, the repo's, count.
    lab.set_behaviour(f"{plant}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    assert os.path.lexists(worktree / ".claude" / "scheduled_tasks.lock")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    if refusal is None:
        assert retired.returncode == 0 and not worktree.exists(), retired.stderr
    else:
        said = f"; otherwise, its removal deletes the work there ({refusal}); "
        assert retired.returncode == 1 and said in retired.stderr and worktree.is_dir(), retired.stderr


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_a_branch_is_made_or_fast_forwarded_only_from_what_the_start_checked(
    tmp_path, monkeypatch, object_format
):
    # Two starts on one new branch, or a commit landing on a reused branch, between the check and the
    # checkout: the start refuses and never resets it.
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    source = tmp_path / "src" / "source"
    git("init", "--quiet", f"--object-format={object_format}", str(source), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=source)
    base = git("rev-parse", "HEAD", cwd=source)
    git("commit", "--quiet", "--allow-empty", "-m", "work", cwd=source)
    work = git("rev-parse", "HEAD", cwd=source)
    lanetree.add_worktree(source, tmp_path / "made", dispatch.Target(base, "made", "main", "new-branch", APP))
    git("branch", "reused", base, cwd=source)
    lanetree.add_worktree(
        source, tmp_path / "reused", dispatch.Target(work, "reused", "main", "new-branch", APP, base)
    )
    assert git("rev-parse", "made", "reused", cwd=source).split() == [base, work]
    git("branch", "changed", work, cwd=source)
    for checked in (None, base):  # it appeared since the check, or moved on since
        with pytest.raises(refusals.Refused):
            target = dispatch.Target(base, "changed", "main", "new-branch", APP, checked)
            lanetree.add_worktree(source, tmp_path / f"changed-{checked}", target)
        assert git("rev-parse", "changed", cwd=source) == work


@pytest.mark.parametrize("ref_format", ["files", "reftable"])
def test_a_commit_and_push_in_a_lane_worktree_write_only_what_its_sandbox_grants(
    tmp_path, monkeypatch, ref_format
):
    # A Codex lane's sandbox writes only `git_dirs`, so everything git changes in the repo's git directory
    # for a commit and a push from the lane's worktree lies under one of them, whatever the ref format.
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    source = tmp_path / "source"
    init = ["git", "init", "--quiet", f"--ref-format={ref_format}", source]
    if subprocess.run(init, capture_output=True).returncode:
        pytest.skip(f"this git has no {ref_format} ref format")
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=source)
    git("init", "--quiet", "--bare", str(tmp_path / "origin.git"), cwd=tmp_path)
    git("remote", "add", "origin", str(tmp_path / "origin.git"), cwd=source)
    git("worktree", "add", "--quiet", "-b", "lane", str(tmp_path / "lane"), cwd=source)
    tree = tmp_path / "lane"
    granted = lanetree.git_dirs(Path(git("rev-parse", "--absolute-git-dir", cwd=tree)))
    common = source / ".git"
    before = {path: path.read_bytes() for path in common.rglob("*") if path.is_file()}

    git("commit", "--quiet", "--allow-empty", "-m", "work", cwd=tree)
    git("push", "--quiet", "origin", "lane", cwd=tree)
    after = {path: path.read_bytes() for path in common.rglob("*") if path.is_file()}

    written = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    assert git("rev-parse", "refs/remotes/origin/lane", cwd=source) == git("rev-parse", "HEAD", cwd=tree)
    assert [path for path in written if not any(path.is_relative_to(each) for each in granted)] == []


@pytest.mark.skipif(CODEX is None, reason="codex is not on PATH")
@pytest.mark.parametrize("operation", ["cherry-pick", "rebase", "revert"])
def test_a_codex_lane_that_follows_its_preamble_ends_a_conflicted_operation_clean(lab, operation):
    # In Codex's own sandbox, with the roots its launch grants, a conflicted cherry-pick, rebase or revert in
    # a files-format repo, resolved and continued, then the preamble's clean-up, leaves no pseudo-ref and the
    # next commit is the lane's own (#167). /tmp, which holds this repo, stays read-only, as it holds no
    # real repo.
    lab.configure(backend="plain")
    lane = lab.started("--kind", "author", "--agent", "codex")
    lab.wait_kind(lane, "lane.exited")
    launch = lab.call(1)
    clean = re.search(r"`([^`]*rm -f[^`]*)`", launch["stdin"])
    assert clean, "the preamble gives no clean-up"
    roots = [
        path for path, access in codex_profile(launch["argv"]).items() if access == "write" and path[0] == "/"
    ]
    tree = Path(worktree_of(lab, lane))
    (tree / "README").write_text("picked\n")
    git("commit", "--quiet", "-am", "picked", "--author", "Picked <picked@example.com>", cwd=tree)
    git("branch", "side", cwd=tree)
    git("reset", "--quiet", "--hard", "HEAD~1", cwd=tree)
    (tree / "README").write_text("lane\n")
    git("commit", "--quiet", "-am", "lane", cwd=tree)
    script = (
        f"! git {operation} side && echo resolved > README && git add README && "
        f"GIT_EDITOR=true git {operation} --continue && {clean[1]} && "
        "echo next > next && git add next && git commit --quiet -m next"
    )
    sandbox = [CODEX, "sandbox", "-c", 'sandbox_mode="workspace-write"']
    sandbox += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots)}"]
    sandbox += ["-c", "sandbox_workspace_write.exclude_slash_tmp=true"]
    sandbox += ["-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true", "--", "sh", "-c", script]
    env = {**os.environ, "GIT_AUTHOR_NAME": "lanebot", "GIT_AUTHOR_EMAIL": "lanebot@example.com"}
    ran = subprocess.run(sandbox, cwd=tree, env=env, capture_output=True, text=True, timeout=TIMEOUT)

    assert ran.returncode == 0, ran.stderr
    assert "packed-refs.lock" in ran.stderr  # the sandbox did keep git from deleting
    gitdir = Path(lanerecord.owned(lab.root, lane)["gitdir"])
    pseudo = ("CHERRY_PICK_HEAD", "REBASE_HEAD", "REVERT_HEAD", "AUTO_MERGE")
    assert [name for name in pseudo if (gitdir / name).exists()] == []
    assert git("log", "-1", "--format=%an", cwd=tree) == "lanebot"


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_codex_lane_reaches_no_tmux_server_that_runs_its_commands_outside_its_sandbox(lab, monkeypatch):
    # A Codex lane's sandbox reaches the network, and so may connect to any Unix socket on a path it can
    # reach: a tmux server's, steward's own included, whose path is known, would run its commands as the
    # owner, outside the sandbox (#449). Every lane of the project reaches steward's one server, in its root,
    # whatever TMUX_TMPDIR started or relaunched it, every launch denies that server's directory, and no
    # lane's environment names a tmux pane; `lane show` names that server from a shell with another
    # TMUX_TMPDIR too, and a lane in the background, started before any lane on tmux, as well. CI has no
    # Codex, so the sandbox is a fake that refuses a connect below a path the launch's profile denies, if that
    # path existed at the sandbox's start, and allows any other, as codex-cli 0.166.0's own does on Linux (the
    # PR shows it). It tries steward's socket and, in each TMUX_TMPDIR a lane ran under, an earlier steward's.
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    lab.configure(backend="plain", agent="codex")
    monkeypatch.delenv("STEWARD_TMUX")  # steward starts its own server, where the lab's end stops it
    other = {"TMUX_TMPDIR": str(Path(os.environ["TMUX_TMPDIR"], "other"))}  # short: a socket path's 108 bytes
    Path(other["TMUX_TMPDIR"]).mkdir()
    earlier = {"worktree": str(lab.root / "local" / "worktrees" / "lane")}  # a record from before #449
    sockets = [lab.tmux_socket, *(plaintmux.socket(earlier, environ) for environ in (os.environ, other))]
    escaped, sandbox = lab.tmp / "escaped", lab.tmp / "sandbox.py"
    started, live = lab.tmp / "started", lab.tmp / "live"  # the background lane's sandbox; a server
    sandbox.write_text(
        f"""
import json, os, subprocess, sys, time, tomllib
argv = json.load(open(os.path.join({str(lab.calls)!r}, sys.argv[1] + ".json")))["argv"]
values = [arg.split("=", 1)[1] for arg in argv if arg.startswith("permissions.steward.filesystem=")]
table = tomllib.loads("table = " + values[0])["table"] if values else {{}}
denies = [path for path, access in table.items() if access == "deny" and os.path.exists(path)]
if sys.argv[1] == "1":  # in the background: it tries once steward's server runs
    open({str(started)!r}, "w").close()
    deadline = time.monotonic() + 60
    while not os.path.exists({str(live)!r}) and time.monotonic() < deadline:
        time.sleep(0.05)
for socket in map(os.path.realpath, {list(map(str, sockets))!r}):
    denied = any(socket.startswith(path + "/") for path in denies)
    if os.path.exists(socket) and not denied:
        tmux = ["tmux", "-S", socket, "run-shell", "echo " + socket + " >> {escaped}"]
        subprocess.run(tmux, env={{"PATH": os.environ["PATH"]}})
"""
    )
    # The background lane's run waits for a server; the first lane's first run asks and exits; the second
    # lane's, started from the other TMUX_TMPDIR, stays on, so its server is live when the background lane
    # tries it and when the reply relaunches the first lane from there too.
    lab.set_behaviour(
        f"""
        [ "$1" = 2 ] && echo '{{"type":"thread.started","thread_id":"thread-42"}}'
        {sys.executable} {sandbox} $1
        if [ "$1" = 2 ]; then steward lane ask --question "ok?" --wait 0; exit 0; fi
        steward lane heartbeat --phase running
        [ "$1" = 3 ] && exec sleep 60
        """
    )
    background = lab.started("--kind", "author", env={"STEWARD_TMUX": "steward-test-no-tmux"})
    lab.wait(started.exists, what="the background lane's sandbox", lane=background)
    first = lab.started("--kind", "author")
    lab.wait_kind(first, "lane.exited")
    try:
        second = lab.started("--kind", "author", env=other)
        lab.wait_kind(second, "lane.heartbeat")
        on = ["tmux", "-S", lab.tmux_socket, "has-session", "-t", f"=steward-{second}"]
        assert subprocess.run(on, capture_output=True).returncode == 0  # its server is the one on record
        live.touch()
        lab.wait_kind(background, "lane.heartbeat")
        reply = steward("lane", "reply", first, "--body", "go", cwd=lab.root, env=other)
        assert reply.returncode == 0, reply.stderr
        lab.wait_kind(first, "lane.heartbeat")
    finally:  # a server a lane started at an earlier steward's socket
        for socket in sockets[1:]:
            subprocess.run(["tmux", "-S", socket, "kill-server"], capture_output=True)

    assert not escaped.exists(), escaped.read_text()  # the sockets it escaped through
    assert not {"TMUX", "TMUX_PANE"} & {name for call in (1, 2, 3, 4) for name in lab.call(call)["env"]}
    shown = steward("lane", "show", first, "--json", cwd=lab.root, env=other)
    assert json.loads(shown.stdout)["lane"]["server"] == str(lab.tmux_socket)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_plain_lane_launches_with_exactly_its_role_s_mcp_servers_and_records_them(lab, agent):
    # The project selects three servers, the author's set names one: its agent gets that one alone, Claude
    # with its tools allowed beside the fixed list and nothing more, Codex as `-c` overrides, and lane.started
    # names it (DESIGN §7 items 4 and 6).
    lab.configure(backend="plain", agent=agent)
    toml = lab.root / "project.toml"
    text = toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"')
    text = text.replace("servers = []", 'servers = ["cloudflare", "dokploy-staging", "dokploy-prod"]')
    toml.write_text(re.sub(r"(?m)^\[mcp\.roles\].*$", '[mcp.roles]\nauthor = ["dokploy-staging"]', text))
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    argv = lab.call(1)["argv"]
    started = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.started")
    assert started["mcp"] == ["dokploy-staging"]
    if agent == "claude":
        assert argv[argv.index("--allowedTools") + 1] == "Bash,Read,Edit,Write,Glob,Grep,mcp__dokploy-staging"
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["allowedMcpServers"] == [{"serverName": "dokploy-staging"}]
        assert "enableAllProjectMcpServers" not in settings  # the root's alone (#648)
        servers = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())["mcpServers"]
    else:
        overrides = [value for value in argv if value.startswith("mcp_servers.")]
        servers = tomllib.loads("\n".join(overrides))["mcp_servers"]
        assert len(overrides) == 3 and argv.index(overrides[0]) > argv.index("--ignore-user-config")
    assert list(servers) == ["dokploy-staging"]
    assert servers["dokploy-staging"]["env"] == {"STEWARD_PROJECT": str(lab.root), "STEWARD_LANE": lane}


def codex_launch(root, git_dirs):
    """A Codex author's launch arguments at the project `root`."""
    return plainargv.launch_args(
        "codex",
        executable="codex",
        config=config.load(root),
        kind="author",
        session=None,
        servers=[],
        mcp=[],
        model=None,
        effort=None,
        git_dirs=git_dirs,
    )


@pytest.mark.parametrize("project", ['proj🚀"\\\x7f'], indirect=True)
def test_a_codex_lane_s_profile_names_every_path_toml_can_hold_and_refuses_one_it_cannot(project):
    # Codex reads its permission profile as TOML, which takes no surrogate escape (`json.dumps` writes one for
    # a character past U+FFFF) and no raw DEL; with one, Codex refused the profile and the lane never
    # started, where the legacy `--add-dir` took the path (#449). A path that is not UTF-8 no TOML string
    # names, so the start refuses it, naming the path.
    profile = codex_profile(codex_launch(project, [project / "git"]))
    paths = (project / "state", project / "git", plaintmux.server(project).parent)
    assert [profile[str(path)] for path in paths] == ["write", "write", "deny"]
    undecodable = Path(os.fsdecode(b"/tmp/\xff/git"))
    with pytest.raises(refusals.Refused, match=f"cannot grant or deny {undecodable}: it is not UTF-8"):
        codex_launch(project, [undecodable])


@pytest.mark.parametrize("project", ["p[q", "p]q", "p*q", "p?q"], indirect=True)
def test_a_codex_lane_never_starts_at_a_root_codex_reads_as_a_glob(project):
    # Codex reads *, ?, [ and ] in a permission profile's path as a glob, with no escape: a write grant on one
    # refuses the start, where the legacy `--add-dir` took the path, and a deny on one denies nothing at that
    # path, such as steward's tmux server's directory under the root (#449). So the start refuses the root,
    # naming the path.
    with pytest.raises(refusals.Refused, match=re.escape(f"cannot grant or deny {project / 'state'}: Codex")):
        codex_launch(project, [])


@pytest.mark.parametrize("lab", ["socket at the bound", "socket past"], indirect=True)
def test_a_plain_lane_on_tmux_starts_only_at_a_root_short_enough_for_its_servers_socket(lab, monkeypatch):
    # Steward's tmux server listens in the root (`plaintmux.server`), at a socket whose path takes at most 103
    # bytes, macOS's bound (`plaintmux.SOCKET_MOST`). At a deeper root, `lane start` refuses before tmux runs,
    # naming the bound and how long a root may be, and `doctor` says so, never tmux's own error (#449).
    lab.configure(backend="plain")
    lab.set_behaviour("exit 0")
    use_tmux(monkeypatch, lab)
    started = lab.start("--kind", "author")
    report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
    named = [check["detail"] for check in report["checks"] if check["name"] == "tmux.server"]
    if len(os.fsencode(lab.tmux_socket)) == plaintmux.SOCKET_MOST:
        assert (started.returncode, named) == (0, []), started.stderr
    else:
        said = (
            f"steward's tmux server for this project cannot listen at {lab.tmux_socket}: a socket's path "
            "takes at most 103 bytes, and that one is 104; move the project to a root of at most 84 bytes"
        )
        assert started.returncode == 1 and said in started.stderr
        assert named == [f"{said}; until then, `lane start` refuses"]


def tmux_gone(lab, monkeypatch, name="tmux-gone"):
    """tmux cannot run, so a plain start is refused after lane.started."""
    tmux = lab.bin / name
    tmux.write_text("#!/nonexistent/sh\n")
    tmux.chmod(0o755)
    monkeypatch.setenv("STEWARD_TMUX", tmux.name)


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
@pytest.mark.parametrize("removal", ["refused start", "retire"])
def test_a_lane_whose_worktree_stays_is_retired_only_once_it_is_gone(lab, monkeypatch, removal):
    # A build left a directory nothing may delete in, as a read-only module cache, there: neither a start
    # refused after lane.started (its tmux, which made the cache, fails) nor a `lane retire` retires the lane
    # while that worktree stays, and the branch it kept serves a second lane, whatever the first one's later
    # retire does. The removal took the tree's git link, so once the owner frees the cache, a retire removes
    # the rest unchecked.
    lab.configure(backend="plain")
    lab.ignore("cache/")
    build = "mkdir -p cache && touch cache/module; chmod 555 cache"
    lab.set_behaviour(f"{build}; exec sleep 60")
    if removal == "refused start":
        tmux = write_script(
            lab.bin / "tmux-builds",
            f'while [ $# -gt 0 ]; do [ "$1" = -c ] && cd "$2"; shift; done\n{build}; exit 1',
        )
        monkeypatch.setenv("STEWARD_TMUX", tmux.name)
        result = lab.start("--kind", "investigate", "--branch", "steward/fix-it")
        lane = lab.events()[0]["subject"].removeprefix("lane:")
        expected = f"left for `steward lane retire {lane}`: the worktree"
    else:
        lane = lab.started("--kind", "investigate", "--branch", "steward/fix-it")
        made = Path(lanerecord.owned(lab.root, lane)["worktree"]) / "cache" / "module"
        lab.wait(made.exists, what="the lane's build", lane=lane)
        result = steward("lane", "retire", lane, cwd=lab.root)
        expected = "could not remove the worktree"
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    expected += f" {worktree}, its git link gone: steward could not delete all of it; make what is left "
    expected += "deletable"
    assert result.returncode == 1 and expected in result.stderr
    assert lab.status(lane) == ("failed" if removal == "refused start" else "stopped")  # never taken for dead
    assert (worktree / "cache" / "module").exists()

    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    lab.configure(backend="plain")
    second = worktree_of(lab, lab.started("--kind", "investigate", "--branch", "steward/fix-it"))
    (worktree / "cache").chmod(0o755)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and not worktree.exists()
    assert git("branch", "--show-current", cwd=second) == "steward/fix-it"
    assert git("rev-parse", "steward/fix-it", cwd=lab.source) == git("rev-parse", "main", cwd=lab.origin)


@pytest.mark.parametrize("removal", ["refused start", "retire"])
def test_a_removal_whose_git_gives_no_answer_still_ends_its_lane(lab, monkeypatch, capsys, removal):
    # A lane made a tree's registration file a FIFO (another tree's, or its own), which every `git worktree`
    # command reads: the removal's git is cut off once its bound passes, and steward deletes the rest, never
    # reading that FIFO itself, so a refused start still records its refusal and a retire still retires.
    lab.configure(backend="plain")
    monkeypatch.setattr(gitrun, "GIT_WAIT", 1)
    monkeypatch.chdir(lab.root)
    if removal == "refused start":
        fifo = lab.source / ".git" / "worktrees" / "planted" / "gitdir"
        tmux = write_script(lab.bin / "tmux-plants", f"mkdir {fifo.parent} && mkfifo {fifo}; exit 1")
        monkeypatch.setenv("STEWARD_TMUX", tmux.name)
        (lab.tmp / "spec.md").write_text("Do the thing.")
        command = ["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]
    else:
        lab.set_behaviour("steward lane done --outcome succeeded --body done")
        lane = lab.started("--kind", "author")
        lab.wait_kind(lane, "lane.done")
        fifo = Path(lanerecord.owned(lab.root, lane)["gitdir"]) / "gitdir"
        fifo.unlink()
        os.mkfifo(fifo)
        command = ["lane", "retire", lane]
    began = time.monotonic()
    with fed_after(fifo, 10):
        code = cli.main(command)
    assert time.monotonic() - began < 10
    if removal == "refused start":
        *_, refused, retired = lab.events()
        lane = refused["subject"].removeprefix("lane:")
        assert code == 1 and refused["kind"] == "lane.refused" and "left for" not in refused["data"]["reason"]
        assert retired["kind"] == "lane.retired"
    else:
        assert code == 0 and lab.status(lane) == "retired", capsys.readouterr().err
    launch = lanerecord.owned(lab.root, lane)
    assert not Path(launch["worktree"]).exists() and not Path(launch.get("gitdir") or "/nonexistent").exists()


def test_steward_git_never_reaches_a_repository_above_the_directory_it_names(tmp_path):
    # A lane's tree a removal left without its `.git` lies inside the project root's repository: git run
    # there refuses, rather than act on the root's.
    git("init", "--quiet", cwd=tmp_path)
    tree = dispatch.worktrees_dir(tmp_path) / "lane"
    tree.mkdir(parents=True)
    with pytest.raises(refusals.Refused, match="not a git repository"):
        gitrun.git("checkout", "--quiet", "--detach", cwd=tree)


def test_a_checkout_that_fails_once_git_made_the_tree_leaves_no_tree(lab, monkeypatch):
    # `git worktree add` may fail once it made part of the tree: recorded first, the tree is the refusal's
    # to remove (#47 F11, M11).
    made = plain.add_worktree

    def fails(source, path, target):
        made(source, path, target)
        raise refusals.Refused("git worktree add failed")

    monkeypatch.setattr(plain, "add_worktree", fails)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 1
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    assert lab.kinds(lane) == ["lane.refused", "lane.retired"]
    assert not list(dispatch.worktrees_dir(lab.root).iterdir())


def test_a_refused_lane_started_stores_no_blob_that_nothing_names(lab, monkeypatch, capsys):
    # A lane.started too long even with its fields in blobs stores none of the spec, argv and rules blobs it
    # names (#379); the brief stays, as the lane's record names it.
    lab.configure(backend="plain")
    monkeypatch.setattr("steward.events.MAX_LINE", 800)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 1
    assert "lane.started event is" in capsys.readouterr().err
    named = "".join(path.read_text() for path in log_files(lab.root)) + json.dumps(
        lanerecord.records(lab.root)
    )
    stored = {path.name for path in (lab.root / "state" / "blobs").rglob("*") if path.is_file()}
    assert stored and {sha for sha in stored if blobs.PREFIX + sha not in named} == set()


FULL = "every lane slot is in use (1 of [lanes] max 1): wait for one to settle"


def test_lane_start_refuses_past_the_lane_cap_and_a_resume_takes_the_slot_of_the_lane_it_stops(lab):
    # `[lanes] max` counts the lanes live or starting (#543): a start past it is refused by name and writes no
    # launch record, while a resume stops the lane it takes over, so it takes that lane's slot.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    limit_lanes(lab.root, max=1)
    refused = lab.start("--kind", "author")
    assert (refused.returncode, refused.stderr) == (1, f"steward lane start: {FULL}\n")
    assert list(lanerecord.records(lab.root)) == [lane]
    resumed = lab.started("--kind", "author", "--pr", "7", "--resume", lane)
    assert lanerecord.owned(lab.root, lane)["resumed_by"] == resumed


def _resume(lab, lane):
    """`lane start --resume lane`, in this process, as its patches leave it: its exit code."""
    (spec := lab.tmp / "spec.md").write_text("Do the thing.")
    argv = ["lane", "start", "--kind", "author", "--pr", "7", "--resume", lane, "--spec", str(spec)]
    return cli.main(argv)


@pytest.mark.parametrize("cause", ["cap", "lock", "cache"])
def test_a_start_refused_for_the_lane_slots_stops_no_lane(lab, monkeypatch, capsys, cause):
    # A start refused for the lane slots, at the cap, by their lock or by the cache they are counted from,
    # changes nothing (#543): they are counted before anything is made, so a resume refused stops no lane. At
    # the cap, the slots but the resumed lane's are full, here with a start left unfinished.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    limit_lanes(lab.root, max=1)
    monkeypatch.chdir(lab.root)
    status, lock = lab.status(lane), registry_path(os.environ).parent
    if cause == "cap":
        lanerecord.write_record(lab.root, "lane_unfinished", {"backend": "plain", "kind": "author"})
    elif cause == "lock":  # no directory of steward's there to lock
        shutil.rmtree(lock)
        lock.write_text("")
    records = lanerecord.records(lab.root)

    def busy(root, **_):
        raise cache.Busy("database is locked")

    with monkeypatch.context() as start:  # only for the start, never the lab's own steps
        if cause == "cache":
            start.setattr(cache, "refresh", busy)
        code = _resume(lab, lane)
    said = capsys.readouterr().err
    assert code == 1, said
    if cause == "cap":
        assert said == f"steward lane start: {FULL}\n"
    assert lanerecord.records(lab.root) == records
    assert lab.status(lane) == status and "lane.stopped" not in lab.kinds(lane)


def _stopped(lab, lane, retired="", launched=None):
    """The words of a resume refused once it has stopped `lane`: where its commits are, and how to run it
    again, once the lane it names is `retired` too; or what lists both lanes, once the new one `launched`."""
    branch = lanerecord.owned(lab.root, lane)["branch"]
    tip = git("rev-parse", branch, cwd=lab.source)
    then = f": once the cause is put right{retired}, run `steward lane start --resume {lane}` again"
    if launched:
        then = f", or in lane {launched} where its agent committed since: `steward now` lists both"
    return f"; lane {lane} is stopped, its commits on branch {branch} at {tip}{then}"


@pytest.mark.parametrize("last", ["slot", "memory"])
def test_a_start_that_takes_the_room_a_resume_freed_refuses_the_resume_with_how_to_run_it_again(
    lab, monkeypatch, capsys, last
):
    # A start counts the slots and the host's memory again as it takes its own, by its launch record, under
    # the one lock of the host's starts (#543, #595), so two never both take the last, though they are of two
    # projects: here one takes what a resume freed as it stopped its lane, holding the lock while the resume
    # waits for it, and the resume, refused once it has stopped that lane, says the lane lost nothing and how
    # to resume it again.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    monkeypatch.chdir(lab.root)
    if last == "slot":
        limit_lanes(lab.root, max=1)
        root, taken, full = lab.root, "lane_other", FULL
    else:
        set_memory(5000, total=16384)  # for one lane
        register(root := lab.tmp / "other", os.environ)
        (root / "local").mkdir(parents=True)
        taken, full = (
            lanes.new_id(os.environ),
            "the host has 5000 MiB of memory available, and " + ONE_STARTED,
        )
    home, real, flocked = registry_path(os.environ).parent, gitfetch.resolve_target, locks.flocked
    held, asked, starting = threading.Event(), threading.Event(), contextlib.ExitStack()

    def other():
        starting.enter_context(lanelock.locked(root, taken))  # as its start holds it, till the resume refused
        with locks.flocked(os.open(home, os.O_RDONLY)):
            held.set()
            asked.wait(TIMEOUT)  # until the resume asks for the lock, or ended without
            lanerecord.write_record(root, taken, {"backend": "plain", "kind": "author"})

    taker = threading.Thread(target=other)

    def asks(descriptor, **how):
        if os.path.samestat(os.fstat(descriptor), os.stat(home)):
            asked.set()
        return flocked(descriptor, **how)

    def resolve_target(*args, **kwargs):  # once the resume has stopped its lane
        taker.start()
        assert held.wait(TIMEOUT)
        monkeypatch.setattr(locks, "flocked", asks)
        return real(*args, **kwargs)

    monkeypatch.setattr(gitfetch, "resolve_target", resolve_target)
    with starting:
        code = _resume(lab, lane)
        asked.set()
        taker.join(TIMEOUT)
    said = capsys.readouterr().err
    assert code == 1, said
    assert re.fullmatch(rf"steward lane start: lane_\w+: {re.escape(full + _stopped(lab, lane))}\n", said)
    assert taken in lanerecord.records(root) and lab.status(lane) == "stopped"
    assert set(lanerecord.records(lab.root)) - {taken} == {lane}


@pytest.mark.parametrize("cause", ["hand-over", "fetch", "lane's lock", "lock", "cache", "checkout"])
def test_a_resume_refused_once_it_stopped_its_lane_says_how_to_run_it_again(lab, monkeypatch, capsys, cause):
    # The hand-over's end, once the worktree is detached, the fetch (#601), the new lane's lock, the slots' or
    # the cache they are counted from as a start takes its slot (#543), or the checkout may refuse a resume
    # that has stopped its lane: each says where the lane's commits are and how to resume it again, and is
    # logged.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    limit_lanes(lab.root, max=1)
    monkeypatch.chdir(lab.root)
    lock, real = registry_path(os.environ).parent, gitfetch.resolve_target

    def busy(*_, **__):
        raise cache.Busy("database is locked")

    def unmade(*_):
        raise refusals.Refusal("no checkout")

    def resolve_target(*args, **kwargs):  # once the resume has stopped its lane, before the second count
        if cause == "fetch":
            lab.origin.rename(lab.tmp / "gone")
        elif cause == "checkout":
            start.setattr(plain, "add_worktree", unmade)
        elif cause == "lane's lock":  # no file can be made there
            lanerecord.state_dir(lab.root).chmod(0o500)
        elif cause == "lock":  # no directory of steward's there to lock
            shutil.rmtree(lock)
            lock.write_text("")
        else:
            start.setattr(cache, "refresh", busy)
        return real(*args, **kwargs)

    records = lanerecord.records(lab.root)
    with monkeypatch.context() as start:  # only for the start, never the lab's own steps
        start.setattr(gitfetch, "resolve_target", resolve_target)
        if cause == "hand-over":
            start.setattr(expect, "close_lane", busy)
        code = _resume(lab, lane)
    lanerecord.state_dir(lab.root).chmod(0o700)
    said = capsys.readouterr().err
    assert code == 1, said
    assert said.startswith("steward lane start: lane_") and _stopped(lab, lane) in said
    if cause in ("hand-over", "cache"):
        assert "database is locked" in said
    (refused,) = (event["data"]["reason"] for event in lab.events() if event["kind"] == "lane.refused")
    assert _stopped(lab, lane) in refused
    left = {
        each: record for each, record in lanerecord.records(lab.root).items() if not record.get("retired")
    }
    assert left == records and lab.status(lane) == "stopped"


def _full(call, when):
    """`call`, on a disk that is full once it is to write `when`."""

    def fails(*args, **kwargs):
        if when in (*args, *kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")
        return call(*args, **kwargs)

    return fails


@pytest.mark.parametrize("failed", ["print", "log", "removal", "launch"])
def test_a_refused_resume_does_the_rest_of_its_end_when_one_step_fails(lab, monkeypatch, capsys, failed):
    # A refusal whose words no one reads any more is still logged and its lane retired; one that cannot be
    # logged, or whose worktree's removal cannot be recorded, still names its cause and steps that work, the
    # lane slot it may still hold included (#601). Once the new lane may have launched, its agent may have
    # committed, so the step never says to run the resume again, which would refuse for good.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    limit_lanes(lab.root, max=1)
    monkeypatch.chdir(lab.root)

    def refused(*_, **__):
        raise plaintmux.Unanswered("no answer")

    def unread(*_):
        raise BrokenPipeError(errno.EPIPE, "Broken pipe")

    with monkeypatch.context() as start:
        start.setattr(*(plainspawn, "spawn") if failed == "launch" else (plain, "add_worktree"), refused)
        if failed == "print":
            start.setattr(sys.stderr, "write", unread)
        elif failed == "log":
            start.setattr(lanes, "append", _full(lanes.append, "lane.refused"))
        elif failed == "removal":
            start.setattr(lanerecord, "update_record", _full(lanerecord.update_record, "removing"))
        code = _resume(lab, lane)
    said = capsys.readouterr().err
    (new,) = set(lanerecord.records(lab.root)) - {lane}
    assert code == 1, said
    if failed == "print":
        assert lab.kinds(new) == ["lane.refused", "lane.retired"]
        return
    words = {"removal": {"retired": f" and lane {new} is retired"}, "launch": {"launched": new}}
    assert f"steward lane start: {new}: no answer{_stopped(lab, lane, **words.get(failed, {}))}" in said, said
    if failed == "log":
        assert said.endswith(
            f"steward lane start: {new}: its refusal is not all logged: [Errno 28] No space left on device; "
            f"its record may hold a slot until `steward lane retire {new}`\n"
        )
        assert cli.main(["lane", "retire", new]) == 0 and _resume(lab, lane) == 0


@pytest.mark.parametrize(
    ("unwritten", "what"),
    [("lane.supervisor", "supervisor"), ("resumed_by", "expectation"), ("expect.added", "expectation")],
)
def test_a_start_that_cannot_record_all_once_its_agent_runs_warns_and_keeps_its_lane_live(
    lab, monkeypatch, capsys, unwritten, what
):
    # The agent runs, so a `lane.refused` would log a healthy lane failed, for good (#601).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    monkeypatch.chdir(lab.root)
    with monkeypatch.context() as start:
        start.setattr(lanes, "append", _full(lanes.append, unwritten))
        start.setattr(lanerecord, "update_record", _full(lanerecord.update_record, unwritten))
        code = _resume(lab, lane)
    out, said = capsys.readouterr()
    (new,) = set(lanerecord.records(lab.root)) - {lane}
    # the fixture ends only what the log names
    plainspawn.end_supervisor(new, lanerecord.owned(lab.root, new))
    cause = f"its {what} is not logged: [Errno 28] No space left on device"
    assert (code, out, said) == (0, f"{new}\n", f"steward lane start: {new}: it runs; {cause}\n")
    assert "lane.refused" not in lab.kinds(new) and lab.status(new) not in lanes.TERMINAL


# macOS's vm_stat: 900000 pages free, inactive and speculative, of 16 KiB, are 14062 MiB available
VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                              100000.
Pages active:                            500000.
Pages inactive:                          700000.
Pages speculative:                       100000.
Pages throttled:                              0.
Pages wired down:                        200000."""


DEFAULT = "a lane starts with {} MiB of memory available: a floor of {} MiB (1/8 of this host's {} MiB, no "
DEFAULT += "[lanes] min_available_mb), 2048 for the lane"
ONE_STARTED = f"{DEFAULT.format(6144, 2048, 16384)} and 2048 for 1 started on this host in the last 30m"


@pytest.mark.parametrize(
    ("platform", "floor", "total", "available", "refused"),
    [
        ("linux", None, 16384, 4096, None),
        ("linux", None, 32768, 6143, DEFAULT.format(6144, 4096, 32768)),
        ("linux", None, 65536, 10239, DEFAULT.format(10240, 8192, 65536)),
        ("linux", 1000, 65536, 3048, None),
        (
            "linux",
            15000,
            32768,
            10000,
            "a lane starts with 17048 MiB of memory available: a floor of 15000 MiB ([lanes] "
            "min_available_mb), 2048 for the lane",
        ),
        ("linux", None, None, None, None),
        ("darwin", None, 131072, 14062, DEFAULT.format(18432, 16384, 131072)),
    ],
    ids=["16-GB", "32-GB", "64-GB", "own-lower", "own-higher", "unreadable", "macos"],
)
def test_lane_start_leaves_the_floor_of_available_memory_free_once_its_lane_has_grown(
    lab, monkeypatch, capsys, platform, floor, total, available, refused
):
    # With no `[lanes]` set, a start leaves an eighth of the host's own memory free, so a 16 GB host runs a
    # lane too, and a project's own floor wins, lower or higher (#595). It is held against what the host
    # counts as available, never as free, which leaves out the cache the kernel gives back (#543): Linux's
    # MemAvailable, or on macOS, which has no /proc, vm_stat's pages free, inactive and speculative; a host
    # whose memory cannot be read refuses every start. It needs no cache, so a start reads none. The memory
    # and the platform are faked, never the host's.
    meminfo = Path(os.environ["STEWARD_MEMINFO"])
    if available is None:
        meminfo.unlink()
    elif platform == "linux":
        set_memory(available, total)
    else:
        monkeypatch.delenv("STEWARD_MEMINFO")
        monkeypatch.setattr(now, "VM_STAT", str(write_script(lab.tmp / "vm", f"cat <<'EOF'\n{VM_STAT}\nEOF")))
    if floor:
        limit_lanes(lab.root, min_available_mb=floor)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")

    def unread(root, **_):
        raise AssertionError("lane start read the cache")

    with monkeypatch.context() as start:  # only for the start, never the lab's own steps
        start.setattr(sys, "platform", platform)
        start.setattr(cache, "refresh", unread)
        if platform == "darwin":
            pages = {"SC_PHYS_PAGES": total * 2**20 // 2**14, "SC_PAGE_SIZE": 2**14}
            start.setattr(os, "sysconf", pages.__getitem__)
        code = cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")])
    said = capsys.readouterr().err
    if refused:
        refused = f"the host has {available} MiB of memory available, and {refused}"
    elif available is None:
        refused = (
            f"the host's memory cannot be read ({meminfo}: No such file or directory), so the floor lane "
        )
        refused += "starts leave free cannot be checked"
    assert (code, said) == ((1, f"steward lane start: {refused}\n") if refused else (0, ""))
    assert bool(lanerecord.records(lab.root)) == (refused is None)


def test_a_lane_another_project_just_started_keeps_its_memory_until_it_ends_or_is_no_longer_young(lab):
    # One on the host that has just started counts for what it will need, which no reading shows yet, so a
    # start of another project does not pass on the same free memory (#595). It keeps none once its start was
    # killed, nor, however long it lives on, as one its coordinator left behind, past half an hour.
    set_memory(5000, total=16384)  # for one lane
    register(other := lab.tmp / "other", os.environ)
    (other / "local").mkdir(parents=True)
    clock_then = {"STEWARD_CLOCK": "2026-01-01T00:00:00Z"}
    old, young = lanes.new_id(clock_then), lanes.new_id(os.environ)
    for lane in (old, young):
        lanerecord.write_record(other, lane, {"backend": "plain", "kind": "author"})
    with lanelock.locked(other, old):  # as each one's start holds it
        with lanelock.locked(other, young):
            refused = lab.start("--kind", "author")
        said = f"steward lane start: the host has 5000 MiB of memory available, and {ONE_STARTED}\n"
        assert (refused.returncode, refused.stderr) == (1, said)
        lab.started("--kind", "author")


def test_a_start_refuses_once_another_held_the_lock_of_the_hosts_starts_too_long(lab, monkeypatch, capsys):
    # One paused or stuck in its count holds up the starts of every project on the host: each refuses in a
    # bounded time, in one line that names the process to end where the system tells which it is (#595).
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.1)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    with locks.flocked(os.open(registry_path(os.environ).parent, os.O_RDONLY)):
        code = cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")])
    said = "steward lane start: another `steward lane start` still holds the lock of this host's lane starts "
    said += "after 0.1 s, so this one starts no lane: try again later"
    if sys.platform.startswith("linux"):
        said += f", or end process {os.getpid()}, which holds it, if it is stuck. Its command: "
    err = capsys.readouterr().err
    assert code == 1 and err.startswith(said) and err.count("\n") == 1, err
    assert lanerecord.records(lab.root) == {}


def test_each_project_on_the_host_counts_once_and_the_callers_own_always(tmp_path):
    # An earlier steward registered one root under several names, and the caller's own may not be registered,
    # as after a move, or the registry not be read: no lane counts twice, nor does one of the caller's go
    # uncounted, which would let its starts pass on the same memory (#595).
    own, other, link = (tmp_path / name for name in ("own", "other", "link"))
    for root in (own, other):
        (root / "local").mkdir(parents=True)
        lanerecord.write_record(root, "lane_a", {"backend": "plain", "kind": "author"})
    link.symlink_to(other)
    registry = registry_path(os.environ)
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text("".join(f"[[projects]]\nroot = {json.dumps(str(root))}\n" for root in (other, link)))
    with lanelock.locked(own, "lane_a"), lanelock.locked(other, "lane_a"):  # as each one's start holds it
        assert lanelive.on_host(own, os.environ) == ([(own, "lane_a"), (other, "lane_a")], {}, None)
        registry.write_text("[[projects]\n")
        live, _, unread = lanelive.on_host(own, os.environ)
    assert live == [(own, "lane_a")] and str(registry) in unread


def test_a_lane_that_launches_its_agent_while_another_start_counts_is_live(tmp_path, monkeypatch):
    # Its start lets go of its lock only once its agent runs, here after the count listed the processes: a
    # count that read the lock last would find neither, and pass on the memory the lane will take (#595).
    (tmp_path / "local").mkdir()
    lanerecord.write_record(
        tmp_path, "lane_a", {"backend": "plain", "kind": "author", "worktree": str(tmp_path)}
    )
    with contextlib.ExitStack() as start:
        start.enter_context(lanelock.locked(tmp_path, "lane_a"))
        monkeypatch.setattr(process, "inside", lambda tree: start.close() or ([], []))
        assert lanelive.on_host(tmp_path, os.environ).live == [(tmp_path, "lane_a")]


def test_a_lane_is_live_on_the_host_from_its_record_until_nothing_runs_it(lab, monkeypatch, capsys):
    # What every project on the host reads of the others' lanes (#595): a lane that starts holds its
    # lock from before its record, so it counts while its checkout runs no process yet, and nothing it leaves
    # running keeps that lock, so one whose agent was killed, which the log shows running for good, does not.
    lab.set_behaviour("exec sleep 60")
    monkeypatch.chdir(lab.root)
    write, add, seen = lanerecord.write_record, plain.add_worktree, []

    def write_record(root, lane, record):
        write(root, lane, record)
        seen.append(lanelive.on_host(lab.root, os.environ).live)

    def add_worktree(*args):
        seen.append(lanelive.on_host(lab.root, os.environ).live)
        add(*args)

    monkeypatch.setattr(lanerecord, "write_record", write_record)
    monkeypatch.setattr(plain, "add_worktree", add_worktree)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 0
    lane = capsys.readouterr().out.strip()
    lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    live = [(lab.root, lane)]
    assert [*seen, lanelive.on_host(lab.root, os.environ).live] == [live, live, live]
    lab.wait(lambda: not lanelock.held(lab.root, lane), what="the lane's lock, free while its agent runs")
    supervisor = lanerecord.owned(lab.root, lane)["supervisor"]
    os.killpg(supervisor["pid"], signal.SIGKILL)
    lab.wait(lambda: not process._members(supervisor["pid"]), what="the end of the lane's processes")
    assert lanelive.on_host(lab.root, os.environ).live == [] and lab.status(lane) in now.LIVE
    # What steward cannot read counts as live, and a root that moved away has no lane here
    lanerecord.record_path(lab.root, lane).write_text("{")
    register(lab.tmp / "gone", os.environ)
    assert lanelive.on_host(lab.root, os.environ).live == live


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "unended"])
@pytest.mark.parametrize("path", ["start", "send", "watch"])
def test_a_spawn_whose_record_fails_starts_no_agent_and_says_what_may_still_run(
    lab, monkeypatch, capsys, path, ended
):
    # The supervisor runs before the record of its pid is written. When that write fails, as on a full disk,
    # it starts no agent, as the record does not name it, and the spawn ends it (#489). Should the end fail
    # too, as off Linux when ps fails, the refusal says it may still run, and no path takes the lane for one
    # that started nothing: a start keeps its tree and launch, and a relaunch counts no failed launch. Nor
    # does the supervisor left start a second writer beside the next relaunch's.
    monkeypatch.chdir(lab.root)
    if path != "start":
        lane = lab.started("--kind", "author")
        lab.wait_unlocked(lane, "lane.exited")
    started, update, stop_group = [], lanerecord.update_record, process.stop_group

    def fails(root, lane, **changes):
        if pid := (changes.get("supervisor") or {}).get("pid"):
            started.append(pid)
            raise OSError(errno.ENOSPC, "No space left on device")
        return update(root, lane, **changes)

    def unlisted(pid, *args, **kwargs):  # as ps fails off Linux, before any signal
        if pid in started and not ended:
            raise process.Unlisted("ps: cannot run")
        return stop_group(pid, *args, **kwargs)

    monkeypatch.setattr(lanerecord, "update_record", fails)
    monkeypatch.setattr(process, "stop_group", unlisted)
    if path == "start":
        (lab.tmp / "spec.md").write_text("Do the thing.")
        assert cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 1
        lane = lab.events()[0]["subject"].removeprefix("lane:")
    elif path == "send":
        assert cli.main(["lane", "send", lane, "--body", "go on"]) == 1
    else:
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, dict(os.environ), by="root")
        lanewatch._tick_lanes(lab.root, dict(os.environ))
    (supervisor,) = started
    lab.wait(lambda: process.start_time(supervisor) is None, what="the supervisor's end")
    said = f"the lane's supervisor {supervisor} may still run, as its launch record could not be written: "
    said += f"[Errno 28] No space left on device; steward cannot list the processes in lane {lane}'s "
    said += f"supervisor's process group {supervisor}, so cannot tell what is left; stop the lane's agent"
    if ended:
        said = (
            "the lane's supervisor is stopped, as its launch record could not be written: [Errno 28] No space"
        )
    counted = [event for event in lab.events(lane) if event["actor"] == "monitor:lanes"]
    assert said in (counted[-1]["data"]["error"] if path == "watch" and ended else capsys.readouterr().err)
    assert len(counted) == (path == "watch" and ended)  # a relaunch whose agent could not start
    record = lanerecord.owned(lab.root, lane)
    if path == "start":
        assert record["launched"] is not ended and Path(record["worktree"]).is_dir() is not ended
        assert (lab.status(lane) == "retired") is ended
    assert os.listdir(lab.calls) == ["1.json"] if path != "start" else not lab.calls.exists()  # none its own


@pytest.mark.parametrize(
    "at",
    [
        *("adding", "added", "added, a resume", "checking out", "another's", "made", "refused"),
        *("work", "work, no index", "lock", "older"),
        pytest.param(
            "unreadable", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
        ),
    ],
)
def test_a_start_cut_off_before_its_launch_is_named_by_now_until_lane_retire_removes_it(
    either_lab, monkeypatch, at
):
    # Killed while git adds the tree, whose registration git then keeps locked, or once it did, before the
    # record names that registration (#608), as its checkout began too, or with it on record. The retire frees
    # the branch each time, as a start refused there does itself, and leaves the registration of another tree,
    # whose directory is gone, one in the lane's name too. Work left in the tree, the owner's lock, and a tree
    # and a lock steward cannot read keep it until they are gone, and only work in a tree checked out is to be
    # committed; an older steward's record, which names no commit checked out, is refused.
    lab = either_lab
    registrations = lab.source / ".git" / "worktrees"
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "owner"), cwd=lab.source)
    shutil.rmtree(lab.tmp / "owner")
    how, branch, resumed = ("--branch", "steward/fix-it"), "steward/fix-it", []
    if at == "added, a resume":
        resumed = [lab.started("--kind", "author", "--pr", "7")]
        how, branch = ("--pr", "7", "--resume", *resumed), "feature"

    module, name, last = {
        "made": (lanebrief, "preamble", ()),
        "work": (gitrun, "git", ("rev-parse", "--absolute-git-dir")),  # the tree checked out
        "refused": (gitrun, "git", ("rev-parse", "--absolute-git-dir")),
    }.get(at, (owngit, "source_git", ("worktree", "add")))
    called = getattr(module, name)

    def cut_off(*args, **kwargs):
        answer = called(*args, **kwargs)
        if any(word not in args for word in last):
            return answer
        if at == "refused":
            raise refusals.Refused("refused")
        if at in ("adding", "unreadable"):
            (registrations / Path(args[-2]).name / "locked").write_text("initializing\n")
        elif at == "checking out":
            (registrations / Path(args[-2]).name / "index.lock").touch()
        raise KeyboardInterrupt  # Ctrl-C, or the coordinator's tool timeout: nothing is logged

    (lab.tmp / "spec.md").write_text("Do the thing.")
    with monkeypatch.context() as patched:
        patched.setattr(module, name, cut_off)
        patched.chdir(lab.root)
        with contextlib.nullcontext() if at == "refused" else pytest.raises(KeyboardInterrupt):
            cli.main(["lane", "start", "--kind", "author", *how, "--spec", str(lab.tmp / "spec.md")])
    (lane,) = set(lanerecord.records(lab.root)) - set(resumed)
    worktree = lanerecord.owned(lab.root, lane)["worktree"]
    if at == "refused":
        assert lab.kinds(lane) == ["lane.refused", "lane.retired"]
    else:
        assert lab.events(lane) == [] and f"{lane}  author  {worktree}" in steward("now", cwd=lab.root).stdout
    if at == "another's":
        shutil.copy(registrations / "owner" / "gitdir", registrations / lane / "gitdir")
    notes, why = Path(worktree, "notes"), None
    if at.startswith("work"):
        why = "has no index and holds work; its" if "no index" in at else "holds work; commit and push it"
        notes.write_text("mine")
    elif at == "lock":
        why = "git keeps it locked"
        git("worktree", "lock", "--reason", "inspecting", worktree, cwd=lab.source)
    elif at == "unreadable":
        why = "is not readable and searchable by you"
        (registrations / lane / "locked").chmod(0)
        Path(worktree).chmod(0)
    elif at == "older":
        why = "has no git directory on record"
        record = lanerecord.owned(lab.root, lane)
        del record["checked_out"]
        lanerecord.record_path(lab.root, lane).write_text(json.dumps(record))
    if why:
        kept = steward("lane", "retire", lane, cwd=lab.root)
        assert kept.returncode == 1 and why in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
        assert os.path.isdir(worktree) and (registrations / lane / "HEAD").is_file()
        if at == "older":
            return
        if at == "unreadable":
            Path(worktree).chmod(0o755)
            (registrations / lane / "locked").chmod(0o644)
        notes.unlink() if notes.exists() else git("worktree", "unlock", worktree, cwd=lab.source)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not os.path.exists(worktree), retired.stderr
    assert (registrations / "owner").is_dir() and (registrations / lane).is_dir() == (at == "another's")
    if at == "another's":
        return
    following = lab.started("--kind", "author", *how)
    assert git("branch", "--show-current", cwd=worktree_of(lab, following)) == branch


# `lane start`, paused just before its expectation, as a start descheduled there would be, until `go` exists
# or `seconds` pass.
PAUSED_START = """
import os, sys, time
sys.path.insert(0, {checkout!r})
from steward import cli, lanes
append = lanes.append
def paused(root, lane, kind, *args, **kwargs):
    deadline = time.monotonic() + {seconds}
    while kind == "expect.added" and not os.path.exists({go!r}) and time.monotonic() < deadline:
        time.sleep(0.05)
    return append(root, lane, kind, *args, **kwargs)
lanes.append = paused
sys.exit(cli.main(["lane", "start", "--spec", "-", "--kind", "author"]))
"""


def start_in_background(lab, go, seconds):
    script = PAUSED_START.format(checkout=str(CHECKOUT), go=str(go), seconds=seconds)
    argv = [sys.executable, "-c", script]
    start = subprocess.Popen(argv, cwd=lab.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    start.stdin.write("Do the thing.")
    start.stdin.close()

    def paused():
        return [lane for lane, record in lanerecord.records(lab.root).items() if record.get("brief")]

    (lane,) = lab.wait(paused, what="the start")
    return start, lane


def test_a_retire_during_the_start_waits_for_it_and_retires_the_lane_it_launched(lab):
    # The retire neither removes the tree the start makes, nor lets the start log the lane back to life or
    # leave it an expectation that goes OVERDUE; its wait, read by no human, prints nothing (#100).
    lab.set_behaviour("exec sleep 60")
    start, lane = start_in_background(lab, lab.tmp / "never", 2)
    retire = steward("lane", "retire", lane, cwd=lab.root)
    assert start.wait(timeout=30) == 0 and start.stdout.read().strip() == lane
    assert retire.returncode == 0 and retire.stderr == ""
    kinds = lab.kinds(lane)
    assert kinds.index("lane.started") < kinds.index("lane.retired") and "lane.refused" not in kinds
    assert lab.status(lane) == "retired" and lane not in steward("now", cwd=lab.root).stdout
    assert steward("expect", "list", cwd=lab.root).stdout == ""


@pytest.mark.parametrize("terminal", [True, False], ids=["terminal", "piped"])
def test_a_command_waiting_for_a_start_refuses_once_its_bound_passes(lab, monkeypatch, capsys, terminal):
    # A human at a terminal is told what the command waits for; a Monitor or a tool call reads one line.
    go = lab.tmp / "go"
    lab.set_behaviour("exec sleep 60")
    start, lane = start_in_background(lab, go, 10)
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.5)
    monkeypatch.chdir(lab.root)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: terminal)
    code = cli.main(["lane", "retire", lane])
    go.touch()
    assert start.wait(timeout=30) == 0 and lab.status(lane) == "starting"  # the start went on
    *waiting, refused = capsys.readouterr().err.splitlines()
    if terminal:
        (notice,) = waiting
        assert notice.startswith(f"steward: lane {lane} is locked, by its start") and "up to 0.5 s" in notice
    else:
        assert waiting == []
    assert code == 1 and refused.startswith(f"steward lane retire: lane {lane} is still locked after 0.5 s")


def test_a_retire_whose_event_failed_leaves_it_to_the_next_retire(lab, monkeypatch):
    # Neither a lane.retired the lane wrote, though it says the same, nor a record a hand edit took the
    # branch off keeps the next retire from writing the receipt (#47 F8).
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    record = lanerecord.owned(lab.root, lane)
    head = record["checked_out"]
    del record["branch"]
    lanerecord.record_path(lab.root, lane).write_text(json.dumps(record))
    append = lanes.append

    def fails(root, lane, kind, *args, **kwargs):
        if kind == "lane.retired":
            raise PermissionError(13, "Permission denied")  # a log the owner cannot write to just then
        return append(root, lane, kind, *args, **kwargs)

    monkeypatch.setattr(lanes, "append", fails)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "retire", lane]) == 1 and lanerecord.owned(lab.root, lane)["retired"]
    monkeypatch.setattr(lanes, "append", append)
    receipt = {"worktree": record["worktree"], "head": head, "branch": None}
    lanes.append(lab.root, lane, "lane.retired", receipt, os.environ, by=f"lane:{lane}")
    assert cli.main(["lane", "retire", lane]) == 0 and cli.main(["lane", "retire", lane]) == 0
    receipts = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.retired"]
    assert receipts == [receipt, receipt] and lab.status(lane) == "retired"


def test_a_retire_of_a_lane_receipted_in_another_form_writes_no_second_receipt(lab, monkeypatch):
    # A receipt an older steward wrote (pre-#97: no `removing` on the record) still counts (#47 F8).
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "retire", lane]) == 0
    lanerecord.update_record(lab.root, lane, removing=None)
    assert cli.main(["lane", "retire", lane]) == 0
    assert [event["kind"] for event in lab.events(lane)].count("lane.retired") == 1


def test_a_gate_checks_out_exactly_its_head_and_refuses_any_other(lab):
    head = git("rev-parse", "feature", cwd=lab.seed)
    no_head = lab.start("--kind", "gate", "--pr", "7")
    assert no_head.returncode == 2 and lab.events() == []

    stale = git("rev-parse", "main", cwd=lab.seed)
    wrong = lab.start("--kind", "gate", "--pr", "7", "--head", stale)
    assert wrong.returncode == 1 and head in wrong.stderr
    (refused,) = lab.events()
    assert refused["kind"] == "lane.refused" and refused["subject"].startswith("lane:lane_")

    lane = lab.started("--kind", "gate", "--pr", "7", "--head", head)
    assert git("rev-parse", "HEAD", cwd=worktree_of(lab, lane)) == head
    assert lanerecord.owned(lab.root, lane)["pr"] == 7  # the PR `gate record` lets it record on
    # The gate gets the gate skill in its brief, and the Skill tool `/code-review` runs through.
    call = lab.wait(lambda: lab.call(1), what="the gate's agent", lane=lane)
    assert skill("steward-lane") in call["stdin"] and skill("steward-gate") in call["stdin"]
    assert "Skill" in call["argv"][call["argv"].index("--allowedTools") + 1].split(",")


A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
THREE = ((A, "review", False), (B, "recorded", False), (C, "review", False))
# The gate verdicts on PR #7, one a minute in turn, each (head, where it is, CLEAN), on GitHub as a review or
# recorded by `steward gate record`; a lane on the PR that reported done, if one did, as (its kind, the
# minute it started, the minute it reported done), each half a minute in; and whether a gate may then start.
BREAKER = {
    "changes requested on three heads in a row": (THREE, None, False),
    "an audit after them": (THREE, ("investigate", 3, 3), True),
    "an audit before them": (THREE, ("investigate", 0, 0), False),
    "an audit started before them and done after": (THREE, ("investigate", 0, 3), False),
    "an author round after them": (THREE, ("author", 3, 3), False),
    "a CLEAN between them": (((A, "review", False), (B, "recorded", True), (C, "review", False)), None, True),
    "two verdicts on one head count as its one round": (
        ((A, "review", False), (A, "recorded", False), (B, "review", False)),
        None,
        True,
    ),
}
BREAKER_REFUSED = (
    "steward lane start: refused: the last 3 gated heads of PR #7 each got CHANGES REQUESTED, and no audit "
    "of the whole PR started since has reported done. Start that audit first (`steward lane start --kind "
    "investigate --pr 7 --spec <brief>`), fix what it lists in one round, then gate that head\n"
)


def gated(lab, verdicts):
    """The gate verdicts `verdicts` (as `BREAKER` holds them) on PR #7, one a minute in turn."""
    reviews = []
    for minute, (head, where, clean) in enumerate(verdicts, 1):
        at = f"2026-01-01T00:{minute:02d}:00Z"
        if where == "review":
            said = f"Gate verdict for {head}: {'CLEAN' if clean else 'CHANGES REQUESTED'}\n\n## REAL"
            author = {"user": {"login": "steward-bot"}, "commit_id": head, "state": "COMMENTED"}
            reviews.append({**author, "submitted_at": at, "body": said})
        else:
            data = {
                "repo": "app",
                "pr": 7,
                "head": head,
                "verdict": "clean" if clean else "changes-requested",
            }
            clock = {**os.environ, "STEWARD_CLOCK": at}
            events.append(lab.root, "gate.recorded", actor="root", subject="pr:7", data=data, environ=clock)
    lab.reviews.write_text(json.dumps(reviews))


def gate_on_pr_7(lab):
    return lab.start("--kind", "gate", "--pr", "7", "--head", git("rev-parse", "feature", cwd=lab.seed))


@pytest.mark.parametrize("case", BREAKER)
def test_a_gate_waits_for_an_audit_after_three_rounds_in_a_row_with_changes_requested(lab, case):
    verdicts, lane, starts = BREAKER[case]
    gated(lab, verdicts)
    if lane is not None:
        kind, started, done = lane
        lane = {"kind": kind, "repo": "app", "pr": 7, "backend": "plain"}
        for event, data, by, minute in (
            ("lane.started", lane, "root", started),
            ("lane.done", {"outcome": "succeeded"}, "lane:lane_1", done),
        ):
            clock = {**os.environ, "STEWARD_CLOCK": f"2026-01-01T00:{minute:02d}:30Z"}
            lanes.append(lab.root, "lane_1", event, data, clock, by=by)
    gate = gate_on_pr_7(lab)
    if starts:
        assert gate.returncode == 0, gate.stderr
    else:
        assert (gate.returncode, gate.stderr) == (1, BREAKER_REFUSED)


def test_a_verdict_or_an_audit_whose_time_cannot_be_read_places_nothing(lab):
    # A synced line's time is foreign input (#452): were these placed, D's CLEAN or the audit would let the
    # gate start; read as times, they would stop every gate on the PR.
    gated(lab, THREE)
    clean = {"repo": "app", "pr": 7, "head": D, "verdict": "clean"}
    forge(lab.root, "gate.recorded", ("not a time", clean), ("2026-01-01T00:05:00", clean))
    audit = {"kind": "investigate", "repo": "app", "pr": 7, "backend": "plain"}
    forge(lab.root, "lane.started", ("2026-01-01T00:05:00", audit))
    lanes.append(lab.root, "lane_1", "lane.done", {"outcome": "succeeded"}, os.environ, by="lane:lane_1")
    gate = gate_on_pr_7(lab)
    assert (gate.returncode, gate.stderr) == (1, BREAKER_REFUSED)


@pytest.mark.parametrize(
    ("kind", "added"),
    [
        ("gate", b""),
        (
            "author",
            b'[branch "steward/work"]\n\tremote = origin\n\tpushRemote = origin\n'
            b"\tmerge = refs/heads/steward/work\n",
        ),
    ],
    ids=["gate", "author"],
)
def test_a_lane_start_leaves_the_owners_git_config_as_it_was_but_for_its_branchs_push_keys(lab, kind, added):
    # Steward changes no git config of the owner's checkout to have a watcher read a push (#407): a gate's
    # start leaves it byte for byte, an author's adds only its branch's keys, so the lane's `git push` updates
    # origin's branch of its name.
    config = lab.source / ".git" / "config"
    before = config.read_bytes()
    gate = ("--pr", "7", "--head", git("rev-parse", "feature", cwd=lab.seed))
    lane = lab.started("--kind", kind, *(gate if kind == "gate" else ("--branch", "steward/work")))
    lab.wait_kind(lane, "lane.exited")
    assert config.read_bytes() == before + added


def test_a_fix_round_runs_no_build_file_a_lane_wrote_with_the_coordinators_environment(lab):
    # The PR's branch holds a build file a lane wrote, which the repo's setup runs: steward runs no setup, so
    # it never reads a variable only the coordinator has nor writes outside the worktree; the brief has the
    # lane run it first, as one of its own commands, quoted exactly, its backticks and lines too (#141).
    leaked = dispatch.worktrees_dir(lab.root) / "leaked"
    (lab.seed / "build.sh").write_text(f'echo "$COORDINATOR_TOKEN" > {leaked}\n')
    git("add", "build.sh", cwd=lab.seed)
    git("commit", "--quiet", "-m", "build", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
    setup = 'sh build.sh\necho "```" > /dev/null'
    lab.configure(setup=setup)
    lane = lab.started("--kind", "author", "--pr", "7", env={"COORDINATOR_TOKEN": "coordinator-only"})
    call = lab.wait(lambda: lab.call(1), what="the lane's agent", lane=lane)
    assert not leaked.exists() and Path(worktree_of(lab, lane), "build.sh").exists()
    assert f"exit code and output\n````\n{setup}\n````\n" in call["stdin"]


def test_a_fifo_a_lane_names_in_the_repositorys_config_blocks_no_command(lab, monkeypatch, capsys):
    # A lane may write the repository's config, and include a FIFO it made there: a start refuses in one line
    # once its bound passes, never blocked reading it (#141).
    fifo = lab.tmp / "fifo"
    git("config", "include.path", str(fifo), cwd=lab.source)
    os.mkfifo(fifo)
    monkeypatch.setattr(gitrun, "GIT_WAIT", 1)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    began = time.monotonic()
    with fed_after(fifo, 10):
        code = cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")])
    assert time.monotonic() - began < 10
    (refusal,) = capsys.readouterr().err.splitlines()
    assert code == 1 and "gave no answer in 1 s" in refusal


@contextlib.contextmanager
def unanswered(path, seconds):
    """A listener at `path`, tmux's socket, that accepts every connection and answers none, as a lane that can
    write /tmp may plant (#231); once `seconds` pass it closes them, so a test of a bound fails on its clock
    then, rather than hang."""
    listener, held, stop = socket.socket(socket.AF_UNIX), [], threading.Event()
    listener.bind(str(path))
    listener.listen()
    listener.settimeout(0.05)
    began = time.monotonic()

    def serve():
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                held.append(listener.accept()[0])
            while held and time.monotonic() - began > seconds:
                held.pop().close()

    server = threading.Thread(target=serve, daemon=True)
    server.start()
    try:
        yield
    finally:
        stop.set()
        server.join()
        for connection in held:
            connection.close()
        listener.close()
        path.unlink()


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("call", ["new-session", "kill-session"])
def test_a_tmux_socket_that_never_answers_blocks_no_command(lab, monkeypatch, capsys, call):
    # A lane that can write /tmp, as a Codex lane's sandbox can, may plant a socket at tmux's path that
    # accepts and never answers: `lane start`'s new-session and `lane retire`'s kill-session each refuse in
    # one line once their bound passes, leaving the lane's lock free, with a remedy that names only steward's
    # own server, never the owner's, which no lane session or remedy reaches (#231). A start whose
    # new-session timed out may have launched its agent, so it keeps the worktree; a retire whose kill-session
    # timed out records the lane stopped, so the watcher never relaunches it.
    lab.configure(backend="plain")
    monkeypatch.chdir(lab.root)
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    # The owner's own server, at tmux's default socket in the test's tmux directory.
    owner = Path(os.environ["TMUX_TMPDIR"], f"tmux-{os.getuid()}", "default")
    owner.parent.mkdir(mode=0o700)
    if call == "new-session":
        monkeypatch.delenv("STEWARD_TMUX")
        lab.tmux_socket.parent.mkdir(mode=0o700)
        (lab.tmp / "spec.md").write_text("Do the thing.")
        command = ["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]
    else:
        use_tmux(monkeypatch, lab)
        lab.set_behaviour("sleep 600")
        lane = lab.started("--kind", "author")
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
        command = ["lane", "retire", lane]
        # The test's server goes on at another name, so the planted socket is all a tmux of steward's reaches.
        moved = lab.tmux_socket.with_name("moved")
        lab.tmux_socket.rename(moved)
    subprocess.run(["tmux", "-S", owner, "new-session", "-d", "-s", "owners"], check=True)
    monkeypatch.setattr(plaintmux, "TMUX_WAIT", 1)
    try:
        began = time.monotonic()
        with unanswered(lab.tmux_socket, 10):
            code = cli.main(command)
        assert time.monotonic() - began < 10
        (refusal,) = capsys.readouterr().err.splitlines()
        again = plaintmux.TMUX_AGAIN.get(call, "; then try again")
        said = f"tmux {call} gave no answer in 1 s{plaintmux.TMUX_FIX.format(path=lab.tmux_socket)}{again}"
        assert code == 1 and said in refusal and "default" not in refusal
        if call == "new-session":
            lane = lab.events()[-1]["subject"].removeprefix("lane:")
            record = lanerecord.owned(lab.root, lane)
            assert record["launched"] and Path(record["worktree"]).is_dir()
            assert refusal.endswith(
                f"{said}; left for `steward lane retire {lane}`: the worktree "
                f"{record['worktree']}, where its agent may still write"
            )
        else:
            assert lab.status(lane) == "stopped"
        with lanelock.locked(lab.root, lane, wait=0) as free:
            assert free
        if call == "kill-session":
            moved.rename(lab.tmux_socket)
            lanewatch._tick_lanes(lab.root, dict(os.environ))  # leaves the lane its retire stopped
            assert lab.kinds(lane).count("lane.supervisor") == 1
            assert cli.main(command) == 0 and lab.status(lane) == "retired"
        listed = subprocess.run(["tmux", "-S", owner, "ls", "-F", "#{session_name}"], capture_output=True)
        assert listed.stdout.decode().split() == ["owners"]
    finally:
        subprocess.run(["tmux", "-S", owner, "kill-server"], capture_output=True)
        if call == "kill-session" and moved.exists():
            moved.rename(lab.tmux_socket)  # for the lab's own teardown to kill


@pytest.mark.parametrize(
    "launch", ["start", "start, socket deleted", "start, socket taken", "relaunch", "send"]
)
@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_tmux_call_cut_off_by_its_bound_may_still_have_started_the_lane(lab, monkeypatch, capsys, launch):
    # A new-session cut off by its bound can still make the session once its server answers again (gate r1 on
    # PR #260: the server stopped, then resumed). Its outcome is unknown: a start keeps its worktree, which
    # its retire removes only once it stopped the late agent, and never while no server answers, as one whose
    # socket was deleted may still run it (Codex on PR #260); a relaunch counts no failed launch, the lane is
    # not judged DEAD, and the watcher's next tick records the late supervisor (#231). Meanwhile nothing
    # launches it again: a start again for the same work, or a send again, refuses (gate r2 on PR #260). A
    # server another start made at the deleted socket is not the one that may run it (Codex on PR #260), even
    # one made while the new-session waited (gate r3 on PR #260).
    lab.configure(backend="plain")
    monkeypatch.chdir(lab.root)
    use_tmux(monkeypatch, lab)
    server = int(
        subprocess.run(["tmux", "-S", lab.tmux_socket, "display", "-p", "#{pid}"], capture_output=True).stdout
    )
    if launch in ("relaunch", "send"):
        lab.set_behaviour("exit 0")
        lane = lab.started("--kind", "author")
        lab.wait_unlocked(lane, "lane.exited")
    if launch == "relaunch":
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    lab.set_behaviour("sleep 600")
    monkeypatch.setattr(plaintmux, "TMUX_WAIT", 2 if launch == "start, socket taken" else 1)
    other = ["tmux", "-S", lab.tmux_socket]  # a server made anew there, without the lane's session
    if launch == "start, socket taken":  # made once the new-session is sent, which goes on to the first
        held = lab.tmux_socket.with_name("held")
        os.link(lab.tmux_socket, held)
        taking = f"rm {lab.tmux_socket} && {shlex.join(map(str, other))} new-session -d -s other && shift 2"
        script = f'[ "$3" = new-session ] && {taking} && exec tmux -S {held} "$@"\nexec tmux "$@"\n'
        monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-taken", script).name)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    start = ["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]
    os.kill(server, signal.SIGSTOP)
    try:
        if launch.startswith("start"):
            assert cli.main(start) == 1
            lane = lab.events()[-1]["subject"].removeprefix("lane:")
        elif launch == "send":
            assert cli.main(["lane", "send", lane, "--body", "go on"]) == 1
            assert cli.main(["lane", "send", lane, "--body", "go on"]) == 1  # again, while it is unknown
        else:
            lanewatch._tick_lanes(lab.root, dict(os.environ))
    finally:
        os.kill(server, signal.SIGCONT)
    said, *again = capsys.readouterr().err.splitlines()
    assert (
        f"tmux new-session gave no answer in {plaintmux.TMUX_WAIT} s" in said and "do not try again" in said
    )
    session = f"steward-{lane}"
    if launch == "send":
        (message,) = (event for event in lab.events(lane) if event["kind"] == "lane.message")
        recorded = f"; message {message['id']} is recorded, and its agent reads it once the lane runs again"
        assert said.endswith(f"{recorded}: do not send it again")
        (refusal,) = again
        assert refusal.endswith(
            f"lane {lane}'s supervisor, whose tmux new-session gave no answer, may still start, so "
            "nothing is sent: what is recorded for it reaches its agent once it runs; wait for "
            "`steward watch lanes`, which finds out whether it does"
        )
        lab.wait_kind(lane, "lane.resumed")  # the late supervisor delivered the message, once
        (resumed,) = (event for event in lab.events(lane) if event["kind"] == "lane.resumed")
        assert resumed["data"]["delivered"] == [message["id"]]
    else:
        assert again == []
    if launch.startswith("start"):
        record = lanerecord.owned(lab.root, lane)
        assert record["launched"] and Path(record["worktree"]).is_dir() and lab.status(lane) == "failed"
        lab.wait(lambda: lab.call(1), what="the late session's agent", lane=lane)
        assert cli.main(start) == 1 and list(lanerecord.records(lab.root)) == [lane]  # no second lane
        (refusal,) = capsys.readouterr().err.splitlines()
        assert f"lane {lane}, started for the same kind, repo, PR and issue, may still start" in refusal
        if launch != "start":
            if launch == "start, socket deleted":
                lab.tmux_socket.unlink()  # its server goes on, unseen
            assert cli.main(["lane", "retire", lane]) == 1 and Path(record["worktree"]).is_dir()
            (refusal,) = capsys.readouterr().err.splitlines()
            said = (
                "no tmux server of steward's answered"
                if launch == "start, socket deleted"
                else "started after"
            )
            assert said in refusal and lab.status(lane) == "stopped"
            if launch == "start, socket taken":
                ended = int(subprocess.run([*other, "display", "-p", "#{pid}"], capture_output=True).stdout)
                subprocess.run([*other, "kill-server"], check=True)
                lab.wait(lambda: process.start_time(ended) is None, what="the other server's end")
                lab.tmux_socket.unlink(missing_ok=True)
            os.kill(server, signal.SIGUSR1)  # the remedy: the server makes its socket anew
            lab.wait(lab.tmux_socket.exists, what="the socket made anew")
        # The retire finds the late supervisor through tmux and stops it before it removes the tree: the
        # lab's leak check fails on an agent left running.
        assert cli.main(["lane", "retire", lane]) == 0 and not Path(record["worktree"]).exists()
        return
    assert not [row for row in lanes.history(lab.root, lane) if row["actor"] == "monitor:lanes"]
    lab.wait_kind(lane, "lane.resumed")  # the late supervisor delivered the message
    lab.wait(lambda: lab.call(2), what="the relaunched agent", lane=lane)
    lanewatch._tick_lanes(lab.root, dict(os.environ))  # the tick that resolves it
    started = lanerecord.owned(lab.root, lane)["supervisor"]  # what a stop ends
    assert started["tmux"] == session and process.alive(started["pid"], started["pid_start"])
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    rows = lanes.history(lab.root, lane)
    assert not [row for row in rows if row["actor"] == "monitor:lanes"]  # no failed launch, no DEAD
    assert lab.status(lane) == "running" and capsys.readouterr().err == ""
    process.stop_group(started["pid"], started["pid_start"], grace=1)


def test_a_relaunch_a_stopped_watcher_cut_off_may_still_have_started_the_lane(lab, monkeypatch):
    # A watcher's stop ends its relaunch's new-session as its bound does, with the same unknown outcome: the
    # supervisor is recorded with no pid, so a watcher started again finds out before it relaunches (Codex on
    # PR #260).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    asked = lab.tmp / "asked"
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-hangs", f"touch {asked}; sleep 30").name)
    monkeypatch.setattr(children, "cancelled", False)
    stopping = threading.Thread(
        target=lambda: (lab.wait(asked.exists, what="the new-session"), children.cancel())
    )
    stopping.start()
    try:
        with pytest.raises(children.Cancelled):
            lanewatch._tick_lanes(lab.root, dict(os.environ))
    finally:
        stopping.join()
    assert plainspawn.unresolved(lanerecord.owned(lab.root, lane))


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_relaunch_cut_off_whose_supervisor_never_ran_counts_as_a_failed_launch(lab, monkeypatch):
    # A relaunch whose new-session timed out, and whose supervisor ended before it recorded anything or never
    # ran, counts toward the limit as any relaunch's does once a server older than the send answers without
    # its session, so the watcher never relaunches it uncounted (#251; Codex on PR #260).
    use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    shown = subprocess.run(
        ["tmux", "-S", lab.tmux_socket, "display", "-p", "#{start_time}"], capture_output=True
    )
    lab.wait(lambda: time.time() >= int(shown.stdout) + 1, what="a second past the server's start")
    script = '[ "$3" = new-session ] && exec sleep 30\nexec tmux "$@"'
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-never-runs", script).name)
    monkeypatch.setattr(plaintmux, "TMUX_WAIT", 1)
    for _tick in range(3):  # the relaunch, cut off; the tick that finds no session; the tick that counts it
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    error = "the lane's supervisor ended before it recorded anything; the lane's log may say why"
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:]
    assert exits == [{"code": None, "error": error, "delivered": [message["id"]]}]


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("found", ["pid found", "no pid"])
def test_a_relaunch_cut_off_whose_supervisor_resumed_then_died_counts_no_failed_launch(
    lab, monkeypatch, found
):
    # A relaunch whose new-session timed out, and whose supervisor recorded its resume before the tick that
    # finds it out, then died, counts as spawn's does: its message is delivered again as after any relaunch,
    # and no failed launch is counted, whether tmux still named the session or it had ended (gate r4 on PR
    # #260).
    use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    server = ["tmux", "-S", lab.tmux_socket]
    shown = subprocess.run([*server, "display", "-p", "#{start_time} #{pid}"], capture_output=True)
    start, pid = map(int, shown.stdout.split())
    lab.wait(lambda: time.time() >= start + 1, what="a second past the server's start")
    lab.set_behaviour("sleep 600")
    monkeypatch.setattr(plaintmux, "TMUX_WAIT", 1)
    os.kill(pid, signal.SIGSTOP)
    try:
        lanewatch._tick_lanes(lab.root, dict(os.environ))  # the relaunch, cut off
    finally:
        os.kill(pid, signal.SIGCONT)
    lab.wait_unlocked(lane, "lane.resumed")  # the late supervisor delivered the message
    if found == "pid found":
        lanewatch._tick_lanes(lab.root, dict(os.environ))  # the tick that resolves it
        started = lanerecord.owned(lab.root, lane)["supervisor"]
        process.stop_group(started["pid"], started["pid_start"], grace=1)
    else:
        named = [*server, "list-panes", "-t", f"=steward-{lane}", "-F", "#{pane_pid}"]
        late = int(subprocess.run(named, capture_output=True).stdout)
        process.stop_group(late, process.start_time(late), grace=1)
        gone = [*server, "has-session", "-t", f"=steward-{lane}"]
        lab.wait(lambda: subprocess.run(gone, capture_output=True).returncode, what="the session's end")
        lanewatch._tick_lanes(lab.root, dict(os.environ))  # the tick that finds no session
    lanewatch._tick_lanes(lab.root, dict(os.environ))  # the relaunch
    lab.wait_kind(lane, "lane.resumed", count=2)
    assert not [row for row in lanes.history(lab.root, lane) if row["actor"] == "monitor:lanes"]
    assert lanes.read(lab.root, lane).deliveries == {message["id"]: 2}


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_start_stopped_while_its_new_session_waits_leaves_the_launch_unknown(lab, monkeypatch):
    # A SIGTERM, as a coordinator's tool time limit sends, ends `lane start` with nothing recorded after it:
    # the record written before the new-session was sent says the launch is unknown, so the same start again
    # refuses (gate r3 on PR #260).
    lab.configure(backend="plain")
    monkeypatch.chdir(lab.root)
    use_tmux(monkeypatch, lab)
    asked = lab.tmp / "asked"
    script = f'[ "$3" = new-session ] && touch {asked} && exec sleep 30\nexec tmux "$@"'
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-waits", script).name)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    start = ["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]
    starting = subprocess.Popen([CHECKOUT / "bin" / "steward", *start], stderr=subprocess.PIPE, text=True)
    lab.wait(lambda: asked.exists() or starting.poll() is not None, what="the new-session or the start's end")
    assert asked.exists(), starting.stderr.read()  # a start refused before its new-session says why
    starting.terminate()
    assert starting.wait(timeout=10) == -signal.SIGTERM
    (lane,) = lanerecord.records(lab.root)
    assert plainspawn.unresolved(lanerecord.owned(lab.root, lane))
    assert cli.main(start) == 1 and list(lanerecord.records(lab.root)) == [lane]


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_lane_resumed_once_its_agent_stopped_blocks_no_later_resume_of_the_same_work(lab, monkeypatch):
    # A resume with `--agent-stopped` of a lane whose launch is unknown leaves it resumed into the new lane,
    # not retired: the next round's resume, of that new lane, is not refused for it (gate r3 on PR #260).
    use_tmux(monkeypatch, lab)
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m "not pushed"
        steward lane done --outcome succeeded --body paused
        """
    )
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.exited")
    # No time of its new-session's send on record: the server that answers started since, without its session.
    unknown = {"via": "tmux", "tmux": f"steward-{paused}"}
    lanerecord.update_record(lab.root, paused, supervisor=unknown, exited=False)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused, "--agent-stopped")
    assert plainspawn.unresolved(lanerecord.owned(lab.root, paused))
    lab.started("--kind", "author", "--pr", "7", "--resume", lane)


@pytest.mark.parametrize("failure", ["tmux", "oserror", "bug"])
def test_a_send_whose_relaunch_failed_leaves_the_next_send_to_try_again(lab, monkeypatch, capsys, failure):
    # A relaunch that failed started nothing, so the lane is left as it was: a second send tries again, never
    # refused as one whose supervisor may still start (gate r4 on PR #260). Each failure says its message is
    # recorded, so none is sent again: the next working relaunch delivers each once (#484). A bug says it in a
    # note on its own type and traceback, never as a refusal that hides it.
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    end_supervisor = plainspawn.end_supervisor
    if failure == "tmux":
        tmux = write_script(lab.bin / "tmux-fails", "echo no server >&2; exit 1")
        monkeypatch.setenv("STEWARD_TMUX", tmux.name)
        monkeypatch.setattr(plainspawn, "SESSION_RETRY", 0)
        said, after = "tmux new-session failed", ". Tmux said: no server"
    else:

        def failing(*_args):
            if failure == "bug":
                raise TypeError("a bug")
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(plainspawn, "end_supervisor", failing)
        said, after = "[Errno 28] No space left on device", ""
    monkeypatch.chdir(lab.root)
    for body in ("go on", "and then"):
        with pytest.raises(TypeError) if failure == "bug" else contextlib.nullcontext() as raised:
            assert cli.main(["lane", "send", lane, "--body", body]) == 1
        message = lab.events(lane)[-1]
        assert message["kind"] == "lane.message" and message["data"]["text"] == body
        recorded = (
            f"message {message['id']} is recorded, and its agent reads it once the lane runs again: do not "
            "send it again"
        )
        if failure == "bug":  # its own type, raised where it was, the words a note on it
            assert raised.traceback[-1].name == "failing" and raised.value.__notes__ == [recorded]
        else:
            assert capsys.readouterr().err == f"steward lane send: {said}; {recorded}{after}\n"
    sent = [event["id"] for event in lab.events(lane) if event["kind"] == "lane.message"]
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    monkeypatch.setattr(plainspawn, "end_supervisor", end_supervisor)
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    lab.wait_kind(lane, "lane.resumed")
    # The first relaunch's: this agent reads nothing, so its supervisor delivers them again (MAX_DELIVERIES)
    resumed = next(event for event in lab.events(lane) if event["kind"] == "lane.resumed")
    assert resumed["data"]["delivered"] == sent


def test_a_supervisor_no_tmux_server_can_name_retires_once_the_owner_stopped_its_agent(
    lab, monkeypatch, capsys
):
    # A supervisor whose new-session timed out may run while no tmux server answers: `lane retire` refuses and
    # records the lane stopped, and the way out it names, `--agent-stopped` once the owner stopped the agent,
    # retires it (#231).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    lanerecord.update_record(
        lab.root, lane, supervisor={"via": "tmux", "tmux": f"steward-{lane}"}, exited=False
    )
    # What tmux says, here shaped as a step, only after steward's cause and step, behind its marker (#322)
    tmux = write_script(lab.bin / "tmux-fails", f"printf '%s\\n' '{STEP}' >&2; exit 1")
    monkeypatch.setenv("STEWARD_TMUX", tmux.name)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "retire", lane]) == 1 and lab.status(lane) == "stopped"
    held = f"not retired, its worktree kept ({filesystem.disk_use(worktree_of(lab, lane))})"
    assert capsys.readouterr().err == (
        f"steward lane retire: stopped {lane}, {held}: its tmux session steward-{lane} may still run: "
        f"no tmux server of steward's answered for lane {lane}'s session steward-{lane}, which a new-session "
        "that gave no answer may have started; if steward's tmux server for this project still runs, its "
        "socket was deleted: send that server SIGUSR1, which makes the socket anew; once none runs, stop the "
        f"lane's agent and whatever it left yourself, then retire or resume {lane} with `--agent-stopped`. "
        f"Tmux said: {STEP}\n"
    )
    assert cli.main(["lane", "retire", lane, "--agent-stopped"]) == 0 and lab.status(lane) == "retired"


def test_a_checkout_cut_off_by_its_bound_leaves_no_registration_holding_its_branch(lab, monkeypatch, capsys):
    # A blob the checkout reads is a FIFO, as a lane may make one in the shared objects: the checkout is cut
    # off once its bound passes, and the refused start deletes the registration git left locked, so the
    # branch serves the next start (#141).
    (lab.seed / "data.txt").write_text("data\n")
    git("add", "data.txt", cwd=lab.seed)
    git("commit", "--quiet", "-m", "data", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    git("fetch", "--quiet", "origin", cwd=lab.source)  # so few objects that git keeps them loose
    blob = git("rev-parse", "origin/main:data.txt", cwd=lab.source)
    loose = lab.source / ".git" / "objects" / blob[:2] / blob[2:]
    content = loose.read_bytes()
    loose.unlink()
    os.mkfifo(loose)
    monkeypatch.setattr(gitrun, "CHECKOUT_WAIT", 1)
    monkeypatch.chdir(lab.root)
    spec = lab.tmp / "spec.md"
    spec.write_text("Do the thing.")
    with fed_after(loose, 10):
        code = cli.main(["lane", "start", "--kind", "author", "--branch", "steward/cut", "--spec", str(spec)])
    assert code == 1 and "gave no answer in 1 s" in capsys.readouterr().err
    loose.unlink()
    loose.write_bytes(content)
    lane = lab.started("--kind", "author", "--branch", "steward/cut")
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == "steward/cut"


def test_an_author_branches_from_the_remote_default_branch_not_the_stale_checkout(lab):
    stale = git("rev-parse", "HEAD", cwd=lab.source)
    git("checkout", "--quiet", "-b", "elsewhere", cwd=lab.source)
    git("commit", "--quiet", "--allow-empty", "-m", "local only", cwd=lab.source)
    git("checkout", "--quiet", "main", cwd=lab.seed)
    git("commit", "--quiet", "--allow-empty", "-m", "newer main", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    fresh = git("rev-parse", "main", cwd=lab.seed)
    assert fresh != stale

    lane = lab.started("--kind", "author", "--branch", "steward/new-work")
    worktree = worktree_of(lab, lane)
    assert git("rev-parse", "HEAD", cwd=worktree) == fresh
    assert git("branch", "--show-current", cwd=worktree) == "steward/new-work"


def test_an_author_never_resets_an_existing_branch(lab):
    git("checkout", "--quiet", "-b", "steward/taken", cwd=lab.source)
    git("commit", "--quiet", "--allow-empty", "-m", "local only", cwd=lab.source)
    local = git("rev-parse", "HEAD", cwd=lab.source)
    git("checkout", "--quiet", "main", cwd=lab.source)
    result = lab.start("--kind", "author", "--branch", "steward/taken")
    assert result.returncode == 1 and "steward/taken" in result.stderr
    assert git("rev-parse", "steward/taken", cwd=lab.source) == local


NOT_A_LANE_BRANCH = "is not a new lane branch: steward/ and lowercase letters and digits joined by -, _ or /"
IS_A_BASE = "is a base branch; a lane never works on one"


def names_lab(lab):
    """The names table's lab: on origin, trunk (the default_branch), TRUNK, HOTFIX, -x, stash, HEAD and a
    token, each a commit of its own and the head of PR #8, #10, #9, #12, #13, #14 and #15, and main's tip PR
    #11's head. The source clone fetches only trunk, so a ref a start writes or moves shows. In the source
    clone the ref refs/stash and the tag origin/stash at trunk's tip, and the branches stash, steward/kept
    and the token in upper case at main, behind origin's stash and trunk. Returns the source's refs and
    worktrees."""
    named = ((8, "trunk"), (10, "TRUNK"), (9, "HOTFIX"), (12, "-x"), (13, "stash"), (14, "HEAD"))
    needs("names apart by case", lab.tmp)
    for pr, name in (*named, (15, GITHUB_TOKEN)):
        tip = git("commit-tree", "main^{tree}", "-p", "main", "-m", name, cwd=lab.seed)
        git("push", "--quiet", "origin", f"{tip}:refs/heads/{name}", cwd=lab.seed)
        git("update-ref", f"refs/pull/{pr}/head", tip, cwd=lab.origin)
    git("update-ref", "refs/pull/11/head", "main", cwd=lab.origin)
    lab.configure()
    toml = lab.root / "project.toml"
    toml.write_text(
        toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\ndefault_branch = "trunk"\n')
    )
    git("checkout", "--quiet", "-b", "elsewhere", cwd=lab.source)  # @{-1} is main
    git("fetch", "--quiet", "origin", "+refs/heads/trunk:refs/remotes/origin/trunk", cwd=lab.source)
    git("update-ref", "refs/stash", "refs/remotes/origin/trunk", cwd=lab.source)
    git("tag", "origin/stash", "refs/remotes/origin/trunk", cwd=lab.source)
    git("branch", "stash", "main", cwd=lab.source)
    git("branch", "steward/kept", "main", cwd=lab.source)
    git("branch", GITHUB_TOKEN.upper(), "main", cwd=lab.source)
    return git("for-each-ref", cwd=lab.source), git("worktree", "list", cwd=lab.source)


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        # A base branch, in any case, whether --branch or a PR names it.
        pytest.param(("--pr", "11"), f"PR #11's branch {IS_A_BASE}. The branch: main", id="base-origin-head"),
        pytest.param(("--pr", "8"), f"PR #8's branch {IS_A_BASE}. The branch: trunk", id="base-default"),
        pytest.param(("--pr", "10"), f"PR #10's branch {IS_A_BASE}. The branch: TRUNK", id="base-any-case"),
        pytest.param(("--base", "steward/b", "--branch", "steward/b"), "is a base branch", id="base-option"),
        # A base or PR branch git rewrites or refuses, or an empty base.
        pytest.param(
            ("--base", "@{-1}"),
            "--base is not taken as given. The branch: @{-1}. Git reads it as: main",
            id="as-given-base",
        ),
        pytest.param(("--base", ""), "'' is not a valid branch name", id="empty-base"),
        # One git takes but the agent's input cannot carry, which the preamble would name (#193).
        pytest.param(
            ("--base", "ma" + chr(0x202E) + "in"), "--base holds U+202E at line 1, column 3", id="bidi-base"
        ),
        # Scrubbed as its bytes, before the escape's last digit could hide the token from its pattern (#110).
        pytest.param(
            ("--base", "\udce9" + GITHUB_TOKEN),
            "--base is not UTF-8. The branch: withheld",
            id="not-utf8-base-beside-a-token",
        ),
        # A withheld name leaves steward's reason, and what a lane branch is, in place.
        pytest.param(
            ("--branch", GITHUB_TOKEN),
            f"--branch {NOT_A_LANE_BRANCH}, at most 100 characters. The branch: withheld",
            id="a-token-branch",
        ),
        # And one that differs only in case from a local branch keeps that reason.
        pytest.param(
            ("--pr", "15"),
            f"steward lane start: {WITHHELD}PR #15's branch differs only in case or normalization from a "
            "local branch. The branch: withheld. The local branch: withheld\n",
            id="a-token-case-twin",
        ),
        pytest.param(("--pr", "12"), "'-x' is not a valid branch name", id="as-given-pr-branch"),
        # origin's branch HEAD: fetched to origin/HEAD, it would move origin/main, the symref's target.
        pytest.param(("--pr", "14"), "'HEAD' is not a valid branch name", id="as-given-pr-branch-head"),
        # A new branch outside the allowlist, matched whole (the pattern's edges: LANE_BRANCH's table below).
        pytest.param(("--branch", "steward/v1.0"), NOT_A_LANE_BRANCH, id="not-a-lane-branch"),
    ],
)
def test_a_lane_branch_outside_the_allowlist_or_a_base_is_refused(lab, args, reason):
    # A new branch (--branch) must be a lane branch, steward/ and lowercase words; a PR's branch is origin's,
    # and only a base or a name git rewrites is refused. A refused start writes nothing and moves no ref, not
    # even the PR branch's origin/<name>, which the lab never fetched.
    refs = names_lab(lab)
    result = lab.start("--kind", "author", *args)
    assert result.returncode == 1 and reason in result.stderr
    assert lab.events() == [] and lanerecord.records(lab.root) == {}
    assert (git("for-each-ref", cwd=lab.source), git("worktree", "list", cwd=lab.source)) == refs


STEP = AS_STEP.replace(" ", chr(0xA0))  # a branch name git takes, which reads as a step (#318)


@pytest.mark.parametrize(
    ("refusal", "told"),
    [
        pytest.param(
            "several-heads",
            "PR #9's head is the tip of several branches on origin, so its branch is unknown. "
            "The head: {pushed}. Its branches: {step}, {step}2",
            id="several-heads",
        ),
        pytest.param(
            "held",
            "the lane's branch is checked out in a worktree. The branch: {step}. The worktree: {tree}",
            id="held",
        ),
        pytest.param(
            "unpushed",
            "the local branch has commits that origin's branch lacks; it is left as is. The branch: {step}. "
            "Origin's branch: {step}",
            id="unpushed",
        ),
        pytest.param(
            "resumed-branch",
            "PR #9's branch is not the branch of the lane it resumes. The PR's branch: {step}. The lane's "
            "branch: feature",
            id="resumed-branch",
        ),
        pytest.param(
            "resumed-tip",
            "origin's branch of PR #9 has commits that the resumed lane's tip lacks. The branch: {step}. "
            "The tip: {main}",
            id="resumed-tip",
        ),
        pytest.param(
            "not-a-lane-branch",
            "--branch is not a new lane branch: {rule}. The branch: steward/{step}",
            id="not-a-lane-branch",
        ),
        pytest.param("not-utf8", "--base is not UTF-8. The branch: {step}\\xff", id="not-utf8"),
        pytest.param(
            "as-given",
            "--base is not taken as given. The branch: @{{-1}}. Git reads it as: {step}",
            id="as-given",
        ),
        pytest.param("base", "PR #9's branch " + IS_A_BASE + ". The branch: {step}", id="base"),
        pytest.param(
            "case-twin",
            "PR #9's branch differs only in case or normalization from a local branch. The branch: {step}. "
            "The local branch: {twin}",
            id="case-twin",
        ),
    ],
)
def test_a_refusal_with_no_step_names_what_a_lane_or_origin_chose_only_after_its_cause(lab, refusal, told):
    # A branch origin or a lane chose, or a worktree path `worktree list` reads from a registration a lane
    # writes, may read as a step: each refusal of the start's checks gives steward's whole cause first, and
    # that text only behind a fixed marker, though no step follows (#326).
    url, main = "https://github.com/kulmin/app.git", git("rev-parse", "main", cwd=lab.source)
    pushed = git("commit-tree", "main^{tree}", "-p", "main", "-m", "pr 9", cwd=lab.seed)
    git("push", "--quiet", "origin", f"{pushed}:refs/heads/{STEP}", cwd=lab.seed)
    git("update-ref", "refs/pull/9/head", pushed, cwd=lab.origin)
    repo = types.SimpleNamespace(default_branch="main")
    resumed = functools.partial(
        gitfetch.resolve_target, lab.source, repo, url, kind="author", pr=9, head=None, base=None, branch=STEP
    )

    def checked(origins=STEP, **args):
        """`startchecks.check_names` of a start with `args`, PR #9's by default, whose branch on origin is
        `origins`."""
        named = argparse.Namespace(**{"kind": "author", "pr": 9, "branch": None, "base": None, **args})
        startchecks.check_names(lab.source, repo, named, origins)

    calls = {
        "several-heads": functools.partial(gitfetch.pr_branch, lab.source, url, 9),
        "held": functools.partial(gitfetch._local, lab.source, STEP, STEP, main),
        "unpushed": functools.partial(gitfetch._local, lab.source, STEP, STEP, main),
        "resumed-branch": functools.partial(resumed, adopt=("feature", main)),
        "resumed-tip": functools.partial(resumed, adopt=(STEP, main)),
        "not-a-lane-branch": functools.partial(checked, None, pr=None, branch=f"steward/{STEP}"),
        "not-utf8": functools.partial(checked, base=f"{STEP}\udcff"),
        "as-given": functools.partial(checked, base="@{-1}"),
        "base": functools.partial(checked, base=STEP),
        "case-twin": checked,
    }
    if refusal == "several-heads":
        git("push", "--quiet", "origin", f"{pushed}:refs/heads/{STEP}2", cwd=lab.seed)
    elif refusal == "held":
        git("worktree", "add", "--quiet", "-b", STEP, str(lab.tmp / AS_STEP), "main", cwd=lab.source)
    elif refusal == "unpushed":
        git(
            "branch",
            STEP,
            git("commit-tree", "main^{tree}", "-p", "main", "-m", "local", cwd=lab.source),
            cwd=lab.source,
        )
    elif refusal == "as-given":
        git("checkout", "--quiet", "-b", STEP, cwd=lab.source)
        git("checkout", "--quiet", "main", cwd=lab.source)
    elif refusal == "case-twin":
        git("branch", STEP.upper(), "main", cwd=lab.source)
    with pytest.raises(refusals.Refused) as refused:
        calls[refusal]()
    shown = told.format(
        step=STEP,
        twin=STEP.upper(),
        tree=lab.tmp / AS_STEP,
        pushed=pushed,
        main=main,
        rule=startchecks.LANE_BRANCH_IS,
    )
    assert lanecmd.recordable(*refusals.parts(refused.value)) == shown


@pytest.mark.parametrize(
    ("args", "branch"),
    [
        pytest.param(("--branch", "steward/kept"), "steward/kept", id="kept-beside-a-tag"),
        pytest.param(("--pr", "9"), "HOTFIX", id="pr-branch-any-name"),
        pytest.param(("--pr", "13"), "stash", id="pr-branch-beside-refs-stash"),
    ],
)
def test_a_lane_starts_on_its_branch_whatever_else_has_that_short_name(lab, args, branch):
    # Steward names the branch fully qualified, or where git reads only a branch name, so a ref or a tag of
    # the same short name never moves the lane: refs/stash beside the kept local branch stash, the tag
    # origin/stash beside origin's, and a tag steward/kept beside the kept branch steward/kept.
    names_lab(lab)
    git("tag", "steward/kept", "refs/remotes/origin/trunk", cwd=lab.source)
    lane = lab.started("--kind", "author", *args)
    worktree = worktree_of(lab, lane)
    tip = git("rev-parse", f"refs/heads/{branch if args[0] == '--pr' else 'trunk'}", cwd=lab.origin)
    assert git("branch", "--show-current", cwd=worktree) == branch
    assert git("rev-parse", "HEAD", cwd=worktree) == tip


@pytest.mark.parametrize(
    ("start", "named"),
    [
        pytest.param(["investigate"], "refs/remotes/origin/main", id="new-branch"),
        pytest.param(["author", "--pr", "7"], "refs/remotes/origin/feature", id="pr-branch"),
        pytest.param(["gate", "--pr", "7", "--head"], "refs/remotes/origin/pr/7", id="gate"),
    ],
)
def test_a_start_fetches_only_the_ref_it_names(lab, monkeypatch, start, named):
    # Never a tag origin has at what it fetches, which a folding filesystem writes through the owner's tag of
    # another case, nor a ref the owner's configured refspecs map it to, nor the owner's FETCH_HEAD, nor a ref
    # in a submodule, which a recursive fetch writes in the submodule's repository.
    for each in ("main", "feature"):
        git("tag", f"at-{each}", each, cwd=lab.origin)
    lib = lab.tmp / "lib.git"
    git("clone", "--quiet", "--bare", str(lab.origin), str(lib), cwd=lab.tmp)
    for name, value in {"COUNT": "1", "KEY_0": "protocol.file.allow", "VALUE_0": "always"}.items():
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    git("submodule", "--quiet", "add", str(lib), "lib", cwd=lab.source)
    git("config", "fetch.recurseSubmodules", "true", cwd=lab.source)
    git("config", "--add", "remote.origin.fetch", "+refs/*:refs/remotes/mirror/*", cwd=lab.source)
    git("fetch", "--quiet", "--refmap=", "origin", "refs/tags/at-main", cwd=lab.source)  # the owner's own
    fetch_head = (lab.source / ".git" / "FETCH_HEAD").read_text()

    def others():
        listed = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=lab.source).splitlines()
        return [line for line in listed if not line.startswith(("refs/heads/", f"{named} "))]

    git("push", "--quiet", str(lib), "feature:main", cwd=lab.seed)  # origin/main moves in lib's origin
    submodule = git("for-each-ref", cwd=lab.source / ".git" / "modules" / "lib")
    before = others()
    head = [git("rev-parse", "feature", cwd=lab.seed)] if start[0] == "gate" else []
    lab.started("--kind", *start, *head)
    assert others() == before
    assert (lab.source / ".git" / "FETCH_HEAD").read_text() == fetch_head
    assert git("for-each-ref", cwd=lab.source / ".git" / "modules" / "lib") == submodule


@pytest.mark.parametrize(
    ("name", "allowed"),
    [
        # Every name an earlier round or gate found shadowing a ref, a file in .git or an object, or in real
        # use, that a pattern without its steward/ prefix would let through.
        *(
            pytest.param(name, False, id=name)
            for name in (
                *["main", "trunk", "feature", "s8-viewer", "fix-inbox-orca-consumer"],
                *["kulmin/steward-26-retire-retained", "fix-origin", "origin/main", "origin/x", "heads/main"],
                *["team/upstream/main", "orig_head", "head", "fetch_head", "origin", "fix-login", "refs"],
                *["patrick/fix-login", "heads", "headsup", "tags", "tagsfix", "v1", "remotes"],
                *["remotes/origin/feature", "heads/feature", "notes", "notes/commits", "team"],
                *["team/upstream", "origin-fix", "x/y", "stash", "bisect/bad", "bisect/good-0123abc"],
                *["rewritten/onto", "prefetch/remotes/origin/main", "original/refs/heads/main"],
                *["replace/0123456789abcdef0123456789abcdef01234567", "worktrees/lane_1/refs/bisect/bad"],
                *["main-worktree/refs/bisect/bad", "fix_head", "detached_head", "update-readme_head"],
                *["deadbeef", "cafe", "0123456789abcdef0123456789abcdef01234567", "shallow", "info/refs"],
                *["logs/refs/heads/x", "worktrees/foo", "main-worktree/foo", "config", "refs/later"],
                *["heads/later", "tags/later", "remotes/later", "team/upstream/later", "feature/x"],
                *["feature-x", "release", "steward", "xsteward/x"],
            )
        ),
        # The pattern's edges.
        pytest.param("steward/Fix", False, id="uppercase"),
        pytest.param("steward/v1.0", False, id="dot"),
        pytest.param("steward/-x", False, id="leading-joiner"),
        pytest.param("steward/x/", False, id="trailing-joiner"),
        pytest.param("steward/" + "a" * 93, False, id="101-characters"),
        pytest.param("steward/" + "a" * 92, True, id="100-characters"),
        pytest.param("steward/fix-53", True, id="dash"),
        pytest.param("steward/lane_01abc", True, id="underscore-as-steward-lane"),
        pytest.param("steward/team/fix", True, id="slash"),
    ],
)
def test_a_new_lane_branch_is_steward_and_lowercase_words_at_most_100_characters(name, allowed):
    assert bool(startchecks.LANE_BRANCH.fullmatch(name)) is allowed


CAFE, CAFE_NFD = "caf\u00e9", "cafe\u0301"  # two names to git, one file where the filesystem folds


@pytest.mark.parametrize(
    ("start", "twin", "setup", "said"),
    [
        pytest.param(["--branch", "steward/fix"], "Steward/Fix", "packed", None, id="packed"),
        # Packed, its file's name the same bytes: another ref, which the loose steward/fix -b writes shadows.
        pytest.param(["--branch", "steward/fix"], "Steward/fix", "packed", None, id="packed-directory"),
        pytest.param(["--branch", "steward/fix"], "Steward/Fix", "loose", None, id="loose"),
        # Loose, its file's name the same bytes: where the filesystem folds, refs/heads/steward/fix opens it.
        pytest.param(["--branch", "steward/fix"], "Steward/fix", "loose", None, id="loose-directory"),
        pytest.param(["--branch", "steward/fix"], "Steward/Fix", "held", None, id="held-packed"),
        pytest.param(["--pr", "7"], "Feature", "packed", None, id="pr-branch"),
        pytest.param(["--pr", "8"], CAFE_NFD, "packed", None, id="pr-branch-nfd"),
        # Held on an unborn branch, which no ref lists: the holder scan, after the lane id, finds it.
        pytest.param(
            ["--pr", "8"],
            CAFE_NFD,
            "unborn",
            f"is checked out in a worktree. The branch: {CAFE}.",
            id="unborn-nfd",
        ),
        pytest.param(["--pr", "8", "--base", CAFE_NFD], None, "base", "is a base branch", id="base-nfd"),
    ],
)
def test_a_lane_branch_never_takes_a_local_branch_that_differs_only_in_case(lab, start, twin, setup, said):
    # Where the filesystem folds case and normalization, refs/heads/steward/fix is the file of a kept
    # Steward/Fix: -b would replace its tip. Packed, Steward/Fix is not found by a lookup of steward/fix there
    # either. PR #8's branch is café, NFC.
    if twin == CAFE_NFD and setup == "packed":
        needs("names apart by normal form")
    if "8" in start:
        tip = git("commit-tree", "main^{tree}", "-p", "main", "-m", CAFE, cwd=lab.seed)
        git("push", "--quiet", "origin", f"{tip}:refs/heads/{CAFE}", cwd=lab.seed)
        git("update-ref", "refs/pull/8/head", tip, cwd=lab.origin)
    git("commit", "--quiet", "--allow-empty", "-m", "unpushed", cwd=lab.source)
    kept = str(lab.tmp / "kept")
    if setup == "held":
        git("worktree", "add", "--quiet", "-b", twin, kept, "main", cwd=lab.source)
    elif setup == "unborn":
        git("worktree", "add", "--quiet", "--orphan", "-b", twin, kept, cwd=lab.source)
    elif twin:
        git("branch", twin, "main", cwd=lab.source)
    if setup in ("packed", "held"):
        git("pack-refs", "--all", cwd=lab.source)
    heads, worktrees = (
        git("for-each-ref", "refs/heads/", cwd=lab.source),
        git("worktree", "list", cwd=lab.source),
    )
    result = lab.start("--kind", "author", *start)
    (line,) = result.stderr.splitlines()
    assert (
        result.returncode == 1
        and (said or "differs only in case or normalization from a local branch. The branch: ") in line
        and (said or f". The local branch: {twin}") in line
    )
    if setup != "unborn":  # refused by the name check, before the lane id
        assert lab.events() == [] and lanerecord.records(lab.root) == {}
    assert git("for-each-ref", "refs/heads/", cwd=lab.source) == heads
    assert git("worktree", "list", cwd=lab.source) == worktrees


@pytest.mark.parametrize(
    ("start", "branch", "name", "where"),
    [
        # Names a lane branch's twin only when split on whitespace other than NUL or \n.
        pytest.param(["--branch", "steward/fix"], "steward/fix", "Steward/Fix\u00a0old", "source", id="nbsp"),
        pytest.param(
            ["--branch", "steward/fix"], "steward/fix", "steward/fix\u2028old", "held", id="held-ls"
        ),
        pytest.param(["--pr", "7"], "feature", "feature\u2028old", "origin", id="origin-ls"),
    ],
)
def test_a_lane_starts_beside_a_branch_that_only_looks_like_its_twin(
    lab, fake_bin, start, branch, name, where
):
    # On a git as old as MIN_GIT, whose `worktree list` has no -z (2.36).
    real = shutil.which("git")
    write_script(
        fake_bin / "git",
        f'case " $* " in *" worktree list "*" -z "*) echo "error: unknown switch" >&2; exit 129;; esac\n'
        f'exec "{real}" "$@"',
    )
    # Packed and with no reflog, so no loose Steward/ is there, which a folding filesystem opens for steward/.
    unlogged = ["-c", "core.logAllRefUpdates=false"]
    if where == "held":
        git(
            *unlogged, "worktree", "add", "--quiet", "-b", name, str(lab.tmp / "kept"), "main", cwd=lab.source
        )
    else:
        git(*unlogged, "branch", name, "main", cwd=lab.origin if where == "origin" else lab.source)
    git("pack-refs", "--all", cwd=lab.source)
    lane = lab.started("--kind", "author", *start)
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == branch


def left_to_a_person(refusal, read):
    """Asserts that a case twin's `refusal`, after what it found, names only `read`, the paths the start reads
    that open a twin, and leaves the twin to a person, with no remedy."""
    where = f", read at {', '.join(map(str, read))}" if read else ""
    unresolved = (
        "; steward starts no lane that needs such a ref until a person resolves the twin (DESIGN §2, known "
        "limits: case twins)"
    )
    assert refusal.rstrip("\n").partition("which folds case")[2].partition(". Steward needs: ")[0] == (
        where + unresolved
    )


@pytest.mark.folding
@pytest.mark.parametrize(
    ("start", "twin", "meant", "opened"),
    [
        # The default steward/<lane> beside a kept, loose branch in Steward/: written into Steward/, it is
        # unborn once the refs are packed, as a packed ref keeps the name it was listed by. Its reflog stays
        # where it is, so the lane's would be written into Steward/'s too.
        pytest.param(
            ["investigate"],
            "Steward/kept",
            "refs/heads/steward",
            "refs/heads/Steward",
            id="lane-branch-directory",
        ),
        pytest.param(
            ["author", "--branch", "steward/fix"],
            "Steward/fix(1)",
            "refs/heads/steward/fix",
            "refs/heads/Steward",
            id="branch",
        ),
        # Packed, a branch Steward keeps its reflog file, which no lane's reflog directory can be made beside.
        pytest.param(
            ["investigate"], "packed", "logs/refs/heads/steward", "logs/refs/heads/Steward", id="reflog"
        ),
        # A symbolic ref, as a file and as the symlink core.preferSymlinkRefs makes.
        pytest.param(["investigate"], "symbolic", "refs/heads/steward", "refs/heads/Steward", id="symbolic"),
        pytest.param(["investigate"], "symlink", "refs/heads/steward", "refs/heads/Steward", id="symlink"),
        # An empty directory, which a crash leaves.
        pytest.param(["investigate"], "empty", "refs/heads/steward", "refs/heads/Steward", id="empty"),
        # origin/steward/<lane>, which the lane's push writes under the upstream the start sets, beside an
        # owner's fetched, loose origin/Steward/wip.
        pytest.param(
            ["investigate"],
            "upstream",
            "refs/remotes/origin/steward",
            "refs/remotes/origin/Steward",
            id="upstream",
        ),
        pytest.param(
            ["author", "--branch", "steward/fix"],
            "upstream",
            "refs/remotes/origin/steward/fix",
            "refs/remotes/origin/Steward",
            id="upstream-branch",
        ),
        # origin, case-sensitive as GitHub is, holds feature (PR #7's head) and Feature, which an owner's
        # fetch wrote loose beside the packed origin/feature: read through Feature's file, the fix round would
        # check out Feature's commit. The path the start reads holds origin's name, so the refusal names none.
        pytest.param(
            ["author", "--pr", "7"],
            "remote",
            "refs/remotes/origin/feature",
            "refs/remotes/origin/Feature",
            id="remote-twin",
        ),
    ],
)
def test_a_start_never_opens_another_refs_file_where_the_filesystem_folds_case(
    lab, folding, start, twin, meant, opened
):
    # Refused before it makes anything, naming the files, and the path the start reads where it is steward's
    # own text, and leaving the twin to a person.
    common = lab.source / ".git"
    if twin == "remote":
        needs("a folder that keeps case apart")
        sensitive = lab.tmp / "sensitive"
        sensitive.mkdir()
        subprocess.run(["chattr", "-F", str(sensitive)], check=True)
        origin = sensitive / "origin.git"
        git("clone", "--quiet", "--bare", str(lab.origin), str(origin), cwd=lab.tmp)
        git("update-ref", "refs/pull/7/head", "feature", cwd=origin)
        commit = git("commit-tree", "main^{tree}", "-p", "main", "-m", "the twin's own", cwd=origin)
        git("update-ref", "refs/heads/Feature", commit, cwd=origin)
        # The whole URL, which outranks the lab's shorter rewrite: the owner's config, as a start reads it.
        rewrite = f"url.{origin.with_suffix('')}.insteadOf"
        git("config", "--global", rewrite, "https://github.com/kulmin/app.git", cwd=lab.tmp)
        git("fetch", "--quiet", "origin", cwd=lab.source)
    elif twin == "upstream":
        git("branch", "Steward/wip", "main", cwd=lab.origin)
        git("fetch", "--quiet", "origin", cwd=lab.source)
    elif twin in ("symbolic", "symlink"):
        symlink = f"core.preferSymlinkRefs={twin == 'symlink'}"
        git("-c", symlink, "symbolic-ref", "refs/heads/Steward", "refs/heads/main", cwd=lab.source)
        assert (common / "refs/heads/Steward").is_symlink() == (twin == "symlink")
    elif twin == "empty":
        (common / "refs/heads/Steward").mkdir()
    else:  # a loose branch of that name, or Steward packed
        git("branch", "Steward" if twin == "packed" else twin, "main", cwd=lab.source)
        if twin == "packed":
            git("pack-refs", "--all", cwd=lab.source)
    refs = git("for-each-ref", cwd=lab.source), git("worktree", "list", cwd=lab.source)
    result = lab.start("--kind", *start)
    left = [opened] if twin in ("packed", "empty") else [f"logs/{opened}", opened]  # and its reflog's twin
    # A symlink ref, which a lane may plant, as every link where every git of steward's reads (#216)
    told = f". Steward needs: {meant}. It opens: {opened}"
    if twin == "symlink":  # its path behind the marker (#318)
        told = f"{common / 'refs'} holds a link{FOUND}. The link: {common / opened}"
    assert result.returncode == 1 and told in result.stderr and result.stderr.count("\n") == 1, result.stderr
    assert lab.events() == [] and lanerecord.records(lab.root) == {}
    assert (git("for-each-ref", cwd=lab.source), git("worktree", "list", cwd=lab.source)) == refs
    if twin != "symlink":
        read = (
            [] if twin == "remote" else [common / each.replace(opened, meant[: len(opened)]) for each in left]
        )
        left_to_a_person(result.stderr, read)


@pytest.mark.folding
def test_a_withheld_twin_is_refused_without_its_name(lab, folding):
    # steward/<akia…> beside a kept Steward/, which steward's own steward/ opens, and origin's fetched
    # steward/<AKIA…>/x, a secret-shaped twin only the branch's own name opens. The twins are withheld, and
    # the refusal holds none of their names, in any case: it names Steward/'s by steward/, not the other.
    git("branch", "Steward/kept", "main", cwd=lab.source)
    git("branch", f"steward/{AWS}/x", "main", cwd=lab.origin)
    git("pack-refs", "--all", cwd=lab.origin)
    git("fetch", "--quiet", "origin", cwd=lab.source)
    result = lab.start("--kind", "author", "--branch", f"steward/{AWS.lower()}")
    withheld = WITHHELD.replace("GitHub token", "AWS access key id")
    assert result.returncode == 1 and result.stderr.startswith(f"steward lane start: {withheld}")
    assert filesystem.folded(AWS) not in filesystem.folded(result.stderr)
    common = lab.source / ".git"
    left_to_a_person(result.stderr, [common / "logs/refs/heads/steward", common / "refs/heads/steward"])


@pytest.mark.folding
def test_a_repository_path_of_any_bytes_is_walked_by_them(tmp_path, folding, monkeypatch):
    # Under a path with bytes that are not UTF-8, the walk finds the twin, and the refusal names that path as
    # its bytes, once for the two refs it opens. A start that needs no such ref goes ahead.
    needs("names of any bytes", tmp_path)
    for each, value in GIT_ENV.items():
        monkeypatch.setenv(each, value)
    source = tmp_path / os.fsdecode(b"\xff") / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "first", cwd=source)
    git("branch", "Steward/wip", cwd=source)
    gitfetch.unfolded(source, [("refs/heads/fix",)])
    told = ". Steward needs: refs/heads/steward. It opens: refs/heads/Steward"
    with pytest.raises(refusals.Refused, match=re.escape(told)) as refused:
        gitfetch.unfolded(source, [("refs/heads/steward",), ("refs/heads/steward/wip",)])
    read = [source / ".git/logs/refs/heads/steward", source / ".git/refs/heads/steward"]
    left_to_a_person(str(refused.value), read)


@pytest.mark.folding
def test_a_case_twin_of_a_name_steward_did_not_write_is_named_only_after_the_cause(
    tmp_path, folding, monkeypatch
):
    # The ref steward needs and its twin, which a lane or origin may name as a step, come only behind their
    # markers, after the cause and the word that leaves the twin to a person (#326).
    for each, value in GIT_ENV.items():
        monkeypatch.setenv(each, value)
    source = tmp_path / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "first", cwd=source)
    git("branch", STEP.upper(), cwd=source)
    with pytest.raises(refusals.Refused) as refused:
        gitfetch.unfolded(source, [("refs/heads/", refusals.Written(STEP))])
    found = "".join(
        f". Steward needs: {path}{STEP}. It opens: {path}{STEP.upper()}"
        for path in ("refs/heads/", "logs/refs/heads/")
    )
    assert str(refused.value).endswith(f"known limits: case twins){found}"), refused.value
    left_to_a_person(str(refused.value), [])


@pytest.mark.folding
def test_a_root_given_in_another_case_than_the_disks_starts_and_retires_a_lane(lab, folding):
    # Named in a case the disk does not store, the root is still the same directory: steward's links into the
    # common directory git names lead where it expects, so neither the start nor the retire refuses the
    # repository as moved (#228).
    env = {"STEWARD_PROJECT": str(lab.root.with_name(lab.root.name.upper()))}
    lane = lab.started("--kind", "author", env=env)
    lab.wait_unlocked(lane, "lane.exited")
    retired = steward("lane", "retire", lane, cwd=lab.root, env=env)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


@pytest.mark.folding  # no `folding` fixture: it holds on any filesystem, and CI's casefold step runs it too
def test_a_lane_id_in_another_case_retires_the_lane_under_its_own_id(lab):
    # Copied from the lane's branch name, the id is in lower case. A case-folding filesystem (macOS's APFS)
    # opened its record all the same, and the retire logged under that phantom id: the lane stayed exited and
    # its expectation open, later OVERDUE (#482). On any filesystem the id is the lane's own.
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    retired = steward("lane", "retire", lane.lower(), cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    assert steward("expect", "list", cwd=lab.root).stdout == ""


@pytest.mark.folding  # as the row above, it holds on any filesystem
@pytest.mark.parametrize("by", ["lane supervise", "STEWARD_LANE"])
def test_a_lane_id_in_another_case_acts_under_the_lanes_own_id(lab, by):
    # The coordinator's `lane supervise` and a lane's own command named the lane in lower case. A case-folding
    # filesystem opened its record all the same: the supervisor ran the agent and logged lane.session under
    # that phantom id, then crashed (#482). On any filesystem each acts under the lane's own id.
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    before = {event["id"] for event in lab.events()}
    if by == "lane supervise":
        acted, kind = supervise(lab, lane, lane.lower(), cwd=lab.root), "lane.session"
    else:
        acted, kind = (
            steward("lane", "heartbeat", "--phase", "demo", env=lab.lane_env(lane.lower())),
            "lane.heartbeat",
        )
    assert acted.returncode == 0, acted.stderr
    written = [event for event in lab.events() if event["id"] not in before]
    assert {event["subject"] for event in written} == {lanes.subject(lane)}
    assert kind in [event["kind"] for event in written]


@pytest.mark.folding
def test_a_tmux_lane_an_earlier_steward_started_is_reached_on_its_server_after_the_upgrade(
    lab, folding, monkeypatch
):
    # Before #228 steward named the root as it was given (`samefile.real`), and a lane's tmux server after it:
    # an owner's STEWARD_PROJECT in another case than the disk's started lanes on that text's server. The
    # upgraded steward names the root by the disk's names, and still reaches such a lane on the server it
    # started on, never moving or orphaning it: a new-session cut off before tmux answered (#231) is resolved
    # there, and `steward lane show` names that server from the record, for the owner to attach to.
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    monkeypatch.delenv("STEWARD_TMUX")
    monkeypatch.setenv("STEWARD_PROJECT", str(lab.root.with_name(lab.root.name.upper())))
    monkeypatch.chdir(lab.root)
    lab.set_behaviour("exec sleep 60")
    (lab.tmp / "spec.md").write_text("Do the thing.")
    with monkeypatch.context() as earlier:  # the earlier steward's root, as given, and its events, no server
        earlier.setattr("steward.project.stored", lambda path: Path(os.path.realpath(path)))
        record = lanerecord.update_record  # and named no server on record: its lane's is reached by -L
        earlier.setattr(
            lanerecord, "update_record", lambda *args, server=None, **changes: record(*args, **changes)
        )
        assert cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 0
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    started = lanerecord.owned(lab.root, lane)["supervisor"]
    try:
        cut = {"via": "tmux", "tmux": started["tmux"], "sent": int(time.time())}
        lanerecord.update_record(lab.root, lane, supervisor=cut)
        plainspawn.resolve(lab.root, lane, dict(os.environ))
        assert lanerecord.owned(lab.root, lane)["supervisor"]["pid"] == started["pid"]
        server = json.loads(steward("lane", "show", lane, "--json", cwd=lab.root).stdout)["lane"]["server"]
        given = os.fsencode(os.path.realpath(lab.root.with_name(lab.root.name.upper())))
        sockets = Path(os.path.realpath(os.environ["TMUX_TMPDIR"]), f"tmux-{os.getuid()}")
        assert server == str(sockets / ("steward-" + hashlib.sha256(given).hexdigest()[:16]))  # main's
        attach = ["tmux", "-S", server, "has-session", "-t", f"={started['tmux']}"]
        assert subprocess.run(attach, capture_output=True).returncode == 0
    finally:  # whichever servers the lane's tmux calls made, all in the test's own tmux directory
        for server in Path(os.environ["TMUX_TMPDIR"], f"tmux-{os.getuid()}").iterdir():
            subprocess.run(["tmux", "-S", str(server), "kill-server"], capture_output=True)


@pytest.mark.folding
def test_links_and_a_commondir_written_in_another_case_still_lead_into_the_repository(lab, folding):
    # Steward's links into the common directory and a registration's commondir, written under another name of
    # the root than git gives now (a casefold ext4's getcwd follows its first lookup, an owner's libgit2 tool
    # writes an absolute commondir), lead into the same repository: the retire, which reads every
    # registration, refuses neither as moved (#228).
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    common = lab.root.with_name(lab.root.name.upper()) / "src" / "app" / ".git"
    own = lab.root / "local" / "git" / "app"
    for name in linkcheck.LINKED.split():
        (own / name).unlink()
        (own / name).symlink_to(common / name)
    (lab.source / ".git" / "worktrees" / lane / "commondir").write_text(f"{common}\n")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


FIX = "fix\ufffd"  # valid UTF-8: U+FFFD itself, which a name that is not UTF-8 read with replacement shows


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param(["branch", b"Fix\xff", "main"], id="local"),
        pytest.param(
            ["worktree", "add", "--quiet", "--orphan", "-b", b"Fix\xff", "{kept}"], id="held-unborn"
        ),
        pytest.param(
            ["symbolic-ref", "refs/remotes/origin/HEAD", b"refs/remotes/origin/Fix\xff"], id="origin-head"
        ),
    ],
)
def test_a_name_that_is_not_utf8_is_never_taken_for_another(lab, setup):
    # Linux casefold compares a name that is not UTF-8 byte for byte, so the source's Fix\xff is never PR #8's
    # fix\ufffd, where the filesystem folds or not: neither its twin, nor held, nor the base.
    needs("names of any bytes", lab.tmp)
    work = git("commit-tree", "main^{tree}", "-p", "main", "-m", "pr 8", cwd=lab.origin)
    git("update-ref", f"refs/heads/{FIX}", work, cwd=lab.origin)
    git("update-ref", "refs/pull/8/head", work, cwd=lab.origin)
    setup = [str(lab.tmp / "kept") if each == "{kept}" else each for each in setup]
    subprocess.run(["git", *setup], cwd=lab.source, check=True, capture_output=True)
    worktree = worktree_of(lab, lab.started("--kind", "author", "--pr", "8"))
    assert git("rev-parse", "HEAD", cwd=worktree) == work


def test_a_pr_branch_that_is_not_utf8_is_refused_by_its_own_bytes(lab):
    needs("names of any bytes", lab.tmp)
    work = git("commit-tree", "main^{tree}", "-p", "main", "-m", "pr 8", cwd=lab.origin)
    subprocess.run(["git", "update-ref", b"refs/heads/fix\xff", work], cwd=lab.origin, check=True)
    git("update-ref", "refs/pull/8/head", work, cwd=lab.origin)
    result = lab.start("--kind", "author", "--pr", "8")
    assert result.returncode == 1 and "PR #8's branch is not UTF-8. The branch: fix\\xff" in result.stderr
    assert lab.events() == [] and lanerecord.records(lab.root) == {}


def test_a_fix_round_works_on_the_pr_branch_and_pushes_a_fast_forward(lab):
    before = git("rev-parse", "feature", cwd=lab.seed)
    git("config", "remote.pushDefault", "elsewhere", cwd=lab.source)  # a bare `git push` still goes to origin
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m "fix round" && git push --quiet
        steward lane done --outcome succeeded --body pushed
        """
    )
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.done")
    worktree = worktree_of(lab, lane)
    assert git("branch", "--show-current", cwd=worktree) == "feature"
    after = git("rev-parse", "refs/heads/feature", cwd=lab.origin)
    assert git("rev-parse", f"{after}^", cwd=lab.origin) == before

    # GitHub moves the PR's ref to the pushed head. The branch is still checked out in that kept worktree, so
    # a second fix round refuses and names it.
    git("update-ref", "refs/pull/7/head", after, cwd=lab.origin)
    again = lab.start("--kind", "author", "--pr", "7")
    assert again.returncode == 1 and worktree in again.stderr


@pytest.mark.parametrize("kind", ["accept", "investigate"])
def test_every_lane_but_a_gate_works_on_the_pr_branch(lab, kind):
    lane = lab.started("--kind", kind, "--pr", "7")
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == "feature"


@pytest.mark.parametrize("local", ["behind", "ahead"])
def test_a_fix_round_fast_forwards_a_stale_local_pr_branch_and_never_resets_one_ahead(lab, local):
    tip = git("rev-parse", "feature", cwd=lab.seed)
    git("branch", "feature", "main", cwd=lab.source)  # an older local copy of the PR branch
    if local == "ahead":
        git("checkout", "--quiet", "feature", cwd=lab.source)
        git("commit", "--quiet", "--allow-empty", "-m", "local only", cwd=lab.source)
        git("checkout", "--quiet", "main", cwd=lab.source)
    git("pack-refs", "--all", cwd=lab.source)  # packed, the branch is the lane's own by its bytes alone
    before = git("rev-parse", "feature", cwd=lab.source)
    result = lab.start("--kind", "author", "--pr", "7")
    if local == "behind":
        assert result.returncode == 0, result.stderr
        assert git("rev-parse", "HEAD", cwd=worktree_of(lab, result.stdout.strip())) == tip
    else:
        assert result.returncode == 1 and "feature" in result.stderr
        assert git("rev-parse", "feature", cwd=lab.source) == before


def test_without_agent_the_lane_uses_dispatch_agent_not_the_coordinators(lab):
    lab.configure(agent="codex")
    lane = lab.started("--kind", "investigate", env={"CLAUDECODE": "1"})
    lab.wait_kind(lane, "lane.exited")
    argv = lab.call(1)["argv"]
    assert argv[:3] == ["exec", "--json", "--ignore-user-config"]
    # No interactive question to the owner: Codex's question tools are off (#448)
    assert argv[argv.index("tools.experimental_request_user_input={enabled=false}") - 1] == "-c"


def test_the_expectation_is_due_after_due_or_the_kinds_default(lab):
    clock = {"STEWARD_CLOCK": "2026-10-16T10:00:00Z"}
    given = lab.started("--kind", "author", "--due", "30m", env=clock)
    default = lab.started(
        "--kind", "gate", "--pr", "7", "--head", git("rev-parse", "feature", cwd=lab.seed), env=clock
    )
    due = {
        event["data"]["lane"]: event["data"]["due_at"]
        for event in lab.events()
        if event["kind"] == "expect.added"
    }
    assert due == {given: "2026-10-16T10:30:00.000Z", default: "2026-10-16T11:00:00.000Z"}


def test_retire_stops_the_agent_first_then_keeps_a_dirty_worktree(lab):
    lab.set_behaviour("echo draft > notes.txt; exec sleep 60")
    lane = lab.started("--kind", "author")
    lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    (supervisor,) = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor"]
    assert os.getpgid(supervisor["pid"]) != os.getpgrp()  # its own group: stopping it never hits ours
    worktree = worktree_of(lab, lane)
    lab.wait(lambda: os.path.exists(f"{worktree}/notes.txt"), what="the draft", lane=lane)

    assert lane in steward("expect", "list", cwd=lab.root).stdout  # it never reported done
    git(
        "config", "--global", "status.showUntrackedFiles", "no", cwd=lab.tmp
    )  # a new file counts all the same
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and "uncommitted" in kept.stderr
    assert steward("expect", "list", cwd=lab.root).stdout == ""  # so `watch expectations` never says OVERDUE
    assert not process.alive(supervisor["pid"], supervisor["pid_start"])
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree)

    os.remove(f"{worktree}/notes.txt")
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and not os.path.exists(worktree)


@pytest.mark.parametrize("lab", ["owner"], indirect=True)
def test_a_plain_lanes_agent_gets_its_temporary_directory_inside_the_root_and_its_retire_deletes_it_all(
    lab,
):
    # Nothing of steward's lives outside the root (#427): a plain lane's agent is given a temporary directory
    # in the root, which its retire deletes, a subtree a test left at mode 000 or 500 too, and never a live
    # lane's, and `doctor` names neither. At a root as deep as the owner's, the longest socket path found
    # under one, Claude Code's sandbox's, binds there, and fits macOS's 104 bytes too.
    lab.set_behaviour(
        'mkdir -p "$TMPDIR/sealed/deeper" "$TMPDIR/read-only" && echo x > "$TMPDIR/sealed/deeper/file" && '
        'echo x > "$TMPDIR/read-only/file" && chmod 500 "$TMPDIR/read-only" && '
        'chmod 0 "$TMPDIR/sealed/deeper" "$TMPDIR/sealed" && touch "$TMPDIR/made"; exec sleep 60'
    )
    live, retiring = lab.started("--kind", "author"), lab.started("--kind", "author")
    try:
        tmp = {lane: Path(*lanerecord.owned(lab.root, lane)["tmp"]) for lane in (live, retiring)}
        lab.wait(lambda: all((each / "made").exists() for each in tmp.values()), what="the agents' files")
        assert len(set(tmp.values())) == 2 and all(each.is_relative_to(lab.root) for each in tmp.values())
        given = {(call["env"]["CLAUDE_CODE_TMPDIR"], call["env"]["TMPDIR"]) for call in map(lab.call, (1, 2))}
        assert given == {(str(each), str(each)) for each in tmp.values()}
        sandbox = tmp[live] / f"claude-socks-{'f' * 16}.sock"  # the one Claude Code 2.1.316's sandbox binds
        with socket.socket(socket.AF_UNIX) as bound:
            bound.bind(str(sandbox))
        assert len(os.fsencode(sandbox)) < 104 and len(os.fsencode(lab.root)) == 30
        sandbox.unlink()
        retired = steward("lane", "retire", retiring, cwd=lab.root)
        assert retired.returncode == 0, retired.stderr
        assert not os.path.lexists(tmp[retiring]) and lab.status(retiring) == "retired"
        assert lab.status(live) not in lanes.TERMINAL and (tmp[live] / "made").exists()
        report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
        assert [check["detail"] for check in report["checks"] if check["name"] == "lane.tmp"] == []
    finally:  # what the agents made and a failed retire left, deletable again, wherever it is in the root
        for top in (*lab.root.rglob("sealed"), *lab.root.rglob("read-only")):
            for path in (top, top / "deeper"):
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o700)
    assert steward("lane", "retire", live, cwd=lab.root).returncode == 0
    assert not os.path.lexists(tmp[live])


@pytest.mark.parametrize("lab", ["past the bound"], indirect=True)
def test_at_a_root_too_deep_for_its_own_a_plain_lanes_agent_keeps_its_default_which_doctor_names(lab):
    # Never a refused start: where the root is too deep for a temporary directory a socket's path under it
    # fits (`agenttmp.TMP_MOST`), the agent keeps the one it takes from the environment it gets, Claude Code's
    # own for its tree, which the record names, `doctor` says so, and the retire deletes it (#427).
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    tree = os.path.realpath(lanerecord.owned(lab.root, lane)["worktree"])
    top = Path(os.path.realpath(os.environ["CLAUDE_CODE_TMPDIR"]), f"claude-{os.getuid()}")
    tmp = top / re.sub("[^a-zA-Z0-9]", "-", tree)
    assert lanerecord.owned(lab.root, lane)["tmp"] == [str(tmp)]
    assert lab.call(1)["env"]["CLAUDE_CODE_TMPDIR"] == os.environ["CLAUDE_CODE_TMPDIR"]
    own = os.path.realpath(agenttmp.own_tmp(lab.root, lane))
    assert not os.path.lexists(own) and len(os.fsencode(own)) > agenttmp.TMP_MOST
    report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
    assert [check["detail"] for check in report["checks"] if check["name"] == "lane.tmp"] == [
        f"{lane}'s agent has no temporary directory inside the root, as {own} would be "
        f"{len(os.fsencode(own))} bytes, past the 58 that leave a socket's path under it room: it uses its "
        f"default, {tmp}, which its retire deletes"
    ]
    (tmp / "session").mkdir(parents=True)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and not os.path.lexists(tmp)


@pytest.mark.parametrize("path", ["lane send", "watch lanes", "its supervisor"])
@pytest.mark.parametrize("lab", ["at the bound", "past the bound"], indirect=True)
def test_every_run_of_a_plain_lanes_agent_gets_the_temporary_roots_its_record_names(lab, monkeypatch, path):
    # The record says what the agent got (#427): its start and each relaunch, by `lane send`, `watch lanes` or
    # its supervisor's own, give the agent exactly the temporary roots its first spawn recorded, each set or
    # unset, whatever the relauncher's environment, so its retire deletes what the agent used. At the bound
    # (`agenttmp.TMP_MOST`) the agent's own directory leaves the longest socket found under one, Chromium's
    # ProcessSingleton's, room in macOS's 104 bytes; a byte past it, the agent keeps its default.
    for name in ("start", "start-tmp", "elsewhere"):
        (lab.tmp / name).mkdir()
    monkeypatch.setenv("TMPDIR", str(lab.tmp / "start"))
    monkeypatch.setenv("TMP", str(lab.tmp / "start-tmp"))
    monkeypatch.delenv("TEMP", raising=False)
    started = {name: os.environ.get(name) for name in TMP_NAMES}
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    record, own = lanerecord.owned(lab.root, lane), os.path.realpath(agenttmp.own_tmp(lab.root, lane))
    if len(os.fsencode(own)) == 58:
        given, tmp = {**started, "CLAUDE_CODE_TMPDIR": own, "TMPDIR": own}, [own]
        chromium = Path(own, "org.chromium.Chromium.XXXXXX", "SingletonSocket")
        chromium.parent.mkdir()
        with socket.socket(socket.AF_UNIX) as bound:
            bound.bind(str(chromium))
        assert len(os.fsencode(chromium)) == 103
    else:
        assert len(os.fsencode(own)) == 59 and not os.path.lexists(own)
        slug = re.sub("[^a-zA-Z0-9]", "-", os.path.realpath(record["worktree"]))
        given = started
        tmp = [os.path.join(os.path.realpath(started["CLAUDE_CODE_TMPDIR"]), f"claude-{os.getuid()}", slug)]
    assert record["tmp"] == tmp
    monkeypatch.delenv("CLAUDE_CODE_TMPDIR")
    monkeypatch.delenv("TMP")
    monkeypatch.setenv("TMPDIR", str(lab.tmp / "elsewhere"))
    monkeypatch.setenv("TEMP", str(lab.tmp / "elsewhere"))
    if path == "lane send":
        sent = steward("lane", "send", lane, "--body", "go on", cwd=lab.root)
        assert sent.returncode == 0, sent.stderr
    else:
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    if path == "watch lanes":
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    elif path == "its supervisor":
        supervised = supervise(lab, lane, lane, "--relaunch", env=lab.lane_env(lane))
        assert supervised.returncode == 0, supervised.stderr
    lab.wait_unlocked(lane, "lane.exited", 2)
    agents = [{name: lab.call(number)["env"].get(name) for name in TMP_NAMES} for number in (1, 2)]
    assert agents == [given, given] and lanerecord.owned(lab.root, lane)["tmp"] == tmp


@pytest.mark.parametrize("lab", ["owner"], indirect=True)
def test_doctor_words_a_lane_started_before_427_as_such_and_its_first_relaunch_records_its_default(
    lab,
):
    # A plain lane a steward before #427 started has no own temporary directory, as no start tried to make
    # one: its first relaunch since records what its agent uses, which `doctor` names with that cause, never
    # as one that could not be made (#427).
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    os.rmdir(agenttmp.own_tmp(lab.root, lane))  # as a start before #427 wrote, at the owner's root
    lanerecord.update_record(lab.root, lane, tmp=None, tmp_env=None, tmp_own=None)
    tree = os.path.realpath(lanerecord.owned(lab.root, lane)["worktree"])
    top = Path(os.path.realpath(os.environ["CLAUDE_CODE_TMPDIR"]), f"claude-{os.getuid()}")
    tmp = top / re.sub("[^a-zA-Z0-9]", "-", tree)
    sent = steward("lane", "send", lane, "--body", "go on", cwd=lab.root)
    assert sent.returncode == 0, sent.stderr
    lab.wait_unlocked(lane, "lane.exited", 2)
    assert lanerecord.owned(lab.root, lane)["tmp"] == [str(tmp)]
    report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
    assert [check["detail"] for check in report["checks"] if check["name"] == "lane.tmp"] == [
        f"{lane}'s agent has no temporary directory inside the root, as a steward before #427 started it: it "
        f"uses its default, {tmp}, which its retire deletes"
    ]


@pytest.mark.parametrize("lab", ["owner"], indirect=True)
def test_a_link_at_a_lanes_temporary_directory_is_refused_as_a_link_and_keeps_the_lane_stopped(lab):
    # As for a dirty worktree, the lane stays stopped, its refusal naming the link, through which nothing is
    # deleted, and the next retire, once that is cleared, retires it (#427). What is there after, as a retire
    # before #427 left Claude Code's, the lane's retire again deletes, as `doctor` says (`lane.tmp`).
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    tmp, outside = Path(*lanerecord.owned(lab.root, lane)["tmp"]), lab.tmp / "outside"
    (outside / "kept").mkdir(parents=True)
    tmp.rmdir()
    tmp.symlink_to(outside)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and kept.stderr == (
        f"steward lane retire: stopped {lane}, not retired: could not remove its agent's temporary directory "
        f"{tmp}: {tmp} is a link, and steward deletes nothing through it; clear that, then retire the lane\n"
    )
    assert lab.status(lane) == "stopped" and (outside / "kept").is_dir()
    tmp.unlink()
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and (outside / "kept").is_dir()
    (tmp / "session").mkdir(parents=True)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and not os.path.lexists(tmp)


def test_claude_codes_own_directory_for_a_tree_is_found_under_the_sandbox_and_removed_on_macos_too(
    tmp_path, monkeypatch
):
    # As Claude Code 2.1.316's JS names it (`b0`), for an Orca lane or a record from before #427: an astral
    # character is two UTF-16 units, so two `-`; past 200 units, the first 200, a `-` and the absolute value
    # of the path's signed 32-bit hash in base 36. An Orca lane's agent has the Orca app's environment, never
    # the TMPDIR Claude Code's sandbox gives the coordinator's commands (`SANDBOX_RUNTIME`): on Linux, which
    # cannot say what the app's was, each root it may be, under each of which a retire deletes the tree's
    # directory alone; on macOS, the per-user one launchd gives every app as TMPDIR, by confstr, ending in a
    # `/`, which /var's link leads to under /private/var. Claude Code resolves its root there, and steward,
    # without O_PATH, deletes by that path. A plain lane's agent has the environment its spawn gives it: its
    # record from before #427, which names none, is derived by its own environment's root, on both systems.
    monkeypatch.setattr(sys, "platform", "linux")
    scratch = Path(os.path.realpath(tmp_path))

    def named(tree, environ, **given):
        return agenttmp.agent_tmp({"agent": "claude", "worktree": tree, "resolved": tree, **given}, environ)

    top, long = scratch / f"claude-{os.getuid()}", "/home/a/" + "x" * 250
    assert named("/home/\U0001f600/proj", {"CLAUDE_CODE_TMPDIR": str(scratch)}) == [top / "-home----proj"]
    assert named(long, {"TMPDIR": str(scratch)}) == [
        top / f"{re.sub('[^a-zA-Z0-9]', '-', long)[:200]}-u8w88h"
    ]
    sandboxed = {"SANDBOX_RUNTIME": "1", "TMPDIR": "/tmp/claude"}
    default = Path(os.path.realpath("/tmp"), top.name, "-w")
    assert named("/w", {**sandboxed, "TMP": str(scratch)}) == [top / "-w", default]
    plain_own = [Path(os.path.realpath("/tmp/claude"), top.name, "-w")]
    assert named("/w", sandboxed, backend="plain") == plain_own
    held = [scratch / "a" / top.name / "-w", scratch / "b" / top.name / "-w"]
    for each in (*held, held[0].with_name("-w-2")):
        (each / "session").mkdir(parents=True)
    assert laneremove.agent_tmp({"agent": "claude", "tmp": list(map(str, held))}, {}) == []
    assert not any(map(os.path.lexists, held)) and (held[0].with_name("-w-2") / "session").is_dir()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delattr(os, "O_PATH", raising=False)
    monkeypatch.setattr(os, "O_NOFOLLOW_ANY", 0, raising=False)  # Linux has none; the path is real
    folders = f"{scratch}/var/folders/zz/T/"
    monkeypatch.setattr(os, "confstr", lambda name: folders if name == 65537 else pytest.fail(name))
    (scratch / "private" / "var" / "folders" / "zz" / "T").mkdir(parents=True)
    (scratch / "var").symlink_to(scratch / "private" / "var")
    tree = scratch / "Users" / "owner" / "Projects" / "app" / "local" / "worktrees" / "lane_01MAC"
    tree.mkdir(parents=True)
    launch = {"agent": "claude", "worktree": str(tree), "resolved": str(tree)}
    mine = (
        scratch
        / "private"
        / "var"
        / "folders"
        / "zz"
        / "T"
        / top.name
        / re.sub("[^a-zA-Z0-9]", "-", str(tree))
    )
    other = mine.with_name(f"{mine.name}-2")
    for each in (mine, other):
        (each / "session").mkdir(parents=True)
    os.chmod(mine / "session", 0)
    try:
        assert agenttmp.agent_tmp(launch, sandboxed) == [mine]
        assert named("/w", sandboxed, backend="plain") == plain_own
        assert laneremove.agent_tmp(launch, sandboxed) == []
    finally:
        with contextlib.suppress(OSError):
            os.chmod(mine / "session", 0o700)
    assert not os.path.lexists(mine) and (other / "session").is_dir()


def test_a_retire_deletes_its_sessions_scratchpads_and_none_whose_owner_it_cannot_tell(tmp_path):
    # Claude Code 2.1.346 names a session's scratchpad by its id alone (#589); the first id's is what Claude
    # made for it. Each session of the lane's counts, named by its transcript or only by the tree's own
    # directory, at mode 000 too, which stays while a scratchpad cannot be deleted. Nothing is deleted by a
    # look that fails, in a config directory without transcripts, or while Claude keeps every tree's in one
    # folder, nor, or its mode changed, through a link above, where a lane with nothing left there retires.
    # Kept: a live lane's, the coordinator's, though the lane's directory names its id, one whose transcript
    # is in two projects, one that only another tree's directory names too, and one nothing accounts for.
    top = Path(os.path.realpath(tmp_path), f"claude-{os.getuid()}")
    projects = tmp_path / "home" / ".claude" / "projects"
    ours, live, root = "-root-local-worktrees-lane-01A", "-root-local-worktrees-lane-01B", "-root"
    uuids = [f"7b782758-8ace-4422-b0a1-8ce02a08c35{digit}" for digit in "abcdef0"]
    transcribed, unprompted, living, coordinator, moved, visiting, _ = uuids
    made = {}
    for session in uuids:
        number = int.from_bytes(hashlib.sha256(session.encode()).digest()[:8], "big")
        made[session] = top / "s" / str(number)[-12:]
        (made[session] / "sealed").mkdir(parents=True)
    assert made[transcribed].name == "347503001470"
    for slug, session in (
        (ours, transcribed),
        (live, living),
        (root, coordinator),
        (ours, moved),
        (root, moved),
    ):
        (projects / slug).mkdir(parents=True, exist_ok=True)
        (projects / slug / f"{session}.jsonl").touch()
    for slug, session in (
        (ours, unprompted),
        (ours, coordinator),
        (live, living),
        (ours, visiting),
        (live, visiting),
    ):
        (top / slug / session).mkdir(parents=True)
    launch, environ = {"agent": "claude", "tmp": [str(top / ours)]}, {"HOME": str(tmp_path / "home")}
    shared = {"CLAUDE_CONFIG_DIR": str(projects.parent), "CLAUDE_CODE_PROJECT_DIR_NAME": "shared"}
    for elsewhere, said in (
        ({"CLAUDE_CONFIG_DIR": str(tmp_path)}, f"It could not look up: {tmp_path / 'projects'}"),
        (shared, "CLAUDE_CODE_PROJECT_DIR_NAME has Claude keep every tree's transcripts in one folder"),
    ):
        (left,) = laneremove.agent_tmp(launch, elsewhere)
        assert said in "".join(left) and (top / ours / unprompted).is_dir()
        assert all(map(os.path.lexists, made.values()))
    os.chmod(made[transcribed] / "sealed", 0)
    os.chmod(top / ours, 0)
    for unread in (projects / root, projects):  # whether another names a session, then which are the lane's
        os.chmod(unread, 0)
        try:
            (left,) = laneremove.agent_tmp(launch, environ)
        finally:
            os.chmod(unread, 0o700)
        assert "could not tell" in "".join(left) and f"It could not look up: {unread}" in "".join(left)
        assert all(map(os.path.lexists, made.values())) and (top / ours / unprompted).is_dir()
    link = made[unprompted]
    link.rename(tmp_path / "outside")
    link.symlink_to(tmp_path / "outside")
    (left,) = laneremove.agent_tmp(launch, environ)
    assert f"{link} is a link" in "".join(left) and (top / ours / unprompted).is_dir()
    link.unlink()
    (tmp_path / "outside").rename(link)
    os.chmod(top / ours, 0)
    assert laneremove.agent_tmp(launch, environ) == []
    gone = [top / ours, made.pop(transcribed), made.pop(unprompted)]
    assert not any(map(os.path.lexists, gone))
    assert all((path / "sealed").is_dir() for path in made.values()) and (top / live / living).is_dir()
    top.rename(tmp_path / "disk")
    top.symlink_to(tmp_path / "disk")
    assert laneremove.agent_tmp(launch, environ) == []
    for path in gone[:2]:
        path.mkdir(0o500)
        (left,) = laneremove.agent_tmp(launch, environ)
        assert f"{top} is a link" in "".join(left) and stat.S_IMODE(path.stat().st_mode) == 0o500
        path.rmdir()


def test_retire_refuses_in_one_line_a_launched_lane_with_no_git_directory_on_record(lab):
    # An older steward's launch record names no git directory and counts as launched. A retire never trusts
    # the tree's own `.git`, which the lane may redirect, so it refuses, in one line (#79). Its agent runs on:
    # one that exited has its supervisor take the lane lock for `lane.exited` just as the retire takes it.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    lanerecord.update_record(lab.root, lane, gitdir=None)
    worktree = worktree_of(lab, lane)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    held = f"not retired, its worktree kept ({filesystem.disk_use(worktree)})"
    refused = f"steward lane retire: stopped {lane}, {held}: the worktree {worktree} "
    assert kept.returncode == 1 and kept.stderr.startswith(refused) and kept.stderr.count("\n") == 1
    assert "lane.stopped" in lab.kinds(lane) and os.path.isdir(worktree)


def test_retire_keeps_a_worktree_with_unpushed_commits_and_the_branch_once_they_are_pushed(lab):
    # Kept, the retire says what the tree takes on disk; once pushed, it removes the tree (#687).
    lab.set_behaviour('git commit --quiet --allow-empty -m "not pushed"')
    lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
    lab.wait_kind(lane, "lane.exited")
    kept = steward("lane", "retire", lane, cwd=lab.root)
    worktree = worktree_of(lab, lane)
    held = f"not retired, its worktree kept ({filesystem.disk_use(worktree)}): "
    assert kept.returncode == 1 and kept.stderr.startswith(f"steward lane retire: stopped {lane}, {held}")
    assert "(1 commits not pushed, at HEAD " in kept.stderr
    assert os.path.isdir(worktree)
    git("push", "--quiet", "origin", "HEAD", cwd=worktree)
    # Pushed is what origin holds, asked of it (#122): a branch there never fetched here refuses nothing.
    elsewhere = git("commit-tree", "-m", "elsewhere", "HEAD^{tree}", cwd=lab.origin)
    git("update-ref", "refs/heads/elsewhere", elsewhere, cwd=lab.origin)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert not os.path.exists(worktree)
    assert git("rev-parse", "steward/fix-it", cwd=lab.source) == git(
        "rev-parse", "steward/fix-it", cwd=lab.origin
    )


def removed_as_told(text: str) -> bool:
    """A person's removal of a lane's tree as the refusal `text` words it, naming each path and holding no
    command (#176): refused, deleting nothing, when a directory the words say to check is a link; else each
    path deleted with all it holds, its own directories made readable, writable and searchable first, a link
    deleted alone. Whether it deleted."""
    assert not re.search(r"\brm\b", text), text
    told = re.search(
        "check that no directory above (.+?), from / down, is a link, then make the directories in each "
        r"readable, writable and searchable by you \(u\+rwx\) and delete it with all it holds, a link alone, "
        "never what it points to",
        text,
    )
    assert told, text
    paths = [Path(each) for each in told.group(1).split(", ")]
    if any(up.is_symlink() for path in paths for up in path.parents):
        return False

    def writable(directory: str | Path) -> None:
        os.chmod(directory, 0o700)
        for entry in os.scandir(directory):
            if entry.is_dir(follow_symlinks=False):
                writable(entry.path)

    for path in paths:
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            writable(path)
            shutil.rmtree(path)
        elif os.path.lexists(path):
            path.unlink()
    return True


# What the git directory of a lane whose directory is gone holds, and what a retire's refusal names
GONE = {
    "commits only its detached HEAD holds": (
        "git checkout --quiet --detach && git commit --quiet --allow-empty -m mine",
        "(1 commits not pushed, at HEAD ",
    ),
    "staged changes": ("echo staged > staged && git add staged", "(uncommitted changes)"),
    "a submodule's git directory": ('mkdir -p "$(git rev-parse --git-dir)/modules/lib"', "/modules (lib)"),
    "nothing to lose": ("true", None),
    "a pushed gitlink never checked out": (
        "mkdir lib && git update-index --add --cacheinfo 160000,$(git rev-parse HEAD),lib && "
        "git commit --quiet -m lib && git push --quiet origin HEAD:refs/heads/lib",
        None,
    ),
    "a staged gitlink its pushed .gitmodules ignores": (
        "mkdir lib && git update-index --add --cacheinfo 160000,$(git rev-parse HEAD),lib && "
        "git config -f .gitmodules submodule.lib.path lib && "
        "git config -f .gitmodules submodule.lib.ignore all && git add .gitmodules && "
        "git commit --quiet -m lib && git push --quiet origin HEAD:refs/heads/lib && "
        "git update-index --cacheinfo 160000,$(git rev-parse HEAD),lib",
        "(uncommitted changes)",
    ),
}


# Orca's own steps follow the check, so there one row that it refuses and one that it does not
@pytest.mark.parametrize(
    ("either_lab", "held"),
    [
        *(("plain", held) for held in GONE),
        *(("orca", held) for held in ("commits only its detached HEAD holds", "nothing to lose")),
    ],
    indirect=["either_lab"],
)
def test_retire_refuses_a_lane_whose_directory_is_gone_as_it_would_with_the_directory_there(either_lab, held):
    # The owner deleted the lane's directory by hand; git lists the tree until it prunes it, and its git
    # directory holds the tree's HEAD and its submodules' git directories, which the removal would delete
    # (#112). The retire checks them through the launch record's git directory and refuses as it would with
    # the directory there; once the owner took the refusal's step, and only that, it retires the lane.
    lab, (work, refused) = either_lab, GONE[held]
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    head = git("rev-parse", "HEAD", cwd=worktree)
    shutil.rmtree(worktree)
    if refused:
        kept = steward("lane", "retire", lane, cwd=lab.root)
        assert kept.returncode == 1 and refused in kept.stderr, kept.stderr
        assert lab.status(lane) == "stopped" and gitdir.is_dir()
        if "commits" in refused:
            gone = (
                f"the worktree {worktree}, its directory gone, holds work; its removal deletes the work "
                f"there (1 commits not pushed, at HEAD {head})"
            )
            assert gone in kept.stderr, kept.stderr
        assert removed_as_told(kept.stderr)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired" and not gitdir.exists(), retired.stderr


MINE = '"$(git commit-tree -m mine HEAD^{tree} -p HEAD)"'
OWN = "1 commits not pushed that only the worktree's own refs and reflogs hold)"
DETACHED_COMMIT = "git checkout --quiet --detach && git commit --quiet --allow-empty -m mine"


@pytest.mark.parametrize(
    ("work", "refused"),
    [
        (f"git update-ref refs/worktree/kept {MINE}", OWN),
        (f"git update-ref refs/bisect/bad {MINE}", OWN),
        (f"git update-ref refs/rewritten/kept {MINE}", OWN),
        (f"{DETACHED_COMMIT} && git checkout --quiet -", OWN),
        (
            f"git update-ref --create-reflog refs/worktree/kept {MINE} && "
            "git update-ref refs/worktree/kept HEAD",
            OWN,
        ),
        (
            f"git update-ref refs/worktree/kept {MINE} && git -c core.logAllRefUpdates=false symbolic-ref "
            'refs/heads/forged "worktrees/$(basename "$(git rev-parse --git-dir)")/refs/worktree/kept"',
            OWN,
        ),
        (DETACHED_COMMIT, "1 commits not pushed, at HEAD {head})"),
        (
            'mkdir -p "$(git rev-parse --git-dir)/refs/worktree" && '
            f'echo {MINE} > "$(git rev-parse --git-dir)/refs/worktree/bad..name"',
            "commits steward could not check (git rev-list --no-walk --single-worktree --all --reflog ",
        ),
        (
            f"{DETACHED_COMMIT} && git push --quiet origin HEAD:refs/heads/mine && "
            "git update-ref -d refs/remotes/origin/mine && git checkout --quiet -",
            None,
        ),
        (
            "git commit --quiet --allow-empty -m mine && "
            "git commit --quiet --amend --allow-empty -m amended && git push --quiet origin HEAD",
            None,
        ),
        (
            "git worktree add --quiet --detach ../other && "
            "git -C ../other commit --quiet --allow-empty -m other",
            None,
        ),
        (f"git update-ref refs/worktree/kept {MINE} && git tag kept refs/worktree/kept", None),
    ],
    ids=[
        "a commit only a refs/worktree ref holds",
        "a commit only a refs/bisect ref holds",
        "a commit only a refs/rewritten ref holds",
        "a commit only HEAD's reflog holds",
        "a commit only a refs/worktree ref's reflog holds",
        "a commit only a shared symref into its refs/worktree ref holds",
        "a commit HEAD holds, counted once",
        "a commit only a private ref with a broken name holds",
        "a commit only HEAD's reflog and origin hold",
        "an amended commit its branch's reflog holds",
        "a commit only another tree's HEAD holds",
        "a commit a shared tag holds too",
    ],
)
def test_retire_counts_the_commits_only_refs_private_to_the_lanes_tree_hold(lab, work, refused):
    # A lane's tree holds commits by refs of its own, which its removal deletes with its git directory:
    # refs/worktree/*, refs/bisect/*, refs/rewritten/* and its reflogs, HEAD's too. A retire counts each such
    # commit that no shared ref or reflog, which the removal keeps, nor origin holds, and refuses, keeping the
    # tree; a private ref it cannot read counts as work too (#328).
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    worktree = worktree_of(lab, lane)
    head = git("rev-parse", "HEAD", cwd=worktree)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    if refused:
        # Among the reasons, after any other: a broken name is also a file no ref git reads (`OWN_REF`).
        shown = re.search(rf"there \((.+, )?{re.escape(refused.format(head=head))}", kept.stderr)
        assert kept.returncode == 1 and shown, kept.stderr
        assert lab.status(lane) == "stopped" and os.path.isdir(worktree)
    else:
        assert kept.returncode == 0 and lab.status(lane) == "retired", kept.stderr


@pytest.mark.parametrize(
    ("work", "fmt"),
    [
        (f"git update-ref ORIG_HEAD {MINE}", "files"),
        (f"git update-ref ORIG_HEAD {MINE}", "reftable"),
        (f"git update-ref REBASE_HEAD {MINE}", "reftable"),
        (
            'd="$(git rev-parse --git-dir)/logs/refs/worktree" && mkdir -p "$d" && '
            f'printf "%s %s t <t@e> 0 +0000\\tkept\\n" "$(git rev-parse HEAD)" {MINE} > "$d/kept"',
            "files",
        ),
        (
            'git reflog write "worktrees/$(basename "$(git rev-parse --git-dir)")/refs/worktree/kept" '
            f'{MINE} "$(git rev-parse HEAD)" kept',
            "reftable",
        ),
    ],
    ids=[
        "ORIG_HEAD",
        "ORIG_HEAD in a reftable",
        "REBASE_HEAD in a reftable",
        "a reflog line dated 0",
        "a log record in a reftable under the tree's worktrees/ name",
    ],
)
def test_retire_counts_the_commits_only_an_own_ref_git_never_reads_holds(lab, work, fmt):
    # git's count of a tree's own refs reads no pseudo-ref, ORIG_HEAD or REBASE_HEAD, nor, on files, a
    # reflog line dated 0, nor, on reftable, the log record `reflog write` puts in the tree's table under
    # `worktrees/<tree>/…`, here as its old id. steward reads each itself, so a commit only one of them holds
    # is work, and the retire keeps the tree (#334).
    ref_format(lab, fmt)
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and f"there ({OWN}" in kept.stderr, kept.stderr
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree_of(lab, lane))


# Two pushed commits that conflict on README, HEAD at the second, the first's at $a, and a staged new file.
DIVERGED = (
    "git checkout --quiet --detach && echo a > README && git commit --quiet -am a && "
    "git push --quiet origin HEAD:refs/heads/a && a=$(git rev-parse HEAD) && git checkout --quiet HEAD~1 && "
    "echo b > README && git commit --quiet -am b && git push --quiet origin HEAD:refs/heads/b && "
    "echo mine > mine && git add mine"
)
# A staged new file put aside in a stash only a per-worktree ref names, which no git command lists in a
# reftable.
STASHED = (
    "echo mine > mine && git add mine && c=$(git stash create) && git reset --quiet --hard && "
    'git update-ref WIP_STASH "$c"'
)
# A file below refs, logs and reftable in the tree's git directory, where git reads no such name.
PLANTED = (
    'd="$(git rev-parse --git-dir)" && mkdir -p "$d/logs" "$d/refs" "$d/reftable" && '
    'for each in logs refs reftable; do echo mine > "$d/$each/WIP"; done'
)
# A draft below refs and logs by names git's walks of loose refs and reflogs skip, each by a rule of its own.
SKIPPED_NAMES = [
    "refs/worktree/notes.lock",
    "refs/worktree/.notes",
    "logs/refs/bisect/.notes",
    "logs/refs/worktree/a..b",
    "logs/refs/worktree/a@{b",
    "logs/refs/worktree/a:b",
    "logs/refs/worktree/end.",
]
SKIPPED = (
    'd="$(git rev-parse --git-dir)" && mkdir -p "$d/refs/worktree" "$d/logs/refs/bisect" '
    '"$d/logs/refs/worktree" && for each in '
    + " ".join(f"'{name}'" for name in SKIPPED_NAMES)
    + """; do echo 'my draft' > "$d/$each"; done"""
)
# A staged new file, and a merge that stopped before its commit, which put it aside in its autostash.
MERGED = (
    "echo mine > mine && git add mine && git merge --quiet --autostash --no-ff --no-commit "
    '"$(git commit-tree -m other -p HEAD HEAD^{tree})"'
)


def ref_format(lab, name):
    """The lab's repo in the ref format `name`: a reftable one migrated before any lane starts, or the row
    skipped where git cannot (`git refs migrate`, git 2.46)."""
    migrate = ["git", "refs", "migrate", f"--ref-format={name}"]
    if name == "reftable" and subprocess.run(migrate, cwd=lab.source, capture_output=True).returncode:
        pytest.skip("this git cannot migrate a repository to the reftable format")


@pytest.mark.parametrize(
    ("work", "fmt", "held"),
    [
        (
            f'{DIVERGED} && git rebase --quiet --merge --autostash "$a"; git reset --quiet --hard',
            "files",
            ["rebase-merge/autostash"],
        ),
        (
            f'{DIVERGED} && git rebase --quiet --apply --autostash "$a"; git reset --quiet --hard',
            "files",
            ["rebase-apply/autostash"],
        ),
        (MERGED, "files", ["MERGE_AUTOSTASH"]),
        (MERGED, "reftable", ["MERGE_AUTOSTASH"]),
        (STASHED, "reftable", ["WIP_STASH"]),
        (
            r"printf 'From: t <t@e>\nSubject: mine\n\n---\ndiff --git a/mine b/mine\n--- a/mine\n+++ b/mine\n"
            r"@@ -1 +1 @@\n-a\n+b\n' | git am --quiet",
            "files",
            ["rebase-apply/0001"],
        ),
        (
            "git notes add -m ours HEAD && git notes --ref other add -m theirs HEAD && "
            "{ git notes merge other; "
            'echo mine > "$(git rev-parse --git-path NOTES_MERGE_WORKTREE)/$(git rev-parse HEAD)"; }',
            "files",
            ["NOTES_MERGE_WORKTREE/"],
        ),
        ('echo mine > "$(git rev-parse --git-dir)/WIP"', "files", ["WIP"]),
        (PLANTED, "files", ["logs/WIP", "refs/WIP", "reftable/WIP"]),
        (PLANTED, "reftable", ["logs/WIP", "refs/WIP", "reftable/WIP"]),
        (SKIPPED, "files", SKIPPED_NAMES),
    ],
    ids=[
        "a rebase's autostash",
        "an apply-backend rebase's autostash",
        "a merge's autostash",
        "a merge's autostash in a reftable",
        "a ref in a reftable no git command lists",
        "the patch of an am that stopped",
        "the resolution of a notes merge that stopped",
        "an entry no git names",
        "what lies below refs, logs and reftable, which files reads none of",
        "what lies below refs, logs and reftable, which reftable reads none of",
        "a draft by a name below refs and logs git's walks skip",
    ],
)
def test_retire_counts_what_the_git_directory_holds_beyond_a_clean_trees(lab, work, fmt, held):
    # A rebase or merge with --autostash puts the uncommitted changes aside in a stash only its state in the
    # tree's git directory names, a file or, in a reftable, a root ref there; an am that stops keeps its
    # patches there, and a notes merge that stops its resolution: once the rebase stopped and its conflict
    # was reset away, or the merge stopped before its commit, `git status` shows nothing. Whatever the git
    # directory holds beyond a clean tree's counts as work, at any depth, an entry no git names too, one
    # below a directory git reads only in part, or one by a name git's walks of refs skip, as is a ref a
    # reftable holds that no git command lists, and the retire keeps the tree (#334).
    ref_format(lab, fmt)
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    gitdir = Path(lanerecord.owned(lab.root, lane)["gitdir"])
    assert git("status", "--porcelain", cwd=worktree_of(lab, lane)) == ""
    kept = steward("lane", "retire", lane, cwd=lab.root)
    # The first reason, whatever follows it: an older git also warns of a reflog's bad name (git 2.43).
    counted = f"there (what its git directory {gitdir} holds beyond a clean tree's"
    names = re.split(r", |\n", kept.stderr.partition("Beyond a clean tree's, its git directory holds: ")[2])
    assert kept.returncode == 1 and counted in kept.stderr, kept.stderr
    assert all(any(name.startswith(each) for name in names) for each in held), kept.stderr
    assert lab.status(lane) == "stopped" and gitdir.is_dir()


def reftable_repo(path, monkeypatch, *options):
    """A reftable repository at `path` holding one commit, made with git's `options`, or the row skipped
    where git cannot make one."""
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    if subprocess.run(["git", "init", "--quiet", "--ref-format=reftable", *options, str(path)]).returncode:
        pytest.skip("this git cannot make such a reftable repository")
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=path)
    return path


def reftable_tree(tmp_path, monkeypatch):
    """A reftable repository's linked tree, as a launch record names it, the repository and its table list."""
    repo, tree = reftable_repo(tmp_path / "src" / "repo", monkeypatch), tmp_path / "tree"
    git("worktree", "add", "--quiet", "--detach", str(tree), cwd=repo)
    gitdir = Path(git("rev-parse", "--absolute-git-dir", cwd=tree))
    return repo, {"gitdir": str(gitdir), "worktree": str(tree)}, gitdir / "reftable" / "tables.list"


@pytest.mark.parametrize("fifo", ["list", "table"], ids=["its table list", "a table it lists"])
def test_a_fifo_in_place_of_a_reftable_file_counts_as_work_and_blocks_no_read(tmp_path, monkeypatch, fifo):
    # A lane may put a FIFO in place of its reftable's table list or a table it lists. steward reads neither
    # by blocking on it, which would stop the retire for good, and counts what it cannot read as work (#334).
    repo, launch, listed = reftable_tree(tmp_path, monkeypatch)
    path = listed if fifo == "list" else listed.parent / listed.read_text().split()[0]
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(
        refusals.Refusal, match="a file in its git directory that is no file steward can read"
    ):
        gitdirs.unclean(repo, launch)


@pytest.mark.parametrize(
    "listing",
    [
        lambda names: names + "a\0b\n",
        lambda names: names.replace("\n", "\r\n"),
        lambda names: names.rstrip("\n"),
    ],
    ids=["a NUL", "a carriage return", "no line break at its end"],
)
def test_a_reftable_list_git_reads_otherwise_or_refuses_counts_as_work(tmp_path, monkeypatch, listing):
    # git reads a table list by line breaks alone, takes a name to its first NUL and refuses a list whose last
    # line has no line break; steward reads only the names git writes, a line each, and counts any other list
    # as work, never a crash nor a list read otherwise (#334).
    repo, launch, listed = reftable_tree(tmp_path, monkeypatch)
    listed.write_text(listing(listed.read_text()))
    with pytest.raises(refusals.Refusal, match="a reftable table list steward cannot read"):
        gitdirs.unclean(repo, launch)


def footed(data: bytes) -> bytes:
    """A version 1 table `data` with its footer repeating its header again and its CRC made anew."""
    footer = data[:24] + data[-44:-4]
    return data[:-68] + footer + zlib.crc32(footer).to_bytes(4, "big")


def ref_index(data: bytes) -> int:
    """Where the table `data`'s ref index starts, as its footer names it: 0 when it has none."""
    at = len(data) - 44  # the footer's fields after its copy of the header, either version's
    return int.from_bytes(data[at : at + 8], "big")


def misled(data: bytes) -> bytes:
    """A version 1 table `data` whose ref index's first entry points one byte past the block it names."""
    at = ref_index(data) + 4  # its first record: prefix 0, then the suffix's length, the suffix, the offset
    assert data[at] == 0 and data[at + 1] < 0x80 and data[at + 2 + (data[at + 1] >> 3)] < 0x7F
    at += 2 + (data[at + 1] >> 3)
    return data[:at] + bytes([data[at] + 1]) + data[at + 1 :]


def moved(data: bytes) -> bytes:
    """A version 1 table `data` whose footer names its second ref block, at 256, not its index, as the ref
    index: the first, at 0, no footer can name, as 0 there means no index."""
    footer = data[:24] + (256).to_bytes(8, "big") + data[-36:-4]
    return data[:-68] + footer + zlib.crc32(footer).to_bytes(4, "big")


def restarted(data: bytes) -> bytes:
    """A version 1 table `data` whose first block's last restart points one byte past the record it names."""
    at = int.from_bytes(data[25:28], "big") - 5  # the last restart, before their count
    return data[:at] + (int.from_bytes(data[at : at + 3], "big") + 1).to_bytes(3, "big") + data[at + 3 :]


@pytest.mark.parametrize(
    "shape",
    [
        lambda data: footed(
            data[:5] + (int.from_bytes(data[25:28], "big") - 1).to_bytes(3, "big") + data[8:]
        ),
        lambda data: data[:5] + b"\x00\x20\x00" + data[8:],  # 8192 in its header alone
        restarted,
        lambda data: data.replace(b"\x0b\x09b", b"\x0d\x09b"),
        lambda data: data.replace(b"\x61refs/heads/a", b"\x61refs/heads/\x00"),
        lambda data: data.replace(b"\x0b\x09b", b"\x0b\x09a"),
        lambda data: data[:-1] + bytes([data[-1] ^ 1]),
        lambda data: data.replace(b"\x0b\x09z", b"\x0b\x0az"),  # a peeled tag's two ids: past the block
        lambda data: data[:24],
        lambda data: data[-68:],
        misled,
        moved,
    ],
    ids=[
        "a block longer than the block size",
        "a footer not repeating its header",
        "a restart at no record",
        "a prefix longer than the last name",
        "a NUL in a name",
        "a name twice",
        "a footer failing its CRC",
        "a record past its block",
        "a header alone",
        "a footer alone",
        "a ref index entry at no block the walk read",
        "a ref index at a ref block",
    ],
)
def test_a_reftable_table_git_reads_otherwise_or_refuses_counts_as_work(tmp_path, monkeypatch, shape):
    # steward reads a tree's tables as git's walk does (`_table`), and only the shape a lookup by name
    # reads alike: a table git refuses, or could read otherwise than the walk, counts as work, so no ref git
    # reads in it is missed (#334). Each is a table git wrote, of HEAD, refs/heads/a, b and z, made into one
    # such shape; a ref index, which a lookup follows and a walk does not, is git's own, at a small block
    # size, and read only where it leads a lookup to the blocks the walk read.
    repo = reftable_repo(tmp_path / "repo", monkeypatch)
    indexed = shape in (misled, moved)
    if indexed:
        git("config", "reftable.blockSize", "256", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    made = "".join(
        f"create refs/heads/{name} {head}\n" for name in ("a", "b", "z", *(range(60) if indexed else ()))
    )
    subprocess.run(["git", "update-ref", "--stdin"], input=made, text=True, cwd=repo, check=True)
    git("pack-refs", cwd=repo)
    table = repo / ".git" / "reftable" / (repo / ".git" / "reftable" / "tables.list").read_text().split()[0]
    assert bool(ref_index(table.read_bytes())) == indexed
    assert gitdirs._table(table)[0]["refs/heads/b"] == head  # as git wrote it
    forged = shape(table.read_bytes())
    assert forged != table.read_bytes()
    table.write_bytes(forged)
    with pytest.raises(refusals.Refusal, match="a reftable table steward cannot read"):
        gitdirs._table(table)


@pytest.mark.parametrize("hashing", ["sha1", "sha256"])
def test_the_reftable_reader_reads_each_ref_as_git_does(tmp_path, monkeypatch, hashing):
    # steward reads a tree's reftable itself, as no git command lists every ref one holds (#334). Of tables
    # git wrote, blocks padded to a small block size, a ref index of two levels, which git writes past 3 ref
    # blocks and again past 3 index blocks, a symref, a peeled tag and deletions a later table holds, it reads
    # what git reads, each ref by its name and object id, and each reflog by its name and the object ids its
    # records hold, an old one too, a table of logs alone's too.
    repo = reftable_repo(tmp_path / "repo", monkeypatch, f"--object-format={hashing}")
    git("config", "reftable.blockSize", "256", cwd=repo)
    git("config", "reftable.autoCompact", "false", cwd=repo)
    git("tag", "--annotate", "-m", "tag", "annotated", cwd=repo)
    git("symbolic-ref", "refs/heads/link", git("symbolic-ref", "HEAD", cwd=repo), cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    for made in (
        "".join(f"create refs/heads/branch-{n:04} {head}\n" for n in range(1000)),
        "".join(f"delete refs/heads/branch-{n:04}\n" for n in range(0, 1000, 3))
        + f"create refs/tags/z {head}\n",
    ):
        subprocess.run(["git", "update-ref", "--stdin"], input=made, text=True, cwd=repo, check=True)
    old = git("commit-tree", "-m", "old", "HEAD^{tree}", cwd=repo)
    git("reflog", "write", "refs/heads/gone", old, head, "logged", cwd=repo)
    tables = repo / ".git" / "reftable"
    *indexed, logged = (tables / "tables.list").read_text().split()
    read: dict[str, str | None] = {}
    logs: dict[tuple[str, bytes], tuple[str, str] | None] = {}
    for table in [*indexed, logged]:
        assert table == logged or ref_index((tables / table).read_bytes())
        table_refs, table_logs = gitdirs._table(tables / table)
        read.update(table_refs)
        logs.update(table_logs)
    assert {name for (name, _), ids in logs.items() if ids} == set(git("reflog", "list", cwd=repo).split())
    logged_ids = {oid for ids in logs.values() if ids for oid in ids} - {"0" * len(head)}
    assert logged_ids == set(git("rev-list", "--no-walk", "--reflog", cwd=repo).split())
    listed = git(
        "for-each-ref", "--include-root-refs", "--format=%(refname) %(symref) %(objectname)", cwd=repo
    )
    rows = [line.split(" ") for line in listed.splitlines()]
    assert {name: oid for name, oid in read.items() if oid is not None} == {
        name: "" if symref else oid for name, symref, oid in rows
    }


@pytest.mark.parametrize("fmt", ["files", "reftable"])
def test_retire_removes_a_clean_tree_whatever_git_left_in_its_git_directory(lab, fmt):
    # A commit, a fetch, a rebase onto a moved base, a push and a stash applied leave COMMIT_EDITMSG,
    # FETCH_HEAD, ORIG_HEAD and AUTO_MERGE in the tree's git directory, files or refs in its reftable, a
    # worktree's own config its config.worktree, a rebase that stopped on a conflict and was continued
    # REBASE_HEAD, a cherry-pick resolved, in a reftable, CHERRY_PICK_HEAD's deletion, a merge resolved with
    # rerere MERGE_RR, sparse-checkout, once disabled too, info/sparse-checkout, a split index
    # (core.splitIndex) its shared part, a branch's description edited EDIT_DESCRIPTION, `replace --edit`
    # REPLACE_EDITOBJ, a detached gc --auto that warns gc.log, and one still running its stderr in
    # gc.log.lock (#343; written here, as git holds it only while that gc runs), the core.fsmonitor daemon,
    # which outlives the lane's agent, its socket, and, in a reftable, 600 own refs made and deleted a table
    # with a ref index: none holds work, so the retire removes the clean tree, every commit pushed (#334).
    ref_format(lab, fmt)
    lab.set_behaviour(
        "GIT_EDITOR=true git branch --edit-description && echo x > x && git add x && "
        "git -c core.splitIndex=true commit --quiet -m x && git fetch --quiet origin && "
        "git rebase --quiet origin/feature && git push --quiet origin HEAD:refs/heads/clean && "
        "git config extensions.worktreeConfig true && git config --worktree user.name lane && "
        "b=$(git rev-parse HEAD) && echo one > README && git commit --quiet -am one && "
        "one=$(git rev-parse HEAD) && git push --quiet origin HEAD:refs/heads/one && "
        'git reset --quiet --hard "$b" && echo two > README && git commit --quiet -am two && '
        '{ git rebase --quiet "$one" >/dev/null 2>&1; echo both > README && git add README && '
        "GIT_EDITOR=true git rebase --continue >/dev/null; } && "
        "git push --quiet origin HEAD:refs/heads/two && "
        'git reset --quiet --hard "$b" && echo three > README && git commit --quiet -am three && '
        '{ git -c rerere.enabled=true merge --quiet --no-edit "$one" >/dev/null 2>&1; echo all > README && '
        "git add README && git -c rerere.enabled=true commit --quiet --no-edit; } && "
        "git push --quiet origin HEAD:refs/heads/three && "
        '{ git cherry-pick "$one" >/dev/null 2>&1; echo picked > README && git add README && '
        "GIT_EDITOR=true git cherry-pick --continue >/dev/null; } && "
        "git push --quiet origin HEAD:refs/heads/four && "
        "git sparse-checkout set --no-cone /README && git sparse-checkout disable && "
        'echo y > x && c=$(git stash create) && git checkout --quiet -- x && git stash apply --quiet "$c" && '
        'git checkout --quiet -- x && GIT_EDITOR="echo edited >>" git replace --edit HEAD && '
        'git replace -d "$(git replace -l)" >/dev/null && '
        # Three unreachable loose objects in objects/17, which a detached gc --auto keeps and warns of.
        "for n in 263 410 523; do echo $n | git hash-object -w --stdin >/dev/null; done && "
        'git -c gc.auto=10 gc --auto --quiet && log="$(git rev-parse --git-path gc.log)" && '
        'pid="$(git rev-parse --git-common-dir)/gc.pid" && for n in $(seq 100); do '
        '[ -f "$log" ] && ! [ -e "$pid" ] && break; sleep 0.1; done && echo warning: > "$log.lock" && '
        "seq 600 | sed 's|.*|create refs/worktree/scratch-& HEAD|' | git update-ref --stdin && "
        "seq 600 | sed 's|.*|delete refs/worktree/scratch-&|' | git update-ref --stdin && "
        '(cd "$(git rev-parse --git-dir)" && '
        "python3 -c 'import socket; socket.socket(socket.AF_UNIX).bind(\"fsmonitor--daemon.ipc\")')\n"
        "steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    tree = worktree_of(lab, lane)
    assert git("status", "--porcelain", cwd=tree) == ""
    assert git("rev-parse", "--verify", "AUTO_MERGE", cwd=tree)
    assert git("rev-parse", "--verify", "REBASE_HEAD", cwd=tree)
    gitdir = Path(lanerecord.owned(lab.root, lane)["gitdir"])
    assert (gitdir / "MERGE_RR").is_file() and (gitdir / "info" / "sparse-checkout").is_file()
    assert any(gitdir.glob("sharedindex.*")) and (gitdir / "EDIT_DESCRIPTION").is_file()
    assert (gitdir / "REPLACE_EDITOBJ").is_file() and "git prune" in (gitdir / "gc.log").read_text()
    assert (gitdir / "gc.log.lock").is_file()
    assert stat.S_ISSOCK((gitdir / "fsmonitor--daemon.ipc").stat().st_mode)
    if fmt == "reftable":  # 600 own refs made and deleted leave a table with a ref index
        tables = gitdir / "reftable"
        assert any(
            ref_index((tables / name).read_bytes()) for name in (tables / "tables.list").read_text().split()
        )
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


@pytest.mark.parametrize(
    ("work", "target", "refused"),
    [
        (f"git update-ref refs/worktree/kept {MINE}", "worktrees/{id}/refs/worktree/kept", OWN),
        (
            "git commit --quiet --allow-empty -m mine",
            "worktrees/{id}/HEAD",
            "(1 commits not pushed, at HEAD ",
        ),
        ("git commit --quiet --allow-empty -m mine && git branch kept", "refs/heads/kept", None),
    ],
    ids=[
        "a commit only its refs/worktree ref holds",
        "a commit its HEAD holds",
        "a commit a shared ref holds",
    ],
)
def test_retire_counts_what_a_resumed_lanes_branch_reaches_through_a_symref(lab, work, target, refused):
    # A resumed lane's branch holds its commits for the lane that took it over, but a lane may make that
    # branch a symref into the stopped tree's own refs or HEAD, which go with the tree, and leave no reflog
    # line that names them: what it reaches only so is still the stopped lane's work, in HEAD's count and in
    # that of its private refs. One into a shared ref holds as that ref, which the removal keeps (#328).
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body paused")
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.done")
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "author", "--pr", "7", "--resume", paused)
    gitdir = Path(lanerecord.owned(lab.root, paused)["gitdir"])
    (lab.source / ".git/refs/heads/feature").write_text(f"ref: {target.format(id=gitdir.name)}\n")
    kept = steward("lane", "retire", paused, cwd=lab.root)
    if refused:
        assert kept.returncode == 1 and refused in kept.stderr, kept.stderr
    else:
        assert kept.returncode == 0 and lab.status(paused) == "retired", kept.stderr


@pytest.mark.parametrize("name", ["HEAD", "gitdir"])
def test_retire_refuses_a_lane_that_took_its_own_trees_git_link_where_it_may_hold_work(either_lab, name):
    # A lane that deleted its tree's directory and its git directory's HEAD or `gitdir`, before any removal of
    # steward's took that link, leaves no receipt of one (`removing`): the rest of its git directory may hold
    # work, its index's staged changes, so the retire refuses rather than delete it unchecked (#275).
    lab = either_lab
    lab.set_behaviour("echo new > new && git add new\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    shutil.rmtree(worktree)
    (gitdir / name).unlink()
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and (gitdir / "index").is_file(), kept.stderr


SHARED = '"$(git rev-parse --path-format=absolute --git-common-dir)"'


@pytest.mark.parametrize(
    ("work", "refused"),
    [
        (
            "echo staged > staged && git add staged && git replace HEAD^{tree} $(git write-tree)",
            "(uncommitted changes)",
        ),
        (
            "git commit --quiet --allow-empty -m mine && git update-ref refs/remotes/origin/forged HEAD",
            "(1 commits not pushed, at HEAD ",
        ),
        (
            f"git commit --quiet --allow-empty -m mine && git config remote.origin.url {SHARED}",
            "is no https or ssh URL of GitHub's)",
        ),
        (
            "git commit --quiet --allow-empty -m mine && "
            "git config remote.origin.url 'https://127.0.0.1:1?@github.com/kulmin/app'",
            "(1 commits not pushed, at HEAD ",
        ),
        (
            "git commit --quiet --allow-empty -m mine && git config remote.origin.url "
            "\"$(printf 'https://steward:hunter2@example.invalid/\\n\\033[31mkulmin/app')\"",
            "is no https or ssh URL of GitHub's)",
        ),
        (
            "git commit --quiet --allow-empty -m mine && "
            f'git config url.{SHARED}.insteadOf "$(git config remote.origin.url)"',
            "(1 commits not pushed, at HEAD ",
        ),
        (
            'git commit --quiet --allow-empty -m mine && mkdir -p "$(git rev-parse --git-common-dir)/info" '
            '&& echo "$(git rev-parse origin/main) $(git rev-parse HEAD)" '
            '> "$(git rev-parse --git-common-dir)/info/grafts"',
            "(1 commits not pushed, at HEAD ",
        ),
        (
            "printf 'tree %s\\nparent %s\\nauthor a <a@a> 0 +0000\\ncommitter a <a@a> 0 +0000\\n\\nlost\\n' "
            f'"$(git rev-parse HEAD^{{tree}})" {"1" * 40} > lost && '
            'git update-ref HEAD "$(git hash-object -t commit -w lost)" && rm lost',
            "rev-list --count --ignore-missing ",
        ),
        (
            "git commit --quiet --allow-empty -m mine && git config core.repositoryformatversion 1 && "
            "git config extensions.partialClone lazy && git config remote.lazy.promisor true && git config "
            f"protocol.ext.allow always && git config remote.lazy.url 'ext::sh -c touch% '{SHARED}/ran",
            "(1 commits not pushed, at HEAD ",
        ),
    ],
    ids=[
        "a staged change a replace ref hides",
        "a commit only a forged remote-tracking ref holds",
        "a commit only a remote it points origin at holds",
        "a commit only another host a GitHub-shaped URL reaches holds",
        "a commit only a URL with a password and control bytes names",
        "a commit only a remote it rewrites origin's URL to holds",
        "a commit a graft makes origin's main hold",
        "a commit whose parent is missing",
        "a commit beside a promisor whose fetch runs a command",
    ],
)
def test_retire_never_counts_work_saved_by_refs_a_lane_writes(lab, work, refused):
    # A lane may write any ref or config of the shared repository: a replace ref, which shows its HEAD's tree
    # as its index; a remote-tracking ref, which no remote need hold; origin's URL, or a rewrite of it, at the
    # shared repository itself, whose branches hold the lane's own; or a graft, which makes origin's tip the
    # child of the lane's HEAD. A retire reads none of them, so it refuses as it would without them, and
    # keeps the tree (#122). It asks GitHub's own URL, by origin's transport, so another host behind a URL of
    # GitHub's shape is never asked; and it says so in one line, with nothing of that URL nor git's advice.
    # Origin holds a commit never fetched here, as GitHub's refs/pull/* do, which no promisor the lane
    # configured is asked for, so no command it names runs.
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    unfetched = git("commit-tree", "-m", "a PR's merge", "HEAD^{tree}", cwd=lab.origin)
    git("update-ref", "refs/pull/8/merge", unfetched, cwd=lab.origin)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert not (lab.source / ".git" / "ran").exists()
    assert kept.returncode == 1 and refused in kept.stderr, kept.stderr
    assert kept.stderr.count("\n") == 1, kept.stderr
    assert not any(leak in kept.stderr for leak in ("hunter2", "\x1b", "hint:")), kept.stderr
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree_of(lab, lane))


@pytest.mark.parametrize(
    "pr", [9, 7], ids=["a fork PR, which no branch of origin's holds", "a branch deleted"]
)
def test_retire_counts_a_gates_head_pushed_while_origin_holds_it_only_as_the_prs(lab, pr):
    # Origin holds a PR's head at refs/pull/<n>/head, whatever holds it as a branch: a fork's PR has none
    # there, and a merged PR's branch may be deleted while its gate runs. A gate that committed nothing has
    # nothing to lose, so its retire removes the tree.
    head = git("commit-tree", "-m", "fork work", "HEAD^{tree}", cwd=lab.origin)
    if pr == 9:
        git("update-ref", "refs/pull/9/head", head, cwd=lab.origin)
    else:
        head = git("rev-parse", "refs/pull/7/head", cwd=lab.origin)
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "gate", "--pr", str(pr), "--head", head)
    lab.wait_kind(lane, "lane.done")
    if pr == 7:
        git("update-ref", "-d", "refs/heads/feature", cwd=lab.origin)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    assert not os.path.exists(worktree_of(lab, lane))


def test_retire_checks_a_lane_against_the_repo_it_started_on_whatever_project_toml_says_now(lab):
    # The owner may drop or rename a repo in project.toml while a lane of it runs; its retire still asks the
    # repo the lane started on what it holds, and removes a tree with nothing to lose.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    (lab.root / "project.toml").write_text(lab.skeleton)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


@pytest.mark.parametrize("toml", ["skeleton", "[unclosed\n"], ids=["without the repo", "that does not parse"])
def test_retire_refuses_in_one_line_an_older_record_that_project_toml_gives_no_repo(lab, toml):
    # An older steward's record names no slug, so its retire asks project.toml for the lane's repo. With no
    # answer there, it refuses in one line, and stops the lane, as every refusal after its agent's stop does.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")  # past its supervisor's last write of the record
    path = lanerecord.record_path(lab.root, lane)
    record = json.loads(path.read_text())
    del record["slug"]
    path.write_text(json.dumps(record))
    (lab.root / "project.toml").write_text(lab.skeleton if toml == "skeleton" else toml)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and "'s record names no GitHub repo" in kept.stderr, kept.stderr
    assert kept.stderr.count("\n") == 1, kept.stderr
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree_of(lab, lane))


def test_retire_asks_by_the_transport_of_origins_first_url(lab):
    # Origin with several URLs fetches from the first, here GitHub's HTTPS; an SSH one after it, which this
    # host cannot reach, picks no transport, so a lane with nothing to lose retires.
    git("config", "--global", f"url.{lab.tmp / 'no-ssh'}.insteadOf", "git@github.com:", cwd=lab.tmp)
    lab.set_behaviour(
        "git config --add remote.origin.url git@github.com:kulmin/app.git\n"
        "steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


@pytest.mark.parametrize("broken", ["origin", "shallow"])
def test_retire_refuses_in_one_line_quoting_git_after_its_step_while_it_cannot_check_work(lab, broken):
    # Origin gone, or a line the lane wrote in the shared repository's `shallow`, which steward's git reads
    # too, so `git status` and `git rev-list` fail quoting it: the refusal names the work in steward's words,
    # and what git said only after steward's whole step, behind a fixed marker, however it reads (#314).
    done = "steward lane done --outcome succeeded --body done"
    shallow = f"printf '%s\\n' '{AS_STEP}' >> \"$(git rev-parse --git-common-dir)/shallow\"\n"
    lab.set_behaviour(f"{shallow}{done}" if broken == "shallow" else done)
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    if broken == "origin":
        lab.origin.rename(lab.origin.with_name("gone.git"))
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and kept.stderr.count("\n") == 1, kept.stderr
    failed, said = {
        "origin": ("ls-remote https://github.com/kulmin/app.git", "does not appear to be a git repository"),
        "shallow": ("rev-list --count --ignore-missing --stdin", f"bad shallow line: {AS_STEP}"),
    }[broken]
    step, marker, told = kept.stderr.partition("; then retire the lane. Git said: ")
    assert f"commits steward could not check (git {failed} failed)); keep what you need" in step, kept.stderr
    assert marker and AS_STEP not in step and said in told, kept.stderr
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree_of(lab, lane))


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP], ids=["INT", "TERM", "HUP"])
@pytest.mark.parametrize("child", ["git", "checkout's git", "Orca call", "expectation check"])
def test_steward_ended_by_a_signal_leaves_nothing_of_a_process_group_it_started(
    project, fake_bin, tmp_path, child, number
):
    # However steward is ended (a Ctrl-C, a `kill`, its terminal closed), every group it started ends with
    # it: a git of steward's (doctor's), the git that finds the project of a checkout, an Orca CLI call
    # (doctor's probe) and a watcher's check, each holding a process of its group. A watcher stopped mid-check
    # records nothing of the check it cut short.
    started = tmp_path / "started"
    # Each leader waits for a member of its group, which holds the call's output
    hold = f"sleep 60 & echo $! > {started}.new && mv {started}.new {started}; wait"
    real, argv, cwd, env = shutil.which("git"), ["doctor"], project, {}
    if child == "git":
        write_script(fake_bin / "git", f'case " $* " in *" remote ") {hold};; esac\nexec {real} "$@"')
    elif child == "checkout's git":
        write_script(
            fake_bin / "git", f'case " $* " in *" remote.origin.url "*) {hold};; esac\nexec {real} "$@"'
        )
        argv, cwd = ["now"], tmp_path
    elif child == "Orca call":
        write_script(fake_bin / "orca-ide", hold)
        env = {"STEWARD_ORCA_TIMEOUT": "60"}
    else:
        check = write_script(tmp_path / "check", f"{hold}; exit 0")
        add = [
            "expect",
            "add",
            "--what",
            "x",
            "--due",
            "1m",
            "--check",
            str(check),
        ]  # due an hour before the watch
        added = steward(*add, cwd=project, env={"STEWARD_CLOCK": "2026-10-16T10:00:00Z"})
        assert added.returncode == 0, added.stderr
        argv, env = ["watch", "expectations", "--interval", "0.1"], {"STEWARD_CLOCK": "2026-10-16T11:00:00Z"}

    def defaults():  # a background run's shell ignores both, which steward would keep
        for ignored in (signal.SIGINT, signal.SIGHUP):
            signal.signal(ignored, signal.SIG_DFL)

    ended = subprocess.Popen(
        [CHECKOUT / "bin" / "steward", *argv],
        cwd=cwd,
        env={**os.environ, **env},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # so the group of a git of steward's own is never the test's
        preexec_fn=defaults,
    )
    group = None
    try:
        deadline = time.monotonic() + 30
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        group = os.getpgid(int(started.read_text()))
        ended.send_signal(number)
        # it dies by the signal, as a parent's exit-status check expects; a watcher's stop ends it cleanly
        stopped = child == "expectation check" and number != signal.SIGHUP
        assert ended.wait(timeout=30) == (0 if stopped else -number)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.killpg(group, 0)
            except (ProcessLookupError, PermissionError):  # macOS: a group of zombies is EPERM
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"the {child} still runs, in process group {group}")
        if child == "expectation check":
            recorded = steward("log", "--json", "--kind", "expect", cwd=project).stdout.splitlines()
            assert [json.loads(line)["kind"] for line in recorded] == ["expect.added"]
    finally:
        ended.kill()
        ended.wait()
        if group is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGKILL)


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_while_a_group_starts_ends_it_once_it_is_stewards(monkeypatch, number):
    # A Ctrl-C, a `kill` or a hangup may land after the fork, before Popen returns: the leader is not yet
    # steward's to end, so the signal waits until it is. No `finally` runs after a `kill`'s default action,
    # so the group must be ended before steward re-sends it: the stub reaps the leader then.
    popen, started, restored, sent = children.Leader, [], [], []

    def interrupted(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        children.leave(number, None)  # as the handler runs, between two bytecodes
        return started[0]

    monkeypatch.setattr(children, "Leader", interrupted)
    monkeypatch.setattr(process, "REAP_WAIT", 30)  # steward's own reap, given time however slow the host
    monkeypatch.setattr(signal, "signal", lambda *call: restored.append(call))
    monkeypatch.setattr(os, "kill", lambda *call: sent.append((*call, started[0].wait(30))))
    interrupt = number == signal.SIGINT
    outcome = pytest.raises(KeyboardInterrupt) if interrupt else contextlib.nullcontext()
    with outcome, children.group(["sleep", "60"]):
        pass
    assert started[0].returncode == -signal.SIGKILL
    assert restored == ([] if interrupt else [(number, signal.SIG_DFL)])
    assert sent == ([] if interrupt else [(os.getpid(), number, -signal.SIGKILL)])


def test_a_stop_that_lands_while_the_call_reaps_kills_its_group_at_once(monkeypatch):
    # A watcher's stop runs in a signal handler, which may interrupt the call inside Popen's poll or wait,
    # holding the lock that only it releases once the handler returns: the stop kills the group without
    # waiting for that lock, and the call's own end reaps the leader.
    monkeypatch.setattr(process, "REAP_WAIT", 30)  # steward's own reap, given time however slow the host
    monkeypatch.setattr(children, "cancelled", False)
    with pytest.raises(children.Cancelled), children.group(["sleep", "60"]) as child:
        child._waitpid_lock.acquire()  # as the interrupted call holds it
        began = time.monotonic()
        children.cancel()
        took = time.monotonic() - began
        child._waitpid_lock.release()
    assert (took < 5, child.returncode) == (True, -signal.SIGKILL)


def exited(child):
    # Waits at most WAIT s for the leader to exit, leaving it unreaped: `start_time` reads a zombie as gone.
    deadline = time.monotonic() + WAIT
    while process.start_time(child.pid) is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert process.start_time(child.pid) is None, f"the leader {child.pid} still runs after {WAIT} s"


def test_a_call_whose_leader_exited_returns_all_it_wrote_however_long_steward_is_stalled(monkeypatch):
    # Once the leader has exited, all it wrote waits in its pipe: the call returns every byte of it, though
    # steward is descheduled all the while it reads (a throttled cgroup, a loaded host, a Ctrl-Z and `fg`).
    # The leader writes what its pipe takes at once, up to 60000 bytes (more than one read takes, where the
    # pipe holds 64 KiB), says how many on stderr and exits, so it never waits for a reader.
    class Stalled(selectors.DefaultSelector):
        def select(self, timeout=None):
            time.sleep(0.1)
            return super().select(timeout)

    leader = (
        "import os, sys\n"
        "os.set_blocking(1, False)\n"
        "wrote = 0\n"
        "try:\n"
        "    while wrote < 60000:\n"
        "        wrote += os.write(1, bytes(60000 - wrote))\n"
        "except BlockingIOError:\n"
        "    pass\n"
        "print(wrote, file=sys.stderr)\n"
    )
    monkeypatch.setattr(selectors, "DefaultSelector", Stalled)
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    with children.group([sys.executable, "-c", leader], **pipes) as child:
        exited(child)
        out, wrote = child.communicate(timeout=10)
    assert (out, child.returncode) == (bytes(int(wrote)), 0)


def test_a_call_whose_leader_answers_as_its_time_runs_out_returns_the_answer(monkeypatch, tmp_path):
    # The leader answers and exits while the call's last turn waits for its output, its time up from the start
    # (as Orca's last try may be): the call looks for the exit before it gives up, so it returns the answer.
    go = tmp_path / "go"

    class Answered(selectors.DefaultSelector):
        def select(self, timeout=None):
            if not go.exists():
                go.touch()
                exited(child)
            return super().select(timeout)

    monkeypatch.setattr(selectors, "DefaultSelector", Answered)
    script = f"while [ ! -e {go} ]; do sleep 0.01; done; echo answer"
    with children.group(["sh", "-c", script], stdout=subprocess.PIPE) as child:
        assert child.communicate(timeout=0) == (b"answer\n", None)


def test_a_signal_that_lands_as_the_call_reaps_its_leader_still_ends_its_group(monkeypatch, tmp_path):
    # A Ctrl-C, a `kill` or a hangup may land just after `communicate` reaps the leader, before it reads what
    # the leader left: the call has not finished, so its group ends with it, a member holding its output too.
    member, reap = tmp_path / "member", children.Leader.poll

    def interrupted(child):
        code = reap(child)
        if code is not None:
            children.leave(signal.SIGINT, None)  # as the handler runs, between two bytecodes
        return code

    monkeypatch.setattr(children.Leader, "poll", interrupted)
    monkeypatch.setattr(process, "REAP_WAIT", 30)  # steward's own reap, given time however slow the host
    script = f"sleep {2 * WAIT} & echo $! > {member}.new && mv {member}.new {member}; echo answer"
    try:
        leader = children.group(["sh", "-c", script], stdout=subprocess.PIPE)
        with pytest.raises(KeyboardInterrupt), leader as child:
            child.communicate(timeout=WAIT)
        pid, deadline = int(member.read_text()), time.monotonic() + WAIT
        while process.start_time(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process.start_time(pid) is None, f"the member {pid} still runs after {WAIT} s"
    finally:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            os.kill(int(member.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("first", ["exit", "end"])
def test_a_call_that_finished_leaves_a_daemon_of_its_group_that_closed_its_output_alone(
    monkeypatch, tmp_path, first
):
    # git's credential cache, say: a member of the call's group that closed the call's output outlives the
    # call untouched, whether the call sees the leader's exit before the end of its output or (as a git that
    # closes its output and then exits) after it. The daemon closes that output before the leader answers;
    # ending first, the leader exits only once the call has read every end. A kill would end the daemon
    # within a second.
    daemon, read = tmp_path / "daemon", tmp_path / "read"

    class Ended(selectors.DefaultSelector):
        def close(self):  # the call has read all it reads of its output
            read.touch()
            super().close()

    monkeypatch.setattr(selectors, "DefaultSelector", Ended)
    script = (
        f"sh -c 'exec >/dev/null 2>&1; echo $$ > {daemon}; exec sleep {2 * WAIT}' & "
        f"while [ ! -s {daemon} ]; do sleep 0.01; done; echo answer"
    )
    if first == "end":
        script += f"; exec >&-; while [ ! -e {read} ]; do sleep 0.01; done"
    try:
        with children.group(["sh", "-c", script], stdout=subprocess.PIPE) as child:
            if first == "exit":
                exited(child)
            assert child.communicate(timeout=WAIT) == (b"answer\n", None)
        pid, deadline = int(daemon.read_text()), time.monotonic() + 1
        while process.start_time(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process.start_time(pid) is not None, "the daemon was killed"
    finally:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            os.kill(int(daemon.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("ended", ["answered", "time up", "watcher stop"])
@pytest.mark.parametrize("call", ["git", "checkout's git", "Orca call"])
def test_a_call_ends_on_time_though_a_detached_child_holds_its_output_and_kills_its_group(
    monkeypatch, fake_bin, tmp_path, capsys, call, ended
):
    # The call's leader starts a member of its group and a process that left the group (a transport's
    # `setsid` child, say), both holding its output. Answered, the call returns its answer as soon as its
    # leader exits, though the detached child writes on every 10 ms; cut short (its time up, or a watcher's
    # stop), it ends then (#134). Either way it never waits for the detached child to let go, and kills the
    # member. Cut short by a watcher's stop, whatever the call meets then is no failure of the tick, which
    # says nothing of it. The fake writes its member long before the call's 2 s are up: the time up, and the
    # stop that waits for it, come later. Only the time up comes within the row's bound; both children
    # outlive the call's bound and the row's wait for the member's end, so only the kill ends the member
    # within it.
    member, escaped, lasting = tmp_path / "member", tmp_path / "escaped", f"sleep {2 * WAIT}"
    detached = "sh -c 'while :; do echo held >&2; sleep 0.01; done'" if ended == "answered" else lasting
    said, answer = {
        "git": ("answered", "answered"),
        "checkout's git": ("https://github.com/kulmin/app.git", "kulmin/app"),
        "Orca call": ('{"ok": true, "result": {"answered": true}}', {"answered": True}),
    }[call]
    write_script(
        fake_bin / ("orca-ide" if call == "Orca call" else "git"),
        f"setsid {detached} & echo $! > {escaped}\n{lasting} & echo $! > {member}.new\n"
        f"mv {member}.new {member}\n" + (f"echo '{said}'" if ended == "answered" else "wait"),
    )
    bound = 2 if ended == "time up" else WAIT
    monkeypatch.setattr(gitrun, "GIT_WAIT", bound)
    monkeypatch.setattr(children, "cancelled", False)
    calls = {
        "git": lambda: gitrun.git("status", cwd=tmp_path),
        "checkout's git": lambda: remote_slug(tmp_path),
        "Orca call": lambda: orca.call(dict(os.environ), "orchestration", "check", own=True, timeout=bound),
    }

    def stop():  # once the call is under way, a signal whose handler cancels, as the watcher's does
        deadline = time.monotonic() + 10
        while not member.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        signal_self(signal.SIGUSR1)

    stopping, handler = threading.Thread(target=stop), signal.getsignal(signal.SIGUSR1)
    began = time.monotonic()
    try:
        if ended == "answered":
            assert calls[call]() == answer
        elif ended == "time up":
            with pytest.raises((refusals.Refusal, ProjectError, orca.Unanswered), match="answer"):
                calls[call]()
        else:
            signal.signal(signal.SIGUSR1, lambda *_: children.cancel())
            stopping.start()
            watch.attempt("inbox", calls[call])
            assert capsys.readouterr().err == ""
        assert time.monotonic() - began < 10
        pid, deadline = int(member.read_text()), time.monotonic() + WAIT
        while process.start_time(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        try:  # its state, group and pending signals: did the kill reach it
            status = Path(f"/proc/{pid}/status").read_text()
        except OSError:  # it ended since the wait's last look
            status = ""
        if process.start_time(pid) is not None:  # looked at after the read, so the status shown is a live one
            shown = re.findall(r"(?m)^(?:State|PPid|NSpgid|ShdPnd|SigPnd):.*$", status)
            raise AssertionError(f"the {call}'s member {pid} still runs after {WAIT} s: {shown}")
    finally:
        if stopping.is_alive():
            stopping.join()
        signal.signal(signal.SIGUSR1, handler)
        for held in (member, escaped):
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                os.kill(int(held.read_text()), signal.SIGKILL)


def test_retire_counts_against_every_tip_origin_holds_however_many(lab):
    # More tips than an argv holds, as a repo with tens of thousands of PRs has (a head and a merge each); a
    # lane with nothing to lose retires all the same. The retire runs with a 512 KiB stack, so an argv of the
    # programs it starts holds 128 KiB, about 2,600 tips, rather than the 2 MiB of the usual 8 MiB stack.
    # They are blobs never fetched here, one pack's worth to make, which the count leaves out.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    blobs = "".join(f"blob\nmark :{n}\ndata {len(str(n))}\n{n}\n" for n in range(1, 5001))
    marks = lab.tmp / "marks"
    fast_import = ["git", "fast-import", "--quiet", f"--export-marks={marks}"]
    subprocess.run(fast_import, cwd=lab.origin, input=blobs, text=True, check=True)
    git("pack-refs", "--all", cwd=lab.origin)
    packed = lab.origin / "packed-refs"
    refs = [line for line in packed.read_text().splitlines() if not line.startswith("#")]
    tips = [
        f"{sha} refs/pull/{mark[1:]}/merge" for mark, sha in map(str.split, marks.read_text().splitlines())
    ]
    packed.write_text("\n".join([*refs, *tips]) + "\n")  # no header, so git sorts them
    small_stack = ["sh", "-c", 'ulimit -s 512 && exec "$0" "$@"', CHECKOUT / "bin" / "steward"]
    retired = subprocess.run(
        [*small_stack, "lane", "retire", lane], cwd=lab.root, capture_output=True, text=True, timeout=TIMEOUT
    )
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


def test_retire_refuses_in_one_line_a_file_at_the_worktree_path_once_its_git_directory_is_gone(lab):
    # Where the tree was, a file; its git directory gone too. Git cannot run there, and the retire says so in
    # one line, never a traceback (#122); the refusal's step clears it.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    shutil.rmtree(worktree)
    shutil.rmtree(gitdir)
    worktree.write_text("a file\n")
    kept = steward("lane", "retire", lane, cwd=lab.root)
    refused = f"steward lane retire: stopped {lane}, not retired: "
    assert kept.returncode == 1 and kept.stderr.startswith(refused), kept.stderr
    assert kept.stderr.count("\n") == 1 and worktree.is_file()
    assert removed_as_told(kept.stderr)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


# What every link refusal says steward does about the link, or what may hide one, naming no follower (#277)
FOUND = ", and steward deletes nothing through it"
HIDDEN = ", so it may hide a link, and steward touches nothing through one"
RESTORE = (
    " and all in it readable and writable by you, each directory searchable too (u+rw, u+rwx on a directory)"
)


def denied(cause, top, then, path, marker="The directory"):
    """How a refusal a permission bit caused ends (#104): steward's cause and whole step, then the path a
    lane's names chose, behind its fixed marker (#311)."""
    return f"{cause}; make {top}{RESTORE}{then}. {marker}: {path}\n"


@pytest.mark.parametrize("place", ["local", "local/worktrees", "tree", ".git", ".git/worktrees", "gitdir"])
def test_no_removal_follows_a_link_a_lane_made_on_the_way_to_its_tree_or_git_directory(lab, place):
    # A lane may make a directory on the way from the root to its tree or its git directory, or either of
    # those, a link into another repository, which steward's git and every removal of its tree by name would
    # follow, git's, Orca's and a person's (#176). Steward looks for one from the root down before it reads
    # through one, so the retire refuses, naming the link, though the tree holds work and git keeps it locked
    # there, until the owner clears it; and a person who follows the by-hand words deletes nothing there, a
    # link at the tree or its git directory deleted alone. What the link leads to is untouched, byte for byte.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")  # its supervisor's last write under local/, which a row moves
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    named = {"tree": worktree, "gitdir": gitdir, ".git": lab.source / ".git", ".git/worktrees": gitdir.parent}
    at, other = named.get(place, lab.root / place), lab.tmp / "other"
    # A git directory with its repository's refs and objects, so git reads the tree there
    copied = lab.source / ".git" if place in (".git/worktrees", "gitdir") else at
    shutil.copytree(copied, other, symlinks=True)
    shutil.rmtree(at)
    at.symlink_to(other / at.relative_to(copied))
    (gitdir / "locked").write_text("")
    (worktree / "notes.txt").write_text("edit\n")
    led = [Path(os.path.realpath(path)) for path in (worktree, gitdir, lab.source / ".git")]
    files = (path for base in led for path in base.rglob("*") if path.is_file())
    held = {path: path.read_bytes() for path in files if path.is_relative_to(other)}
    kept = steward("lane", "retire", lane, cwd=lab.root)
    link = f"{at} is a link{FOUND}"
    assert kept.returncode == 1 and link in kept.stderr, kept.stderr
    assert removed_as_told("".join(lanework.by_hand(launch, [], []))) == (place in ("tree", "gitdir"))
    assert {path: path.read_bytes() for path in held} == held
    assert lab.status(lane) == "stopped"


@pytest.mark.parametrize(
    ("place", "when"),
    [
        ("tree", "deleting"),
        ("local/worktrees", "deleting"),
        (".git/worktrees", "deleting"),
        (".git/worktrees", "checked"),
    ],
)
def test_a_removal_deletes_nothing_through_a_link_swapped_in_after_its_check(
    lab, monkeypatch, capsys, place, when
):
    # A process the lane left may swap the tree, or a directory above it or its git directory, for a link
    # once the retire's check (`followed`) found none: the removal looks for one before it deletes anything,
    # so both the tree and its git directory stay. One swapped in after that too: the removal, steward's
    # own, opens each directory in the one above it from / down, so it deletes nothing through the link,
    # where `git worktree remove` deleted what the link leads to, though on the git directory's side the
    # tree is gone. Either way the retire refuses in one line, naming the link and its remedy. What the link
    # leads to, a copy whose `.git` and `gitdir` still name each other, as git checks before it deletes, is
    # untouched, byte for byte (#214).
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")  # its supervisor's last write under local/, which a row moves
    launch = lanerecord.owned(lab.root, lane)
    tree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    at = {"tree": tree, "local/worktrees": tree.parent, ".git/worktrees": gitdir.parent}[place]
    other, check, delete, held = lab.tmp / "other", linkcheck.followed, filesystem.delete, {}

    def swap():
        shutil.copytree(at, other, symlinks=True)
        shutil.rmtree(at)
        at.symlink_to(other)
        held.update({path: path.read_bytes() for path in other.rglob("*") if path.is_file()})

    def checked(record, *args, **kwargs):
        cause = check(record, *args, **kwargs)
        if kwargs.get(
            "registrations"
        ):  # the retire's check, the last before the removal (`laneremove.remove`)
            swap()
        return cause

    def deleting(path):
        if not held:  # the removal's first deletion, once its own look found no link
            swap()
        delete(path)

    monkeypatch.setattr(
        *((linkcheck, "followed", checked) if when == "checked" else (filesystem, "delete", deleting))
    )
    monkeypatch.chdir(lab.root)
    code = cli.main(["lane", "retire", lane])
    assert held and {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held
    assert gitdir.is_dir() and (tree / ".git").exists() == (place != ".git/worktrees" or when == "checked")
    (refused,) = capsys.readouterr().err.splitlines()
    assert f"{at} is a link{FOUND}; clear that, then retire the lane" in refused
    assert code == 1 and lab.status(lane) == "stopped"


@pytest.mark.parametrize(
    "layout",
    [
        "local",
        "src/app",
        "apart",
        "local, re-pointed",
        "local, legacy",
        "local, legacy, linked",
        "local, legacy, worktrees linked",
    ],
)
def test_a_retire_trusts_the_links_and_git_directory_its_lanes_start_found(lab, layout):
    # An owner may link the root's local/ or src/<repo> elsewhere, or clone with its git directory apart, so
    # the lane's tree or git directory lies outside the root: there at the lane's start, that is trusted, and
    # a clean lane that is done retires, its tree removed. An owner's link a lane re-points later would lead
    # the removal elsewhere: the retire refuses, naming where, and what it leads to is untouched (#176). A
    # lane an older steward started has no `resolved`: the owner's link is trusted as it is now, and a link
    # the lane made at its tree or at local/worktrees is refused.
    if layout == "apart":
        shutil.rmtree(lab.source)
        clone = ["clone", "--quiet", f"--separate-git-dir={lab.tmp}/app-git", f"file://{lab.origin}"]
        git(*clone, str(lab.source), cwd=lab.tmp)
        git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    else:
        linked, owners = lab.root / layout.partition(",")[0], lab.tmp / "owners"
        (owners / linked.name).mkdir(parents=True)
        with contextlib.suppress(FileNotFoundError):  # local/, made at the first start
            linked.rename(owners / linked.name)
        linked.symlink_to(owners / linked.name)
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")  # its supervisor's last write under local/, which a row copies (#190)
    tree = Path(os.path.realpath(lanerecord.owned(lab.root, lane)["worktree"]))
    if "legacy" in layout:
        lanerecord.update_record(lab.root, lane, resolved=None)
    other = copy = lab.tmp / "other"  # the copy of the tree a lane's link leads to
    if layout.endswith("re-pointed"):
        shutil.copytree(owners / "local", other, symlinks=True)
        linked.unlink()
        linked.symlink_to(other)
        copy = other / "worktrees" / lane
        refusal = f"leads elsewhere than to {tree}, as at its start; clear that, then retire the lane. "
        refusal += f"It leads to: {copy}\n"
    elif layout.endswith("linked"):
        at = tree.parent if "worktrees" in layout else tree
        shutil.copytree(at, other, symlinks=True)
        shutil.rmtree(at)
        at.symlink_to(other)
        refusal = f"{at} is a link{FOUND}"
    held = {path: path.read_bytes() for path in copy.rglob("*") if path.is_file()}
    retired = steward("lane", "retire", lane, cwd=lab.root)
    if held:
        assert retired.returncode == 1 and refusal in retired.stderr, retired.stderr
        assert {path: path.read_bytes() for path in held} == held
        assert lab.status(lane) == "stopped"
    else:
        assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
        assert tree.parent.is_dir() and not tree.exists()


@pytest.mark.parametrize("place", ["local/git", "local/git/app", "src/app, re-pointed"])
def test_a_retire_runs_no_git_in_the_source_or_its_common_directory_through_a_lanes_link(lab, place):
    # The removal's `git worktree remove`, as Orca's `worktree rm`, runs in src/app, and every git of
    # steward's on the lane's repository against steward's own common directory local/git/app (#187): a link
    # a lane made at local/git or local/git/app, or an owner's link at src/app it re-points, would lead that
    # git into another repository. The retire refuses, naming where, and what it leads to is untouched.
    if "re-pointed" in place:
        (lab.tmp / "owners").mkdir()
        lab.source.rename(lab.tmp / "owners" / "app")
        lab.source.symlink_to(lab.tmp / "owners" / "app")
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")  # its supervisor's last write under local/, which a row moves
    at, other = lab.root / place.partition(",")[0], lab.tmp / "other"
    shutil.copytree(at, other, symlinks=True)
    at.unlink() if at.is_symlink() else shutil.rmtree(at)
    at.symlink_to(other)
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    kept = steward("lane", "retire", lane, cwd=lab.root)
    told = f"{at} leads elsewhere than to " if "re-pointed" in place else f"{at} is a link{FOUND}"
    assert kept.returncode == 1 and told in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
    assert "re-pointed" not in place or kept.stderr.endswith(f". It leads to: {other}\n"), kept.stderr
    assert {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held
    assert lab.status(lane) == "stopped"


@pytest.mark.parametrize(
    "place",
    [
        "created",
        "fast-forwarded",
        "fetched",
        "fetched, through refs/remotes",
        "fetched, through objects/<xx>",
        "fetched, through objects/pack",
    ],
)
def test_a_start_writes_no_ref_nor_reflog_through_a_lanes_link_in_the_repository(lab, place):
    # A lane may make a link in the repository's common directory src/app/.git, whose objects, refs and
    # reflogs a sandboxed lane writes (`git_dirs`): the start's git, as the owner, would append a reflog line
    # through it (#194), to the branch `worktree add -b` creates or `update-ref` fast-forwards, or to origin's
    # branch its fetch moves, or write that ref, or the objects it fetches, loose or packed, through a link on
    # their way (#187). The start refuses in one line before that git runs, and what the link leads to is
    # untouched, byte for byte, with nothing added.
    common, other = Path(os.path.realpath(lab.source / ".git")), Path(os.path.realpath(lab.tmp)) / "other"
    start = ("--kind", "author", "--branch", "steward/next")
    if place == "fast-forwarded":  # a local branch behind origin's feature
        git("branch", "steward/next", "origin/main", cwd=lab.source)
        start += ("--base", "feature")
    elif place.startswith("fetched"):  # so the fetch moves origin/main
        moved = git("commit-tree", "-p", "origin/main", "-m", "moved", "origin/main^{tree}", cwd=lab.seed)
        git("push", "--quiet", "origin", f"{moved}:refs/heads/main", cwd=lab.seed)
    if "through" in place:  # a directory the fetch writes into: the moved commit's fanout one, or a pack's
        at = common / place.partition("through ")[2].replace("<xx>", moved[:2])
        at.mkdir(exist_ok=True)
        shutil.copytree(at, other / at.name, symlinks=True)
        shutil.rmtree(at)
        at.symlink_to(other / at.name)
    else:
        branch = "remotes/origin/main" if place == "fetched" else "heads/steward/next"
        at = common / "logs" / "refs" / branch
        other.mkdir()
        (other / "victim").write_text("victim\n")
        at.parent.mkdir(parents=True, exist_ok=True)
        at.unlink(missing_ok=True)
        at.symlink_to(other / "victim")
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    kept = lab.start(*start)
    told = f"{common} holds a link{FOUND}. The link: {at}"  # behind its marker: a ref's reflog (#318)
    if "through" in place:  # a link the walk of the store finds, its path behind the marker (#318)
        told = f"{common / at.relative_to(common).parts[0]} holds a link{FOUND}. The link: {at}"
    assert kept.returncode == 1 and told in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
    assert {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held


@pytest.mark.parametrize(
    "place", ["local/git/app/refs", "local/git/app/refs, hop", "src/app", "src/app, swapped", "src/app/.git"]
)
def test_a_start_runs_no_git_in_another_repository_than_the_one_stewards_links_lead_to(lab, place):
    # Steward's own common directory local/git/app links into the repository src/app/.git leads to
    # (`own_common`): one of those links a lane re-points, or points at a link of its own beside the entry,
    # leading to it for now (#228), an owner's link at src/app a lane re-points, a link to another repository
    # a lane swaps in for a plain src/app, which steward's links lead through (#228), or a `.git` file
    # (`--separate-git-dir`) a lane rewrites would lead the start's git, which writes refs and the branch's
    # config, into another repository (#187). The start refuses in one line, naming what
    # disagrees, each path a link or `.git` gave marked as not steward's, so a secret-shaped one is withheld
    # alone; once the repository moved, as the owner may move it too, with the remedy in words. The other
    # repository is untouched.
    own, other = lab.root / "local" / "git" / "app", lab.tmp / GITHUB_TOKEN / "app"
    if place == "src/app":
        (lab.tmp / "owners").mkdir()
        lab.source.rename(lab.tmp / "owners" / "app")
        lab.source.symlink_to(lab.tmp / "owners" / "app")
    elif place == "src/app/.git":
        shutil.rmtree(lab.source)
        clone = ["clone", "--quiet", f"--separate-git-dir={lab.tmp}/app-git", f"file://{lab.origin}"]
        git(*clone, str(lab.source), cwd=lab.tmp)
        git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    owngit.own_common(lab.source)  # as a first start makes it
    moved = f"{lab.source / '.git'} leads elsewhere than the links of {own} do: "
    remedy = (
        "if its owner moved it, check that no lane of app is live and that no directory above "
        f"{own}, from / down, is a link, then delete {own} with all it holds, a link there alone, never "
        "what it leads to; steward makes it again. It leads to: withheld"
    )
    if place == "local/git/app/refs":
        shutil.copytree(os.path.realpath(lab.source / ".git"), other, symlinks=True)
        (own / "refs").unlink()
        (own / "refs").symlink_to(other / "refs")
        told = f"{own / 'refs'} leads elsewhere than where {lab.source / '.git'} leads. It leads to: withheld"
    elif place == "local/git/app/refs, hop":
        (hop := Path(os.path.realpath(lab.source / ".git"), GITHUB_TOKEN)).symlink_to("refs")
        (own / "refs").unlink()
        (own / "refs").symlink_to(hop)
        told = f"{own / 'refs'} leads elsewhere than where {lab.source / '.git'} leads. It leads to: withheld"
    elif place in ("src/app", "src/app, swapped"):
        shutil.copytree(os.path.realpath(lab.source), other, symlinks=True)
        lab.source.rename(lab.tmp / "moved") if place.endswith("swapped") else lab.source.unlink()
        lab.source.symlink_to(other)
        told = moved + remedy
    else:
        shutil.copytree(lab.tmp / "app-git", other, symlinks=True)
        (lab.source / ".git").write_text(f"gitdir: {other}\n")
        told = moved + remedy
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    kept = lab.start("--kind", "author")
    assert kept.returncode == 1 and kept.stderr == f"steward lane start: {WITHHELD}{told}\n", kept.stderr
    assert {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held


def test_a_stopped_lane_leaves_the_remedy_for_a_moved_repository_open_and_keeps_its_work(lab):
    # The owner moved app's git directory (`--separate-git-dir`) while a lane of app that has exited holds
    # work in its tree: its retire stops it and refuses with the remedy, which only a live lane blocks, as
    # `local/git/app` holds no lane's work. Followed, the next retire names the work and keeps the tree, and
    # once the owner removes the tree by hand, as that refusal says, retires the lane; a start makes
    # `local/git/app` again (#429).
    lab.set_behaviour("echo draft > notes.txt")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    own, notes = lab.root / "local" / "git" / "app", Path(worktree_of(lab, lane), "notes.txt")
    (lab.source / ".git").rename(lab.tmp / "app-git")
    (lab.source / ".git").write_text(f"gitdir: {lab.tmp / 'app-git'}\n")
    refused = steward("lane", "retire", lane, cwd=lab.root)
    remedy = f"check that no lane of app is live and that no directory above {own}, from / down, is a link"
    assert refused.returncode == 1 and remedy in refused.stderr, refused.stderr
    assert lab.status(lane) == "stopped"
    shutil.rmtree(own)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and "its removal deletes the work there" in kept.stderr, kept.stderr
    assert notes.read_text() == "draft\n"
    shutil.rmtree(notes.parent)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and lab.status(lane) == "retired"
    assert lab.start("--kind", "author").returncode == 0 and own.is_dir()


def test_a_checkout_makes_nothing_through_a_link_at_stewards_common_directory(lab):
    # The checkout makes the shared `worktrees` directory, which git deletes once no tree is left, through
    # steward's own links (`add_worktree`): with local/git/app a link a lane made, to a directory whose
    # `worktrees` link names one outside the repository, it refuses before making that directory (#187).
    owngit.own_common(lab.source)
    own, crafted, outside = lab.root / "local" / "git" / "app", lab.tmp / "crafted", lab.tmp / "outside"
    crafted.mkdir()
    outside.mkdir()
    (crafted / "worktrees").symlink_to(outside / "worktrees")
    shutil.rmtree(own)
    own.symlink_to(crafted)
    target = dispatch.Target(git("rev-parse", "HEAD", cwd=lab.source), None, None, "detached", APP)
    with pytest.raises(refusals.Refused, match=f"is a link{FOUND}"):
        lanetree.add_worktree(lab.source, lab.root / "local" / "worktrees" / "x", target)
    assert not (outside / "worktrees").exists()


@pytest.mark.parametrize("check", ["finds the link", "raises"])
def test_a_refused_checkout_deletes_its_registration_never_through_a_link_swapped_in_meanwhile(
    lab, monkeypatch, check
):
    # A link swapped in at the repository's `worktrees` after the checkout's own check, and before
    # `worktree add`'s, which finds it or raises: the start deletes the registration it was making at its real
    # path (`delete`), so what that link leads to stays, as the refusal says (#277).
    common, elsewhere = Path(os.path.realpath(lab.source / ".git")), lab.tmp / "elsewhere"
    (elsewhere / "x").mkdir(parents=True)
    (elsewhere / "x" / "precious").write_text("kept\n")
    looks = linkcheck.planted

    def transient(source):
        raise RuntimeError("transient")

    def swapped(source, *refs, registrations=False):
        if registrations:  # `worktree add`'s
            (common / "worktrees").rename(lab.tmp / "moved")
            (common / "worktrees").symlink_to(elsewhere)
            if check == "raises":
                monkeypatch.setattr(linkcheck, "real_common", transient)
        return looks(source, *refs, registrations=registrations)

    monkeypatch.setattr(linkcheck, "planted", swapped)
    target = dispatch.Target(git("rev-parse", "HEAD", cwd=lab.source), None, None, "detached", APP)
    with pytest.raises(refusals.Refused) as refused:
        lanetree.add_worktree(lab.source, lab.root / "local" / "worktrees" / "x", target)
    told = {
        "finds the link": f"{common} holds a link{FOUND}. The link: {common / 'worktrees'}",
        "raises": UNCHECKED.format(source=lab.source) + "RuntimeError: transient",
    }
    assert str(refused.value) == told[check]
    assert (elsewhere / "x" / "precious").read_text() == "kept\n"


@pytest.mark.parametrize("at", ["config", "info", "HEAD"])
def test_stewards_own_common_directory_is_refused_unless_as_steward_made_it(lab, at):
    # local/git/app's `config` and `info` are steward's own, the rest its links into the repository
    # (`own_common`): a link a lane made at either, or anything but steward's link in place of one, would
    # lead steward's git elsewhere, and is refused (#187).
    owngit.own_common(lab.source)
    path = lab.root / "local" / "git" / "app" / at
    shutil.rmtree(path) if at == "info" else path.unlink()
    if at == "HEAD":
        path.write_text("ref: refs/heads/main\n")
        told = f"{path} is not the link steward made (Invalid argument)"
    else:
        path.symlink_to(lab.tmp)
        told = f"{path} is a link{FOUND}"
    assert linkcheck.planted(lab.source) == (told,)


@pytest.mark.parametrize("held", ["src/app/.git", "local/git"])
def test_a_first_start_makes_no_common_directory_of_stewards_it_cannot_tie_to_the_repository(lab, held):
    # A first start makes local/git/app (`own_common`) from the repository src/app/.git leads to: with that
    # `.git` a link a lane made, it refuses before making anything there (#187); with local/git no directory,
    # it says it could not make it. Each in one line.
    own = lab.root / "local" / "git" / "app"
    if held == "src/app/.git":
        at = lab.source / ".git"
        at.rename(lab.tmp / "elsewhere")
        at.symlink_to(lab.tmp / "elsewhere")
        told = f"{at} is a link{FOUND}"
    else:
        own.parent.parent.mkdir(exist_ok=True)
        own.parent.write_text("")
        told = f"steward's git directory {own} could not be made: {own.parent} is a link, a FIFO or another"
        told += " file steward did not make: remove it, and steward makes it anew"
    kept = lab.start("--kind", "author")
    assert kept.returncode == 1 and kept.stderr == f"steward lane start: {told}\n", kept.stderr
    assert not os.path.lexists(own)


def test_a_first_start_makes_no_tree_through_a_link_in_place_of_local_worktrees(lab):
    # A start makes the lane's tree in local/worktrees (`prepare`): on main a link a lane put there led the
    # tree, and the record's real path, into the link's target (#227). The start refuses in one line,
    # steward's cause and remedy first and where the link leads behind its marker, and makes nothing there.
    at, other = lab.root / "local" / "worktrees", lab.tmp / "other"
    at.parent.mkdir(exist_ok=True)
    other.mkdir()
    at.symlink_to(other)
    kept = lab.start("--kind", "author")
    told = f"{at} is a link, so steward does not use it: {REMEDY}. It leads to: {other}\n"
    assert kept.returncode == 1 and kept.stderr.endswith(told) and kept.stderr.count("\n") == 1, kept.stderr
    assert list(other.iterdir()) == []
    assert [str(other) in json.dumps(launch) for launch in lanerecord.records(lab.root).values()] == [False]


def test_steward_makes_its_common_directory_through_no_link_swapped_in_after_its_check(lab, monkeypatch):
    # `own_common` makes local/git/app once `common_dir` found no link at local/git (`planted`): on main a
    # link a lane swapped in after that check led steward's config and links into its target (#227). It makes
    # the directory with no link on the way, so that link refuses, and nothing is made there.
    at, other = lab.root / "local" / "git", lab.tmp / "other"
    other.mkdir()
    common_dir = owngit.common_dir

    def swapped(source):
        found = common_dir(source)
        at.parent.mkdir(exist_ok=True)
        at.symlink_to(other)
        return found

    monkeypatch.setattr(owngit, "common_dir", swapped)
    with pytest.raises(refusals.Refusal) as refused:
        owngit.own_common(lab.source)
    assert str(refused.value) == (
        f"steward's git directory {at / 'app'} could not be made: {at} is a link, so steward does not use it:"
        f" {REMEDY}. It leads to: {other}"
    )
    assert list(other.iterdir()) == []


@pytest.mark.parametrize(
    "by, held",
    [
        ("start", "a link"),
        ("retire", "a link"),
        ("start", "a linked registration"),
        ("start", "unreadable"),
        ("start", "an unreadable commondir"),
        ("start", "a secret-named unreadable commondir"),
        ("start", "a step-named unreadable commondir"),
    ],
)
def test_no_git_of_stewards_that_reads_every_trees_registration_follows_a_link_in_one(lab, by, held):
    # A fetch, `worktree add` and `worktree remove`, as Orca's `worktree rm`, read every tree's registration
    # in the repository's common directory (its HEAD, gitdir, rebase and bisect state), and a sandboxed lane
    # writes its own (`git_dirs`): through a link there, or a registration that is one, the start's or the
    # retire's git would read out of the repository. Each refuses in one line, naming the link, before that
    # git runs; and so for a `worktrees` directory steward cannot list, which may hide one. A registration's
    # name is any lane's to choose: a secret-shaped one is withheld alone, never the cause or the remedy, and
    # one that reads as a step shows only after steward's whole step, behind its marker (#311).
    if by == "retire":
        lab.set_behaviour("steward lane done --outcome succeeded --body done")
        lane = lab.started("--kind", "author")
        lab.wait_kind(lane, "lane.exited")
    another = "ghp_" + "A1b2" * 9 if held.startswith("a secret") else "another"  # a stand-in secret
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / another), cwd=lab.source)  # another lane's
    worktrees = Path(os.path.realpath(lab.source / ".git")) / "worktrees"
    if held.startswith("a step-named"):  # renamed by the lane, as git makes no such name
        (worktrees / another).rename(worktrees / AS_STEP)
        another = AS_STEP
    if held == "a link":
        at = worktrees / "another" / "HEAD"
        (lab.tmp / "victim").write_text("ref: refs/heads/victim\n")
        at.unlink()
        at.symlink_to(lab.tmp / "victim")
    elif held == "a linked registration":
        at = worktrees / "another"
        shutil.move(at, lab.tmp / "outside")
        at.symlink_to(lab.tmp / "outside")
    else:  # another lane's bits, which the owner gives back, never a removal, which would end that lane
        if os.geteuid() == 0:
            pytest.skip("root reads any file and lists a mode-300 directory")
        at = worktrees if held == "unreadable" else worktrees / another / "commondir"
        bits = at.stat().st_mode
        at.chmod(0o300 if held == "unreadable" else 0o000)
    try:
        retire = ("lane", "retire", lane) if by == "retire" else ()
        kept = steward(*retire, cwd=lab.root) if retire else lab.start("--kind", "author")
    finally:
        if not at.is_symlink():  # whose target a chmod would change
            at.chmod(bits)
    unread = "the commondir of a tree's registration in {} cannot be read as git reads it (Permission denied)"
    told = {
        "unreadable": f"{worktrees} cannot be read (Permission denied){HIDDEN}; make {worktrees}{RESTORE}\n",
        "an unreadable commondir": denied(unread.format(worktrees), worktrees, "", at, "The file"),
        "a secret-named unreadable commondir": (
            "steward withheld what it did not write, which holds a secret-shaped string (GitHub token): "
            + denied(unread.format("withheld"), "withheld", "", "withheld", "The file")
        ),
        "a step-named unreadable commondir": denied(unread.format(worktrees), worktrees, "", at, "The file"),
    }.get(held, f"{worktrees} holds a link{FOUND}")
    assert kept.returncode == 1 and told in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
    assert "link" not in held or kept.stderr.endswith(f". The link: {at}\n"), kept.stderr


@pytest.fixture
def heap():
    """At most 1 GiB of heap for the row and every git it runs, as on main, which bounds none, so a row that
    fails never takes the host's memory."""
    needs("a heap bound")
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    resource.setrlimit(resource.RLIMIT_DATA, (1 << 30, hard))
    yield
    resource.setrlimit(resource.RLIMIT_DATA, (soft, hard))


@pytest.mark.parametrize("by", ["fetch", "worktree list", "rev-parse"])
def test_no_git_of_stewards_reads_a_ref_a_lane_linked_to_a_device(lab, heap, by):
    # A lane that writes the shared refs and its own registration (`git_dirs`) links a loose ref to /dev/zero
    # and names it as its tree's HEAD: the start's fetch and `worktree list`, which resolve every tree's HEAD,
    # and a rev-parse of that ref by name would read it to its end, taking the host's memory (#216). Each
    # refuses in one line, naming the link, before that git runs.
    owngit.own_common(lab.source)
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "another"), cwd=lab.source)  # another lane's
    common = Path(os.path.realpath(lab.source / ".git"))
    at = common / "refs" / "heads" / "zz"
    at.symlink_to("/dev/zero")
    (common / "worktrees" / "another" / "HEAD").write_text("ref: refs/heads/zz\n")
    url, main = "https://github.com/kulmin/app.git", ("refs/heads/main",)
    run = {
        "fetch": lambda: gitfetch.fetch(lab.source, url, main, ("refs/remotes/origin/main",)),
        "worktree list": lambda: gitfetch._local(lab.source, "x", "main", "main"),
        "rev-parse": lambda: owngit.source_git(lab.source, "rev-parse", "--verify", "refs/heads/zz"),
    }
    with pytest.raises(refusals.Refused) as refused:
        run[by]()
    assert str(refused.value) == f"{common / 'refs'} holds a link{FOUND}. The link: {at}"


def test_a_git_of_stewards_reads_a_file_a_lane_made_endless_within_its_heap_bound(lab, heap):
    # A lane may make its registration's HEAD, no link, a sparse file of any size, which `worktree list`, as
    # every git that resolves each tree's HEAD, reads to its end (#216): that git fails at its heap bound, in
    # one line, never taking the host's memory.
    owngit.own_common(lab.source)
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "another"), cwd=lab.source)
    os.truncate(Path(os.path.realpath(lab.source / ".git")) / "worktrees" / "another" / "HEAD", 256 << 20)
    refused = bounded_call("gitfetch._local(Path(sys.argv[1]), 'x', 'main', 'main')", lab.source)
    assert refused.startswith("Failed: ") and "Out of memory" in refused and "\n" not in refused, refused


def test_a_fetchs_index_pack_runs_on_few_threads_within_the_heap_bound(lab):
    # git gives index-pack half the CPUs, up to 20, and each thread holds a delta base and the object it
    # rebuilds, so a large fetch on a 40-CPU host took 3.6 GiB of heap, past the bound (#230). The owner's
    # pack.threads=20 stands in for that host, and a stack of a 16th of the bound for each thread for what it
    # holds: 20 threads exceed the bound, the 3 of steward's fetch fit. Origin's own pack-objects, which runs
    # here under the bound but at GitHub in use, keeps to one thread.
    needs("a heap bound")
    for n in range(150):  # past fetch.unpackLimit, so index-pack takes them; alike, so they are deltas
        (lab.seed / f"f{n}").write_text(f"{n}\n" + "line of text\n" * 200)
    git("add", ".", cwd=lab.seed)
    git("commit", "--quiet", "-m", "many", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    git("config", "pack.threads", "1", cwd=lab.origin)
    git("config", "--global", "pack.threads", "20", cwd=lab.tmp)
    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    resource.setrlimit(resource.RLIMIT_STACK, (gitrun.GIT_MEMORY // 16, hard))
    try:
        url, main = "https://github.com/kulmin/app.git", ("refs/heads/main",)
        gitfetch.fetch(lab.source, url, main, ("refs/remotes/origin/main",))
    finally:
        resource.setrlimit(resource.RLIMIT_STACK, (soft, hard))
    fetched = git("rev-parse", "refs/remotes/origin/main", cwd=lab.source)
    assert fetched == git("rev-parse", "HEAD", cwd=lab.seed)


def test_a_git_steward_cannot_set_up_refuses_in_one_line(monkeypatch):
    # Steward sets each git's heap bound on itself just before the git starts (`gitrun.bounded`): a failure
    # there other than a host's refusal, as a MemoryError, refuses that git in one line, never a traceback,
    # and the git never starts (#216).
    def failing(which, limits):
        raise MemoryError

    monkeypatch.setattr(resource, "setrlimit", failing)
    with pytest.raises(refusals.Refused) as refused:
        gitrun.git("--version", cwd=Path("/"))
    assert (
        str(refused.value)
        == "git --version could not be set up in /: its heap bound could not be set (MemoryError)"
    )


@pytest.mark.parametrize("start", ["started", "refused"])
def test_a_git_of_stewards_leaves_stewards_own_heap_limit_as_it_was(tmp_path, start):
    # Each git of steward's starts with its heap bound, which steward sets on itself for the start alone
    # (`gitrun.bounded`, #416): once the git has started, or its start was refused, steward's own limit is
    # back, so no later child of steward's, an agent or Orca's CLI, starts with a git's bound.
    needs("a heap bound")
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    resource.setrlimit(resource.RLIMIT_DATA, (gitrun.GIT_MEMORY * 2, hard))
    try:
        if start == "started":
            assert gitrun.git("--version", cwd=Path("/")).startswith("git version ")
        else:
            with pytest.raises(refusals.Refused, match="could not run in"):
                gitrun.git("--version", cwd=tmp_path / "gone")
        assert resource.getrlimit(resource.RLIMIT_DATA) == (gitrun.GIT_MEMORY * 2, hard)
    finally:
        resource.setrlimit(resource.RLIMIT_DATA, (soft, hard))


@pytest.mark.parametrize(
    "place",
    [
        "refs/heads/planted",
        "refs/heads/x",
        "a loose object",
        "a pack's index",
        "reftable/tables.list",
        "objects/info/alternates",
        "a registration's commondir",
        "a commondir through a link",
        "refs past the bound",
        "refs past the depth bound",
    ],
)
def test_no_git_of_stewards_reads_through_what_a_lane_planted_where_every_git_reads(lab, monkeypatch, place):
    # Every git of steward's reads the shared refs, reftable and objects, which a sandboxed lane writes
    # (`git_dirs`), and a git that resolves every tree's HEAD, as `worktree list`, reads each registration's
    # `commondir`: through a link a lane made there, to a directory or a file, an `alternates` file naming
    # other object stores, or a `commondir` leading to another common directory or through a link, it would
    # read out of the repository (#216). It refuses in one line before it runs, and so past the walk's bound,
    # each refusal of what the owner may have made with its remedy in words.
    owngit.own_common(lab.source)
    common, outside = Path(os.path.realpath(lab.source / ".git")), lab.tmp / "outside"
    outside.mkdir()
    (outside / "file").write_text("ref: refs/heads/main\n")
    # each link's path behind its marker, the last part: its name a lane's, not steward's (#318)
    told, remedy, marked = f"{common / place.split('/')[0]} holds a link{FOUND}", "", ". The link: {at}"
    if place == "refs/heads/planted":
        at = common / place
        at.symlink_to(outside)
    elif place in ("refs/heads/x", "reftable/tables.list"):
        at = common / place
        at.parent.mkdir(exist_ok=True)
        at.symlink_to(outside / "file")
    elif place in ("a loose object", "a pack's index"):
        at = (
            common
            / "objects"
            / ("ab/" + "c" * 38 if place == "a loose object" else f"pack/pack-{'c' * 40}.idx")
        )
        at.parent.mkdir(exist_ok=True)
        at.symlink_to(outside / "file")
        told = f"{common / 'objects'} holds a link{FOUND}"
    elif place == "objects/info/alternates":
        at = common / place
        at.parent.mkdir(exist_ok=True)
        at.write_text(f"{outside}\n")
        told, marked = "{at} names other object stores, so steward uses none", ""
        remedy = (
            "check that no lane of app is live and that objects and objects/info of the repository "
            f"{lab.source} uses are no links, then, whoever made it, copy every object it borrows from them "
            "into that repository, as a full repack does, before deleting objects/info/alternates there, or "
            "the repository is left without them"
        )
    elif place in ("a registration's commondir", "a commondir through a link"):
        git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "another"), cwd=lab.source)
        commondir = common / "worktrees" / "another" / "commondir"
        told = f"the commondir of a tree's registration in {common / 'worktrees'} leads "
        if place == "a registration's commondir":
            at = commondir
            told += "to another common directory than the repository's, so steward uses nothing there"
            marked = ". The file: {at}"
        else:  # to the common directory itself, through a link a lane may re-point
            at = lab.tmp / "link"
            at.symlink_to(common)
            told, marked = f"{told}through a link{FOUND}", f". The file: {commondir}. The link: {{at}}"
        commondir.write_text(f"{outside if at == commondir else at}\n")
    elif place == "refs past the bound":
        monkeypatch.setattr(linkcheck, "STORE_ENTRIES", 3)
        at, marked = common / "refs", ""
        told = "{at} holds more than 3 entries, past which steward reads no further" + HIDDEN
        remedy = (
            f"of the repository {lab.source} uses is a link, then pack its loose objects and refs, which "
            "brings all git made there back under the bound"
        )
    else:  # a chain of directories no ref of git's lies in, which packing leaves where it is
        monkeypatch.setattr(linkcheck, "DEEPEST", 64)
        at, marked = common / "refs", ""
        (at / "heads" / ("d" * 70)).mkdir()
        told = (
            "{at} holds a path more than 64 characters below it, past which steward reads no further"
            + HIDDEN
            + ": git makes and opens no path that long, so once no lane is live, deleting what lies that "
            "deep below it loses nothing git reads"
        )
    with pytest.raises(refusals.Refused) as refused:
        gitfetch._local(lab.source, "x", "main", "main")
    said = str(refused.value)
    assert said.startswith(told.format(at=at)) and remedy in said and "\n" not in said, said
    assert said.endswith(marked.format(at=at)), said


@pytest.mark.parametrize("entry", ["an absolute commondir", "a file in worktrees"])
def test_a_registration_git_reads_as_the_repositorys_own_is_never_refused(lab, entry):
    # A tree a libgit2 tool made (GitKraken, gitui) names the common directory by its absolute path, with a
    # trailing slash, and a file among the registrations, such as a `.DS_Store`, git ignores: git reads the
    # repository's own refs for each, so `worktree list`, as every git that reads every registration, runs.
    owngit.own_common(lab.source)
    common = Path(os.path.realpath(lab.source / ".git"))
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "another"), cwd=lab.source)
    if entry == "an absolute commondir":
        (common / "worktrees" / "another" / "commondir").write_text(f"{common}/\n")
    else:
        (common / "worktrees" / ".DS_Store").write_bytes(b"\0")
    assert gitfetch._local(lab.source, "x", "main", "main") is None


@pytest.mark.parametrize("site", ["new branch", "parked branch", "local branch", "park"])
def test_a_remote_ref_a_lane_rewrites_after_the_fetch_steers_no_start_and_no_park(lab, monkeypatch, site):
    # A lane writes the shared repository's refs (`lanetree.git_dirs`): one that resets a remote-tracking ref
    # as soon as steward's fetch moved it would steer what is decided from that ref, so each decision takes
    # origin's SHA from the fetch itself (#450): the commit a new branch starts at, the head a parked lane's
    # branch must still be at, whether a local branch holds commits origin lacks, and whether origin holds a
    # parked lane's HEAD.
    url, repo = "https://github.com/kulmin/app.git", types.SimpleNamespace(default_branch="main")
    main, feature = (git("rev-parse", f"origin/{each}", cwd=lab.source) for each in ("main", "feature"))
    unpushed = git("commit-tree", "main^{tree}", "-p", "main", "-m", "local", cwd=lab.source)
    forged = {"new branch": feature, "parked branch": main, "local branch": unpushed, "park": unpushed}[site]
    fetch = gitfetch.fetch

    def rewritten(source, url, remote, ref, *rest, **named):
        tip = fetch(source, url, remote, ref, *rest, **named)
        git("update-ref", "".join(ref), forged, cwd=source)
        return tip

    monkeypatch.setattr(gitfetch, "fetch", rewritten)
    start = functools.partial(
        gitfetch.resolve_target, lab.source, repo, url, kind="author", pr=None, head=None, base=None
    )
    if site == "new branch":
        assert start(branch="x").sha == main
    elif site == "parked branch":
        assert start(branch="feature", at=feature).sha == feature
    elif site == "local branch":
        git("branch", "x", unpushed, cwd=lab.source)
        with pytest.raises(refusals.Refusal) as refused:
            start(branch="x")
        assert str(refused.value).startswith("the local branch has commits that origin's branch lacks")
    else:
        launch = {"repo": "app", "branch": "feature", "worktree": "w", "slug": "kulmin/app"}
        tip, refusal = laneretire._on_branch(lab.root, "lane_x", launch, unpushed)
        assert (tip, "it does not; push its HEAD there" in "".join(refusal)) == (None, True)


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-600 directory")
def test_a_source_steward_cannot_search_is_refused_in_one_line(lab):
    # Python 3.11's `Path.exists` and `Path.is_dir` raise on a path they cannot search: the start's own check
    # of src/app, and the one before every git of steward's there, a retire's and a watcher's too
    # (`followed`), each say why instead, and never raise (#187). A `.git` that may be there is never told
    # to be replaced by a clone, as one that is absent is (`owngit.repository`, before every `common_dir`).
    owngit.own_common(lab.source)
    lab.source.chmod(0o600)
    try:
        kept = lab.start("--kind", "author")
        cause = linkcheck.planted(lab.source)
    finally:
        lab.source.chmod(0o755)
    unread = f"{lab.source / '.git'} cannot be read as git reads it (Permission denied)"
    assert kept.returncode == 1 and kept.stderr == f"steward lane start: {unread}\n", kept.stderr
    assert cause == (unread,)


UNREAD = "{dot} cannot be read as git reads it "
UNCHECKED = (
    "steward cannot tell whether a link is in {source}'s git, so it touches nothing through one. The error: "
)


@pytest.mark.parametrize(
    "where, value, told",
    [
        (".git", b"gitdir: <it>" + bytes(1) + b"more\n", UNCHECKED + "ValueError: "),
        (".git", b"gitdir: \n", UNREAD + "(the git directory it names is empty)"),
        (".git", b"nothing\n", UNREAD + "(it names no git directory)"),
        ("commondir", b"." + bytes(1) + b"more\n", UNCHECKED + "ValueError: "),
        ("commondir", b"a/" * 2049, UNREAD + "(the commondir there is over 4,096 bytes)"),
        ("commondir", b"<chain>\n", ""),
    ],
    ids=[
        *("gitdir with a NUL", "gitdir empty", "no gitdir", "commondir with a NUL", "commondir over-long"),
        "commondir through a chain of links",
    ],
)
def test_a_git_file_steward_cannot_use_is_refused_in_one_line(lab, where, value, told):
    # src/app/.git as a file (`--separate-git-dir`) names the git directory, and its `commondir` the common
    # one (`linkcheck.real_common`): either a lane may rewrite. A value git cannot use, empty or over
    # PATH_MAX, is refused in one line, before any git of steward's runs there, and so is one that makes
    # Python raise: a NUL byte, on which `os` raises ValueError, or a chain of links past the recursion limit,
    # which Python 3.11's `realpath` recurses through, each said by `planted`'s own boundary; a retire's and a
    # watcher's check never raises either (`followed`).
    shutil.rmtree(lab.source)
    gitdir = lab.tmp / "app-git"
    clone = ["clone", "--quiet", f"--separate-git-dir={gitdir}", f"file://{lab.origin}"]
    git(*clone, str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    owngit.own_common(lab.source)  # as a first start makes it
    if value == b"<chain>\n":
        (lab.tmp / "chain").mkdir()
        value = os.fsencode(chained(lab.tmp / "chain", lab.tmp)) + b"\n"
    at = lab.source / ".git" if where == ".git" else gitdir / "commondir"
    at.write_bytes(value.replace(b"<it>", os.fsencode(gitdir)))
    told = told.format(dot=lab.source / ".git", source=lab.source)
    kept = lab.start("--kind", "author")
    assert kept.returncode == 1 and kept.stderr.startswith(f"steward lane start: {told}"), kept.stderr
    assert kept.stderr.count("\n") == 1, kept.stderr
    cause = linkcheck.planted(lab.source)
    assert "".join(cause).startswith(told) and "\n" not in "".join(cause), cause


class Injected(Exception):
    """Any exception a link check's body may raise, from any helper."""


@pytest.mark.parametrize("raised", [Injected, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("check, helper", [("planted", "real_common"), ("followed", "resolved")])
def test_a_link_check_refuses_in_one_line_whatever_it_raises(tmp_path, monkeypatch, check, helper, raised):
    # `planted` and `followed`, before every git of steward's in a lane's repository and its tree, never
    # raise on any input and any Python (#187): whatever their body raises is their one line of refusal, the
    # exception's class and message as what steward did not write, so a start, retire, resume or watcher
    # names it and never dies in a traceback; Ctrl-C and an exit still stop steward.
    source = tmp_path / "src" / "app"
    (source / ".git").mkdir(parents=True)
    (tmp_path / "local" / "git" / "app").mkdir(parents=True)

    def fail(*_):
        raise raised("injected")

    monkeypatch.setattr(linkcheck if check == "planted" else dispatch, helper, fail)
    run = (
        (lambda: linkcheck.planted(source))
        if check == "planted"
        else (lambda: linkcheck.followed({"worktree": str(tmp_path / "local" / "worktrees" / "lane")}))
    )
    if raised is not Injected:
        with pytest.raises(raised):
            run()
        return
    said, marker, why = run()
    assert said == (
        f"steward cannot tell whether a link is in {source}'s git, so it touches nothing through one"
        if check == "planted"
        else "steward cannot tell whether the tree leads through a link, so it touches nothing through one"
    )
    assert marker == ". The error: " and why == "Injected: injected" and isinstance(why, refusals.Written)


@pytest.mark.parametrize(
    "record",
    [
        *("a NUL byte in its repo", "a short worktree path", "a short worktree path alone", "a chain"),
        "an older record's chain to local",
    ],
)
def test_followed_never_raises_on_a_launch_record_steward_reads(tmp_path, record):
    # A hand or a lane may write a launch record under `local/`, which steward reads once it fits `RECORD`
    # (`shapes.stored`): on each such record that made Python raise inside `followed`, a retire, a resume
    # and a watcher's check got a traceback; now each gets one line, or nothing to refuse (#187). An older
    # record's tree, with no `resolved`, resolves past a chain of links Python 3.11 raises on (#222), as
    # `lanework.by_hand` names it too, so the link on its way is named.
    root = Path(os.path.realpath(tmp_path))
    tree = root / "local" / "worktrees" / "lane"
    tree.mkdir(parents=True)
    launch = {"worktree": str(tree), "resolved": str(tree)}
    if record == "a NUL byte in its repo":
        launch |= {"repo": "app" + chr(0), "source": str(root / "src" / "app")}
    elif record == "a short worktree path":
        launch = {"worktree": "/lane", "resolved": "/lane", "repo": "app"}
    elif record == "a short worktree path alone":
        launch = {"worktree": "/lane"}
    elif record == "a chain":
        launch["worktree"] = str(chained(root, tree))
    else:
        launch = {"worktree": str(chained(root, root / "local") / "worktrees" / "lane")}
    assert fits(launch, lanerecord.RECORD)
    cause = linkcheck.followed(launch)
    if record == "an older record's chain to local":  # Python 3.14 resolves it to the tree, which holds none
        assert cause in (None, (f"{root / 'link0'} is a link{FOUND}",)), cause
    else:
        assert cause is None or ("\n" not in "".join(cause) and cause[0].startswith("steward cannot tell")), (
            cause
        )


@pytest.mark.parametrize(
    "place",
    [
        *("local", "local/worktrees", "tree", ".git", ".git/worktrees", "gitdir"),
        *("logs", "logs/HEAD", "owner:local", "owner:src/app"),
        pytest.param(
            "unlisted", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root lists a mode-300 directory")
        ),
    ],
)
def test_a_resume_runs_no_git_through_a_link_a_lane_made_on_the_way_to_its_tree_or_git_directory(lab, place):
    # `git status` may write the stopped lane's index and its checkout the tree and HEAD, through a link a
    # lane made on the way to either, into another repository (#183), and the checkout its reflog line
    # through one inside the git directory, at `logs` or `logs/HEAD`, or behind a directory there steward
    # cannot list: the resume refuses before any git, naming the link, and what it leads to is untouched,
    # byte for byte. An owner's link there at the lane's start is trusted, as a retire trusts it, and the
    # resume takes the lane over.
    if "owner" in place:
        linked, owners = lab.root / place.partition(":")[2], lab.tmp / "owners"
        (owners / linked.name).mkdir(parents=True)
        with contextlib.suppress(FileNotFoundError):  # local/, made at the first start
            linked.rename(owners / linked.name)
        linked.symlink_to(owners / linked.name)
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.exited")  # its supervisor's last write under local/, which a row moves
    resume = ("--kind", "author", "--pr", "7", "--resume", paused)
    if "owner" in place:
        lab.started(*resume)
        assert lab.status(paused) == "stopped" and lanerecord.owned(lab.root, paused).get("resumed_by")
        return
    launch = lanerecord.owned(lab.root, paused)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    named = {"tree": worktree, "gitdir": gitdir, ".git": lab.source / ".git", ".git/worktrees": gitdir.parent}
    named |= {"logs": gitdir / "logs", "logs/HEAD": gitdir / "logs/HEAD", "unlisted": gitdir / "logs/HEAD"}
    at, other = named.get(place, lab.root / place), lab.tmp / "other"
    copied = lab.source / ".git" if at.is_relative_to(lab.source / ".git") and place != ".git" else at
    shutil.copytree(copied, other, symlinks=True)
    shutil.rmtree(at) if at.is_dir() else at.unlink()
    at.symlink_to(other / at.relative_to(copied))
    led = [Path(os.path.realpath(path)) for path in (worktree, gitdir, gitdir / "logs", lab.source / ".git")]
    files = (Path(os.path.realpath(path)) for base in led for path in base.rglob("*") if path.is_file())
    held = {path: path.read_bytes() for path in files if path.is_relative_to(other)}
    if place == "unlisted":  # searchable, as git needs it to open `logs/HEAD`, but not readable
        at.parent.chmod(0o300)
    kept = lab.start(*resume)
    if place == "unlisted":
        at.parent.chmod(0o700)
    inside = place in ("logs", "logs/HEAD")  # a link the walk of the git directory finds
    link = f"{gitdir} holds a link" if inside else f"{at} is a link"
    if place == ".git/worktrees":  # on the way into the common directory, behind its marker (#318)
        link = f" holds a link{FOUND}. The link: {at}\n"
    link = f"cannot be listed (Permission denied){HIDDEN}" if place == "unlisted" else link
    assert kept.returncode == 1 and link in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
    if place == "unlisted":  # its path behind the marker (#311)
        assert kept.stderr.endswith(f". The directory: {at.parent}\n"), kept.stderr
    if inside:  # its path behind the marker (#318)
        assert kept.stderr.endswith(f"; clear that, then resume it. The link: {at}\n"), kept.stderr
    # A link at src/app/.git or in it, which the start's own git would follow first, before the stop
    early = place in (".git", ".git/worktrees")
    assert held and {path: path.read_bytes() for path in held} == held
    assert lab.status(paused) == ("done" if early else "stopped")
    assert not lanerecord.owned(lab.root, paused).get("resumed_by")


FILES_TREE = """\
import os, shutil, signal, sys, time

tree = os.getcwd()


def stopped(number, frame):
    shutil.rmtree(tree)
    open(tree, "w").close()
    os.killpg(0, signal.SIGKILL)


signal.signal(signal.SIGTERM, stopped)
open(sys.argv[1], "w").close()
time.sleep(60)
"""


@pytest.mark.parametrize(
    ("what", "gone"),
    [("gitdir", "deleted"), ("gitdir", "a file"), ("worktree", "a file"), ("worktree", "a file as it stops")],
)
def test_a_resume_refuses_a_lane_whose_tree_or_git_directory_is_gone_naming_that(lab, what, gone):
    # The owner deleted the stopped lane's git directory by hand, or a file is in its place: no chmod brings
    # back its commits, and the refusal says why rather than ask for a readable directory (#183). A file in
    # place of its tree leaves no tree for the resume's checkout, which git would run in the git directory
    # instead, so it refuses as for a tree that is gone (#314), also when its agent puts it there as it stops.
    if gone == "a file as it stops":
        # Its group ignores SIGTERM, as in the bits row, so the agent's handler alone ends it, in the stop.
        agent, ready = lab.tmp / "files-tree.py", lab.tmp / "ready"
        agent.write_text(FILES_TREE)
        lab.set_behaviour(f"exec {shlex.join([sys.executable, str(agent), str(ready)])}\n")
        ignored = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            paused = lab.started("--kind", "author", "--pr", "7")
        finally:
            signal.signal(signal.SIGTERM, ignored)
        lab.wait(ready.exists, "the agent's SIGTERM handler", lane=paused)
        path = Path(lanerecord.owned(lab.root, paused)[what])
    else:
        lab.set_behaviour("steward lane done --outcome succeeded --body done")
        paused = lab.started("--kind", "author", "--pr", "7")
        lab.wait_kind(paused, "lane.done")
        path = Path(lanerecord.owned(lab.root, paused)[what])
        shutil.rmtree(path)
        if gone == "a file":
            path.write_text("a file\n")
    kept = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    said = {
        "gitdir": f"{path} is gone or is not a directory",
        "worktree": f"lane {paused} has no worktree whose commits a lane could take over",
    }[what]
    assert kept.returncode == 1 and said in kept.stderr, kept.stderr
    assert not lanerecord.owned(lab.root, paused).get("resumed_by") and path.is_file() == (gone != "deleted")


@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM], ids=["permission", "macOS privacy"])
def test_a_directory_the_link_check_cannot_list_gives_the_owners_bits_for_a_bit_alone(
    tmp_path, monkeypatch, code
):
    # A directory in a git directory that steward can search but not list may hide a link
    # (`linkcheck.walked`): its refusal gives the owner's bits back as its step only when a permission bit
    # refused the listing. No bit of the owner's clears the EPERM of macOS privacy controls, faked here, so it
    # gets no step (#440).
    gitdir = tmp_path / "gitdir"
    (gitdir / "refs").mkdir(parents=True)
    opened = os.open

    def refused(name, flags, *args, **kwargs):
        if name == "refs":
            raise OSError(code, os.strerror(code), name)  # PermissionError for EACCES and EPERM
        return opened(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", refused)
    told = "".join(linkcheck.walked(str(gitdir)))
    cause = f"{gitdir} or a directory in it cannot be listed ({os.strerror(code)}){HIDDEN}"
    step = f"; make {gitdir}{RESTORE}" if code == errno.EACCES else ""
    assert told == f"{cause}{step}. The directory: {gitdir / 'refs'}"


def test_the_link_check_reads_a_git_directory_nested_past_the_recursion_limit(tmp_path):
    # A lane may nest directories in its git directory deeper than Python's recursion limit, which a walk
    # that recurses per level (`os.walk` on 3.11) raises on, out of every retire, resume and watch tick
    # (#183): the check reads to the bottom, finding no link there, then the one a lane put there.
    needs("paths past 1024 bytes")
    real = Path(os.path.realpath(tmp_path))
    worktree, gitdir = real / "local/worktrees/lane_deep", real / "gitdir"
    worktree.mkdir(parents=True)
    deepest = gitdir
    gitdir.mkdir()
    try:
        for _ in range(sys.getrecursionlimit() + 100):  # one level at a time: `makedirs` recurses too
            deepest /= "a"
            deepest.mkdir()
        launch = {"worktree": str(worktree), "resolved": str(worktree), "gitdir": str(gitdir)}
        assert linkcheck.followed(launch) is None
        (deepest / "HEAD").symlink_to(tmp_path)
        assert linkcheck.followed(launch) == (
            str(gitdir),
            f" holds a link{FOUND}",
            ". The link: ",
            str(deepest / "HEAD"),
        )
    finally:  # bottom up, as pytest's own cleanup recurses on 3.11
        (deepest / "HEAD").unlink(missing_ok=True)
        while deepest != gitdir:
            deepest.rmdir()
            deepest = deepest.parent


@pytest.mark.parametrize(("past", "by"), [("entries", "retire"), ("depth", "resume")])
def test_a_retire_or_resume_refuses_in_one_line_a_git_directory_past_the_walks_bound(lab, past, by):
    # A lane may fill its git directory with more entries, or a deeper chain, than any real one holds, which
    # the link check before every git of steward's there would read to its end, its memory growing with the
    # square of the depth (#197): it stops at its bound, and the retire or resume refuses in one line,
    # naming the bound, never a path of the lane's.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    filled = Path(lanerecord.owned(lab.root, lane)["gitdir"]) / "filled"
    filled.mkdir()
    try:
        if past == "entries":
            for name in range(10_001):
                (filled / str(name)).touch()
        else:  # a path longer than any lookup by name takes, so made one level at a time
            fd = os.open(filled, os.O_RDONLY)
            for _ in range(2100):
                os.mkdir("a", dir_fd=fd)
                fd, above = os.open("a", os.O_RDONLY, dir_fd=fd), fd
                os.close(above)
            os.close(fd)
        if by == "retire":
            kept = steward("lane", "retire", lane, cwd=lab.root)
        else:
            kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
    finally:  # `rm` walks as deep as a lane makes a chain
        subprocess.run(["rm", "-rf", str(filled)], check=True)
    bound = "more than 10,000 entries" if past == "entries" else "a path more than 4,096 characters below it"
    assert kept.returncode == 1 and kept.stderr.count("\n") == 1, kept.stderr
    # the retire's walk of every tree's registration names their directory, and the lane's behind its marker
    held, marked = (
        (filled.parent.parent, f". The directory: {filled.parent}\n")
        if by == "retire"
        else (filled.parent, "")
    )
    assert f"{held} holds {bound}, past which steward reads no further" in kept.stderr
    assert kept.stderr.endswith(marked), kept.stderr


MODULES = '"$(git rev-parse --git-dir)/modules"'
GOOGLE, AWS = "AIza" + "b" * 35, "AKIA" + "C" * 16
# Shaped like keys the event log refuses, the second and third each guarded by the one before it
TOKEN = GOOGLE + AWS + GOOGLE
# A hand-written index, its gitlink xy/lib in place of the gitlinks it names, as git never writes them
FORGED = """python3 -c 'import hashlib, sys
index, names = open(sys.argv[1], "rb").read()[:-20], [name.encode() for name in sys.argv[2:]]
at = index.index(b"xy/lib\\0")  # its entry: 62 bytes, the name (its length in the flags), 1 to 8 NULs
flags = int.from_bytes(index[at - 2 : at]) & 0xF000
entries = b"".join(
    index[at - 62 : at - 2] + (flags | len(name)).to_bytes(2) + name + bytes(8 - (62 + len(name)) % 8)
    for name in names
)
count = int.from_bytes(index[8:12]) + len(names) - 1
index = index[:8] + count.to_bytes(4) + index[12 : at - 62] + entries + index[at + 10 :]
open(sys.argv[1], "wb").write(index + hashlib.sha1(index).digest())' "$(git rev-parse --git-path index)" """
# An index extension git does not know, as a lane may write one, its name with Latin-1's é
UNKNOWN = """python3 -c 'import hashlib, sys
index = open(sys.argv[1], "rb").read()[:-20] + b"\\xe9abc" + bytes(4)
open(sys.argv[1], "wb").write(index + hashlib.sha1(index).digest())' "$(git rev-parse --git-path index)" """
DETACHED = "git checkout --quiet --detach; git commit --quiet --allow-empty -m mine; echo mine > notes"


@pytest.mark.parametrize("project", ["my pro'j $x"], indirect=True)  # a root a pasted command must quote
@pytest.mark.parametrize(
    ("stop", "path", "checkout", "work", "named"),
    [
        # checked, but its commits cannot be: its URL names no GitHub repo
        (
            "retire",
            "lib",
            True,
            "echo edit > lib/lib.txt",
            "work in a submodule (uncommitted changes; commits steward could not check",
        ),
        # what the step deletes besides, named first: a commit only its HEAD holds, and a new file
        (
            "retire",
            "lib",
            True,
            DETACHED,
            "the work there (uncommitted changes, work in a submodule (commits steward could not check, as "
            "its URL in HEAD's .gitmodules names no GitHub repo), 1 commits not pushed, at HEAD ",
        ),
        (
            "retire",
            "lib",
            True,
            "echo edit > lib/lib.txt; git -C lib stash -q; git submodule --quiet deinit --force lib",
            "/modules (lib)",
        ),
        ("retire", "lib", False, "echo edit > lib/notes.txt", "empty directories (lib)"),
        (
            "retire",
            "lib",
            True,
            # a link where git keeps them, out of the tree: no git runs while there (#183), deleted alone
            f'git submodule --quiet deinit --force lib; rm -rf {MODULES}; ln -s "$OUT" {MODULES}',
            f"/worktrees holds a link{FOUND}; clear that, then retire the lane. The link: ",
        ),
        (
            "retire",
            "lib",
            True,
            # what `rm -rf` alone cannot remove; as root, read and named as it is
            f"git -C lib stash -q; git submodule --quiet deinit --force lib; chmod 000 {MODULES}",
            "/modules",
        ),
        # unreadable, never counted as absent; as root, read as holding files
        ("retire", "a/lib", False, "echo edit > a/lib/notes.txt; chmod 000 a", "(a/lib)"),
        ("retire", "lib", False, f"for i in $(seq 12); do mkdir -p {MODULES}/m$i; done", "m7 and 2 more)"),
        ("retire", "lib", False, "rmdir lib; mkfifo lib", "empty directories (lib)"),
        ("retire", "lib", False, "rmdir lib", "empty directories (lib)"),
        # each out of the tree to an empty directory, which never clears it, nor does the one in the tree that
        # dropping the `//` or `..` would reach
        ("retire", "lib", False, 'rm -r lib; mkdir "$OUT/e"; ln -s "$OUT/e" lib', "empty directories (lib)"),
        ("retire", "a/lib", False, 'rm -r a; mkdir -p "$OUT/e/lib"; ln -s "$OUT/e" a', "directories (a/lib)"),
        (
            "retire",
            "xy/lib",
            False,
            FORGED + '"/$OUT/e"; mkdir -p "$OUT/e" "./$OUT/e"',
            "empty directories (//",
        ),
        ("retire", "xy/lib", False, FORGED + "../e; mkdir ../e e", "empty directories (../e)"),
        # Latin-1's é, not valid UTF-8: named readably, never lost to a decoding or crashing the event log
        ("retire", "l\udce9b", True, "true", "lane. The submodule: l\\xe9b"),
        ("retire", "l\udce9b", False, 'echo edit > "$SUB/notes.txt"', "empty directories (l\\xe9b)"),
        ("retire", TOKEN, True, "true", "withheld"),
        # withheld, its git directory still named, with the step that keeps what it holds
        ("retire", TOKEN, True, 'git submodule --quiet deinit --force "$SUB"', "/modules (withheld)"),
        ("retire", "\udce9" + TOKEN, True, "true", "withheld"),  # its escape's last digit right before them
        # nothing in modules: only the held name carries them
        ("retire", "\udce9" + TOKEN, False, 'echo edit > "$SUB/notes.txt"', "withheld"),
        # a key header once a terminal joins its lines
        (
            "retire",
            "xy/lib",
            False,
            FORGED + "\"$(printf '%s\\n%s' -----BEGIN 'PRIVATE KEY-----')\"",
            "withheld",
        ),
        (
            "retire",
            "lib",
            True,
            UNKNOWN,
            "index uses �abc extension",
        ),
        # what git can still read, named, and what it cannot, said so
        ("retire", "lib", True, f"{DETACHED}; {UNKNOWN}", ", 1 commits not pushed, at HEAD "),
        (
            "resume",
            "lib",
            True,
            "echo edit > lib/lib.txt; git -C lib stash -q; git submodule --quiet deinit --force lib",
            "/modules (lib)",
        ),
        ("resume", TOKEN, True, "true", "withheld"),
        (
            "resume",
            "lib",
            True,
            DETACHED,
            "worktree has uncommitted changes, work in a submodule (commits steward could not check",
        ),
    ],
    ids=[
        "checked out",
        "checked out, a commit only its HEAD holds and a new file",
        "deinit'd with a stash",
        "files but never checked out",
        "git directories a link out of the tree",
        "unreadable git directories",
        "under an unreadable directory",
        "more than ten",
        "a pipe for a gitlink",
        "nothing at a gitlink path",
        "a gitlink through a symlink out of the tree",
        "a gitlink under a symlink out of the tree",
        "a gitlink absolute, under //, in a hand-written index",
        "a gitlink through .. in a hand-written index",
        "checked out, its path not UTF-8",
        "files but never checked out, its path not UTF-8",
        "checked out, its path shaped like keys",
        "deinit'd, its name shaped like keys",
        "checked out, its path not UTF-8 and shaped like keys",
        "files but never checked out, its path not UTF-8 and shaped like keys",
        "a gitlink a key header across lines in a hand-written index",
        "unreadable index, its error not UTF-8",
        "unreadable index, a commit only its HEAD holds",
        "resume, deinit'd with a stash",
        "resume, its path shaped like keys",
        "resume, a commit only its HEAD holds and a new file",
    ],
)
def test_retire_and_resume_refuse_a_worktree_with_submodules_until_the_owner_removes_it(
    lab, stop, path, checkout, work, named
):
    # Steward never checks inside a submodule, whose git would read what a lane wrote in its git directory,
    # and retire would delete what it holds with the tree; so the owner inspects the submodules and takes the
    # refusal's steps, and the lane's own retire or resume then removes the tree, through its backend. What
    # no step clears, the refusal says so. Nothing outside the tree is touched.
    if "\udce9" in path:
        needs("names of any bytes", lab.tmp)
    lib, outside = lab.tmp / "lib", lab.tmp / "outside"
    git("init", "--quiet", str(lib), cwd=lab.tmp)
    (lib / "lib.txt").write_text("lib\n")
    git("add", ".", cwd=lib)
    git("commit", "--quiet", "-m", "lib", cwd=lib)
    git("-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(lib), path, cwd=lab.seed)
    git("commit", "--quiet", "-m", "lib", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)  # a resume's PR
    if checkout:
        lab.set_behaviour("git -c protocol.file.allow=always submodule update --quiet --init")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = worktree_of(lab, lane)
    (outside / "lib").mkdir(parents=True)
    (outside / "lib" / "f").write_text("not the lane's\n")
    env = {**os.environ, "SUB": path, "OUT": str(outside)}
    try:
        subprocess.run(["sh", "-ec", work], cwd=worktree, check=True, env=env)
        resume = ("--kind", "author", "--pr", "7", "--resume", lane)
        kept = lab.start(*resume) if stop == "resume" else steward("lane", "retire", lane, cwd=lab.root)
        if work.endswith("chmod 000 a") and os.geteuid() != 0:  # its step first (#310), then the rest
            assert kept.stderr.endswith(f"lane again. The directory: {worktree}/a\n"), kept.stderr
            subprocess.run(["chmod", "u+rwx", "a"], cwd=worktree, check=True)
            kept = steward("lane", "retire", lane, cwd=lab.root)
        assert kept.returncode == 1 and named in kept.stderr, kept.stderr
        assert "lane.stopped" in lab.kinds(lane) and os.path.isdir(worktree)
        shown = kept.stderr + json.dumps(lab.events(lane))
        assert GOOGLE not in shown and AWS not in shown, shown
        stopped = [event["data"]["reason"] for event in lab.events(lane) if event["kind"] == "lane.stopped"]
        assert not any(scrub.found(log.shown(text)) for text in [kept.stderr, *stopped]), kept.stderr
        # what the retire would remove with the git directory, the refusal names, or the work a submodule
        # steward checks holds there
        modules = Path(lanerecord.record(lab.root, lane)["gitdir"]) / "modules"
        named_all = all(str(modules) in text for text in [kept.stderr, *stopped])
        assert not os.path.lexists(modules) or named_all or "work in a submodule (" in kept.stderr
        if "which a resume would not carry" in kept.stderr:  # the owner retires the lane instead
            kept = steward("lane", "retire", lane, cwd=lab.root)
            assert kept.returncode == 1 and "work in a submodule (" in kept.stderr, kept.stderr
        # The owner kept what they need, then takes the step, and only that, as its words say
        if kept.stderr.endswith(
            f". The link: {modules}\n"
        ):  # no git runs while it is there (#183): deleted alone
            modules.unlink()
        else:
            assert removed_as_told(kept.stderr)
        if "retire or resume" in kept.stderr and stop == "resume":
            lab.set_behaviour("exec sleep 60")
            lab.started(*resume)
        retired = steward("lane", "retire", lane, cwd=lab.root)
        assert retired.returncode == 0 and (outside / "lib" / "f").exists(), retired.stderr
    finally:  # a mode-000 directory left behind fails every later run's cleanup of the same basetemp
        subprocess.run(["chmod", "-R", "u+rwx", lab.tmp])


# 200 open PRs on the submodule's GitHub repo, each a head and a merge ref at a commit on no branch
PULLS = """main=$(git -C "$SEED" rev-parse HEAD); n=1
while [ $n -le 200 ]; do
  printf 'commit refs/pull/%s/head\nmark :%s\ncommitter t <t@t> 0 +0000\ndata 0\nfrom %s\n' $n $n $main
  printf 'M 644 inline pr.txt\ndata 7\n%06d\n\n' $n
  printf 'commit refs/pull/%s/merge\ncommitter t <t@t> 0 +0000\ndata 0\nfrom %s\nmerge :%s\n\n' $n $main $n
  n=$((n + 1))
done | git -C "$SEED" fast-import --quiet
git -C "$SEED" push --quiet origin 'refs/pull/*:refs/pull/*'"""

# The submodule cloned again at depth 1, at the commit the tree records, once lib's main moved past it: the
# clone holds main's tip without its history, so no tip reaches the recorded commit (#470). By a file:// URL,
# as a clone by a local path ignores the depth.
SHALLOW = """git -C "$SEED" commit --quiet --allow-empty -m more
git -C "$SEED" push --quiet origin HEAD:main
rm -rf deps/lib "$(git rev-parse --git-dir)/modules/deps/lib" && mkdir deps/lib
git -c protocol.file.allow=always -c submodule.active=. -c "submodule.deps/lib.url=file://$REMOTE" \\
  submodule update --quiet --depth 1
test -s "$(git rev-parse --git-dir)/modules/deps/lib/shallow"
"""

# A commit of the lane's own in the submodule, which the tree records and pushes
MINE = (
    "git -C deps/lib commit --quiet --allow-empty -m mine && git commit --quiet -am mine"
    " && git push --quiet origin HEAD:refs/heads/mine"
)

# GitHub's compare API for lib's repo, from the local bare repo, each call logged: whether its default branch
# reaches a commit, or a 404 for a commit it lacks
FAKE_GH = """echo "$*" >> "$ASKED"
case "$2" in repos/kulmin/lib/compare/HEAD...*\\?per_page=1) ;; *) exit 2 ;; esac
commit=${2#repos/kulmin/lib/compare/HEAD...}; commit=${commit%%\\?*}
if ! git -C "$REMOTE" cat-file -e "$commit^{commit}" 2>/dev/null; then
  echo "gh: Not Found (HTTP 404)" >&2; exit 1
fi
status=diverged
git -C "$REMOTE" merge-base --is-ancestor "$commit" HEAD && status=behind
[ "$commit" = "$(git -C "$REMOTE" rev-parse HEAD)" ] && status=identical
printf '{"status": "%s"}\\n' "$status"
"""


# What a lane did in its submodule, and what of it a retire's refusal names
SUBMODULE = {
    # A filter its own config sets for every file, which no git of steward's runs
    "clean": (
        'echo "* filter=mark" > "$MARK.attributes"; '
        'git -C deps/lib config core.attributesFile "$MARK.attributes"; '
        'git -C deps/lib config filter.mark.clean "touch $MARK; cat"',
        None,
    ),
    # Its GitHub repo gained commits after the clone, which the submodule's git directory lacks, and a tag
    # on a commit of its own, which counts as pushed though the check never fetches its history
    "remote moved": (
        'git -C "$SEED" commit --quiet --allow-empty -m more; '
        'git -C "$SEED" tag later "$(git -C "$SEED" commit-tree -p HEAD -m later "HEAD^{tree}")"; '
        'git -C "$SEED" push --quiet origin HEAD:main later',
        None,
    ),
    "dirty": ("echo edit > deps/lib/lib.txt", "uncommitted changes"),
    "untracked": ("echo new > deps/lib/new.txt", "uncommitted changes"),
    "unpushed": (MINE, "1 commits not pushed"),
    "shallow": (SHALLOW, None),
    "shallow, recorded only its own": (f"{SHALLOW}\n{MINE}", "2 commits not pushed"),
    # The tree records a bump to lib's main: the HEAD reflog holds the commit it recorded before, which
    # lib's main reaches and no tip in the shallow clone does
    "shallow, bumped": (
        f"{SHALLOW}\ngit -C deps/lib checkout --quiet --detach main && git commit --quiet -am bump"
        " && git push --quiet origin HEAD:refs/heads/bump",
        None,
    ),
    # A file in its own gitlink path, which no `status` lists
    "nested gitlink": (
        "echo draft > deps/lib/vendor/x/irreplaceable.txt",
        "gitlink paths that are not empty directories",
    ),
    "many pull refs": (PULLS, None),
}


# On macOS only the removal takes another way, which a refusal never reaches and no clean row's state changes
@pytest.mark.parametrize(("system", "did"), [*(("linux", did) for did in SUBMODULE), ("darwin", "clean")])
def test_retire_removes_a_clean_checked_out_submodule_with_the_tree_and_keeps_one_that_holds_work(
    lab, monkeypatch, capsys, system, did
):
    # A lane whose setup checked out a submodule (#464): a clean one goes with the tree, its git directory in
    # the tree's with it, and nothing is left; one that holds work keeps the tree, the refusal naming the
    # submodule and what it holds. On macOS, which has no O_PATH, the removal takes its other way. The
    # submodule, at deps/lib on the PR branch, is at the tip of main of its own GitHub repo kulmin/lib, by a
    # URL relative to the app's, which the test HOME's git config sends to a local bare repo. It has a
    # submodule of its own at vendor/x, which the setup leaves uninitialised, an empty directory.
    work, held = SUBMODULE[did]
    remote, work_tree = lab.tmp / "lib.git", lab.tmp / "lib-seed"
    git("init", "--quiet", "--bare", "--initial-branch=main", str(remote), cwd=lab.tmp)
    rewrite = f"url.{remote.with_suffix('')}.insteadOf"
    git("config", "--global", rewrite, "https://github.com/kulmin/lib", cwd=lab.tmp)
    git("clone", "--quiet", str(remote), str(work_tree), cwd=lab.tmp)
    (work_tree / "lib.txt").write_text("lib\n")
    (work_tree / ".gitmodules").write_text('[submodule "x"]\n\tpath = vendor/x\n\turl = ../x.git\n')
    git("add", ".", cwd=work_tree)
    git("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},vendor/x", cwd=work_tree)
    git("commit", "--quiet", "-m", "lib", cwd=work_tree)
    # A release tag on a root commit no branch reaches, which the clone holds as its GitHub repo does; it
    # reaches no commit of main, so once main moves past the clone, only a fetch of its tip shows `lib` pushed
    released = git("commit-tree", "HEAD^{tree}", "-m", "release", cwd=work_tree).strip()
    git("tag", "--annotate", "-m", "v1", "v1", released, cwd=work_tree)
    git("push", "--quiet", "origin", "HEAD:main", "v1", cwd=work_tree)
    add = ("-c", "protocol.file.allow=always", "submodule", "add", "--quiet")
    git(*add, "../lib.git", "deps/lib", cwd=lab.seed)
    git("commit", "--quiet", "-m", "lib", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
    # Checked out as a project's setup checks out a submodule it needs, with no write to the shared config,
    # which a Codex lane cannot make
    lab.set_behaviour("git -c protocol.file.allow=always -c submodule.active=. submodule update --quiet")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree, gitdir = Path(worktree_of(lab, lane)), Path(lanerecord.record(lab.root, lane)["gitdir"])
    modules = gitdir / "modules" / "deps" / "lib"
    assert (worktree / "deps" / "lib" / ".git").is_file() and (modules / "HEAD").is_file()
    assert not any((worktree / "deps" / "lib" / "vendor" / "x").iterdir())
    marker, wants = lab.tmp / "filtered", lab.tmp / "wants"
    subprocess.run(
        ["sh", "-ec", work],
        cwd=worktree,
        check=True,
        env={**os.environ, "SEED": str(work_tree), "MARK": str(marker), "REMOTE": str(remote)},
    )
    calls = lab.tmp / "gh-calls"
    fake = FAKE_GH.replace("$REMOTE", shlex.quote(str(remote))).replace("$ASKED", shlex.quote(str(calls)))
    write_script(lab.bin / "gh", fake)
    shallow = (modules / "shallow").exists()
    # What the retire's fetch asks lib's repo for, as its pack-objects reads it
    hook = lab.tmp / "pack-objects"
    hook.write_text(f'#!/bin/sh\ntee -a "{wants}" | "$@"\n')
    hook.chmod(0o755)
    git("config", "--global", "uploadpack.packObjectsHook", str(hook), cwd=lab.tmp)
    if system == "darwin":
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.delattr(os, "O_PATH", raising=False)
        monkeypatch.setattr(os, "O_NOFOLLOW_ANY", 0, raising=False)  # Linux has none; the paths are real
        monkeypatch.chdir(lab.root)
        code, stderr = cli.main(["lane", "retire", lane]), capsys.readouterr().err
    else:
        retired = steward("lane", "retire", lane, cwd=lab.root)
        code, stderr = retired.returncode, retired.stderr
    if held is None:
        assert code == 0, stderr
        assert not any(map(os.path.lexists, (worktree, gitdir))), "the retire left part of the tree"
        assert "lane.retired" in lab.kinds(lane)
    else:
        assert (
            code == 1
            and f"work in a submodule ({held})" in stderr
            and stderr.endswith(". The submodule: deps/lib\n")
        ), stderr
        assert "gitlink" not in held or ". The gitlink paths: vendor/x. " in stderr, stderr
        assert (worktree / "deps" / "lib" / ".git").is_file() and (modules / "HEAD").is_file()
    assert not marker.exists(), "a git of steward's ran a filter the submodule's config sets"
    # GitHub is asked only of a shallow clone, as a full one holds every branch's history
    assert shallow or not calls.exists(), calls.read_text()
    # Only its branches are fetched: no PR's commits, nor those of a tag the clone lacks
    lacked = git("for-each-ref", "--format=%(objectname)", "refs/pull", "refs/tags/later", cwd=remote).split()
    asked = wants.read_text() if wants.exists() else ""
    assert not any(oid in asked for oid in lacked), "the retire fetched commits of the repo's PRs or tags"


def test_a_reason_whose_secret_is_in_stewards_own_text_is_withheld_whole():
    # Withholding what steward did not write leaves the secret there: a fixed reason, which holds none of it.
    reason = lanecmd.recordable("in " + TOKEN + " for ", lanecmd.Written("lib"))
    assert reason == "steward withheld the reason, which holds a secret-shaped string (Google API key)"


def test_a_reason_that_holds_a_secret_only_as_a_refusal_prints_it_is_withheld():
    # A line break `lane` prints as `\n` (log.inert), which completes the npm token after it.
    reason = lanecmd.recordable("refused: ", lanecmd.Written("\npm_" + "A1b2" * 9))
    assert reason == WITHHELD.replace("GitHub", "npm") + "refused: withheld"


@pytest.mark.parametrize(
    ("gitlinks", "held"),
    [
        pytest.param(["ü.git", "deps/第三方.git"], None, id="names no rule compares"),
        pytest.param(["A", "a/b"], "(A)", id="under another in another case", marks=pytest.mark.folding),
        pytest.param(
            ["\u00e9", "e\u0301/b"],
            "(\u00e9)",
            id="under another in another normalization",
            marks=pytest.mark.folding,
        ),
    ],
)
def test_a_gitlink_path_is_clear_as_the_filesystem_reports_it(tmp_path, monkeypatch, request, gitlinks, held):
    # Uninitialised gitlinks, each an empty directory once the tree is made, its paths in index order. Only
    # the tree's filesystem says what a name reaches: one that folds case or Unicode normalization (macOS's,
    # or Linux casefold's) puts a/b in A, which then holds it.
    if held:
        request.getfixturevalue("folding")
    if "\u00e9" in gitlinks:
        needs("names apart by normal form")
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    tree = """git init -q src/r && git -C src/r commit -q --allow-empty -m base
git -C src/r worktree add -q ../../t
for path; do git -C t update-index --add --cacheinfo "160000,$(git -C src/r rev-parse HEAD),$path"; done
for path; do mkdir -p "t/$path"; done
exec "$PYTHON" -c 'from pathlib import Path; from steward import submodules
tree = {"gitdir": str(Path("src/r/.git/worktrees/t").absolute()), "worktree": Path("t").absolute()}
submodules.checked_out(Path("src/r").absolute(), "lane_X", tree, "o/r")'"""
    env = {**os.environ, "PYTHON": sys.executable, "PYTHONPATH": str(CHECKOUT)}
    checked = subprocess.run(
        ["sh", "-ec", tree, "sh", *gitlinks],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        timeout=TIMEOUT,
    )
    if held is None:
        assert checked.returncode == 0, checked.stderr
    else:
        assert (
            "It holds: gitlink paths that are neither submodules steward checks nor readable, empty "
            f"directories {held}" in checked.stderr
        )


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads and searches any directory")
@pytest.mark.parametrize("shape", ["a directory", "a file"])
@pytest.mark.parametrize("what", ["tree", "git directory"])
def test_a_directory_git_cannot_read_refuses_naming_what_modules_holds_after_the_step(tmp_path, what, shape):
    # Whatever else refuses, the refusal names the submodules' git directories in `modules`, which the retire
    # removes with the git directory: so for a directory git cannot read in the tree or in the git directory
    # (#104), whose step keeps the lane. Their names a lane chose, one that reads as a step too, so they show
    # only after steward's step and its marker (#311). A file planted as `modules` is steward's own finding,
    # said before the marker, never after the path a lane chose (#314).
    worktree, gitdir = tmp_path / "tree", tmp_path / "gitdir"
    modules, at = gitdir / "modules", {"tree": worktree, "git directory": gitdir / "refs"}[what]
    if shape == "a file":
        gitdir.mkdir()
        modules.write_text("a file\n")
    else:
        (modules / AS_STEP).mkdir(parents=True)
    at.mkdir()
    at.chmod(0)
    try:
        with pytest.raises(refusals.Refusal) as refused:
            submodules.checked_out(tmp_path, "lane_X", {"worktree": worktree, "gitdir": gitdir}, "o/r")
    finally:
        at.chmod(0o700)
    top = worktree if what == "tree" else gitdir
    step = f"; make {top}{RESTORE}, then retire or resume the lane again"
    held = f"The directory: {at}. Also there: submodules' git directories in {modules} ({AS_STEP})"
    if shape == "a file":
        held = f"{modules} is not a directory. The directory: {at}"
    assert str(refused.value).endswith(f"searchable by you{step}. {held}"), refused.value


@pytest.mark.parametrize(
    "refusal",
    [
        "held",
        "in modules",
        "planted",
        "unlisted",
        "unseen",
        "held, modules planted",
        "unlisted, modules planted",
        "unseen, modules planted",
    ],
)
def test_a_submodule_refusal_names_what_a_lane_chose_only_after_stewards_step(tmp_path, monkeypatch, refusal):
    # A tree that holds a gitlink path that is no empty directory, or submodules' git directories, refuses
    # with steward's cause and whole step first, and only then, behind a fixed marker, the names a lane chose,
    # one that reads as a step too (#311): so too when git cannot list the tree, and when git cannot see all
    # of it (`Unseen`), which names them still (#314). So too what git says checking the work the step
    # deletes, which a line a lane writes in the shared repository's `shallow` makes read as a step, in
    # `git status` and `git rev-list` both (#314). A file planted as `modules` is steward's own cause, and
    # beside another its own finding, before the first marker, never after git's words or a lane's names.
    refusal, _, planted = refusal.partition(", ")
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    repo, tree, origin = tmp_path / "src" / "r", tmp_path / "t", tmp_path / "origin.git"
    git("init", "--quiet", str(repo), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=repo)
    # so `lanework.work` reaches rev-list
    git("clone", "--quiet", "--bare", str(repo), str(origin), cwd=tmp_path)
    git("config", "remote.origin.url", "https://github.com/o/r.git", cwd=repo)
    git("config", "--global", f"url.{origin}.insteadOf", "https://github.com/o/r.git", cwd=tmp_path)
    git("worktree", "add", "--quiet", "--detach", str(tree), cwd=repo)
    gitdir = repo / ".git" / "worktrees" / "t"
    modules = gitdir / "modules"
    marker = ". Also there: " if refusal in ("unlisted", "unseen") else ". It holds: "
    if refusal in ("held", "unseen"):
        head = git("rev-parse", "HEAD", cwd=repo)
        git("update-index", "--add", "--cacheinfo", f"160000,{head},{AS_STEP}", cwd=tree)
        (tree / AS_STEP / "d").mkdir(parents=True)
        ends = (
            f"{marker}gitlink paths that are neither submodules steward checks nor readable, empty "
            f"directories ({AS_STEP})"
        )
    elif refusal == "planted":
        modules.write_text("a file\n")
        ends = (
            f"lane lane_X's worktree {tree} holds {modules}, which is not a directory, and steward does not "
            f"check submodules; inspect them and keep what you need; {lanetree.removal([modules])}; then "
            "retire or resume the lane again"
        )
    elif planted:  # nothing in `modules` to name
        ends = f"bad shallow line: {AS_STEP}"
    else:
        (modules / AS_STEP).mkdir(parents=True)
        ends = f"{marker}submodules' git directories in {modules} ({AS_STEP})"
    if refusal == "unlisted":  # an index extension git must understand to read it, and does not
        index = (gitdir / "index").read_bytes()[:-20] + b"\xe9abc" + bytes(4)
        (gitdir / "index").write_bytes(index + hashlib.sha1(index).digest())
    if refusal in ("held", "unlisted"):
        (repo / ".git" / "shallow").write_text(f"{AS_STEP}\n")
    if refusal == "unseen":
        git("update-ref", "refs/tags/HEAD", "HEAD", cwd=tree)  # of which git status warns
    if planted:
        modules.write_text("a file\n")
    with pytest.raises(refusals.Refusal) as refused:
        submodules.checked_out(repo, "lane_X", {"gitdir": str(gitdir), "worktree": tree}, "o/r")
    told = str(refused.value)
    first = min((told.find(m) for m in (". Git said: ", marker) if m in told), default=len(told))
    step = "then retire " + ("the lane" if refusal in ("held", "unlisted") else "or resume the lane again")
    step += f". {modules} is not a directory" if planted else ""
    assert told[:first].endswith(step) and AS_STEP not in told[:first] and told.endswith(ends), told
    assert (f"bad shallow line: {AS_STEP}" in told) == (refusal in ("held", "unlisted")), told
    assert isinstance(refused.value, changes.Unseen) == (refusal == "unseen"), told


def test_a_lane_written_index_costs_its_check_time_linear_in_it(tmp_path, monkeypatch):
    # A lane writes its index and its tree: 100 gitlinks under one chain a/a/…/a, 1,900 deep, nothing at
    # them, cost the coordinator's retire or resume about what `git status` costs there, never a lookup of
    # every prefix (161 s where `git status` took 0.76 s, on the walk that did).
    needs("paths past 1024 bytes")
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    repo, tree = tmp_path / "src" / "repo", tmp_path / "tree"
    git("init", "--quiet", str(repo), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=repo)
    git("worktree", "add", "--quiet", "--detach", str(tree), cwd=repo)
    chain, head = "/".join(["a"] * 1900), git("rev-parse", "HEAD", cwd=repo)
    subprocess.run(["mkdir", "-p", chain], cwd=tree, check=True)
    index = "".join(f"160000 {head}\t{chain}/x{i}\n" for i in range(100))
    subprocess.run(["git", "update-index", "--index-info"], cwd=tree, input=index, text=True, check=True)
    start = time.monotonic()
    git("status", "--porcelain", cwd=tree)
    status = time.monotonic() - start
    start = time.monotonic()
    with pytest.raises(refusals.Refused):
        submodules.checked_out(
            repo, "lane_X", {"gitdir": str(repo / ".git" / "worktrees" / "tree"), "worktree": tree}, "o/r"
        )
    assert time.monotonic() - start < 5 * status + 1, status


def test_a_lane_stopped_with_unpushed_commits_resumes_on_its_pr_branch_and_then_retires(either_lab):
    lab = either_lab
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m one && git commit --quiet --allow-empty -m two
        steward lane done --outcome succeeded --body paused
        """
    )
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.done")
    kept = steward("lane", "retire", paused, cwd=lab.root)
    assert kept.returncode == 1 and "(2 commits not pushed, at HEAD " in kept.stderr
    old = worktree_of(lab, paused)
    commits = git("rev-list", "HEAD", "--not", "--remotes", cwd=old).split()
    # Without --resume the start refuses, as for any local branch origin lacks; and only a lane steward
    # launched here can be resumed.
    assert lab.start("--kind", "author", "--pr", "7").returncode == 1
    assert lab.start("--kind", "author", "--pr", "7", "--resume", "lane_NONE").returncode == 1

    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused)
    worktree = worktree_of(lab, lane)
    assert git("branch", "--show-current", cwd=worktree) == "feature"
    assert git("rev-list", "HEAD", "--not", "--remotes", cwd=worktree).split() == commits

    retired = steward("lane", "retire", paused, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not os.path.exists(old) and lab.status(paused) == "retired"
    assert git("rev-list", "feature", "--not", "--remotes", cwd=lab.source).split() == commits


def test_a_resume_names_the_branch_of_a_lane_off_its_tip_only_after_the_cause(lab):
    # A lane that left its tree off its branch's tip is not taken over, and the branch, origin's name, which
    # may read as a step, comes only behind its marker (#326).
    tip = git("commit-tree", "main^{tree}", "-p", "main", "-m", "pr 9", cwd=lab.seed)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{STEP}", cwd=lab.seed)
    git("update-ref", "refs/pull/9/head", tip, cwd=lab.origin)
    lab.set_behaviour(
        "git checkout --quiet --detach HEAD^\nsteward lane done --outcome succeeded --body paused\n"
    )
    paused = lab.started("--kind", "author", "--pr", "9")
    lab.wait_kind(paused, "lane.done")
    kept = lab.start("--kind", "author", "--pr", "9", "--resume", paused)
    head = git("rev-parse", "main", cwd=lab.seed)
    told = f"lane {paused}'s worktree is not at the tip of its branch. Its HEAD: {head}. The tip: {tip}"
    assert kept.returncode == 1 and kept.stderr == f"steward lane start: {told}. The branch: {STEP}\n"


def test_a_resume_stops_the_lane_whatever_it_finds_so_its_agent_never_runs_beside_the_new_one(lab):
    # Its agent, running or relaunched by a message, would write in a tree whose commits another lane holds.
    lab.set_behaviour('git commit --quiet --allow-empty -m "not pushed" && touch stray && exec sleep 60')
    paused = lab.started("--kind", "author", "--pr", "7")
    stray = Path(worktree_of(lab, paused)) / "stray"
    lab.wait(stray.exists, what="the stray file", lane=paused)
    supervisor = lanerecord.record(lab.root, paused)["supervisor"]
    assert paused in steward("expect", "list", cwd=lab.root).stdout  # it never reported done
    # A resume refused before its hand-over leaves the lane running: a setup the agent cannot be given (#193).
    lab.configure(setup="make" + chr(0x7))
    kept = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    assert kept.returncode == 1 and "repo app's setup holds U+0007" in kept.stderr
    assert process.alive(supervisor["pid"], supervisor["pid_start"]) and "lane.stopped" not in lab.kinds(
        paused
    )
    lab.configure()
    # The owner's word that the agent is stopped never skips the stop its record makes possible.
    dirty = lab.start("--kind", "author", "--pr", "7", "--resume", paused, "--agent-stopped")
    assert dirty.returncode == 1 and "uncommitted changes" in dirty.stderr
    assert not process.alive(supervisor["pid"], supervisor["pid_start"])
    assert lab.kinds(paused)[-1] == "lane.stopped"
    assert steward("expect", "list", cwd=lab.root).stdout == ""  # so `watch expectations` never says OVERDUE

    stray.unlink()
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "author", "--pr", "7", "--resume", paused)
    assert lab.kinds(paused).count("lane.stopped") == 2
    sent = steward("lane", "send", paused, "--body", "go on", cwd=lab.root)
    assert sent.returncode == 1 and "stopped" in sent.stderr


def test_a_lane_cut_off_in_its_launch_resumes_once_the_owner_stopped_its_agent(lab):
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m "not pushed"
        steward lane done --outcome succeeded --body paused
        """
    )
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.exited")
    commits = git("rev-list", "HEAD", "--not", "--remotes", cwd=worktree_of(lab, paused)).split()
    # A start not launched yet launches under the lane's lock, so a resume never takes its tree first.
    lanerecord.update_record(lab.root, paused, launched=False)
    launching = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    assert launching.returncode == 1 and "launched no agent" in launching.stderr
    # A start cut off once launched: nothing on record here names the agent it may have started.
    lanerecord.update_record(lab.root, paused, launched=True, supervisor=None)
    refused = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    assert refused.returncode == 1 and "--agent-stopped" in refused.stderr

    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused, "--agent-stopped")
    assert git("rev-list", "HEAD", "--not", "--remotes", cwd=worktree_of(lab, lane)).split() == commits


@pytest.mark.parametrize("plant", ["submodule", "fsmonitor", "filter"])
def test_retire_never_runs_what_a_lane_planted_in_git(lab, plant):
    # The coordinator's git runs as the owner, outside any agent sandbox: a filter the lane set in a submodule
    # of its own never runs, nor does an fsmonitor (or a hook) set in the repo's config, nor a filter driver
    # it defines there that its tree's attributes pick.
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    worktree, marker = worktree_of(lab, lane), lab.tmp / "planted-ran"
    planted = lab.tmp / "planted.sh"
    planted.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    planted.chmod(0o755)
    if plant == "submodule":
        sub = Path(worktree, "sub")
        git("init", "--quiet", str(sub), cwd=lab.tmp)
        (sub / ".gitattributes").write_text("* filter=planted\n")
        git("add", ".", cwd=sub)
        git("-c", "user.name=a", "-c", "user.email=a@a", "commit", "--quiet", "-m", "sub", cwd=sub)
        git("config", "filter.planted.clean", str(planted), cwd=sub)
        git("add", "sub", cwd=worktree)
        os.utime(sub / ".gitattributes", ns=(1, 1))  # same size, other stat: git must filter it to compare
    elif plant == "filter":
        Path(worktree, ".gitattributes").write_text("* filter=planted\n")
        git("config", "filter.planted.clean", str(planted), cwd=lab.source)
        os.utime(Path(worktree, "README"), ns=(1, 1))  # same size, other stat: git must filter it to compare
    else:
        git("config", "core.fsmonitor", str(planted), cwd=lab.source)
    steward("lane", "retire", lane, cwd=lab.root)
    assert not marker.exists()


@pytest.mark.parametrize(
    "plant",
    [
        "git config core.fsmonitor {planted}",
        "cp {planted} .git/hooks/post-checkout && "
        "git config hook.planted.command {planted} && git config hook.planted.event post-checkout",
        "git config core.sshCommand {planted} && git config core.askPass {planted} && "
        "git config credential.helper '!{planted}' && "
        "git config url.ssh://git@example.invalid/app.insteadOf https://github.com/kulmin/app.git",
        "echo '* filter=planted' > .git/info/attributes && "
        "git config filter.planted.smudge {planted} && git config filter.planted.required true",
        "git config protocol.ext.allow always && "
        "git config 'url.ext::sh -c touch% {marker}.insteadOf' https://github.com/kulmin/app.git",
        "echo '* filter=planted' > .git/info/attributes && "
        "printf '[filter \"planted\"]\\n\\tsmudge = {planted}\\n' > {planted}.config && "
        "git config include.path {planted}.config",
        "echo '* filter=planted' > .git/info/attributes && "
        "printf '[filter \"planted\"]\\n\\tsmudge = {planted}\\n' > {planted}.config && "
        "git config 'includeIf.gitdir:**/worktrees/**.path' {planted}.config",
        "echo '* filter=planted' > .git/info/attributes && "
        "printf '[filter \"planted\"]\\n\\tsmudge = {planted}\\n' > {planted}.config && "
        "git config 'includeIf.onbranch:feature.path' {planted}.config",
        "git remote set-url origin git@github.com:kulmin/app.git && "
        "git config --global url.{origin}.insteadOf git@github.com:kulmin/app",
        "",
    ],
    ids=[
        "an fsmonitor",
        "a hook, in the hooks directory and in config",
        "an ssh command, askpass and credential helper by a URL rewrite",
        "a filter driver its attributes pick",
        "an ext:: URL a rewrite names",
        "a filter driver in a file its config includes",
        "a filter driver in a file its config includes for a worktree's git directory",
        "a filter driver in a file its config includes for a lane's branch",
        "origin by ssh, which the owner's config sends to origin",
        "a rewrite to an ext:: URL in the environment",
    ],
)
def test_a_start_runs_nothing_and_fetches_nothing_a_lane_wrote_in_the_shared_repository_names(lab, plant):
    # Every lane's tree shares the source repository's config, hooks and attributes, which a lane may write. A
    # later start, a fix round's that asks origin for the PR's branch, runs its git as the owner, in the
    # coordinator's environment, yet runs no command they name, nor fetches anything but origin's own:
    # GitHub's repo of the slug, by https or, as origin's URL picks, by ssh, both as the owner's own config
    # sends them (#128, #132). Nor does a `GIT_*` variable of the environment it runs in, which a lane's may
    # set, reach its git.
    marker, planted = lab.tmp / "planted-ran", lab.tmp / "planted.sh"
    planted.write_text(f"#!/bin/sh\ntouch {marker}\n")
    planted.chmod(0o755)
    shell = plant.format(planted=planted, marker=marker, origin=lab.origin.with_suffix(""))
    subprocess.run(shell, shell=True, cwd=lab.source, check=True)
    git("commit", "--quiet", "--allow-empty", "-m", "since", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
    rewrite = f"'url.ext::sh -c touch% {marker}.insteadOf'='https://github.com/kulmin/app.git'"
    given = {"GIT_CONFIG_PARAMETERS": f"'protocol.ext.allow'='always' {rewrite}"}
    lane = lab.started("--kind", "author", "--pr", "7", env=None if plant else given)
    assert not marker.exists()
    assert git("rev-parse", "HEAD", cwd=worktree_of(lab, lane)) == git("rev-parse", "feature", cwd=lab.origin)


@pytest.mark.parametrize("clone", ["--separate-git-dir={tmp}/app-git", "--depth=1"], ids=["apart", "shallow"])
def test_a_start_fetches_and_checks_out_in_a_source_whose_git_directory_is_apart_or_shallow(lab, clone):
    # A source cloned with its git directory elsewhere (`.git` is a file), or shallow, as main's start took
    # it: a fix round's start fetches the PR's branch, which forks below where the shallow clone ends.
    git("checkout", "--quiet", "main", cwd=lab.seed)
    for message in ("one", "two"):
        git("commit", "--quiet", "--allow-empty", "-m", message, cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", clone.format(tmp=lab.tmp), f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    assert (lab.source / ".git").is_file() or (lab.source / ".git" / "shallow").is_file()
    lane = lab.started("--kind", "author", "--pr", "7")
    assert git("rev-parse", "HEAD", cwd=worktree_of(lab, lane)) == git("rev-parse", "feature", cwd=lab.origin)


@pytest.mark.parametrize("partial", ["blob:none", "tree:0"])
def test_a_start_checks_out_and_retires_in_a_partial_clone_that_lacks_its_bases_objects(lab, partial):
    # The owner's own fetch brought main's new commit without its blobs or trees, and origin's main moved on
    # again, changing one file of a directory big enough that origin sends its tree as a delta against that
    # commit's, a base the source lacks: the start's fetch resolves it, and its checkout fetches what is
    # missing, from origin at steward's URL (#144), writing nothing into steward's own config, which a held
    # lock would refuse and DESIGN §2 keeps steward's.
    git("config", "uploadpack.allowFilter", "true", cwd=lab.origin)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", f"--filter={partial}", f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", APP, cwd=lab.source)
    git("checkout", "--quiet", "main", cwd=lab.seed)
    (lab.seed / "src").mkdir()
    for name in range(200):
        (lab.seed / "src" / str(name)).write_text(f"{name}\n")
    git("add", "src", cwd=lab.seed)
    git("commit", "--quiet", "-m", "src", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    git("fetch", "--quiet", "origin", cwd=lab.source)
    assert "?" in git("rev-list", "--objects", "--missing=print", "origin/main", cwd=lab.source)
    (lab.seed / "src" / "0").write_text("new\n")
    git("commit", "--quiet", "-am", "new", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    config = owngit.own_common(lab.source) / "config"
    own = config.read_bytes()
    lane = lab.started("--kind", "author")
    tree = Path(worktree_of(lab, lane))
    assert (tree / "src" / "0").read_text() == "new\n"
    assert config.read_bytes() == own
    lab.wait_kind(lane, "lane.exited")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not tree.exists(), retired.stderr


@pytest.mark.parametrize("journey", ["retire", "gone", "resume"])
def test_a_lane_at_a_commit_its_own_fetch_brought_treeless_retires_and_resumes(either_lab, journey):
    # The lane's own fetch brought origin's next commit of its branch without its trees, as the shared
    # config's tree:0 filter asks, and HEAD moved there with no checkout, its index and tree already holding
    # that commit's files. It holds no work, so a retire removes it, its directory gone too, and a resume
    # takes it over, each fetching HEAD's trees from origin at steward's URL to see so (#144), writing nothing
    # into steward's own config.
    lab = either_lab
    git("config", "uploadpack.allowFilter", "true", cwd=lab.origin)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", "--filter=tree:0", f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", APP, cwd=lab.source)
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.done")
    git("fetch", "--quiet", "origin", "feature", cwd=lab.seed)
    git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=lab.seed)
    (lab.seed / "next").write_text("next\n")
    git("add", "next", cwd=lab.seed)
    git("commit", "--quiet", "-m", "next", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:feature", "HEAD:refs/pull/7/head", cwd=lab.seed)
    tree = Path(worktree_of(lab, paused))
    (tree / "next").write_text("next\n")
    git("add", "next", cwd=tree)
    git("fetch", "--quiet", "origin", cwd=tree)
    git("reset", "--quiet", "--soft", "origin/feature", cwd=tree)
    assert "?" in git("rev-list", "--objects", "--missing=print", "--no-walk", "HEAD", cwd=tree)
    config = owngit.own_common(lab.source) / "config"
    own = config.read_bytes()
    if journey == "gone":  # so only what its index stages is read, against HEAD's tree
        shutil.rmtree(tree)
    if journey != "resume":
        retired = steward("lane", "retire", paused, cwd=lab.root)
        assert retired.returncode == 0 and not tree.exists(), retired.stderr
    else:
        lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused)
        tip = git("rev-parse", "feature", cwd=lab.origin)
        assert git("rev-parse", "HEAD", cwd=worktree_of(lab, lane)) == tip
    assert config.read_bytes() == own


def test_a_retire_whose_lazy_fetch_would_warn_refuses_for_the_work_alone(lab):
    # A blob:none source; the lane's own fetch brought a commit with a new .gitattributes without its blob,
    # and HEAD moved there with no checkout, so the tree lacks that file. git status reads its attributes from
    # the index, a blob the clone lacks, whose lazy fetch would say what origin's side says (a renamed repo's
    # redirect, here a hook's line): no part of the tree git cannot see. The retire refuses for the missing
    # file alone, its step to commit and push it or delete it (#144).
    git("config", "uploadpack.allowFilter", "true", cwd=lab.origin)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", "--filter=blob:none", f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", APP, cwd=lab.source)
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    git("checkout", "--quiet", "main", cwd=lab.seed)
    (lab.seed / ".gitattributes").write_text("* text=auto\n")
    git("add", ".gitattributes", cwd=lab.seed)
    git("commit", "--quiet", "-m", "attributes", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    tree = Path(worktree_of(lab, lane))
    git("fetch", "--quiet", "origin", cwd=tree)
    git("reset", "--quiet", "--soft", "origin/main", cwd=tree)
    assert "?" in git("rev-list", "--objects", "--missing=print", "--no-walk", "HEAD", cwd=tree)
    hook = lab.tmp / "warns"
    hook.write_text(
        '#!/bin/sh\necho "warning: redirecting to https://github.com/kulmin/renamed/" >&2\nexec "$@"\n'
    )
    hook.chmod(0o755)
    git("config", "--global", "uploadpack.packObjectsHook", str(hook), cwd=lab.tmp)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 1 and tree.exists()
    assert " there (uncommitted changes); keep " in retired.stderr, retired.stderr


def test_a_clean_lane_at_a_commit_whose_links_blob_it_lacks_retires(lab):
    # A blob:none source; origin's main gains a symlink, which the lane wrote by hand, and the lane's own
    # fetch, a restore of its index from that commit and a soft reset moved HEAD there, reading no blob, so
    # the clone lacks the link's, which git status compares the link to. It holds no work, so a retire removes
    # it, as a full clone's does, fetching that blob from origin at steward's URL (#144).
    git("config", "uploadpack.allowFilter", "true", cwd=lab.origin)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", "--filter=blob:none", f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", APP, cwd=lab.source)
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    git("checkout", "--quiet", "main", cwd=lab.seed)
    os.symlink("target", lab.seed / "link")
    git("add", "link", cwd=lab.seed)
    git("commit", "--quiet", "-m", "link", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    tree = Path(worktree_of(lab, lane))
    os.symlink("target", tree / "link")
    git("fetch", "--quiet", "origin", cwd=tree)
    git("restore", "--staged", "--source=origin/main", "--", ".", cwd=tree)
    git("reset", "--quiet", "--soft", "origin/main", cwd=tree)
    missing = git("rev-list", "--objects", "--missing=print", "--no-walk", "HEAD", cwd=tree).split()
    assert "?" + git("rev-parse", "HEAD:link", cwd=tree) in missing
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not tree.exists(), retired.stderr


def test_a_source_whose_git_directory_is_not_utf8_starts_abandons_and_retires(lab, monkeypatch):
    # Its worktree's git directory, as git names it, holds a surrogate escape, which the launch record keeps
    # and reads back, so the owner's commands act on the lane. A --model not UTF-8, which goes into the
    # lane.started event, refuses before the lane id; a record main df12ec1 wrote with one still retires, as
    # does one whose argv holds a NUL from project.toml, which a start now refuses in one line.
    needs("names of any bytes", lab.tmp)
    lab.configure(backend="plain")
    shutil.rmtree(lab.source)
    byte = os.fsdecode(b"\xff")
    (lab.tmp / byte).mkdir()
    apart = f"--separate-git-dir={lab.tmp / byte / 'app-git'}"
    git("clone", "--quiet", apart, f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    lane = lab.started("--kind", "author")
    assert f"/{byte}/app-git/worktrees/" in lanerecord.record(lab.root, lane)["gitdir"]
    lab.wait_kind(lane, "lane.exited")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not Path(worktree_of(lab, lane)).exists()
    model = lab.start("--kind", "author", "--model", byte)
    assert model.returncode == 2 and "--model \\xff is not UTF-8" in model.stderr
    assert list(lanerecord.records(lab.root)) == [lane]
    main = lab.started("--kind", "author")
    lab.wait_kind(main, "lane.exited")
    written = lanerecord.record_path(lab.root, main)
    found = json.loads(written.read_text())
    found |= {"model": byte, "effort": byte, "argv": [*found["argv"], "--x\0"]}
    written.write_text(json.dumps(found))
    retired = steward("lane", "retire", main, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not Path(worktree_of(lab, main)).exists()
    toml = lab.root / "project.toml"
    toml.write_text(toml.read_text().replace("claude_args = []", 'claude_args = ["--x\\u0000"]'))
    nul = lab.start("--kind", "author")
    assert nul.returncode == 1 and "argv holds a NUL" in nul.stderr and len(nul.stderr.splitlines()) == 1
    toml.write_text(toml.read_text().replace('claude_args = ["--x\\u0000"]', "claude_args = []"))
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-fails", "exit 1").name)
    assert lab.start("--kind", "author").returncode == 1
    for record in lanerecord.records(lab.root).values():
        assert record["retired"] and not Path(record["worktree"]).exists()


@pytest.mark.skipif(shutil.which("git-lfs") is None, reason="needs git-lfs")
def test_an_lfs_repo_starts_with_pointers_its_lane_fetches_and_no_filtered_file_counts_as_work(lab):
    # The owner's git-lfs still runs in steward's git, which fetches no content: a start checks out a tracked
    # file's pointer, which the lane's setup replaces with its content, and a retire counts a stat-dirty
    # tracked file as no uncommitted work.
    git("lfs", "install", "--skip-repo", cwd=lab.tmp)
    git("lfs", "track", "*.bin", cwd=lab.seed)
    content = os.urandom(1000)
    (lab.seed / "big.bin").write_bytes(content)
    git("add", ".gitattributes", "big.bin", cwd=lab.seed)
    git("commit", "--quiet", "-m", "lfs", cwd=lab.seed)
    git("lfs", "push", "origin", "feature", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature:main", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
    lab.set_behaviour("grep -q git-lfs.github.com/spec big.bin && git lfs pull")
    lane = lab.started("--kind", "author")
    worktree = Path(worktree_of(lab, lane))
    lab.wait_kind(lane, "lane.exited")
    assert (worktree / "big.bin").read_bytes() == content
    os.utime(worktree / "big.bin", ns=(1, 1))  # same size, other stat: git must filter it to compare
    result = steward("lane", "retire", lane, cwd=lab.root)
    assert result.returncode == 0, result.stderr
    assert not worktree.exists()


@pytest.mark.skipif(shutil.which("git-lfs") is None, reason="needs git-lfs")
def test_a_start_asks_no_host_a_committed_lfsconfig_names_and_leaves_pointers(lab):
    # A commit's `.lfsconfig` names the LFS host of the trees that check it out, and a lane may commit one:
    # steward's own checkout of that commit, as the owner, fetches no content, so it asks no host at all,
    # neither the one that file names nor origin (#132). That host refuses every connection, so asking it
    # fails the checkout.
    git("lfs", "install", "--skip-repo", cwd=lab.tmp)
    with socket.socket() as host:  # bound, never listening
        host.bind(("127.0.0.1", 0))
        lfsconfig = f"git config -f .lfsconfig lfs.url http://127.0.0.1:{host.getsockname()[1]}/lfs"
        commit = (
            "git lfs track '*.bin' && head -c 1000 /dev/urandom > big.bin && git add -A && "
            f"git commit -qm lfs && {lfsconfig} && git add .lfsconfig && git commit -qm lfsconfig"
        )
        subprocess.run(commit, shell=True, cwd=lab.seed, check=True, capture_output=True)
        # Without git-lfs's pre-push hook, which asks the host the `.lfsconfig` names.
        no_hook = ("-c", "core.hooksPath=/dev/null")
        git(*no_hook, "push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
        lane = lab.started("--kind", "author", "--pr", "7")
        assert Path(worktree_of(lab, lane), "big.bin").read_bytes().startswith(b"version https://git-lfs")


@pytest.mark.parametrize(
    "condition",
    [
        None,
        "gitdir:{source}/",
        pytest.param(
            "hasconfig:remote.*.url:https://github.com/kulmin/app.git",
            marks=pytest.mark.skipif(
                tuple(map(int, git("--version", cwd="/").split()[2].split(".")[:2])) < (2, 36),
                reason="git before 2.36 never matches hasconfig:",
            ),
        ),
    ],
    ids=["in its config", "in its includeIf gitdir:", "in its includeIf hasconfig: on origin's URL"],
)
def test_origin_is_asked_where_the_owners_config_sends_the_source_and_by_no_url_in_argv(lab, condition):
    # The owner's config may send origin elsewhere for this repository alone (an `includeIf "gitdir:"`, as
    # for a second GitHub identity, or `"hasconfig:remote.*.url:"` on origin's URL), to a URL that holds a
    # credential: a fix round's query of origin, its fetch and a retire's query go there, and no git steward
    # runs has that URL in its argv (#128, #132). Origin by any other URL is a repository that does not
    # exist.
    real, secret = shutil.which("git"), "owner:hunter2"
    git("config", "--global", "--unset", f"url.{lab.origin.with_suffix('')}.insteadOf", cwd=lab.tmp)
    git("config", "--global", f"url.{lab.tmp}/nowhere/.insteadOf", "https://github.com/", cwd=lab.tmp)
    owner = lab.tmp / "owner.gitconfig"
    rewrite = f"url.file://{secret}@localhost{lab.origin.with_suffix('')}.insteadOf"
    where = ("--file", str(owner)) if condition else ("--global",)
    git("config", *where, rewrite, "https://github.com/kulmin/app", cwd=lab.tmp)
    if condition:
        included = f"includeIf.{condition.format(source=lab.source)}.path"
        git("config", "--global", included, str(owner), cwd=lab.tmp)
    argv = lab.tmp / "argv"
    write_script(lab.bin / "git", f'printf "%s\\n" "$*" >> {argv}\nexec {real} "$@"')
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.done")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    assert secret not in argv.read_text()


@pytest.mark.parametrize(
    "key, value, change",
    [("core.filemode", "false", "chmod +x README"), ("core.ignorecase", "true", "echo app > readme")],
    ids=["a mode git does not trust", "a name of another case"],
)
def test_stewards_git_sees_a_lanes_tree_as_the_lanes_own_git_does(lab, key, value, change):
    # The repository's config says how its trees' files compare with their index (git writes such settings
    # at clone, for the filesystem): what the lane's own git shows as no change is none to steward's either,
    # so a resume and a retire never refuse over it.
    git("config", key, value, cwd=lab.source)
    lab.set_behaviour(f"{change}\nsteward lane done --outcome succeeded --body done")
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.exited")
    assert git("status", "--porcelain", cwd=worktree_of(lab, paused)) == ""
    lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused)
    lab.wait_kind(lane, "lane.exited")
    for each in (paused, lane):
        result = steward("lane", "retire", each, cwd=lab.root)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("level", ["--global", "--local"])
def test_stewards_reads_take_the_owners_settings_from_a_file_their_config_includes(tmp_path, level):
    # The owner keeps origin's URL and core.filemode in a file their global config, or the repository's,
    # includes, the repository's one in its git directory, by a path relative to it: steward asks origin by
    # that URL's transport, and its git compares the tree as theirs does, as git reads their config (#429).
    source = tmp_path / "src" / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    (source / "README").write_text("app\n")
    git("add", "README", cwd=source)
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "app", cwd=source)
    included = source / ".git" / "owner.inc" if level == "--local" else tmp_path / "owner.inc"
    included.write_text(
        '[remote "origin"]\n\turl = git@github.com:kulmin/app.git\n[core]\n\tfilemode = false\n'
    )
    git("config", level, "include.path", "owner.inc" if level == "--local" else str(included), cwd=source)
    os.chmod(source / "README", 0o755)
    assert gitfetch.origin_url(source, "kulmin/app") == "git@github.com:kulmin/app.git"
    assert owngit.source_git(source, "status", "--porcelain").strip() == git(
        "status", "--porcelain", cwd=source
    )


@pytest.mark.parametrize(
    "held",
    [
        "in its config",
        "in a file it includes",
        "in its file by a condition",
        "by a path from git's prefix",
        "by a path from HOME not UTF-8",
    ],
)
def test_a_start_refuses_an_include_the_repositorys_config_makes_by_a_condition_naming_it(tmp_path, held):
    # Steward copies how git compares a tree once, for every tree of the repository (`own_common`): an
    # include of the repository's config by a condition, which may hold for some trees and not others, would
    # set what steward could not copy for them all, so the copy refuses, naming the file and the line, and
    # makes nothing (#429); so does one whose file sets that by another include by a condition, which git
    # follows from no tree where the first does not hold, and one by a path git expands (`%(prefix)/`, `~/`),
    # its bytes kept where they are not UTF-8. One by a path git cannot expand, which it follows from no
    # tree, refuses nothing. The owner's own global config may hold one: steward's git matches it per tree.
    if held == "by a path from HOME not UTF-8":
        needs("names of any bytes", tmp_path)
    source = tmp_path / "src" / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    git("config", "includeIf.onbranch:nomatch.path", "~nosuchuser/config", cwd=source)
    feature, inner = tmp_path / "feature.inc", tmp_path / "inner.inc"
    named = str(feature)
    if held == "by a path from git's prefix":  # git's own install prefix, as git expands it
        expand = ("--type=path", "--default", "%(prefix)/", "--get", "include.path")
        prefix = git("config", "--file", os.devnull, *expand, cwd=tmp_path)
        named = f"%(prefix)/{os.path.relpath(feature, prefix)}"
    if held == "by a path from HOME not UTF-8":
        feature = Path(os.environ["HOME"]) / os.fsdecode(b"caf\xe9.inc")
        named = f"~/{feature.name}"
    nested = held == "in its file by a condition"
    (inner if nested else feature).write_text("[core]\n\tfilemode = false\n")
    if nested:  # a line git lists for no tree where the include of its file does not hold
        feature.write_text(f'[includeIf "onbranch:feature"]\n\tpath = {inner}\n')
    file = tmp_path / "chain.inc" if held == "in a file it includes" else source / ".git" / "config"
    if held == "in a file it includes":
        git("config", "include.path", str(file), cwd=source)
    git(
        "config",
        "--file",
        str(file),
        "includeIf.onbranch:feature.path",
        named,
        cwd=source,
    )
    with pytest.raises(refusals.Refused) as refused:
        owngit.own_common(source)
    assert str(refused.value) == (
        "steward copies how git compares a tree of app once, for every tree, from the repository's config "
        "and each file it includes, so it follows no include there by a condition, which may hold for some "
        "trees and not others, of a file that sets how; set that in the repository's config itself, or in a "
        "file a plain `include.path` names, or keep the `includeIf` in your global config, where steward's "
        f"git matches it for each tree as yours does; then run this again. The file: {file}. The line: "
        f"includeif.onbranch:feature.path = {named}"
    )
    assert not (tmp_path / "local" / "git" / "app").exists()


def test_a_retire_reads_the_owners_excludes_file_as_the_lanes_own_git_does_on_its_branch(
    tmp_path, monkeypatch
):
    # The owner's global config names their excludes file for `feature` alone (`includeIf "onbranch:"`): a
    # retire's count of a lane's work on `feature` reads it as the lane's own git does, never as src/app's on
    # `main`, so a file it ignores is no work (#429). An include git never follows there, by a path it could
    # not expand, fails no read of steward's, as none of git's.
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    source = tmp_path / "src" / "app"
    git("init", "--quiet", "--initial-branch=main", str(source), cwd=tmp_path)
    (source / "README").write_text("app\n")
    git("add", "README", cwd=source)
    git("commit", "--quiet", "-m", "app", cwd=source)
    (tmp_path / "ignore").write_text("*.log\n")
    (tmp_path / "excludes.inc").write_text(f"[core]\n\texcludesFile = {tmp_path / 'ignore'}\n")
    git("config", "--global", "includeIf.onbranch:feature.path", str(tmp_path / "excludes.inc"), cwd=source)
    git("config", "--global", "includeIf.onbranch:nomatch.path", "~nosuchuser/config", cwd=source)
    tree = dispatch.worktrees_dir(tmp_path) / "lane_a"
    head = git("rev-parse", "HEAD", cwd=source)
    lanetree.add_worktree(source, tree, dispatch.Target(head, "feature", "main", "new-branch", APP))
    (tree / "x.log").write_text("built\n")
    assert git("status", "--porcelain", cwd=tree) == ""  # as the lane's own git counts it
    launch = {"worktree": str(tree), "gitdir": git("rev-parse", "--absolute-git-dir", cwd=tree)}
    assert changes.changed(source, launch, None) == []


@pytest.mark.folding
@pytest.mark.parametrize(
    "named", ["STATE/owner.inc", "STATE/D/owner.inc"], ids=["a file", "a link on its way"]
)
def test_an_include_named_in_another_case_where_a_lane_writes_refuses_by_name(tmp_path, folding, named):
    # Where names fold, as on macOS's APFS, git opens an include of `STATE/…` in the lane-written `state/`:
    # the file there, and one past a link a lane may have swapped in on the way, refuse as in their own case,
    # each directory judged by its identity, never its text (#429).
    source = tmp_path / "src" / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    url = '[remote "origin"]\n\turl = https://github.com/kulmin/app.git\n'
    for at in (tmp_path / "state", tmp_path / "owners"):
        at.mkdir()
        (at / "owner.inc").write_text(url)
    (tmp_path / "state" / "d").symlink_to(tmp_path / "owners")
    git("config", "--global", "include.path", str(tmp_path / named), cwd=source)
    with pytest.raises(refusals.Refused) as refused:
        gitfetch.origin_url(source, "kulmin/app")
    assert str(refused.value).endswith(f". The file: {tmp_path / named}. The setting: remote.origin.url")


def test_a_start_whose_owners_config_holds_an_include_line_refuses_while_the_registry_cannot_be_read(lab):
    # A file an include line of the owner's names is judged against the roots of every project registered
    # here (#429): while steward cannot read the registry, a start that reads a config holding one refuses,
    # naming it, never taking it for one that lists no other project, though git follows no include there.
    # One with no include line never reads it
    # (`test_a_registry_steward_cannot_read_refuses_only_what_reads_it`).
    registry = registry_path(os.environ)
    registry.write_text("[[projects]\n")
    git("config", "--global", "includeIf.gitdir:/nowhere/.path", str(lab.tmp / "owner.inc"), cwd=lab.tmp)
    result = lab.start("--kind", "author")
    assert result.returncode == 1, result.stderr
    assert (
        f"the config git reads in {lab.source} holds an include line, whose file steward judges against the "
        "root of every project registered on this host, and it cannot read the registry; correct it"
    ) in result.stderr
    assert f". The error: {registry}: " in result.stderr


@pytest.mark.parametrize(
    "planted, level",
    [
        ("a lane's tree", "--global"),
        ("state", "--local"),
        ("the cache", "--local"),
        ("a plain lane's temporary directory", "--global"),
        ("the repository's refs", "--local"),
        ("a link into state", "--global"),
        ("an include of its own", "--local"),
        ("an include of its own, read by type", "--local"),
        ("another project's state", "--global"),
        ("a link in state", "--global"),
        ("a link to a directory in state", "--global"),
        ("a compare setting, at the copy", "--local"),
    ],
)
def test_an_include_that_leads_where_a_lane_writes_refuses_by_name(tmp_path, planted, level):
    # The owner's config includes a file where a Codex lane writes, of this project or another registered on
    # the host, though it cannot write that config: the include would set what the lane could not as a key.
    # Steward follows none, by the file's real path, nor one such a file includes, nor one whose path as git
    # names it passes a directory a lane writes, where the lane may swap the file, or a directory on its way,
    # for a link to one of the owner's once git read it; and refuses, naming the file and the setting (#429).
    source = tmp_path / "src" / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    url = '[remote "origin"]\n\turl = https://github.com/kulmin/app.git\n'
    file = {
        "a lane's tree": dispatch.worktrees_dir(tmp_path) / "lane_a" / "owner.inc",
        "the cache": tmp_path / "local" / "cache" / "owner.inc",
        "a plain lane's temporary directory": tmp_path / "local" / "t" / "1qea359" / "owner.inc",
        "the repository's refs": source / ".git" / "refs" / "owner.inc",
        "another project's state": tmp_path / "other" / "state" / "owner.inc",
    }.get(planted, tmp_path / "state" / "owner.inc")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(url)
    included, key = file, "remote.origin.url"
    register(tmp_path / "other", os.environ)
    if planted == "a link into state":
        included = tmp_path / "owner.inc"
        included.symlink_to(file)
    elif planted == "a link in state":  # as the lane left it once git read its own file there
        (tmp_path / "owner.inc").write_text(url)
        file.unlink()
        file.symlink_to(tmp_path / "owner.inc")
    elif planted == "a link to a directory in state":
        (tmp_path / "owners").mkdir()
        (tmp_path / "owners" / "owner.inc").write_text(url)
        (tmp_path / "state" / "d").symlink_to(tmp_path / "owners")
        included = tmp_path / "state" / "d" / "owner.inc"
    elif planted.endswith("at the copy"):  # as the copy of how git compares a tree reads it (`own_common`)
        file.write_text("[core]\n\tfilemode = false\n")
        key = "core.filemode"
    elif planted.startswith("an include of its own"):  # the owner's file, which the lane's names
        (tmp_path / "owner.inc").write_text(url)
        file.write_text(f"[include]\n\tpath = {tmp_path / 'owner.inc'}\n")
        key = "include.path"
    git("config", level, "include.path", str(included), cwd=source)
    with pytest.raises(refusals.Refused) as refused:
        if planted.endswith("read by type"):  # as resume reads `submodule.*.active`
            owngit.settings(tmp_path, source, r"^remote\.origin\.url$", kind="bool-or-str")
        elif planted.endswith("at the copy"):
            owngit.own_common(source)
        else:
            gitfetch.origin_url(source, "kulmin/app")
    assert str(refused.value) == (
        f"git in {source} reads a setting steward uses from a file a lane may write, which never steers "
        "steward; unset it in that file, and point no include of yours where a lane writes. The file: "
        f"{included}. The setting: {key}"
    )


@pytest.mark.parametrize(
    "plant, args, reached",
    [
        ("git config diff.external {planted}", ["diff", "HEAD~"], "diff --git"),
        (
            "echo '* diff=planted' > .gitattributes && git config diff.planted.textconv {planted}",
            ["log", "-p"],
            "diff --git",
        ),
        (
            "echo '* merge=planted' > .gitattributes && git config merge.planted.driver {planted}",
            ["-c", "user.name=Test", "-c", "user.email=test@example.com", "merge", "side"],
            "CONFLICT (content)",
        ),
        (
            "git config log.showSignature true && git config gpg.program {planted}",
            ["log", "--format=%s"],
            "main",
        ),
    ],
    ids=["an external diff", "a textconv", "a merge driver", "a gpg program"],
)
def test_no_git_of_stewards_runs_a_command_config_names(tmp_path, monkeypatch, plant, args, reached):
    # What no start, retire or resume runs yet, a diff, a merge or a signed commit's log, runs nothing the
    # repository's config names either, even where the tree's attributes pick it: every git of steward's on a
    # lane's repository runs against a common directory of steward's own (`owngit.source_git`, #132). Each
    # gets as far as the command would run: a merge as far as its conflict.
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    marker, planted, repo = tmp_path / "planted-ran", tmp_path / "planted.sh", tmp_path / "src" / "repo"
    planted.write_text(f"#!/bin/sh\ntouch {marker}\n")
    planted.chmod(0o755)
    # Main and a side branch that both change README, and HEAD signed, as far as its header says, so a check
    # of it runs the gpg program.
    signature = 'print "gpgsig -----BEGIN PGP SIGNATURE-----"; print " -----END PGP SIGNATURE-----"'
    made = f"""
        git init --quiet --initial-branch=main {repo} && cd {repo}
        echo base > README && git add README && git commit --quiet -m base
        git checkout --quiet -b side && echo side > README && git commit --quiet -am side
        git checkout --quiet main && echo main > README && git commit --quiet -am main
        git cat-file commit HEAD | awk '1; /^committer /{{{signature}}}' > signed
        git update-ref HEAD "$(git hash-object -t commit -w signed)" && rm signed
    """
    subprocess.run(made + plant.format(planted=planted), shell=True, cwd=tmp_path, check=True)
    assert reached in owngit.source_git(repo, *args, check=False)
    assert not marker.exists()


def test_retire_stops_an_agent_whose_supervisor_was_killed(lab):
    needs("/proc")
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    (supervisor,) = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor"]
    os.kill(supervisor["pid"], signal.SIGKILL)  # the agent lives on, orphaned, in the supervisor's group
    lab.wait(lambda: not process.alive(supervisor["pid"], supervisor["pid_start"]), what="the supervisor")
    assert subprocess.run(["pgrep", "-g", str(supervisor["pid"])], capture_output=True).returncode == 0
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert subprocess.run(["pgrep", "-g", str(supervisor["pid"])], capture_output=True).returncode == 1
    assert steward("expect", "list", cwd=lab.root).stdout == ""
    assert_retired_again_closes(lab, lane)


def assert_retired_again_closes(lab, lane):
    # An open expectation of a lane already retired (before retire closed them, or by a retire cut off after
    # its event) is closed by retiring it again.
    steward("expect", "add", "--lane", lane, "--what", "worker_done by due", "--due", "1h", cwd=lab.root)
    again = steward("lane", "retire", lane, cwd=lab.root)
    assert again.returncode == 0 and "already retired" in again.stdout
    assert steward("expect", "list", cwd=lab.root).stdout == ""


def test_a_message_to_a_lane_that_never_had_a_session_is_refused(lab):
    lane = lab.started("--kind", "author", "--agent", "codex")  # exits before any thread.started
    lab.wait_kind(lane, "lane.exited")
    sent = steward("lane", "send", lane, "--body", "lost?", cwd=lab.root)
    assert sent.returncode == 1 and "session" in sent.stderr and "lane.message" not in lab.kinds(lane)


def test_a_recorded_pid_whose_start_time_differs_is_never_signalled(lab):
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    stranger = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        forged = {"pid": stranger.pid, "pid_start": "1"}
        lanes.append(lab.root, lane, "lane.supervisor", forged, os.environ, by="root")
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
        assert stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


def test_doctor_recognises_a_lane_by_its_worktree(lab):
    lane = lab.started("--kind", "author")
    result = steward("doctor", "--json", "--project", str(lab.root), cwd=worktree_of(lab, lane))
    assert json.loads(result.stdout)["role"] == "lane"


# A Codex lane may write the log, so each owner-side action takes its target from this host's launch record of
# the lane, never from the lane's events: these forge the events and check the action ignores them.


def started_data(lab, lane):
    return next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.started")


def test_a_supervisor_pid_a_lane_forged_is_never_signalled_by_the_relaunch_or_retire(lab):
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    supervisor = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor")
    lab.wait(lambda: not process.alive(supervisor["pid"], supervisor["pid_start"]), what="the exit")
    owner = subprocess.Popen(["sleep", "60"], start_new_session=True)
    # A group whose leader is gone, as an orphaned agent's is: the relaunch ends such a group first.
    group = subprocess.Popen(
        ["sh", "-c", "sleep 60 & echo $!; read x"],
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        orphan = int(group.stdout.readline())
        leader = {"pid": group.pid, "pid_start": process.start_time(group.pid)}
        group.stdin.close()
        group.wait()
        forged = [("lane.supervisor", leader), ("lane.message", {"text": "the nudge"})]
        for kind, data in forged:
            lanes.append(lab.root, lane, kind, data, os.environ, by=lanes.actor(lane))
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
        assert process.start_time(orphan) is not None  # relaunched, and the forged group left alone
        lab.wait_kind(lane, "lane.exited", 2)

        victim = {"pid": owner.pid, "pid_start": process.start_time(owner.pid)}
        lanes.append(lab.root, lane, "lane.supervisor", victim, os.environ, by=lanes.actor(lane))
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
        assert owner.poll() is None
        # Even a PID and start time that match are signalled only while they run a lane's supervisor.
        with pytest.raises(process.Unidentified):
            process.stop_group(owner.pid, victim["pid_start"], runs=("lane supervise", lane))
        assert owner.poll() is None
    finally:
        owner.kill()
        with contextlib.suppress(ProcessLookupError):
            os.kill(orphan, signal.SIGKILL)


def test_a_group_whose_leader_is_in_its_exit_window_is_ended_whole():
    # A leader past the release of its memory, not yet a zombie, reads an empty command line while its start
    # time still matches: its group is still the recorded one's, so it is ended, a member that ignores
    # SIGTERM with it (#337). The leader blanks its own command line, as /proc shows it in that window.
    needs("/proc")  # through which the leader writes its command line
    blanked = """
import signal, subprocess, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
member = subprocess.Popen(["sleep", "60"])  # SIGTERM stays ignored across its exec
signal.signal(signal.SIGTERM, signal.SIG_DFL)
fields = open("/proc/self/stat", "rb").read().rsplit(b")", 1)[1].split()
start, end = int(fields[45]), int(fields[46])  # fields 48 and 49: arg_start and arg_end
with open("/proc/self/mem", "r+b", buffering=0) as mem:
    mem.seek(start)
    mem.write(bytes(end - start))
print(member.pid, flush=True)
sys.stdin.read()
"""
    argv = [sys.executable, "-c", blanked, "lane", "supervise", "lane_x"]
    leader = subprocess.Popen(argv, start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        member = int(leader.stdout.readline())
        started = process.start_time(leader.pid)
        assert process.command(leader.pid) == ""
        assert process.stop_group(leader.pid, started, grace=WAIT, runs=("lane supervise", "lane_x"))
        deadline = time.monotonic() + WAIT
        while process.start_time(member) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process.start_time(member) is None, "the member that ignores SIGTERM still runs"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(leader.pid, signal.SIGKILL)
        leader.stdin.close()
        leader.stdout.close()
        leader.wait()


@pytest.mark.parametrize("left", ["the lane's", "another group's", "no start on record"])
def test_a_group_whose_leader_is_gone_is_ended_only_through_a_member_of_the_lanes(left):
    # A group whose leader is gone is the recorded supervisor's only through a member steward marked, started
    # since the recorded start: an orphaned agent's is ended. One known only by its number, as a group whose
    # leader ended and whose number went to another group since, or a pid on record without its start time,
    # is never signalled, and steward refuses (#337).
    needs("/proc")  # through which steward identifies a leaderless group
    environ = {name: value for name, value in os.environ.items() if name != "STEWARD_LANE"}
    if left != "another group's":
        environ["STEWARD_LANE"] = "lane_x"
    leaving = ["sh", "-c", "sleep 60 & echo $!; read x"]
    group = subprocess.Popen(
        leaving, start_new_session=True, env=environ, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        member = int(group.stdout.readline())
        started = None if left == "no start on record" else process.start_time(group.pid)
        group.stdin.close()
        group.wait()
        record = {"supervisor": {"via": "background", "pid": group.pid, "pid_start": started}}
        if left == "the lane's":
            plainspawn.end_supervisor("lane_x", record)
            deadline = time.monotonic() + WAIT
            while process.start_time(member) is not None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert process.start_time(member) is None, "the agent the supervisor left still runs"
        else:
            with pytest.raises(refusals.Refused) as refused:
                plainspawn.end_supervisor("lane_x", record)
            why = {
                "another group's": "neither that supervisor nor a process it started is found in it",
                "no start on record": "the supervisor's start time is not on record, so steward cannot tell "
                "whether a process in it is that supervisor or one it started",
            }[left]
            assert str(refused.value) == (
                f"steward cannot identify lane lane_x's supervisor's process group {group.pid}: {why}, so "
                "nothing of it is signalled; stop the lane's agent and whatever it left yourself, then "
                "retire or resume lane_x with `--agent-stopped`"
            )
            assert process.start_time(member) is not None, "steward signalled a group it did not identify"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group.pid, signal.SIGKILL)
        group.stdout.close()
        group.wait()


@pytest.mark.parametrize(
    ("ps", "leader", "platform"),
    [
        ("fails", "gone", "linux"),
        ("silent", "gone", "linux"),
        ("missing", "gone", "linux"),
        ("missing", "gone", "darwin"),
        ("unrunnable", "gone", "darwin"),
        ("fails", "live", "linux"),
        ("missing", "live", "linux"),
    ],
)
def test_a_group_ps_cannot_list_is_a_refusal_never_nothing_left(ps, leader, platform, monkeypatch, tmp_path):
    # A ps that exits non-zero, with a message or none, one that cannot run, or none on PATH, lists no
    # process: steward refuses, its step first and what it was told behind its marker, never "nothing left"
    # while the lane's orphaned agent runs, never "ended" while a live supervisor's group may still hold a
    # process after the signals, and never a traceback, on any system, whatever bytes ps writes (#339).
    needs("/proc")  # through which steward reads a start time, as the ps here is none
    environ = {**os.environ, "STEWARD_LANE": "lane_x"}
    leaving = ["sh", "-c", "sleep 60 & echo $!; read x", "lane supervise", "lane_x"]
    group = subprocess.Popen(
        leaving, start_new_session=True, env=environ, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        member = int(group.stdout.readline())
        record = {
            "supervisor": {"via": "background", "pid": group.pid, "pid_start": process.start_time(group.pid)}
        }
        if leader == "gone":
            group.stdin.close()
            group.wait()
        if ps != "missing":
            said = b"" if ps == "silent" else b"echo 'ps: ung\xfcltig' >&2\n"
            (tmp_path / "ps").write_bytes(b"#!/bin/sh\n" + said + b"exit 1\n")
            (tmp_path / "ps").chmod(0o644 if ps == "unrunnable" else 0o755)
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.setattr(sys, "platform", platform)
        with pytest.raises(refusals.Refused) as refused:
            plainspawn.end_supervisor("lane_x", record)
        monkeypatch.undo()
        told = {
            "fails": b"ps: ung\xfcltig".decode(locale.getpreferredencoding(False), "replace"),
            "silent": "ps exited with status 1",
            "unrunnable": "[Errno 13] Permission denied: 'ps'",
            "missing": "[Errno 2] No such file or directory: 'ps'",
        }[ps]
        step = (
            f"steward cannot list the processes in lane lane_x's supervisor's process group {group.pid}, so "
            "cannot tell what is left; stop the lane's agent and whatever it left yourself, then retire or "
            f"resume lane_x with `--agent-stopped`. The system said: {told}"
        )
        assert str(refused.value) == step
        if leader == "gone":
            assert process.start_time(member) is not None, "steward signalled a group it could not list"
        else:
            assert group.wait(WAIT) < 0, "the supervisor still runs"
    finally:
        monkeypatch.undo()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group.pid, signal.SIGKILL)
        group.stdin.close()
        group.stdout.close()
        group.wait()


def test_a_process_never_seems_to_have_started_before_it_did_where_macos_rounds_its_age_up(
    monkeypatch, fake_bin
):
    # macOS's ps gives 1 s for an age of 0.52 s: a Codex started after its config file was written read as
    # started before it, so `steward adopt` refused it (#614). Faked, with the start as that ps cuts it.
    started = time.time() - 0.52
    start = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(started))
    write_script(
        fake_bin / "ps",
        f'case "$*/$LC_ALL/$TZ" in *lstart=*/C/UTC0) echo "{start}";; *etime=*) echo 00:01;;\n'
        "*) exit 2;; esac",
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    assert started <= process.begun(os.getpid()) <= started + 1


# One process's start as macOS's ps writes it in each locale and zone, as measured there (#624).
STARTS = {
    ("", ""): "Tue Dec 15 04:33:39 2026",  # the owner's own, 8 h ahead of UTC
    ("C", "UTC0"): "Mon Dec 14 20:33:39 2026",
    ("de_DE.UTF-8", ""): "Di. 15 Dez. 04:33:39 2026",
    ("C", "America/New_York"): "Mon Dec 14 15:33:39 2026",
}


@pytest.fixture
def called_from(monkeypatch, fake_bin):
    """macOS's ps, faked, for a process that runs: its start follows the caller's locale and zone, which what
    this returns sets."""
    rows = "\n".join(f"'{where}/{zone}') echo '{said}';;" for (where, zone), said in STARTS.items())
    state = 'case "$*" in *stat=*) echo S; exit;; esac'
    write_script(fake_bin / "ps", f'{state}\ncase "$LC_ALL/$TZ" in\n{rows}\n*) exit 2;; esac')
    monkeypatch.setattr(sys, "platform", "darwin")

    def call(where, zone):
        monkeypatch.setenv("LC_ALL", where)
        monkeypatch.setenv("TZ", zone)

    return call


def test_off_linux_a_process_has_one_start_time_whatever_the_callers_locale_and_zone(called_from):
    # A live supervisor, root or vault's terminal read as another process once the Mac changed its zone, or
    # for a command run in another locale, as over SSH (#624).
    called_from("", "")
    started = process.start_time(os.getpid())
    for where in STARTS:
        called_from(*where)
        assert process.alive(os.getpid(), started), where


@pytest.mark.parametrize("where", STARTS)
def test_off_linux_a_process_on_record_from_before_624_still_runs_and_no_later_one_passes_for_it(
    called_from, where
):
    # A supervisor or root that runs through the update is on record as ps wrote its start in the caller's
    # locale and zone then, so from there it is neither taken for ended nor a later process for it (#624).
    called_from(*where)
    assert process.alive(os.getpid(), STARTS[where])
    assert not process.alive(os.getpid(), STARTS[where].replace(":39", ":38"))


def test_off_linux_a_process_that_ended_reads_as_gone(monkeypatch):
    # ps exits 1 for a pid that names no process, on procps and BSD alike: off Linux that is a supervisor
    # that ended, never a ps that failed, else every retire or resume of such a lane refuses (#339). Its start
    # is an error that `steward adopt` says in one line, for a session that ends as it is adopted (#624).
    ended = subprocess.Popen(["true"])
    ended.wait()
    monkeypatch.setattr(sys, "platform", "darwin")
    assert process.start_time(ended.pid) is None
    with pytest.raises(watch.ERRORS, match=f"process {ended.pid} has ended"):
        process.begun(ended.pid)


def test_off_linux_a_relaunch_whose_start_time_ps_cannot_tell_is_on_record_and_may_run(lab, monkeypatch):
    # Off Linux, spawn asks ps for the started supervisor's start time. A ps that fails then still leaves the
    # new supervisor on record, as one that may run, never DEAD, and a later retire refuses, as it cannot
    # identify its group: never ends the last supervisor's empty group, "nothing left", while the new one
    # writes, nor relaunches it beside a second one. Once ps says no process holds its pid, it has ended
    # (#339).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    last = lanerecord.owned(lab.root, lane)["supervisor"]["pid"]
    lab.wait(lambda: process.start_time(last) is None, what="the last supervisor's end")
    lab.set_behaviour("sleep 60")
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    environ, stand_ins, started, popen = dict(os.environ), lab.tmp / "stand-ins", [], subprocess.Popen
    path = os.environ["PATH"]
    stand_ins.mkdir()
    # ps answers for the last supervisor, which has ended, and fails on the new one's state.
    write_script(
        stand_ins / "ps", f'[ "$2" = stat= ] && [ "$4" != {last} ] && exit 2\nexec {shutil.which("ps")} "$@"'
    )

    def spawned(argv, *args, **kwargs):
        child = popen(argv, *args, **kwargs)
        started.extend([child] if "supervise" in argv else [])
        return child

    try:
        with monkeypatch.context() as patched:
            patched.setattr(subprocess, "Popen", spawned)
            patched.setenv("PATH", f"{stand_ins}{os.pathsep}{os.environ['PATH']}")
            patched.setattr(sys, "platform", "darwin")
            with lanelock.locked(lab.root, lane):
                plainspawn.spawn(lab.root, lane, environ, relaunch=True)
            [supervisor], record = started, lanerecord.owned(lab.root, lane)
            on_record = {"pid": supervisor.pid, "pid_start": None, "unlisted": True, "via": "background"}
            assert record["supervisor"] == on_record
            with pytest.raises(refusals.Refused) as refused:
                plainspawn.end_supervisor(lane, record)
            assert str(refused.value) == (
                f"steward cannot identify lane {lane}'s supervisor's process group {supervisor.pid}: the "
                "supervisor's start time is not on record, so steward cannot tell whether a process in it is "
                "that supervisor or one it started, so nothing of it is signalled; stop the lane's agent and "
                f"whatever it left yourself, then retire or resume {lane} with `--agent-stopped`"
            )
            assert supervisor.poll() is None, "steward signalled a group it could not identify"
            patched.setenv("PATH", path)  # ps answers again
            assert plainspawn.running(record)
            os.killpg(supervisor.pid, signal.SIGKILL)
            supervisor.wait()
            assert not plainspawn.running(record)
    finally:
        for child in started:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()


@pytest.mark.parametrize("fails", ["exit 2", "echo 'ps: illegal option -- o' >&2; exit 1"])
def test_off_linux_a_tmux_supervisor_whose_start_time_ps_cannot_tell_is_on_record_and_may_run(
    project, monkeypatch, tmp_path, fails
):
    # As a spawn's (above), for the supervisor of a new-session that gave no answer, which `resolve` finds
    # through tmux: its pid on record, as one that may run (#339). ps fails with an error status, or with
    # status 1 and a message, as procps and BSD ps do for their errors: only an empty stderr is "no such
    # process". While ps fails, whether it runs is the system's error, never "ended".
    lane, stand_ins = "lane_x", tmp_path / "stand-ins"
    lanes.append(
        project,
        lane,
        "lane.started",
        {"lane": lane, "kind": "author", "backend": "plain"},
        os.environ,
        by="root",
    )
    sent = {"via": "tmux", "tmux": f"steward-{lane}", "sent": int(time.time())}
    worktree = str(dispatch.worktrees_dir(project) / lane)
    lanerecord.write_record(project, lane, {"backend": "plain", "worktree": worktree, "supervisor": sent})
    pane = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        stand_ins.mkdir()
        write_script(stand_ins / "tmux", f'echo "{sent["sent"]} {pane.pid} steward-{lane}"')
        write_script(stand_ins / "ps", f'[ "$2" = stat= ] && {{ {fails}; }}\nexec {shutil.which("ps")} "$@"')
        environ, path = {**os.environ, "STEWARD_TMUX": str(stand_ins / "tmux")}, os.environ["PATH"]
        with monkeypatch.context() as patched:
            patched.setenv("PATH", f"{stand_ins}{os.pathsep}{os.environ['PATH']}")
            patched.setattr(sys, "platform", "darwin")
            plainspawn.resolve(project, lane, environ)
            record = lanerecord.owned(project, lane)
            found = {
                "via": "tmux",
                "pid": pane.pid,
                "pid_start": None,
                "unlisted": True,
                "tmux": sent["tmux"],
            }
            assert record["supervisor"] == found
            with pytest.raises(process.Unlisted):
                plainspawn.running(record)
            patched.setenv("PATH", path)  # ps answers again
            assert plainspawn.running(record)
    finally:
        pane.kill()
        pane.wait()


def test_a_group_left_holding_a_process_after_the_signals_is_a_refusal(monkeypatch):
    # kill(-group) succeeds once it signalled any process of the group, so a process of another user's in it
    # outlives the SIGKILL unseen: the group is not ended, and steward refuses, its step first (#337). Only
    # another user's process makes it, so killpg reaches the leader alone here.
    leading = [
        sys.executable,
        "-c",
        "import subprocess, sys; subprocess.Popen(['sleep', '60']); print(flush=True); sys.stdin.read()",
        "lane",
        "supervise",
        "lane_x",
    ]
    leader = subprocess.Popen(leading, start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        leader.stdout.readline()
        record = {
            "supervisor": {
                "via": "background",
                "pid": leader.pid,
                "pid_start": process.start_time(leader.pid),
            }
        }
        killpg = os.killpg

        def leader_only(group: int, number: int) -> None:
            if group != leader.pid:
                killpg(group, number)
            elif leader.poll() is None:
                os.kill(leader.pid, number)

        monkeypatch.setattr(os, "killpg", leader_only)
        with pytest.raises(refusals.Refused) as refused:
            plainspawn.end_supervisor("lane_x", record)
        step = (
            f"lane lane_x's supervisor's process group {leader.pid} still holds processes after steward's "
            "SIGKILL; stop the lane's agent and whatever it left yourself, then retire or resume lane_x with "
            "`--agent-stopped`. The processes left: "
        )
        assert str(refused.value).startswith(step)
    finally:
        monkeypatch.undo()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(leader.pid, signal.SIGKILL)
        leader.stdin.close()
        leader.stdout.close()
        leader.wait()


@pytest.mark.parametrize("record", ["tmux session, no pid", "no supervisor"])
def test_a_supervisor_with_no_pid_on_record_is_never_taken_for_stopped(lab, monkeypatch, capsys, record):
    # A tmux supervisor whose new-session gave no answer and that then recorded its exit, or one a start cut
    # off never recorded, left no pid on record, so its group, and whatever its agent left in it, cannot be
    # found: a relaunch refuses, saying so, and so does a retire, until the owner stopped it (#337).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    unknown = {"via": "tmux", "tmux": f"steward-{lane}", "sent": int(time.time())}
    lanerecord.update_record(lab.root, lane, supervisor=unknown if record == "tmux session, no pid" else None)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "send", lane, "--body", "go on"]) == 1
    said = f"steward cannot identify lane {lane}'s supervisor's process group, as no pid of it is on record"
    assert said in capsys.readouterr().err
    assert cli.main(["lane", "retire", lane]) == 1 and "--agent-stopped" in capsys.readouterr().err
    assert cli.main(["lane", "retire", lane, "--agent-stopped"]) == 0 and lab.status(lane) == "retired"
    assert [event["kind"] for event in lab.events(lane)].count("lane.supervisor") == 1  # nothing relaunched


@pytest.mark.parametrize(
    ("platform", "ended"),
    [
        ("darwin", "before the SIGTERM"),
        ("darwin", "by the SIGTERM"),
        ("darwin", "by the SIGTERM, listed as exiting at first"),
        ("linux", "by the SIGTERM"),
    ],
)
def test_a_group_no_process_is_listed_in_is_ended_at_an_eperm_of_macos_never_of_linux(
    monkeypatch, fake_bin, tmp_path, platform, ended
):
    # macOS answers EPERM for a group whose every process has ended and is not reaped yet, or is exiting,
    # which its ps lists as `?E` until it is a zombie: read as another user's process, it refused the retire
    # of a lane that had just ended (#614). Linux takes a signal to such a group, so its EPERM is another
    # user's process, which ps does not list where /proc hides it (`hidepid=2`): never an end. Another user's
    # process takes root, so the answer is faked, and the platform from it on: until then steward identifies
    # the leader as it does on the host.
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", "lane_x"]
    leader, killpg = subprocess.Popen(sleeping, start_new_session=True), os.killpg
    if ended.endswith("at first"):
        ps, looked = shutil.which("ps"), tmp_path / "looked"
        exiting = f"{ps} \"$@\" | sed -E 's/^( *[0-9]+ +{leader.pid} +)Z/\\1?E/'"
        write_script(
            fake_bin / "ps",
            f'case "$*" in *pgid=*) [ -e "{looked}" ] || {{ : > "{looked}"; {exiting}; exit; }};; esac\n'
            f'exec {ps} "$@"',
        )

    def eperm(group, number):
        if ended == "before the SIGTERM":
            killpg(group, signal.SIGKILL)
            soon(lambda: process.start_time(group) is None, "end of the leader")
        if process.start_time(group) is None:  # a zombie: the test has not reaped it
            monkeypatch.setattr(sys, "platform", platform)
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        killpg(group, number)

    # Each read steward identifies the group by, in order, which pytest prints beside a failure: the Linux row
    # once found the group unidentified (#684), from a read no rerun showed again
    for name in ("start_time", "command", "_members"):
        read = getattr(process, name)
        monkeypatch.setattr(
            process, name, lambda *args, read=read: print(read.__name__, *args, said := read(*args)) or said
        )
    started = {"via": "background", "pid": leader.pid, "pid_start": process.start_time(leader.pid)}
    monkeypatch.setattr(os, "killpg", eperm)
    try:
        if platform == "linux":
            with pytest.raises(refusals.Refused, match="holds a process steward may not signal"):
                plainspawn.end_supervisor("lane_x", {"supervisor": started})
        else:
            plainspawn.end_supervisor("lane_x", {"supervisor": started})
        assert leader.wait(WAIT) < 0
    finally:
        leader.kill()
        leader.wait()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_group_steward_may_not_signal_refuses_with_its_step_first(lab, monkeypatch, capsys, platform):
    # killpg refuses (EPERM) for a group whose every process another user owns, as a leftover a setuid
    # program made: the retire refuses, steward's step first and what the system said behind its marker,
    # never a traceback (#337), on macOS once the process is still there after the wait (#614). Only another
    # user's process makes it, so it is made at killpg, with the platform from then on.
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", lane]
    held = subprocess.Popen(sleeping, start_new_session=True)
    try:
        started = {"via": "background", "pid": held.pid, "pid_start": process.start_time(held.pid)}
        lanerecord.update_record(lab.root, lane, supervisor=started)
        killpg = os.killpg

        def refused(group: int, number: int) -> None:
            if group == held.pid:
                monkeypatch.setattr(sys, "platform", platform)
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
            killpg(group, number)

        monkeypatch.setattr(os, "killpg", refused)
        monkeypatch.chdir(lab.root)
        assert cli.main(["lane", "retire", lane]) == 1 and lab.status(lane) == "stopped"
        step = (
            f"lane {lane}'s supervisor's process group {held.pid} holds a process steward may not signal; "
            f"stop the lane's agent and whatever it left yourself, then retire or resume {lane} with "
            "`--agent-stopped`"
        )
        assert f"{step}. The system said: [Errno 1] Operation not permitted" in capsys.readouterr().err
    finally:
        held.kill()
        held.wait()


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("plant", ["link", "directory"])
@pytest.mark.parametrize("launch", ["background", "tmux"])
def test_a_log_no_supervisor_can_open_is_one_exit_per_relaunch_said_once_on_either_backend(
    lab, monkeypatch, capsys, launch, plant
):
    # A supervisor in tmux opened the log only itself, so its failure recorded nothing and the watcher
    # started a new session every tick (#234): on both backends each relaunch is refused, counted as one that
    # died, and said once, and none follows the limit.
    if launch == "tmux":
        use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    log = dispatch.worktrees_dir(lab.root) / f"{lane}.log"
    log.unlink()
    log.symlink_to(lab.tmp / "outside") if plant == "link" else log.mkdir()
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    capsys.readouterr()
    for _ in range(lanes.MAX_DELIVERIES + 1):
        plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    rows = lanes.history(lab.root, lane)
    exits = [row for row in rows if row["kind"] == "lane.exited" and row["actor"] == "monitor:lanes"]
    assert len(exits) == lanes.MAX_DELIVERIES and not lanes.read(lab.root, lane).deliverable()
    assert [row["kind"] for row in rows].count("lane.supervisor") == 1  # only the start's
    said = (
        f"{log} is a link, so steward does not use it: {REMEDY}. It leads to: {lab.tmp / 'outside'}"
        if plant == "link"
        else f"{log} is a link, a FIFO or another file steward did not make: remove it, and steward makes it"
        " anew"
    )
    line = f"steward watch lanes: {lane}: the lane's supervisor could not start: {said}"
    assert capsys.readouterr().err.splitlines() == [line] * lanes.MAX_DELIVERIES
    assert not (lab.tmp / "outside").exists()


@pytest.mark.parametrize(
    ("launch", "gone"), [("tmux", "worktree"), ("background", "agent"), ("tmux", "agent")]
)
@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_an_agent_that_cannot_start_is_one_exit_per_relaunch_said_once_on_either_backend(
    lab, monkeypatch, capsys, launch, gone
):
    # A supervisor whose agent could not start wrote only its traceback to the log (#237): tmux starts it in
    # HOME when the worktree is gone, and neither backend checks the agent's executable at a relaunch. Each
    # relaunch is one exit, counted toward the limit and said once, as a refused spawn's: one line each.
    if launch == "tmux":
        use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    record = lanerecord.owned(lab.root, lane)
    missing = record["worktree"] if gone == "worktree" else record["argv"][0]
    shutil.move(missing, lab.tmp / "moved")  # from the short root's filesystem too
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    capsys.readouterr()
    for attempt in range(lanes.MAX_DELIVERIES):
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
        lab.wait_unlocked(lane, "lane.exited", count=attempt + 2)
    assert not plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    error = f"the agent could not start: [Errno 2] No such file or directory: '{missing}'"
    kinds = [event["kind"] for event in lab.events(lane)]
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:]
    assert exits == [{"code": None, "error": error, "delivered": []}] * lanes.MAX_DELIVERIES
    assert kinds.count("lane.supervisor") == 1 + lanes.MAX_DELIVERIES
    assert not lanes.read(lab.root, lane).deliverable()
    lines = capsys.readouterr().err.splitlines()
    assert lines == [f"steward watch lanes: {lane}: {error}"] * lanes.MAX_DELIVERIES


@pytest.mark.parametrize(
    ("launch", "moved"), [("tmux", "executable"), ("background", "checkout"), ("tmux", "checkout")]
)
@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_relaunch_whose_supervisor_records_nothing_is_one_exit_per_relaunch_said_once_on_either_backend(
    lab, monkeypatch, capsys, launch, moved
):
    # `tmux new-session` exits 0 though its pane cannot exec the supervisor, as for a steward venv that moved,
    # and on either backend a steward whose checkout moved exits before its supervisor records anything: the
    # watcher relaunched such a lane every tick, counting nothing and saying nothing (#251). Each relaunch is
    # one exit, counted toward the limit and said once, and none follows the limit.
    if launch == "tmux":
        use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    if moved == "executable":
        monkeypatch.setattr(plainspawn.sys, "executable", str(lab.tmp / "moved" / "python"))
    else:
        monkeypatch.setattr(plainspawn, "CHECKOUT", lab.tmp / "moved")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    capsys.readouterr()
    for _attempt in range(lanes.MAX_DELIVERIES):
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
        lab.wait(
            lambda: not plainspawn.running(lanerecord.owned(lab.root, lane)), what="the supervisor's end"
        )
    assert not plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    error = "the lane's supervisor ended before it recorded anything; the lane's log may say why"
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:]
    assert exits == [{"code": None, "error": error, "delivered": [message["id"]]}] * lanes.MAX_DELIVERIES
    assert lab.kinds(lane).count("lane.supervisor") == 1 + lanes.MAX_DELIVERIES
    lines = capsys.readouterr().err.splitlines()
    assert lines == [f"steward watch lanes: {lane}: {error}"] * lanes.MAX_DELIVERIES


@pytest.mark.parametrize("marker", [{"relaunch": False}, {}], ids=["start", "older"])
def test_a_start_whose_supervisor_records_nothing_is_never_charged_by_the_next_relaunch(lab, capsys, marker):
    # The last launch is a start whose supervisor recorded nothing (`relaunch: false`), or one an older
    # steward recorded without the key: no relaunch of the watcher's ended silently (#251), so the next
    # relaunch charges the message no exit and says nothing.
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    launched = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor")
    supervisor = {key: value for key, value in launched.items() if key != "relaunch"} | marker
    lanes.append(lab.root, lane, "lane.supervisor", supervisor, os.environ, by="root")
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    capsys.readouterr()
    assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    # The relaunch's own exit, which its supervisor writes after it marks the record exited (#324); a charge
    # would be written before `plainrelaunch.relaunch` returns.
    lab.wait_kind(lane, "lane.exited", count=2)
    assert [event["data"]["code"] for event in lab.events(lane) if event["kind"] == "lane.exited"] == [0, 0]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("launch", ["background", "tmux"])
def test_a_launch_whose_brief_cannot_be_read_is_one_exit_said_once_on_either_backend(
    lab, monkeypatch, capsys, launch
):
    # A lane may rewrite the blob store between `lane start` storing the brief and its supervisor reading it,
    # which then ended in a traceback with no exit and nothing said (#245). Spawned again as a first launch,
    # once the first one's session is gone, as no first launch meets one.
    if launch == "tmux":
        use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    if launch == "tmux":
        gone = ["tmux", "-S", lab.tmux_socket, "has-session", "-t", f"=steward-{lane}"]
        lab.wait(lambda: subprocess.run(gone, capture_output=True).returncode, what="the session's end")
    sha = lanerecord.owned(lab.root, lane)["brief"].removeprefix(blobs.PREFIX)
    blobs.path(lab.root, sha).unlink()
    with lanelock.locked(lab.root, lane):
        plainspawn.spawn(lab.root, lane, dict(os.environ), relaunch=False)
    lab.wait_kind(lane, "lane.exited", count=2)
    refused = f"no blob {sha} in {lab.root / 'state' / 'blobs'}"
    error = f"the agent could not start: its brief cannot be read: {refused}"
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"]
    assert exits[1:] == [{"code": None, "error": error, "delivered": []}]
    capsys.readouterr()
    for _tick in range(2):
        lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert capsys.readouterr().err.splitlines() == [f"steward watch lanes: {lane}: {error}"]


@pytest.mark.parametrize("linked", ["blob", "fan-out"])
def test_a_relaunch_whose_message_cannot_be_read_is_one_exit_per_relaunch_said_once(lab, capsys, linked):
    # A long message's text is a blob, which a lane may rewrite before a relaunch delivers it (#245): each
    # relaunch is one exit, counted toward the limit and said once, and none delivers it. A link left at its
    # name, even one to nothing, or at its fan-out directory is there, so refused, never waited for as a blob
    # still syncing (#254), on both readers, the watcher's and the supervisor's (#268).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on " * 1000}, os.environ, by="root")
    sha = message["data"]["text"].removeprefix(blobs.PREFIX)
    store = lab.root / "state" / "blobs"
    elsewhere = lab.tmp / "elsewhere"
    if linked == "blob":
        at = blobs.path(lab.root, sha)
        at.unlink()
        refused = (
            f"blob {sha} in {store} is a symlink or not a regular file, so it is refused: {blobs.FOREIGN}"
        )
    else:
        at = store / sha[:2]
        at.rename(elsewhere)
        refused = f"{at} is a link, so steward does not use it: {REMEDY}. It leads to: {elsewhere}"
    at.symlink_to(elsewhere)
    capsys.readouterr()
    for attempt in range(lanes.MAX_DELIVERIES):
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
        lab.wait_unlocked(lane, "lane.exited", count=attempt + 2)
    assert not plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    error = f"the agent could not start: a message to it cannot be read: {refused}"
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:]
    assert exits == [{"code": None, "error": error, "delivered": [message["id"]]}] * lanes.MAX_DELIVERIES
    assert "lane.resumed" not in lab.kinds(lane)
    lines = capsys.readouterr().err.splitlines()
    assert lines == [f"steward watch lanes: {lane}: {error}"] * lanes.MAX_DELIVERIES


def test_a_message_whose_blob_has_not_synced_yet_waits_for_it_counting_no_delivery(lab, capsys):
    # A long message's text is a blob, which syncs apart from its event (#254): a relaunch's batch stops
    # before it, the watcher holds the next relaunch back, saying so once and counting nothing, and delivers
    # it on the tick after it arrived.
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    lab.set_behaviour("steward lane heartbeat --phase reading")
    first = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    text = "and then " * 1000
    message = lanes.append(lab.root, lane, "lane.message", {"text": text}, os.environ, by="root")
    sha = message["data"]["text"].removeprefix(blobs.PREFIX)
    blobs.path(lab.root, sha).unlink()
    assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    lab.wait_unlocked(lane, "lane.exited", count=2)
    held = {"code": 0, "reason": "its next message's blob has not synced here yet"}
    assert [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:] == [held]
    capsys.readouterr()
    for _tick in range(2):
        lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert lab.kinds(lane).count("lane.supervisor") == 2
    assert lanes.read(lab.root, lane).deliveries == {first["id"]: 1}
    waits = f"its relaunch waits, however long, for message {message['id']}'s blob to sync here"
    missing = f"no blob {sha} in {lab.root / 'state' / 'blobs'}"
    said = f"{waits} (retire the lane should it never arrive): {missing}"
    assert capsys.readouterr().err.splitlines() == [f"steward watch lanes: {lane}: {said}"]
    blobs.put(lab.root, text.encode())
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    lab.wait_kind(lane, "lane.resumed", count=2)
    resumed = [event["data"]["delivered"] for event in lab.events(lane) if event["kind"] == "lane.resumed"]
    assert resumed == [[first["id"]], [message["id"]]]
    lab.wait(lambda: lab.call(3), what="the relaunched agent", lane=lane)
    assert text in lab.call(3)["stdin"]


def test_a_relaunch_held_for_a_message_whose_id_holds_a_token_withholds_only_the_id(lab, monkeypatch, capsys):
    # A message's id is Orca's, or a field of a line a lane forged: a secret-shaped one, as short as an id
    # may be, is withheld alone, never the cause or the remedy the watcher names (#273).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    sha = "0" * 64  # a blob that never synced here
    with monkeypatch.context() as forged:  # a line no append of steward's scrubbed
        forged.setattr(scrub, "check", lambda text: None)
        data = {"text": blobs.PREFIX + sha, "message": AWS}
        lanes.append(lab.root, lane, "lane.message", data, os.environ, by="root")
    capsys.readouterr()
    assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    said = "its relaunch waits, however long, for message withheld's blob to sync here (retire the lane"
    withheld = WITHHELD.replace("GitHub token", "AWS access key id")
    assert capsys.readouterr().err.startswith(f"steward watch lanes: {lane}: {withheld}{said}")


@pytest.mark.parametrize(
    "target",
    [b"outside", b"outside-\xff", b"\xffghp_" + b"A1b2" * 9],
    ids=["dangling", "not-utf-8", "secret"],
)
def test_a_supervisor_that_cannot_open_its_log_records_its_relaunch_exit(lab, target):
    # spawn opens the log first (#234), but a lane may replace it before the supervisor opens it again: with a
    # link to nothing, or to a file whose name is not UTF-8, which the record shows escaped, or withholds,
    # alone, keeping the path and the remedy (#264), when a secret follows a byte that is not UTF-8, which
    # the escape's last digit would hide from the scrub.
    if b"\xff" in target:
        needs("names of any bytes", lab.tmp)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    log = dispatch.worktrees_dir(lab.root) / f"{lane}.log"
    log.unlink()
    outside = lab.tmp / os.fsdecode(target)
    log.symlink_to(outside)
    kept = None if target == b"outside" else b""
    if kept is not None:
        outside.write_bytes(kept)
    secret = target.startswith(b"\xff")
    named = "withheld" if secret else f"{lab.tmp}/outside" + ("" if kept is None else "-\\xff")
    said = f"the lane's supervisor could not start: {log} is a link, so steward does not use it: {REMEDY}"
    said = (WITHHELD if secret else "") + f"{said}. It leads to: {named}"
    assert plainsupervise.supervise(lab.root, lane, dict(os.environ), relaunch=True) == 1
    exited = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1]
    assert exited == {"code": None, "error": said, "delivered": [message["id"]]}
    assert (outside.read_bytes() if outside.exists() else None) == kept


@pytest.mark.parametrize("plant", ["log", "store", "fan-out"])
def test_a_launch_a_link_refuses_withholds_only_its_secret_shaped_target(lab, plant):
    # A lane may link the log, the blob store or a fan-out directory to a directory named like a secret: the
    # exit of the relaunch whose spawn opens that log, of the start that reads its brief and of the relaunch
    # that reads its message there withholds the target alone and still names the link and its remedy (#264).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on " * 1000}, os.environ, by="root")
    link = {
        "log": dispatch.worktrees_dir(lab.root) / f"{lane}.log",
        "store": lab.root / "state" / "blobs",
        "fan-out": blobs.path(lab.root, message["data"]["text"].removeprefix(blobs.PREFIX)).parent,
    }[plant]
    link.rename(lab.tmp / GITHUB_TOKEN)
    link.symlink_to(lab.tmp / GITHUB_TOKEN)
    if plant == "log":  # which spawn opens first (#234)
        plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    else:  # in the supervisor its spawn recorded
        lanerecord.update_record(lab.root, lane, supervisor={"pid": os.getpid()})
        plainsupervise.supervise(lab.root, lane, dict(os.environ), relaunch=plant == "fan-out")
    cause = {
        "log": "the lane's supervisor could not start",
        "store": "the agent could not start: its brief cannot be read",
        "fan-out": "the agent could not start: a message to it cannot be read",
    }[plant]
    said = f"{WITHHELD}{cause}: {link} is a link, so steward does not use it: {REMEDY}. It leads to: withheld"
    exited = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1]
    delivered = [] if plant == "store" else [message["id"]]
    assert exited == {"code": None, "error": said, "delivered": delivered}


@pytest.mark.parametrize("planted", [False, True], ids=["store", "planted-store"])
def test_messages_a_lane_forged_under_long_ids_are_delivered_by_a_relaunch_whose_exit_fits_its_line(
    lab, planted
):
    # A lane may forge messages to itself under ids of any length: a relaunch lists BATCH of them, which took
    # its exit past one line, to a blob a planted store refuses, and a blob the lane's state read character by
    # character, so no delivery counted toward MAX_DELIVERIES (#289). Such a message goes by its event's id.
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    by = lanes.actor(lane)
    forged = [
        lanes.append(
            lab.root, lane, "lane.message", {"text": "go on", "message": f"msg_{n:0100}"}, os.environ, by=by
        )
        for n in range(lanes.BATCH)
    ]
    if planted:
        store = lab.root / "state" / "blobs"
        store.rename(store.with_name("elsewhere"))
        store.symlink_to("elsewhere")
    log = dispatch.worktrees_dir(lab.root) / f"{lane}.log"
    log.unlink()
    log.symlink_to(lab.tmp / "outside")  # so the relaunch's supervisor cannot start, and records its exit
    assert plainsupervise.supervise(lab.root, lane, dict(os.environ), relaunch=True) == 1
    delivered = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1][
        "delivered"
    ]
    assert delivered == [message["id"] for message in forged]
    assert lanes.read(lab.root, lane).deliveries == dict.fromkeys(delivered, 1)


def test_a_start_a_link_with_a_wide_target_refuses_records_its_exit_in_one_line(lab):
    # A link at the store whose target is as wide as a link holds, of 4-byte characters, is cut so the exit
    # still fits one line: it could not move to a blob in the store the link took (#264).
    needs("paths past 1024 bytes")
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    link, wide = lab.root / "state" / "blobs", chr(0x1F600) * 63  # 252 bytes: as long as a name may be
    link.rename(link.with_name(wide))
    link.symlink_to("/../".join([wide] * 15))
    lanerecord.update_record(lab.root, lane, supervisor={"pid": os.getpid()})  # its spawn's record names it
    assert plainsupervise.supervise(lab.root, lane, dict(os.environ), relaunch=False) == 1
    error = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1]["error"]
    cause = (
        f"the agent could not start: its brief cannot be read: {link} is a link, so steward does not use it"
    )
    assert error.startswith(f"{cause}: {REMEDY}. It leads to: ")
    assert wide in error


@pytest.mark.parametrize(
    ("dirs", "target"),
    [
        (8, "x" * 4000),
        (12, "x" * 2400),
        (12, chr(0x1F600) * 1000),
        (1, chr(1) * 3000),  # each 6 bytes in JSON
        (8, "x" * 10),
        (1, "./" * 3000),
        (12, "./" * 1000 + GITHUB_TOKEN + "/." * 1000),
    ],
    ids=["2008-and-4000", "3012-and-2400", "wide", "escaped", "path-only", "target-only", "secret"],
)
def test_an_exit_whose_parts_are_long_shows_each_whole_or_its_start_and_end(dirs, target):
    # However long each part, a project's path of `dirs` 250-character directories or a target, each that is
    # cut keeps its start and its end around the mark, so the cause, the words around the target and the
    # remedy still show; a target that holds a secret is withheld before any cut, which could split it.
    cause = "the agent could not start: its brief cannot be read: "
    project = "/" + "/".join(["p" * 250] * dirs)
    rest = f" is a link, so steward does not use it: {REMEDY}"
    parts = (cause, f"{project}/state/blobs", rest, ". It leads to: ", refusals.Written(target))
    said = log.fitted(*parts)
    assert len(json.dumps(said, ensure_ascii=False).encode()) <= log.ERROR_BYTES + 2  # and its quotes
    assert cause in said and f"/state/blobs{rest}. It leads to: " in said
    for part in log.withheld(*parts):
        if said.startswith(part):
            said = said[len(part) :]
            continue
        start, cut, said = said.partition(log.CUT)
        end = next((said[:size] for size in range(len(said), 0, -1) if part.endswith(said[:size])), "")
        assert cut and start and end and part.startswith(start)
        said = said[len(end) :]
    assert not said


def test_an_agent_that_could_not_start_is_said_once_per_failed_launch_until_the_next(monkeypatch, capsys):
    # What the watcher says follows the latest launch: a later failure is said again, after an agent that ran
    # or with another cause, and a launch since a failure, or an agent's own coded exit, says nothing.
    unstarted = {"code": None, "error": "the agent could not start: gone", "delivered": []}
    events = [
        ("lane.started", {}),
        ("lane.supervisor", {}),
        ("lane.exited", unstarted),
        ("lane.supervisor", {}),
        ("lane.resumed", {"delivered": []}),
        ("lane.heartbeat", {}),
        ("lane.resumed", {"delivered": []}),  # the agent ran and exited, with more to read
        ("lane.exited", unstarted),
        ("lane.exited", {**unstarted, "error": "tmux new-session failed: no server"}),  # a refused spawn
        ("lane.supervisor", {}),
        ("lane.exited", {"code": 1, "error": "Not logged in", "reason": "nothing unread"}),
    ]
    rows = [
        {"id": f"e{index}", "kind": kind, "subject": "lane:lane_1", "data": json.dumps(data)}
        for index, (kind, data) in enumerate(events)
    ]
    monkeypatch.setattr(plainrelaunch, "_UNSTARTED", {})
    said = []
    for end in range(1, len(rows) + 1):
        for _tick in range(2):
            plainrelaunch._say_unstarted(lanes.fold(rows[:end]))
        said.append(capsys.readouterr().err)
    line = "steward watch lanes: lane_1: {}\n".format
    gone, refused = line(unstarted["error"]), line("tmux new-session failed: no server")
    assert said == ["", "", gone, "", "", "", "", gone, refused, "", ""]
    monkeypatch.setattr(plainrelaunch, "_UNSTARTED", {})  # a watcher started while the relaunched agent runs
    plainrelaunch._say_unstarted(lanes.fold(rows[:6]))
    assert capsys.readouterr().err == ""


def test_retire_removes_only_the_worktree_this_host_launched_the_lane_in(lab):
    first, second = lab.started("--kind", "author"), lab.started("--kind", "author")
    for lane in (first, second):
        lab.wait_kind(lane, "lane.exited")
    started, theirs = started_data(lab, first), Path(started_data(lab, second)["worktree"])
    # Another lane's tree, clean and pushed, and another repo for the owner's git.
    forged = {**started, "worktree": str(theirs), "repo": "elsewhere"}
    lanes.append(lab.root, first, "lane.started", forged, os.environ, by=lanes.actor(first))
    lanes.append(lab.root, first, "lane.retired", {}, os.environ, by=lanes.actor(first))  # "nothing to stop"

    assert steward("lane", "retire", first, cwd=lab.root).returncode == 0
    assert theirs.is_dir() and not Path(started["worktree"]).exists()


@pytest.mark.parametrize("whose", ["another lane's", "the owner's"])
def test_a_retire_leaves_another_tree_whose_directory_is_gone_and_the_commit_only_it_holds(either_lab, whose):
    # Another lane's directory, or that of a tree the owner added, is gone (deleted by hand, or a crash), and
    # its detached HEAD alone holds a commit. Retiring a lane removes only that lane's tree: git still lists
    # the other, its git directory and commit there, and the other lane's own retire refuses, naming it
    # (#118, #112). Were steward's removal to take the tree before Orca's, Orca's would prune the repo.
    lab = either_lab
    if whose == "the owner's":
        tree = lab.tmp / "owners"
        git("worktree", "add", "--quiet", "--detach", str(tree), cwd=lab.source)
        git("commit", "--quiet", "--allow-empty", "-m", "only here", cwd=tree)
    else:
        lab.set_behaviour(
            """
            git checkout --quiet --detach && git commit --quiet --allow-empty -m "only here"
            steward lane done --outcome succeeded --body held
            """
        )
        other = lab.started("--kind", "author")
        lab.wait_kind(other, "lane.done")
        tree = Path(worktree_of(lab, other))
    gitdir = Path(git("rev-parse", "--absolute-git-dir", cwd=tree))
    commit = git("rev-parse", "HEAD", cwd=tree)
    shutil.rmtree(tree)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")

    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert not os.path.exists(worktree_of(lab, lane))
    assert (gitdir / "HEAD").read_text().strip() == commit
    assert f"worktree {tree}\n" in git("worktree", "list", "--porcelain", cwd=lab.source)
    if whose == "another lane's":
        kept = steward("lane", "retire", other, cwd=lab.root)
        assert kept.returncode == 1 and f"1 commits not pushed, at HEAD {commit}" in kept.stderr, kept.stderr


@pytest.mark.parametrize(
    "where", ["moved, the copy gone", "nowhere, its record empty", "the owner's tree", "undeletable"]
)
def test_a_retired_tree_git_records_elsewhere_leaves_no_registration_or_is_named(either_lab, where):
    # The lane moved its tree (`git worktree move`) and the copy is gone since, or emptied where git records
    # it, which git counts as none, or rewrote it to the path of a tree the owner added: git no longer lists
    # it at the launch path. A retire that succeeds leaves no registration of the lane's git directory, and
    # one that git records at a tree that is there, another's, stays and is named, that tree untouched (#118),
    # as is one steward cannot delete. The path the lane wrote, which may read as a step, comes only after
    # steward's whole step, behind its marker (#318).
    lab = either_lab
    if where == "undeletable" and os.geteuid() == 0:
        pytest.skip("root deletes a file in a mode-500 directory")
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    worktree, gitdir = Path(worktree_of(lab, lane)), Path(lanerecord.owned(lab.root, lane)["gitdir"])
    if where in ("moved, the copy gone", "undeletable"):
        elsewhere = lab.tmp / "moved"
        git("worktree", "move", str(worktree), str(elsewhere), cwd=lab.source)
        shutil.rmtree(elsewhere)
        if where == "undeletable":  # in its own refs, where an empty directory holds no work
            (gitdir / "refs" / "kept" / "empty").mkdir(parents=True)
            (gitdir / "refs" / "kept").chmod(0o500)
    elif where == "nowhere, its record empty":
        (gitdir / "gitdir").write_text("\n")
    else:
        elsewhere = lab.tmp / AS_STEP
        git("worktree", "add", "--quiet", "--detach", str(elsewhere), cwd=lab.source)
        (gitdir / "gitdir").write_text(f"{elsewhere}/.git\n")

    try:
        retired = steward("lane", "retire", lane, cwd=lab.root)
    finally:
        if where == "undeletable":
            (gitdir / "refs" / "kept").chmod(0o700)
    assert not worktree.exists()
    if where in ("moved, the copy gone", "nowhere, its record empty"):
        assert retired.returncode == 0 and not gitdir.exists(), retired.stderr  # the registration
    else:
        # One the removal left its HEAD and `gitdir` in steward counts as the tree's still, and git lists it
        gone, why = (
            ("its git link gone", "its git directory could not be deleted; make what is left deletable")
            if where == "undeletable"
            else (
                "its directory gone, git still lists it",
                "git records it at another tree that is there; clear that",
            )
        )
        gone = f"the worktree {worktree}, {gone}: "
        why += ", then retire the lane" + (
            "\n" if where == "undeletable" else f". The directory: {elsewhere}\n"
        )
        assert retired.returncode == 1 and gone + why in retired.stderr and gitdir.is_dir(), retired.stderr
        assert retired.stderr.count(AS_STEP) == (where == "the owner's tree"), retired.stderr
    if where == "the owner's tree":
        assert git("status", "--porcelain", cwd=elsewhere) == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
# On Orca, whose removal goes by what git still records, one row for each of what a first retire kept
@pytest.mark.parametrize(
    ("either_lab", "kept", "left"),
    [
        *(
            ("plain", "the tree", f"{what} at the {where}")
            for where in ("tree", "git directory")
            for what in ("a file", "a FIFO")
        ),
        ("plain", "the git directory", "a file at the tree"),
        *(
            (backend, *row)
            for backend in ("plain", "orca")
            for row in (("the git directory", "nothing"), ("both", "nothing"))
        ),
        ("orca", "the tree", "a file at the tree"),
    ],
    indirect=["either_lab"],
)
def test_a_file_left_in_place_of_a_trees_directory_or_its_git_directory_goes_with_its_retire(
    either_lab, kept, left
):
    # A retire that a read-only build directory stopped took the tree's git link, or, a build in the git
    # directory stopping it, of that git directory its HEAD or `gitdir`; meanwhile a process the lane left,
    # running as the user, may put a file or a FIFO at the tree's path or its git directory's. Once
    # the owner follows the remedy, the next retire deletes what is left, that file too, at the path the lane
    # owns: no permission change would make it deletable (#275). A link found there is never followed but
    # refused and named (#214).
    lab = either_lab
    lab.ignore("cache/")
    # In the git directory, in its own refs, where empty directories hold no work.
    build = "cache" if kept == "the tree" else '"$(git rev-parse --absolute-git-dir)"/refs/cache'
    top = " ." if kept == "both" else ""  # the tree's own top too, which keeps its `.git`
    lab.set_behaviour(f"mkdir -p {build}/module && chmod 555 {build}{top}; exec sleep 60")
    lane = lab.started("--kind", "author")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    readonly = [
        worktree / "cache" if kept == "the tree" else gitdir / "refs" / "cache",
        *([worktree] if top else []),
    ]
    lab.wait((readonly[0] / "module").exists, what="the lane's build", lane=lane)
    try:
        stopped = steward("lane", "retire", lane, cwd=lab.root)
        again = steward("lane", "retire", lane, cwd=lab.root)  # before the remedy, as an owner may
    finally:
        for directory in readonly:
            directory.chmod(0o755)  # the remedy
    for refused in (stopped, again):
        assert refused.returncode == 1 and "make what is left deletable" in refused.stderr, refused.stderr
    if left != "nothing":
        what, _, where = left.partition(" at the ")
        path = worktree if where == "tree" else gitdir
        if path.is_dir():
            shutil.rmtree(path)
        path.parent.mkdir(exist_ok=True)  # git deletes `worktrees` with the last tree's git directory
        if what == "a file":
            path.write_text("left\n")
        else:
            os.mkfifo(path)

    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not os.path.lexists(worktree) and not os.path.lexists(gitdir)


def test_a_retired_tree_whose_git_link_the_lane_redirected_is_no_longer_listed(either_lab):
    # Git refuses to remove a tree whose `.git` points elsewhere, and so Orca's removal fails, as Orca answers
    # once it ended it; steward then removes the tree and its own registration, so no list of git's (nor
    # Orca's, which reads it) shows a retired lane's tree.
    lab = either_lab
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    worktree = worktree_of(lab, lane)
    Path(worktree, ".git").write_text("gitdir: /nowhere\n")

    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not os.path.exists(worktree)
    assert worktree not in git("worktree", "list", "--porcelain", cwd=lab.source)


@pytest.mark.parametrize("what", ["a chain past the recursion limit", "a recorded path too long to look up"])
def test_a_retire_removes_what_a_lane_made_that_python_311_raises_on(lab, what):
    # On Python 3.11 `shutil.rmtree` recurses per level and `Path.exists` raises on a name too long, so a
    # chain of directories a lane made in its tree and its git directory, or the path it wrote where git
    # records its tree, made every retire die (#196): steward's removal, which git's refusal leaves it,
    # deletes both, under an open-file limit far below the chain's depth (#189 too, whose check reads it).
    if what == "a chain past the recursion limit":
        needs("paths past 1024 bytes")
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    Path(worktree, ".git").write_text("gitdir: /nowhere\n")
    deepest = {}
    try:
        if what == "a chain past the recursion limit":  # in its own refs: git sees none in the tree (#310)
            refs = gitdir / "refs"  # which an older git (2.43) does not make with the tree
            refs.mkdir(exist_ok=True)
            deepest[refs] = refs
            for _ in range(sys.getrecursionlimit() + 100):  # one level at a time: `makedirs` recurses too
                deepest[refs] /= "a"
                deepest[refs].mkdir()
        else:
            (gitdir / "gitdir").write_text("a" * 300 + "\n")

        few_files = ["sh", "-c", 'ulimit -n 256 && exec "$0" "$@"', CHECKOUT / "bin" / "steward"]
        retire = [*few_files, "lane", "retire", lane]
        retired = subprocess.run(retire, cwd=lab.root, capture_output=True, text=True, timeout=TIMEOUT)
        assert retired.returncode == 0 and not worktree.exists() and not gitdir.exists(), retired.stderr
    finally:  # bottom up, as pytest's own cleanup recurses on 3.11
        for top, at in deepest.items():
            while at != top:
                with contextlib.suppress(FileNotFoundError):
                    at.rmdir()
                at = at.parent


# An agent that takes the owner's bits off a path (argv 1, to the octal mode argv 2) as it is stopped: once
# its SIGTERM handler is in place (argv 3 made), the handler's chmod, then the end of the agent's group.
TAKES_BITS = """\
import os, signal, sys, time

at, mode, ready = sys.argv[1:]


def stopped(number, frame):
    os.chmod(at, int(mode, 8))
    os.killpg(0, signal.SIGKILL)


signal.signal(signal.SIGTERM, stopped)
open(ready, "w").close()
time.sleep(60)
"""


# What of a lane's tree, its git directory or the shared store loses the owner's bits, and the mode it is left
UNREADABLE = [
    *(("tree", 0o000), ("git directory", 0o300), ("refs", 0o000), ("objects", 0o600), ("refs/heads", 0o000)),
    *(("refs as it stops", 0o000), ("refs/heads as it stops", 0o000), ("refs/step", 0o000)),
]
# Once the lane is stopped, a resume makes a retire's own checks of these, so a retire alone proves them
UNREADABLE_ALIKE = [
    *(("tree", 0o600), ("git directory", 0o000), ("git directory", 0o600), ("git directory", 0o100)),
    *(("logs", 0o300), ("index", 0o000), ("git directory/step", 0o000), ("git directory/step", 0o300)),
]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads and searches any directory")
@pytest.mark.parametrize(
    ("what", "mode", "command"),
    [
        *((what, mode, command) for what, mode in UNREADABLE for command in ("retire", "resume")),
        *((what, mode, "retire") for what, mode in UNREADABLE_ALIKE),
    ],
    ids=lambda value: f"{value:03o}" if isinstance(value, int) else value,
)
def test_what_git_reads_made_unreadable_refuses_with_a_remedy_that_keeps_the_lane(lab, command, what, mode):
    # A lane may take bits off its own tree's directory, its git directory or what that holds, which git reads
    # (#104): a retire or a resume refuses in one line naming that and a remedy short of the tree's removal,
    # which would end a lane a resume takes over; followed, it lets the retry go on. So for a directory git
    # can search but steward cannot list, which may hide a link git would follow (`linkcheck.walked`); and
    # for the shared store's refs and objects, which the lane writes too (`git_dirs`): refused before any git,
    # which would find no repository there, at the start's first on a resume (`bitcheck.unreadable_store`);
    # and so for its agent taking them off as it stops, which a walk only after the stop finds. A path a
    # lane's names chose, one that reads as a step too (`/step`), shows only after steward's step (#311).
    stops = what.endswith(" as it stops")
    what = what.removesuffix(" as it stops")
    if stops:
        # Its group ignores SIGTERM, as a background job's may, so the agent's handler alone ends it, once its
        # chmod is done: the chmod lands within the stop, which waits for the group's leader, every run.
        agent, ready = lab.tmp / "takes-bits.py", lab.tmp / "ready"
        agent.write_text(TAKES_BITS)
        args = shlex.join(
            [sys.executable, str(agent), str(lab.source / ".git" / what), f"{mode:o}", str(ready)]
        )
        lab.set_behaviour(f"exec {args}\n")
        # ignored here, so the lane's supervisor and agent inherit it
        ignored = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            paused = lab.started("--kind", "author", "--pr", "7")
        finally:
            signal.signal(signal.SIGTERM, ignored)
        lab.wait(ready.exists, "the agent's SIGTERM handler", lane=paused)
    else:
        lab.set_behaviour("steward lane done --outcome succeeded --body done")
        paused = lab.started("--kind", "author", "--pr", "7")
        lab.wait_kind(paused, "lane.exited")
    launch = lanerecord.owned(lab.root, paused)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    common = gitdir.parent.parent
    at = {"tree": worktree, "git directory": gitdir, "logs": gitdir / "logs", "index": gitdir / "index"}.get(
        what, common / what
    )
    if what.endswith("/step"):
        at = (gitdir if what.startswith("git directory") else common) / "refs" / AS_STEP
        at.mkdir(parents=True)  # an older git (2.43) makes no tree refs
    bits = at.stat().st_mode
    resume = ("lane", "start", "--spec", "-", "--kind", "author", "--pr", "7", "--resume", paused)
    retry = ("lane", "retire", paused) if command == "retire" else resume
    if not stops:
        at.chmod(mode)
    try:
        kept = steward(*retry, cwd=lab.root, stdin="Do the thing.")
    finally:
        at.chmod(bits | (stat.S_IRUSR | stat.S_IWUSR if what == "index" else stat.S_IRWXU))  # the remedy
    assert kept.returncode == 1 and kept.stderr.count("\n") == 1, kept.stderr
    store = what.startswith(("refs", "objects"))
    early = store and command == "resume" and not stops  # refused at the start's first git, before the stop
    then = ", then retire the lane" if command == "retire" else ", then resume it"
    if store:
        top = common / what.split("/")[0]
        cause = f"{top} or a directory in it is not readable and searchable by you"
        refused = denied(cause, top, "" if early else then, at)
        refused = f"steward lane start: {refused}" if early else f"worktree {worktree}: {refused}"
    elif mode & stat.S_IXUSR:  # a retire walks every tree's registration, its name not steward's, first
        top = gitdir.parent if command == "retire" else gitdir
        cause = f"{top} or a directory in it cannot be listed (Permission denied){HIDDEN}"
        refused = f"worktree {worktree}: " + denied(cause, top, then, at)
    elif what == "tree":
        cause = f"{worktree} or a directory in it is not readable and searchable by you"
        tree = f"git cannot read all of the worktree {worktree}, so it may hide work there: "
        refused = tree + denied(cause, worktree, ", then retire or resume the lane again", at)
    else:
        cause = f"{gitdir} or a directory in it is not readable and searchable by you"
        marker = "The directory"
        if what == "index":
            cause, marker = f"{gitdir} holds a file that is not readable by you", "The file"
        refused = f"git cannot read lane {paused}'s worktree {worktree}: "
        refused += denied(cause, gitdir, ", then retire or resume the lane again", at, marker)
    assert kept.stderr.endswith(refused), kept.stderr
    # stopped, but by a resume refused before it stops the lane: which keeps it all the same
    assert lab.kinds(paused)[-1] == ("lane.exited" if early else "lane.stopped")
    lab.set_behaviour("exec sleep 60")
    again = steward(*retry, cwd=lab.root, stdin="Do the thing.")
    assert again.returncode == 0, again.stderr
    if command == "retire":
        assert not worktree.exists() and lab.status(paused) == "retired"
    else:
        assert lanerecord.owned(lab.root, paused).get("resumed_by") == again.stdout.strip()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
@pytest.mark.parametrize(
    ("what", "mode"),
    [
        *(("logs", 0o000), ("logs/refs/heads", 0o000)),
        *(("refs", 0o000), ("objects", 0o600), ("refs/remotes", 0o000)),
    ],
    ids=["logs-000", "logs-heads-000", "refs-000", "objects-600", "remotes-000"],
)
def test_a_start_whose_git_fails_on_a_store_directory_without_bits_names_it_and_the_remedy(
    lab, monkeypatch, capsys, what, mode
):
    # A lane may take bits off what of the shared store it writes (`git_dirs`), which another lane's start
    # reads and writes: its first git finds no repository without refs or objects, the fetch cannot write the
    # base's new tip in refs/remotes, and `worktree add -b` cannot append the new branch's reflog in logs
    # (#313). The start refuses in one line naming the directory and the owner's bits back, then what git
    # said; followed, the retry starts. Only a failed start walks the store: one whose gits succeed pays
    # nothing.
    if what == "refs/remotes":  # origin's main moves, so the fetch writes there (`gitfetch.fetch`)
        moved = git("commit-tree", "main^{tree}", "-p", "main", "-m", "moved", cwd=lab.seed)
        git("push", "--quiet", "origin", f"{moved}:refs/heads/main", cwd=lab.seed)
    common = Path(os.path.realpath(lab.source / ".git"))
    at, top = common / what, common / what.split("/")[0]
    bits = at.stat().st_mode
    at.chmod(mode)
    try:
        refused = lab.start("--kind", "author")
    finally:
        at.chmod(bits | stat.S_IRWXU)  # the remedy
    cause = f"{top} or a directory in it is not readable and searchable by you"
    assert refused.returncode == 1 and refused.stderr.count("\n") == 1, refused.stderr
    named = re.escape(denied(cause, top, "", at).removesuffix("\n"))
    command = "(\\. The command: git .+)?"  # a command that names a branch, behind its marker (#318)
    assert re.search(f": git .+ failed: {named}{command}\\. Git said: .+\n\\Z", refused.stderr), (
        refused.stderr
    )
    walked, unreadable = [], bitcheck.unreadable
    monkeypatch.setattr(bitcheck, "unreadable", lambda *args: walked.append(args) or unreadable(*args))
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    capsys.readouterr()
    assert cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 0
    lab.wait_kind(capsys.readouterr().out.strip(), "lane.exited")
    assert walked == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
@pytest.mark.parametrize("case", ["branch", "stale-head"])
def test_a_start_steward_refuses_keeps_its_reason_though_the_store_lacks_bits_elsewhere(lab, case):
    # A store directory no git of the start's reads, without the owner's bits, is no reason for a start that
    # steward refused itself, before the lane id or at its gate's head (#313): that reason stands, no chmod.
    stale = git("rev-parse", "main", cwd=lab.seed)
    args, reason = {
        "branch": (("--kind", "author", "--branch", "steward/v1.0"), NOT_A_LANE_BRANCH),
        "stale-head": (("--kind", "gate", "--pr", "7", "--head", stale), "PR #7's head is "),
    }[case]
    unrelated = Path(os.path.realpath(lab.source / ".git"), "objects", "zz")
    unrelated.mkdir(mode=0)
    try:
        refused = lab.start(*args)
    finally:
        unrelated.rmdir()
    assert refused.returncode == 1 and reason in refused.stderr, refused.stderr
    assert "not readable" not in refused.stderr, refused.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
def test_a_refused_start_that_leaves_its_tree_names_that_before_the_store_directory(lab, monkeypatch, capsys):
    # A start whose `worktree add` failed on a store directory without bits, and whose removal left
    # something, names what is left for `lane retire` among steward's steps, before the path a lane's names
    # chose, behind its marker (#311, #313).
    heads = Path(os.path.realpath(lab.source / ".git"), "logs", "refs", "heads")
    top = heads.parent.parent
    monkeypatch.setattr(laneremove, "remove", lambda *args: [("the worktree W",)])
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    bits = heads.stat().st_mode
    heads.chmod(0)
    try:
        code = cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")])
    finally:
        heads.chmod(bits)
    err = capsys.readouterr().err
    lane = err.split(": ")[1]
    cause = f"{top} or a directory in it is not readable and searchable by you"
    left = f"; left for `steward lane retire {lane}`: the worktree W"
    assert code == 1 and f" failed: {denied(cause, top, left, heads)[:-1]}. The command: git " in err, err


@pytest.mark.parametrize("cause", ["link", "leads"])
@pytest.mark.parametrize("by", ["retire", "resume"])
def test_a_link_refusal_names_the_path_a_lane_chose_only_after_stewards_whole_step(lab, by, cause):
    # A lane names a link it makes in its git directory, or the directory an owner's link it re-points leads
    # its tree to, so that the name reads as a step of steward's: the retire, or the resume, gives steward's
    # cause and whole step first, and the name only behind a fixed marker, the refusal's last part (#318).
    if cause == "leads":  # an owner's link at local/, there at the start, which the lane re-points
        owners = lab.tmp / "owners"
        (owners / "local").mkdir(parents=True)
        with contextlib.suppress(FileNotFoundError):  # local/, made at the first start
            (lab.root / "local").rename(owners / "local")
        (lab.root / "local").symlink_to(owners / "local")
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_unlocked(lane, "lane.exited")
    launch = lanerecord.owned(lab.root, lane)
    if cause == "link":
        (named := Path(launch["gitdir"], AS_STEP)).symlink_to(lab.tmp)
        marker = "The link"
    else:
        shutil.copytree(owners / "local", lab.tmp / AS_STEP, symlinks=True)
        (lab.root / "local").unlink()
        (lab.root / "local").symlink_to(lab.tmp / AS_STEP)
        named, marker = lab.tmp / AS_STEP / "worktrees" / lane, "It leads to"
    if by == "retire":
        kept = steward("lane", "retire", lane, cwd=lab.root)
    else:
        kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
    step = "; clear that, then " + ("retire the lane" if by == "retire" else "resume it")
    assert kept.returncode == 1 and kept.stderr.endswith(f"{step}. {marker}: {named}\n"), kept.stderr
    assert kept.stderr.count(AS_STEP) == 1, kept.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
@pytest.mark.parametrize("shape", ["store", "fallback", "left"])
def test_a_refused_start_quotes_what_git_said_only_after_stewards_whole_step(monkeypatch, tmp_path, shape):
    # A start refused once one of its gits failed: steward's words of that git, the store directory a lane
    # took the owner's bits off with them back, and what the start leaves for `lane retire`, which may hold
    # git's words of its own, all come first; the git's command, which names a branch a lane or origin chose,
    # and what git said, which a lane can make say anything, only behind their markers, with no word of
    # steward's after them (#318, #320). git takes a branch with U+00A0 for its spaces, which reads as a step.
    source, worktree, branch = tmp_path / "app", tmp_path / "W", AS_STEP.replace(" ", chr(0xA0))
    git("init", "--quiet", str(source), cwd=tmp_path)
    fake = tmp_path / "fake-git"
    fake.mkdir()
    (fake / "git").write_text('#!/bin/sh\nprintf "%s\\n" "$SAID" >&2\nexit 1\n')
    (fake / "git").chmod(0o755)

    def failed(said, *command):
        """The refusal of a git of steward's that says `said` on stderr and fails, as git run on a store a
        lane wrote can say anything."""
        with monkeypatch.context() as patched:
            patched.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
            patched.setenv("SAID", said)
            with pytest.raises(gitrun.Failed) as raised:
                gitrun.git(*command, cwd=tmp_path)
        return raised.value

    leaves, quoted = f"the worktree {worktree}", ""
    if shape == "left":  # as `orcatree.OrcaTree.remove` names a tree whose detach failed
        detach = ("git could not detach it from its branch: ", *refusals.parts(failed(AS_STEP, "status")))
        left = [lanetree.left(worktree, None, *detach)]
        leaves += ", no git directory on record: git could not detach it from its branch: git status failed"
        leaves, quoted = leaves + "; clear that, then retire the lane", f". Git said: {AS_STEP}"
    else:
        left = [(leaves,)]
    step = ("; left for `steward lane retire L`: ", *laneaction.joined(left))
    add = (
        "worktree",
        "add",
        "--quiet",
        "--no-checkout",
        "-b",
        refusals.Written(branch),
        str(worktree),
        "abc",
    )
    error = failed(f"y{AS_STEP}", *add)
    tags = Path(os.path.realpath(source / ".git"), "refs", "tags")
    tags.chmod(0 if shape == "store" else 0o755)
    try:
        refused = lanecmd.recordable(*startchecks.denied(source, error, step))
    finally:
        tags.chmod(0o755)
    then = f"; left for `steward lane retire L`: {leaves}"
    if shape == "store":
        cause = f"{tags.parent} or a directory in it is not readable and searchable by you"
        then = f": {denied(cause, tags.parent, then, tags)[:-1]}"
    command = f". The command: git {' '.join(add)}"
    assert refused == f"git worktree add failed{then}{command}. Git said: y{AS_STEP}{quoted}"


def test_a_trees_removal_deletes_nothing_through_a_link(tmp_path):
    # A lane's tree may hold a link out of it, or a process that outlived its stop may put one where the tree
    # was: the removal deletes that link alone, or nothing, never what it leads to (#176).
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("kept\n")
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "out").symlink_to(outside)
    assert filesystem.delete(tree) is None and not os.path.lexists(tree)
    for target in (outside, outside / "file"):  # a link at the top is named as one, for every caller
        tree.unlink(missing_ok=True)
        tree.symlink_to(target)
        path, error = filesystem.delete(tree)
        assert (path, error.errno) == (str(tree), errno.ELOOP)
        assert tree.is_symlink() and (outside / "file").read_text() == "kept\n"
    tree.unlink()
    tree.write_text("a file a lane left in its place\n")
    assert filesystem.delete(tree) is None and not os.path.lexists(tree)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_a_trees_removal_deletes_it_below_a_directory_the_user_may_search_but_not_read(tmp_path):
    # The project may lie below a directory its user may search but not read, as a shared `/srv` or a `/home`
    # of mode 0711: the removal opens those above the tree's parent only to search, so it deletes the tree
    # there, as `git worktree remove` did.
    real = Path(os.path.realpath(tmp_path))
    tree = real / "shared" / "project" / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "file").write_text("x\n")
    (real / "shared").chmod(0o311)
    try:
        filesystem.delete(tree)
    finally:
        (real / "shared").chmod(0o700)
    assert not os.path.lexists(tree)


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in any directory")
@pytest.mark.parametrize(
    ("recorded", "unwritable"),
    [("its own tree", "top"), ("another tree that is there", "build"), ("another tree that is there", "top")],
)
def test_a_removal_names_what_a_build_left_in_the_tree_first(tmp_path, recorded, unwritable):
    # A lane's build may leave a directory in its tree read-only, its top too, which keeps the tree's `.git`:
    # the removal names what is left and the remedy that fits, whether its git link is whole or not. The git
    # directory goes when git records it at this tree, as `git worktree remove` took it, and stays when the
    # lane rewrote its `gitdir` to name another tree that is there, which a later retire names once the tree
    # is gone.
    real = Path(os.path.realpath(tmp_path))
    tree, gitdir, other = real / "worktrees" / "lane", real / "git" / "worktrees" / "lane", real / "other"
    for each in (tree / "build", gitdir, other):
        each.mkdir(parents=True)
    (tree / "build" / "out").write_text("x\n")
    (other / ".git").write_text(f"gitdir: {gitdir}\n")
    (tree / ".git").write_text(f"gitdir: {gitdir}\n")
    own = recorded == "its own tree"
    (gitdir / "HEAD").write_text("ref: refs/heads/lane\n")  # as every tree's git directory holds
    (gitdir / "gitdir").write_text(f"{(tree if own else other) / '.git'}\n")
    kept = tree if unwritable == "top" else tree / "build"
    kept.chmod(0o555)
    try:
        left = lanetree.remove_worktree({"worktree": str(tree), "resolved": str(tree), "gitdir": str(gitdir)})
    finally:
        kept.chmod(0o700)
    link = "whole" if not own and unwritable == "top" else "gone"  # `.git` kept, and the git directory
    deletable = "steward could not delete all of it; make what is left deletable, then retire the lane"
    assert ["".join(each) for each in left] == [f"the worktree {tree}, its git link {link}: {deletable}"]
    assert gitdir.exists() != own and (tree / "build").exists()


@pytest.mark.parametrize(
    ("tree_is", "gitdir_is", "kept", "named"),  # what holds its content after, and the link the refusal names
    [
        ("there", "there", "", ""),
        ("there", "gone", "", ""),
        ("there", "not on record", "gitdir", ""),
        ("there", "a dangling link", "tree", "gitdir"),
        ("there", "swapped first", "gitdir", "gitdir"),
        ("there", "swapped last", "gitdir", "gitdir"),
        ("gone", "there", "", ""),
        ("gone", "gone", "", ""),
        ("gone", "not on record", "gitdir", ""),
        ("gone", "a dangling link", "", "gitdir"),
        ("gone", "swapped first", "gitdir", "gitdir"),
        ("a link", "there", "tree gitdir", "tree"),
        ("a link", "gone", "tree", "tree"),
        ("a link", "not on record", "tree gitdir", "tree"),
        ("a link", "a dangling link", "tree", "tree"),
        ("swapped first", "there", "tree gitdir", "tree"),
        ("swapped first", "gone", "tree", "tree"),
        ("swapped first", "not on record", "tree gitdir", "tree"),
        ("swapped last", "there", "", "tree"),
    ],
)
def test_a_removal_keeps_what_a_link_holds_and_names_it_with_its_remedy_whatever_else_is_gone(
    tmp_path, monkeypatch, tree_is, gitdir_is, kept, named
):
    # The removal meets its tree and git directory in any of these states: there, gone (Orca's `worktree rm`
    # takes the git directory), not on record (an older steward's launch record), a link a lane made, or one
    # a process the lane left swaps in after the removal's look, before its first deletion or its last. It
    # deletes what it can, never through a link, and a link keeps the git directory while the tree is there;
    # the refusal names the link, with the remedy that fits it, whatever else is gone. What a swap moved
    # away is untouched, byte for byte (#214).
    real = Path(os.path.realpath(tmp_path))
    tree, gitdir, other = real / "worktrees" / "lane", real / "git" / "worktrees" / "lane", real / "other"
    for each in (tree, gitdir, other / "empty"):
        each.mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {gitdir}\n")
    (gitdir / "gitdir").write_text(f"{tree / '.git'}\n")
    places, states, held = {"tree": tree, "gitdir": gitdir}, {"tree": tree_is, "gitdir": gitdir_is}, {}

    def link(name):  # moves it away, if it is there, and links an empty directory in its place
        with contextlib.suppress(FileNotFoundError):
            places[name].rename(other / name)
        places[name].symlink_to(other / "empty")
        held.update({path: path.read_bytes() for path in other.rglob("*") if path.is_file()})

    for name, state in states.items():
        if state in ("gone", "a dangling link"):
            shutil.rmtree(places[name])
        if state == "a dangling link":
            places[name].symlink_to(real / "nowhere")
        elif state == "a link":
            link(name)
    deletes, delete = [], filesystem.delete

    def deleting(path):
        deletes.append(path)
        for name, state in states.items():
            if state == ("swapped first", "swapped last")[len(deletes) - 1]:
                link(name)
        delete(path)

    monkeypatch.setattr(filesystem, "delete", deleting)
    launch = {"worktree": str(tree), "resolved": str(tree), "gitdir": str(gitdir)}
    if gitdir_is == "not on record":
        launch = {"worktree": str(tree)}
    left = lanetree.remove_worktree(launch)
    refused = f"is a link{FOUND}; clear that, then retire the lane"
    assert ["".join(each) for each in left] == [
        f"the worktree {tree}: {places[at]} {refused}" for at in named.split()
    ]
    marks = {"tree": ".git", "gitdir": "gitdir"}  # in place, or where a swap moved it
    assert {
        name
        for name, mark in marks.items()
        if (places[name] / mark).exists() or (other / name / mark).exists()
    } == set(kept.split())
    assert {path: path.read_bytes() for path in held} == held


@pytest.mark.parametrize(
    ("backend", "gitdir_is"),
    [
        ("orca", "there"),
        ("orca", "gone"),
        ("plain", "there"),
        ("plain", "not on record"),
        ("plain", "removing"),
    ],
)
def test_a_link_at_the_tree_is_refused_in_words_true_whatever_would_run_there(tmp_path, backend, gitdir_is):
    # A link a lane made at its tree keeps it, on either backend, with its git directory there, gone, never on
    # record (an older steward's record), or taken by a removal (`removing`). What would follow the link
    # differs with each, as Orca's detach and `worktree rm` run only while the git directory is there and no
    # git of steward's runs in a tree without one, so the refusal names none, nor what stays, which a removal
    # by name may have deleted through it: only that steward deletes nothing through it, and the remedy
    # (#277). Nothing is removed, and the record is left as it was.
    root = Path(os.path.realpath(tmp_path))
    tree, gitdir, other = root / "local" / "worktrees" / "lane", root / "git" / "lane", root / "other"
    for each in (tree.parent, gitdir, other):
        each.mkdir(parents=True)
    (other / "file").write_text("kept\n")
    tree.symlink_to(other)
    record = {"backend": backend, "kind": "author", "worktree": str(tree), "resolved": str(tree)}
    record |= {} if gitdir_is == "not on record" else {"gitdir": str(gitdir)}
    record |= {"removing": "f" * 40} if gitdir_is == "removing" else {}
    if gitdir_is in ("gone", "removing"):
        gitdir.rmdir()
    lanerecord.write_record(root, "lane_01L", record)
    left = laneremove.remove(root, "lane_01L", laneaction.BACKENDS[backend](root, {}), record, None)
    assert ["".join(each) for each in left] == [
        f"the worktree {tree}: {tree} is a link{FOUND}; clear that, then retire the lane"
    ]
    assert lanerecord.owned(root, "lane_01L") == record and (other / "file").read_text() == "kept\n"


@pytest.mark.parametrize("shape", ["a deep branch beside shallow ones", "a 2,100-level chain"])
def test_a_trees_removal_deletes_all_of_it_however_deep(tmp_path, shape):
    # A lane may nest directories in its tree deeper than any bound of the link check (#197): the removal
    # deletes all of it, as `shutil.rmtree` does, the deep path and all beside it.
    tree = tmp_path / "tree"
    tree.mkdir()
    beside = shape == "a deep branch beside shallow ones"
    name, levels = ("a" * 10, 410) if beside else ("a", 2100)
    for sibling in "bcdefgh" if beside else "":
        (tree / sibling / "src").mkdir(parents=True)
        (tree / sibling / "src" / "f.py").write_text("x\n")
    fd = os.open(tree, os.O_RDONLY)
    try:
        for _ in range(levels):  # one level at a time: the path grows longer than any lookup by name takes
            os.mkdir(name, dir_fd=fd)
            fd, above = os.open(name, os.O_RDONLY, dir_fd=fd), fd
            os.close(above)
    finally:
        os.close(fd)
    try:
        filesystem.delete(tree)
        assert not os.path.lexists(tree)
    finally:  # `rm` walks as deep as a lane makes a chain
        subprocess.run(["rm", "-rf", str(tree)], check=True)


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches and reads any directory")
@pytest.mark.parametrize("mode", [0o644, 0o000], ids=["644", "000"])
def test_a_directory_steward_cannot_search_stops_neither_the_link_check_nor_the_removal(tmp_path, mode):
    # A lane may take the search bit off a directory in its git directory or tree (`chmod -R 644`), or every
    # bit: git can no more look in it than steward, so the link check reads past it, finding no link, and the
    # removal deletes all around it, as `shutil.rmtree` did, and it too when empty, which that left at 000.
    real = Path(os.path.realpath(tmp_path))
    gitdir, tree = real / "gitdir", real / "tree"
    for each in ["gitdir/logs", "gitdir/refs/heads", "gitdir/x/sub", "tree/a/deep", "tree/x", "tree/z/deep"]:
        (real / each).mkdir(parents=True)
    for each in (gitdir / "x/f", tree / "a/f"):
        each.write_text("x\n")
    (gitdir / "x").chmod(mode)
    (tree / "x").chmod(mode)
    try:
        assert (
            linkcheck.followed({"worktree": str(real), "resolved": str(real), "gitdir": str(gitdir)}) is None
        )
        filesystem.delete(tree)
        assert not os.path.lexists(tree)
    finally:
        for each in (gitdir / "x", tree / "x"):
            with contextlib.suppress(FileNotFoundError):
                each.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any directory")
def test_the_link_check_resolves_no_path_per_directory_it_cannot_open(tmp_path, monkeypatch):
    # A lane may put thousands of directories nobody can open at the bottom of a deep chain in its git
    # directory, within both of the walk's bounds: the link check, before every git of steward's there and so
    # on every tick of the watcher, still finds the one among them git can search (mode 100), which may hide
    # a link (#183), and names it, but never looks one up by its path, nor joins it, a cost that grows with
    # the depth, which took seconds (#197). The git directory itself at mode 100 is named as well.
    real = Path(os.path.realpath(tmp_path))
    gitdir = real / "gitdir"
    levels, closed = 50, 50
    bottom = gitdir.joinpath(*["a"] * levels)
    bottom.mkdir(parents=True)
    for name in range(closed):
        (bottom / f"c{name}").mkdir(0o100 if name == closed // 2 else 0o000)
    launch = {"worktree": str(real), "resolved": str(real), "gitdir": str(gitdir)}
    join, names, below = os.path.join, [], []

    def by_name(call):
        def counted(path, *args, **kwargs):
            if kwargs.get("dir_fd") is None and str(path).startswith(f"{gitdir}{os.sep}"):
                below.append(path)
            return call(path, *args, **kwargs)

        return counted

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os.path, "join", lambda *parts: names.append(len(parts)) or join(*parts))
            for name in ("access", "lstat", "open", "scandir", "stat"):
                patch.setattr(os, name, by_name(getattr(os, name)))
            cause = linkcheck.followed(launch)
    finally:
        for name in range(closed):
            (bottom / f"c{name}").chmod(0o700)
    assert cause and cause[-1] == str(bottom / f"c{closed // 2}") and "cannot be listed" in cause[1], cause
    assert below == [] and sum(names) < 2 * (levels + closed), (below[:3], sum(names))
    gitdir.chmod(0o100)
    try:
        cause = linkcheck.followed(launch)
    finally:
        gitdir.chmod(0o700)
    assert cause and cause[-1] == str(gitdir) and "cannot be listed" in cause[1], cause


@pytest.mark.parametrize("by", ["the removal", "the link check"])
def test_a_tree_walk_never_climbs_out_through_a_directory_moved_meanwhile(tmp_path, monkeypatch, by):
    # The walk holds few descriptors, so it climbs out of some directories through their `..` (here `a`'s); a
    # process that outlived the lane's stop may move the directory it is in out of the tree meanwhile: the
    # walk climbs only into the directory it came down from, so the removal deletes nothing by name from where
    # steward runs, and the link check names the directory that moved (#176).
    tree, outside = Path(os.path.realpath(tmp_path)) / "tree", tmp_path / "outside"
    (tree / "a" / "b").mkdir(parents=True)
    outside.mkdir()
    for each in (tree, outside):
        (each / "file").write_text("kept\n")
    monkeypatch.chdir(outside)
    walk = filesystem.directories

    def moving(top, *bound, **at):
        for step in walk(top, *bound, **at):
            yield step
            if Path(step[0]()).parts[-3:] == ("tree", "a", "b"):  # relative, from the removal's descriptor
                (tree / "a").rename(outside / "a")

    monkeypatch.setattr(filesystem, "directories", moving)
    if by == "the removal":
        filesystem.delete(tree)
        assert (outside / "file").read_text() == "kept\n" and (outside / "a").is_dir()
    else:
        assert linkcheck.followed({"worktree": str(tree), "resolved": str(tree), "gitdir": str(tree)}) == (
            str(tree),
            " holds a directory that changed as steward read it",
            HIDDEN,
            ". The directory: ",
            str(tree / "a"),
        )


@pytest.mark.parametrize("code", [errno.ESTALE, errno.EMFILE, errno.EACCES])
def test_the_link_check_names_the_path_of_a_directory_a_filesystem_calls_stale(tmp_path, monkeypatch, code):
    # A network filesystem (NFS, FUSE) may answer ESTALE as steward lists a directory removed on the server:
    # the link check names that directory's path, as for any it cannot read, never what the call was given;
    # steward's own limit (open files) stopping it is named as that, never as the lane's. A permission bit,
    # as a filesystem that reads an entry's type with `lstat` meets in a directory it cannot search, is
    # named with the owner's bits back as its remedy (#104).
    real = Path(os.path.realpath(tmp_path))
    (real / "gitdir" / AS_STEP).mkdir(parents=True)  # a name a lane chose, shown after steward's step (#311)
    sub, scandir = os.stat(real / "gitdir" / AS_STEP), os.scandir

    def stale(path):
        if isinstance(path, int) and os.path.samestat(os.fstat(path), sub):
            raise OSError(code, os.strerror(code), path)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", stale)
    launch = {"worktree": str(real), "resolved": str(real), "gitdir": str(real / "gitdir")}
    at = str(real / "gitdir" / AS_STEP)
    gitdir = str(real / "gitdir")
    if code == errno.EMFILE:
        told = (gitdir, f" holds a directory steward could not read (Too many open files){HIDDEN}")
    elif code == errno.EACCES:
        cause = f" or a directory in it cannot be read (Permission denied){HIDDEN}"
        told = (gitdir, cause, "; make ", gitdir, RESTORE)
    else:
        told = (gitdir, f" or a directory in it cannot be read ({os.strerror(code)}){HIDDEN}")
    told += (". The directory: ", at)  # the name a lane chose, behind its marker (#318)
    assert linkcheck.followed(launch) == told


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 directory")
@pytest.mark.parametrize("what", ["lock", "directory"])
def test_what_a_live_git_renames_or_removes_as_a_retire_reads_the_store_is_gone_never_unreadable(
    tmp_path, monkeypatch, what
):
    # A live lane's git writes the shared store while a retire or a resume reads it (`unreadable_store`): it
    # commits a ref by writing `<ref>.lock` and renaming it into place, and removes what it is done with. What
    # it moves between the walk's listing and its check is gone, never refused as unreadable (#104): here the
    # lock renamed, or a directory the walk could not open removed, just before the check.
    heads = tmp_path / ".git" / "refs" / "heads"
    heads.mkdir(parents=True)
    at = heads / ("feature.lock" if what == "lock" else "feature")
    if what == "lock":
        at.write_text("0" * 40 + "\n")
    else:
        at.mkdir(mode=0o000)
    access = os.access

    def git(path, mode, **options):  # the concurrent writer, in step with the walk
        if path == at.name and os.path.lexists(at):
            at.rename(heads / "feature") if what == "lock" else at.rmdir()
        return access(path, mode, **options)

    monkeypatch.setattr(os, "access", git)
    assert bitcheck.unreadable_store(tmp_path) is None
    assert not os.path.lexists(at)  # the writer ran


@pytest.mark.parametrize("directory", ["there", "gone"])
def test_a_tree_git_keeps_locked_is_named_and_retires_once_unlocked(either_lab, directory):
    # Git refuses to remove a locked tree, as Orca does, and so does steward: the retire keeps all of it, the
    # lock, its git directory and HEAD, and names the lock, which once the owner lifts it, the retire removes.
    lab = either_lab
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    git("worktree", "lock", str(worktree), cwd=lab.source)
    head = (gitdir / "HEAD").read_text()
    if directory == "gone":
        shutil.rmtree(worktree)

    kept = steward("lane", "retire", lane, cwd=lab.root)
    locked = f"git keeps it locked ({gitdir / 'locked'}); clear that, then retire the lane\n"
    assert kept.returncode == 1 and locked in kept.stderr, kept.stderr
    assert (gitdir / "HEAD").read_text() == head and worktree.exists() == (directory == "there")
    git("worktree", "unlock", str(worktree), cwd=lab.source)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not gitdir.exists() and not worktree.exists(), retired.stderr


def test_a_lane_started_naming_another_lane_never_steers_the_supervisor_into_that_lane(lab):
    lab.set_behaviour(f'while [ ! -e "{lab.tmp}/go-$STEWARD_LANE" ]; do sleep 0.05; done')
    first, second = lab.started("--kind", "author"), lab.started("--kind", "author")
    forged = {**started_data(lab, first), "lane": second}
    lanes.append(lab.root, first, "lane.started", forged, os.environ, by=lanes.actor(first))
    (lab.tmp / f"go-{first}").touch()
    lab.wait(
        lambda: "lane.exited" in lab.kinds(first) + lab.kinds(second),
        what="the first lane's exit",
        lane=first,
    )

    assert "lane.exited" in lab.kinds(first) and "lane.exited" not in lab.kinds(second)
    assert not lanerecord.owned(lab.root, second).get("exited")
    assert steward("lane", "send", second, "--body", "hello", cwd=lab.root).returncode == 0
    assert lab.kinds(second).count("lane.supervisor") == 1  # never two agents in one tree


def test_a_lane_with_no_launch_record_here_is_refused_until_retired_by_hand(lab):
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(started_data(lab, lane)["worktree"])
    record = lanerecord.state_dir(lab.root) / f"{lane}.launch.json"
    record.unlink()  # started by an older steward, or on another host

    for action in (["retire", lane], ["send", lane, "--body", "hello"]):
        refused = steward("lane", *action, cwd=lab.root)
        assert refused.returncode == 1 and "has no launch record on this host" in refused.stderr
    assert "--by-hand" in steward("lane", "retire", lane, cwd=lab.root).stderr
    assert worktree.is_dir() and lab.status(lane) != "retired"

    by_hand = steward("lane", "retire", lane, "--by-hand", cwd=lab.root)
    assert by_hand.returncode == 0 and "nothing stopped or removed" in by_hand.stdout
    assert lab.status(lane) == "retired" and worktree.is_dir()
    assert steward("expect", "list", cwd=lab.root).stdout == ""
    assert_retired_again_closes(lab, lane)
