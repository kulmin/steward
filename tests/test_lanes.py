"""The lane commands themselves (`lanecmd`, `lanerun`, `laneaction`): a lane's round trip, `lane send`, `ask`,
`check` and `reply` with a blob not synced yet, `lane list`, the reason a command records with a secret
withheld, and each owner-side action's target taken from this host's launch record, never a lane's events."""

import argparse
import json
import os
import select
import shutil
import subprocess
import uuid
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import TOKEN
from helpers import steward
from lanefixtures import RULE, git
from plainfixtures import use_tmux
from startfixtures import assert_retired_again_closes, skill
from wording import GITHUB_TOKEN, WITHHELD

from steward import blobs, lanerecord, lanes, laneshow, log, owngit, refusals
from steward.safefiles import REMEDY

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("launch", ["background", "tmux"])
def test_a_lane_round_trip(lab, monkeypatch, launch):
    # Inherited Orca and agent variables never reach the agent, whether steward or the tmux server has them.
    lab.configure(author=["second", "checks-in-services"], backend="plain")  # no order by name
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
    own = {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "pane_1", "CLAUDECODE": "1"}
    own["CLAUDE_CODE_EFFORT_LEVEL"] = "low"  # which would win over the lane's own (#890)
    spec = (
        "Build\tthe thing,\r\nnaïvely.\r\n"  # a tab, CRLF and letters past ASCII reach the agent as they are
    )
    lane = lab.started("--kind", "author", "--issue", "4", spec=spec, env=own)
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
    assert not [name for name in call["env"] if name.startswith("ORCA_") or name in own]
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
    parts = [skill("steward-lane"), spec, "Second rule, verbatim.\n  ", RULE]
    positions = [stdin.index(part) for part in parts]
    assert positions == sorted(positions) and stdin.endswith(parts[-1])
    assert [rule["name"] for rule in started["rules"]] == ["second", "checks-in-services"]
    # Every blob it names holds what it should: `lane start` names them, and the append stores them (#379).
    assert [blobs.get(lab.root, rule["blob"]).decode() for rule in started["rules"]] == parts[2:]
    assert blobs.get(lab.root, started["spec"]).decode() == spec
    assert json.loads(blobs.get(lab.root, started["argv"])) == lanerecord.owned(lab.root, lane)["argv"]
    assert blobs.get(lab.root, started["brief"]).decode() == stdin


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
    # An empty id, an unset variable's, is neither the open ask nor a new one (#798)
    unset = steward("lane", "reply", lane, "--ask", "", "--body", "yes", cwd=lab.root)
    assert unset.returncode == 1 and unset.stderr.startswith("steward lane reply: --ask is empty")
    for option in ("--resume", "--question"):
        assert steward("lane", "ask", option, "", "--wait", "0", env=lab.lane_env(lane)).returncode == 1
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
    # `steward now` (the viewer's overview too) shows its kind as that placeholder, never as `None`. Both
    # say of one that recorded no model or effort, as before #890, that it has none.
    lanes.append(lab.root, "lane_01BARE", "lane.started", {"backend": "plain"}, os.environ, by="root")
    assert laneshow.list_lanes(lab.root, argparse.Namespace(all=False, json=False), {}) == 0
    assert capsys.readouterr().out == "lane_01BARE  -            starting  -  -  -  no model, no effort\n"
    assert (
        "\nLive lanes\n  lane_01BARE  -  no model, no effort  starting  -  "
        in steward("now", cwd=lab.root).stdout
    )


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
    assert log.recordable(*refusals.parts(refused.value)) == WITHHELD + said


def test_a_launch_record_change_it_cannot_hold_withholds_only_the_value(tmp_path):
    # An id from Orca or a session from an agent that UTF-8 cannot take is refused, naming the field it was
    # for; a secret-shaped one withholds that value alone (#273).
    with pytest.raises(refusals.Refused) as refused:
        lanerecord.update_record(tmp_path, "lane_1", run=GITHUB_TOKEN + chr(0xDC80))
    said = "lane lane_1's launch record cannot hold its run withheld"
    assert log.recordable(*refusals.parts(refused.value)) == WITHHELD + said


def test_a_reason_whose_secret_is_in_stewards_own_text_is_withheld_whole():
    # Withholding what steward did not write leaves the secret there: a fixed reason, which holds none of it.
    reason = log.recordable("in " + TOKEN + " for ", refusals.Written("lib"))
    assert reason == "steward withheld the reason, which holds a secret-shaped string (Google API key)"


def test_a_reason_that_holds_a_secret_only_as_a_refusal_prints_it_is_withheld():
    # A line break `lane` prints as `\n` (log.inert), which completes the npm token after it.
    reason = log.recordable("refused: ", refusals.Written("\npm_" + "A1b2" * 9))
    assert reason == WITHHELD.replace("GitHub", "npm") + "refused: withheld"


def test_a_message_to_a_lane_that_never_had_a_session_is_refused(lab):
    lane = lab.started("--kind", "author", "--agent", "codex")  # exits before any thread.started
    lab.wait_kind(lane, "lane.exited")
    sent = steward("lane", "send", lane, "--body", "lost?", cwd=lab.root)
    assert sent.returncode == 1 and "session" in sent.stderr and "lane.message" not in lab.kinds(lane)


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
