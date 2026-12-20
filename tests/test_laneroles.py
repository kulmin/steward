"""Who may run a command, and as which lane (`cli`'s write gate, `lanerecord`): only the coordinator
writes to the project and anyone reads it, a lane's own command writes only as a live lane of the project,
which lane a directory is rests on the launch records alone, and each verb logs its own lane, under its own
id in any case, and makes no host id."""

import hashlib
import json
import os
import select
import subprocess

import plainfixtures
import pytest
from helpers import CHECKOUT, steward
from plainfixtures import supervise, worktree_of
from rootfixtures import old_host_id

from steward import blobs, cache, dispatch, lanerecord, lanes
from steward.safefiles import CACHE_REMEDY

# The fixtures of the plain lane tests
lab = plainfixtures.lab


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


def test_doctor_recognises_a_lane_by_its_worktree(lab):
    lane = lab.started("--kind", "author")
    result = steward("doctor", "--json", "--project", str(lab.root), cwd=worktree_of(lab, lane))
    assert json.loads(result.stdout)["role"] == "lane"
