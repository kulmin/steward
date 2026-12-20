import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import (
    APP,
    FOUND,
    HIDDEN,
    NOT_A_LANE_BRANCH,
    TOKEN,
    UNCHECKED,
    denied,
    ref_format,
    removed_as_told,
)
from helpers import (
    CHECKOUT,
    GITHUB_TOKEN,
    TIMEOUT,
    WITHHELD,
    fed_after,
    forge,
    limit_lanes,
    needs,
    old_host_id,
    set_memory,
    skill,
    steward,
    write_script,
)
from lanefixtures import GIT_ENV, RULE, UNCARRIED, git
from plainfixtures import AS_STEP, STEP, supervise, use_tmux, worktree_of

from steward import (
    bitcheck,
    blobs,
    cache,
    cli,
    dispatch,
    events,
    expect,
    filesystem,
    gitfetch,
    gitrun,
    laneaction,
    lanebrief,
    lanecmd,
    lanelive,
    lanelock,
    lanerecord,
    laneremove,
    lanes,
    lanetree,
    lanewatch,
    linkcheck,
    locks,
    log,
    now,
    owngit,
    plain,
    plainspawn,
    plaintmux,
    process,
    refusals,
    startchecks,
)
from steward.eventread import log_files
from steward.project import register, registry_path
from steward.safefiles import CACHE_REMEDY, REMEDY
from steward.syncblock import BEGIN, END, OTHERS

# The fixtures of the plain lane tests
lab = plainfixtures.lab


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


def test_a_reason_whose_secret_is_in_stewards_own_text_is_withheld_whole():
    # Withholding what steward did not write leaves the secret there: a fixed reason, which holds none of it.
    reason = lanecmd.recordable("in " + TOKEN + " for ", lanecmd.Written("lib"))
    assert reason == "steward withheld the reason, which holds a secret-shaped string (Google API key)"


def test_a_reason_that_holds_a_secret_only_as_a_refusal_prints_it_is_withheld():
    # A line break `lane` prints as `\n` (log.inert), which completes the npm token after it.
    reason = lanecmd.recordable("refused: ", lanecmd.Written("\npm_" + "A1b2" * 9))
    assert reason == WITHHELD.replace("GitHub", "npm") + "refused: withheld"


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


def test_doctor_recognises_a_lane_by_its_worktree(lab):
    lane = lab.started("--kind", "author")
    result = steward("doctor", "--json", "--project", str(lab.root), cwd=worktree_of(lab, lane))
    assert json.loads(result.stdout)["role"] == "lane"


# A Codex lane may write the log, so each owner-side action takes its target from this host's launch record of
# the lane, never from the lane's events: these forge the events and check the action ignores them.


def started_data(lab, lane):
    return next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.started")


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
