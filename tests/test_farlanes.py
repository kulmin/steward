"""A lane on another machine, from its home (`farlanes`), and what that machine's login runs (`hostedlogin`,
DESIGN §6.2). Two roots of one project and one origin: the lab's is home, `far` the other machine's, whose log
reaches home only by `sync`. In place of ssh, a script that does what sshd does with the forced command."""

import contextlib
import datetime
import hashlib
import json
import os
import subprocess

import plainfixtures
import pytest
from helpers import CHECKOUT, TIMEOUT, steward
from lanefixtures import CHOSEN, git, hold
from leasefixtures import machine, sync
from logfixtures import report
from prfixtures import review
from systemfixtures import set_memory, write_script

from steward import (
    agenttmp,
    cache,
    cli,
    dispatch,
    farlanes,
    inboxack,
    lanelock,
    lanerecord,
    lanes,
    locks,
    refusals,
    safefiles,
)

lab = plainfixtures.lab

BRIEF = "Do the thing.\nThen the other.\n"
# `cut` holds where the next connection ends, before it or before the answer, or that it answers `noise` too;
# `clock`, the other machine's time, when it is not home's
SSHD = """
for word; do :; done
printf '%s\\n' "$*" >> "{tmp}/ssh"
cut=$(cat "{tmp}/cut" 2>/dev/null); rm -f "{tmp}/cut"
[ "$cut" = before ] && exit 255
[ "$cut" = noise ] && printf '\\033[2J\\n' && printf '\\033[2J\\n' >&2
[ -e "{tmp}/clock" ] && export STEWARD_CLOCK=$(cat "{tmp}/clock")
export SSH_ORIGINAL_COMMAND="$word"
cd "$HOME"
[ "$cut" = after ] && {{ "{steward}" hosted >/dev/null 2>&1; exit 255; }}
exec "{steward}" hosted
"""


@pytest.fixture
def far(lab):
    lab.configure(extra=f'\n[[machines]]\nname = "far"\nssh = "dev@far"\nroot = "{lab.tmp}/far-0000"\n')
    write_script(lab.bin / "ssh", SSHD.format(tmp=lab.tmp, steward=CHECKOUT / "bin" / "steward"))
    return machine(lab, "far-0000")


def start(lab, *args, brief=BRIEF):
    return lab.start("--kind", "author", "--environment", "far", *args, spec=brief)


def retire(lab, lane, *args):
    return steward("lane", "retire", lane, *args, cwd=lab.root)


def cut(lab, where):
    (lab.tmp / "cut").write_text(where)


def clock(lab, seconds):
    then = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=seconds)
    (lab.tmp / "clock").write_text(then.isoformat())


def connections(lab):
    return (lab.tmp / "ssh").read_text().splitlines()


def kinds(root, lane):
    return [row["kind"] for row in lanes.history(root, lane)]


def sent(lab):
    return [event["subject"].removeprefix("lane:") for event in lab.events() if event["kind"] == "lane.sent"]


def waits(lab, far, lane, exits=1):
    """The agent of `lane` ended or asked and waits, its supervisor ended."""
    lab.wait(lambda: kinds(far, lane).count("lane.exited") >= exits, "the lane's exit")


@pytest.mark.parametrize("kind", ["author", "gate"])
def test_a_lane_is_started_answered_and_retired_on_the_other_machine_from_home(lab, far, kind):
    for due in ("", "bogus"):  # refused at home, with nothing on record or sent
        assert start(lab, "--due", due).returncode == 2 and not sent(lab)
    clock(lab, -60)  # so its start sorts before home's word that it sent it
    lab.set_behaviour("steward lane ask --question 'Which?' --wait 0\n")
    head = git("rev-parse", "feature", cwd=lab.seed)
    work = ("--issue", "12") if kind == "author" else ("--kind", "gate", "--pr", "7", "--head", head)
    started = start(lab, *work)
    (lane,) = sent(lab)
    assert (started.returncode, started.stdout, started.stderr) == (0, f"{lane}\n", "")
    assert lanerecord.record(lab.root, lane) is None and BRIEF in lab.wait(lambda: lab.call(1))["stdin"]
    # Until its log is here, home says only that it sent it
    shown = steward("now", cwd=lab.root).stdout
    assert lab.status(lane) == "sent" and "no word from far" in shown and "0 lane slots in use" in shown
    redispatched = steward("lane", "redispatch", lane, cwd=lab.root).stderr
    assert f"the log here holds no start of {lane} yet" in redispatched
    due = ("--what", "Its done", "--due", "1h", "--lane", lane)
    assert steward("expect", "add", *due, cwd=lab.root).returncode == 0
    waits(lab, far, lane)
    if kind == "gate":
        tree = lanerecord.record(far, lane)["worktree"]
        assert git("rev-parse", "HEAD", "--abbrev-ref", "HEAD", cwd=tree) == f"{head}\nHEAD"  # detached
        assert "# Steward gate" in lab.call(1)["stdin"]
    sync(far, lab.root)
    assert lab.status(lane) == "asked"
    # No watcher at home relaunches it, as the one of a lane's own machine does
    lanes.append(lab.root, lane, "lane.message", {"text": "Go on."}, os.environ, by="root")
    sync(lab.root, far)
    ended = ["ended with a message unread" in steward("now", cwd=root).stdout for root in (lab.root, far)]
    assert ended == [True, False]
    text = "Take  the 'second';  $(id) \"one\"\n"
    # An id typed in another case names the same lane
    assert steward("lane", "reply", lane.lower(), "--body", text, cwd=lab.root).returncode == 0
    waits(lab, far, lane, 2)
    assert text in lab.call(2)["stdin"]
    # The step a handoff names for it works, at home at once
    handoff = steward("handoff", cwd=lab.root)
    assert lane in handoff.stderr and "`steward lane retire <lane>`" in handoff.stderr
    refused = retire(lab, lane, "--keep-scratch")  # as nothing here would name the folder kept there (#892)
    assert refused.returncode == 1 and "without --keep-scratch" in refused.stderr
    own, drop = agenttmp.own_tmp(far, lane), ("lane", "retire", lane, "--drop-scratch")
    lanerecord.update_record(far, lane, keep_scratch=True)  # as a retire typed there records it
    step = f"so nothing was done here: run `steward {' '.join(drop)}` in the project there"
    assert f"on far, {step}" in steward(*drop, cwd=lab.root).stderr and "lane.retired" not in kinds(far, lane)
    assert retire(lab, lane).stdout.startswith(f"far: retired {lane}, its folder {own} kept as asked (")
    assert f"on the machine that ran it, {step}" in steward(*drop, cwd=lab.root).stderr and own.is_dir()
    assert lab.status(lane) == "retired" and lane not in steward("handoff", cwd=lab.root).stderr
    assert steward("expect", "list", cwd=lab.root).stdout == ""
    assert all(call.startswith("-a ") and " dev@far steward lane " in call for call in connections(lab))


@pytest.mark.parametrize("kind", [None, "lane.done", "lane.refused", "lane.stopped", "lane.retired"])
def test_a_cut_start_sent_again_is_the_same_lane_or_says_that_its_id_is_used_up(lab, far, kind):
    answer = 0 if kind in (None, "lane.done") else 5  # never there, or reported failed, so it did start
    cut(lab, "after" if kind else "before")
    assert "can be reached, run the same command again" in start(lab).stderr
    (lane,) = sent(lab)
    if kind:
        waits(lab, far, lane)
    if kind == "lane.retired":
        cut(lab, "after")
        again = f"`steward lane retire {lane} --agent-stopped`"
        assert again in retire(lab, lane, "--agent-stopped").stderr
    elif kind:
        lanes.append(far, lane, kind, {"outcome": "failed"}, os.environ, by="root")
    again = start(lab)
    assert (again.returncode, again.stdout) == (answer, "" if answer else f"{lane}\n"), again.stderr
    assert ("run the same command again, which makes a new id" in again.stderr) == bool(answer)
    waits(lab, far, lane)
    # Answered, the same command is a new lane, as a second `lane start` here is
    assert start(lab).returncode == 0 and len(sent(lab)) == 2
    assert retire(lab, lane).returncode == 0 and lab.status(lane) == "retired"
    assert [kinds(far, lane).count(each) for each in ("lane.started", "lane.retired")] == [1, 1]


def test_a_start_cut_off_before_an_update_asked_for_a_model_is_the_same_lane_sent_again(lab, far):
    cut(lab, "after")
    start(lab)
    (lane,) = sent(lab)
    old = json.dumps(["far", "--kind=author"]).encode() + BRIEF.encode()  # as it was typed then (#890)
    farlanes.rewrite(lab.root, lane, {"request": hashlib.sha256(old).hexdigest()})
    typed = ("lane", "start", "--kind", "author", "--environment", "far", "--spec", "-")
    again = steward(*typed, cwd=lab.root, stdin=BRIEF)
    assert again.stdout == f"{lane}\n" and sent(lab) == [lane], again.stderr
    assert steward(*typed, cwd=lab.root, stdin=BRIEF).returncode == 2 and sent(lab) == [lane]  # a new one


def test_home_alone_checks_the_breaker_of_a_gate_until_it_started_there(lab, far):
    def verdicts(at):
        bad = [review("CHANGES REQUESTED", each * 40) | {"submitted_at": at} for each in "abc"]
        lab.reviews.write_text(json.dumps(bad))

    gate = ("--kind", "gate", "--pr", "7", "--head", git("rev-parse", "feature", cwd=lab.seed))
    verdicts("2026-01-01T00:00:00Z")
    assert start(lab, *gate[:4]).returncode == 2 and "the last 3 gated heads" in start(lab, *gate).stderr
    assert sent(lab) == [] and not (lab.tmp / "ssh").exists()
    audit, data = lanes.new_id(os.environ), {"kind": "investigate", "repo": "app", "pr": 7}
    lanes.append(lab.root, audit, "lane.started", data, os.environ, by="root")  # which home alone has
    lanes.append(lab.root, audit, "lane.done", {"outcome": "succeeded"}, os.environ, by=lanes.actor(audit))
    cut(lab, "before")
    start(lab, *gate)
    (lane,) = sent(lab)
    verdicts("2099-01-01T00:00:00Z")  # before the start arrived there
    assert "the last 3 gated heads" in start(lab, *gate).stderr and kinds(far, lane) == []
    verdicts("2026-01-01T00:00:00Z")
    pulled = ("update-ref", "refs/pull/7/head")
    git(*pulled, "main", cwd=lab.origin)  # so that machine refuses the head before it starts anything
    start(lab, *gate)
    sync(far, lab.root)
    git(*pulled, "feature", cwd=lab.origin)
    verdicts("2099-01-01T00:00:00Z")
    assert "the last 3 gated heads" in start(lab, *gate).stderr and kinds(far, lane) == ["lane.refused"]
    verdicts("2026-01-01T00:00:00Z")
    cut(lab, "after")
    start(lab, *gate)
    waits(lab, far, lane)
    sync(far, lab.root)
    verdicts("2099-01-01T00:00:00Z")  # its own among them, say
    assert start(lab, *gate).stdout == f"{lane}\n"


def test_a_live_author_of_a_pr_there_sent_or_synced_keeps_a_second_from_starting_here(lab, far):
    lab.set_behaviour("steward lane ask --question 'Which?' --wait 0\n")
    cut(lab, "before")
    start(lab, "--pr", "7")
    (lane,) = sent(lab)
    step = f"`steward lane retire {lane}`"
    assert step in lab.start("--kind", "author", "--pr", "7").stderr and lab.status(lane) == "sent"
    assert start(lab, "--pr", "7").stdout == f"{lane}\n"  # the same again is that lane, never a second one
    waits(lab, far, lane)
    sync(far, lab.root)
    assert step in lab.start("--kind", "accept", "--pr", "7").stderr and lab.status(lane) == "asked"
    assert not lanerecord.launched(lab.root)
    assert start(lab, "--kind", "investigate", "--pr", "7").returncode == retire(lab, lane).returncode == 0
    lab.started("--kind", "author", "--pr", "7")  # beside the live reader there, which holds no branch


def test_a_live_author_here_keeps_home_from_sending_a_second_for_the_pr_it_opened(lab, far):
    lab.set_behaviour("steward lane ask --question 'Which?' --wait 0\n")
    cut(lab, "before")
    start(lab, "--pr", "9")
    first = sent(lab)
    lane = lab.started("--kind", "author")  # started with no PR, so its branch tells
    git("commit", "--quiet", "--allow-empty", "-m", "its work", cwd=lab.seed)
    git("push", "origin", f"HEAD:refs/heads/steward/{lane.lower()}", "HEAD:refs/pull/9/head", cwd=lab.seed)
    assert f"`steward lane retire {lane}`" in start(lab, "--pr", "9").stderr  # the first sent again
    assert start(lab, "--pr", "9", brief="Another.\n").returncode and sent(lab) == first
    git("remote", "set-url", "origin", "git@github.com:kulmin/app.git", cwd=lab.root / "src" / "app")
    assert start(lab, "--pr", "7").returncode == 0  # where home cannot read origin, the number tells


def test_only_a_lane_of_the_same_repo_and_of_an_id_steward_writes_keeps_a_start_off_a_pr(lab):
    lane = lanes.new_id(os.environ)
    for each, repo in ((lane, "lib"), ("x`; id", "app")):
        data = {"kind": "author", "repo": repo, "pr": 7, "machine": "far"}
        lanes.append(lab.root, each, "lane.sent", data, os.environ, by="root")
    lanes.untaken(lab.root, "app", 7, None)
    with pytest.raises(refusals.Refused, match=lane):
        lanes.untaken(lab.root, "lib", 7, None)


def test_the_same_start_given_twice_at_once_is_one_lane(lab, far, monkeypatch):
    monkeypatch.chdir(lab.root)
    argv = ["lane", "start", *CHOSEN, "--kind", "author", "--environment", "far", "--spec", __file__]
    new_id, others = lanes.new_id, []

    def between(environ):  # the first one found no lane, and has none on record yet
        others.append(subprocess.Popen([CHECKOUT / "bin" / "steward", *argv]))
        with contextlib.suppress(subprocess.TimeoutExpired):
            others[0].wait(timeout=1)
        return new_id(environ)

    monkeypatch.setattr(lanes, "new_id", between)
    assert cli.main(argv) == 0 and others[0].wait(timeout=TIMEOUT) == 0
    assert len(sent(lab)) == 1


def test_a_message_that_was_cut_and_then_not_handed_on_there_reaches_the_lane_once(lab, far):
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    log = dispatch.worktrees_dir(far) / f"{lane}.log"
    log.unlink()
    log.mkdir()  # its relaunch is refused, the message on record there
    say = lambda: steward("lane", "send", lane, "--body", "The second one.", cwd=lab.root)  # noqa: E731
    assert say().returncode == 1  # a whole answer, yet not taken
    cut(lab, "after")
    assert "far gave no whole answer" in say().stderr
    log.rmdir()
    assert say().returncode == 0 and kinds(far, lane).count("lane.message") == 1
    waits(lab, far, lane, 2)
    # Taken, the same words are a second message; that one is cut, and stays the same once the log here has it
    cut(lab, "after")
    assert say().returncode == 1 and kinds(far, lane).count("lane.message") == 2
    waits(lab, far, lane, 3)
    sync(far, lab.root)
    again = say()
    assert again.returncode == 0 and kinds(far, lane).count("lane.message") == 2
    assert "the message sent before, so the same command again sends a new one" in again.stderr
    third = say()
    assert third.returncode == 0 and kinds(far, lane).count("lane.message") == 3
    assert "sent before" not in third.stderr
    waits(lab, far, lane, 4)


def test_a_reply_answers_the_latest_question_home_has_seen_once_and_the_same_words_the_next(lab, far):
    lab.set_behaviour("mkdir ~/1 || mkdir ~/2 || mkdir ~/3 && steward lane ask --question Q --wait 0\n")
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    say = lambda words: steward("lane", "reply", lane, "--body", words, cwd=lab.root)  # noqa: E731
    assert "has no ask in the log here yet" in say("yes").stderr
    sync(far, lab.root)
    first = next(iter(lanes.read(far, lane).asks))
    unset = steward("lane", "reply", lane, "--ask", "", "--body", "yes", cwd=lab.root)
    assert unset.returncode == 1 and "--ask is empty" in unset.stderr
    assert "lane.reply" not in kinds(far, lane)
    cut(lab, "after")
    assert f"run the same command with --ask {first} again" in say("yes").stderr
    waits(lab, far, lane, 2)  # it asked again, which home has not seen
    again, refused = say("yes"), say("ok")
    assert again.returncode == 0 and f"on record on far, to ask {first};" in again.stderr
    assert refused.returncode == 1 and "already has a reply" in refused.stderr
    for exits, words in ((3, "yes"), (4, "ok"), (4, "ok")):  # with none open, the same to the last
        sync(far, lab.root)
        assert say(words).returncode == 0
        waits(lab, far, lane, exits)
    state = lanes.read(far, lane)
    answered = [(each["data"]["ask"], each["data"]["text"]) for each in state.messages.values()]
    assert answered == list(zip(state.asks, ("yes", "yes", "ok"), strict=True))


def test_the_ack_of_a_lanes_done_retires_it_on_its_machine_once_or_says_that_it_did_not(lab, far):
    lab.set_behaviour("steward lane done --outcome succeeded --body Done.\n")
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    sync(far, lab.root)
    done = steward("inbox", "drain", cwd=lab.root).stdout.split()[1]
    ack = lambda: steward("inbox", "drain", "--ack", done, cwd=lab.root)  # noqa: E731
    cut(lab, "before")
    acked = ack()
    assert acked.returncode == 0 and "far gave no whole answer" in acked.stderr
    assert f"steward lane retire {lane}" in acked.stderr and "lane.retired" not in kinds(far, lane)
    assert f"if far is gone for good, `steward lane retire {lane} --by-hand`" in acked.stderr
    # The next drain retires it too (#825), and then nothing connects for it again
    now = steward("now", cwd=lab.root).stdout
    assert f"{lane}  author  opus, high  done  " in now and inboxack.STEP in now
    assert steward("inbox", "drain", cwd=lab.root).stdout == f"retired {lane}\n"
    assert kinds(far, lane).count("lane.retired") == 1
    before = connections(lab)
    assert ack().stdout == "" and retire(lab, lane).stdout == f"{lane} is already retired\n"
    assert connections(lab) == before


def test_a_lane_another_command_holds_keeps_back_neither_the_ack_nor_a_question(
    lab, far, monkeypatch, capsys
):
    # Home's own retire of it holds it so while its tree is removed there, for longer than an ack waits (#825)
    lab.set_behaviour("steward lane done --outcome succeeded --body Done.\n")
    busy, free = (start(lab, brief=brief).stdout.strip() for brief in ("One.\n", "Two.\n"))
    waits(lab, far, busy)
    waits(lab, far, free)
    sync(far, lab.root)
    done = steward("inbox", "drain", cwd=lab.root).stdout.split()[1]
    report(lab.root, busy, "lane.escalation", {"body": "stuck"})
    monkeypatch.chdir(lab.root)
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.1)
    with lanelock.locked(lab.root, busy):
        assert cli.main(["inbox", "drain", "--ack", done]) == 0
    out, err = capsys.readouterr()
    assert out.startswith(f"retired {free}\nDELIVERY ") and out.endswith(f"  {busy} escalation: stuck\n")
    assert f"lane {busy} is still locked" in err and len(err.splitlines()) == 1
    later = steward("inbox", "drain", cwd=lab.root).stdout
    assert done not in later and later.endswith(f"retired {busy}\n")
    farlanes.rewrite(lab.root, busy, {"acked": True})  # an ack's mark that comes after the retire
    assert lanerecord.sent(lab.root) == []


def test_a_lane_whose_machine_kept_its_tree_is_retired_by_no_later_drain(lab, far):
    # Before that machine's log says so here too, home knows it from the answer (#825), and so do a drain and
    # an ack that had the lane on their list by then and still wait for the one before it (#834)
    lab.set_behaviour("steward lane done --outcome succeeded --body Done.\n")
    busy = start(lab, brief="One.\n").stdout.strip()
    waits(lab, far, busy)
    lab.set_behaviour("echo draft > notes.txt; steward lane done --outcome succeeded --body Done.\n")
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    sync(far, lab.root)
    done = steward("inbox", "drain", cwd=lab.root).stdout.split()[1]
    for each in (busy, lane):  # as an ack that was cut off leaves them
        farlanes.rewrite(lab.root, each, {"acked": True})
    command = [CHECKOUT / "bin" / "steward", "inbox", "drain"]
    pipes = {"cwd": lab.root, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    lock, top = cache.monitors_dir(lab.root) / inboxack.LOCK, safefiles.local_dir(lab.root)
    with lanelock.locked(lab.root, busy):
        drain = subprocess.Popen(command, **pipes)
        lab.wait(lambda: locks.held(lock, top=top, cause="", exclusive=True), "the drain's list")
        ack = subprocess.Popen([*command, "--ack", done], **pipes)
        lab.wait(lambda: any(event["kind"] == "inbox.acked" for event in lab.events()), "the ack")
        kept = retire(lab, lane)
    assert kept.returncode == 1 and lab.status(lane) == "done"
    assert f"stopped {lane}, not retired, its worktree kept (" in kept.stderr
    assert not any(lane in waiting.communicate()[1] for waiting in (drain, ack))
    assert kinds(far, lane).count("lane.stopped") == 1
    before = connections(lab)
    again = steward("inbox", "drain", cwd=lab.root)
    assert (again.stdout, again.stderr, connections(lab)) == ("", "", before)
    assert inboxack.STEP not in steward("now", cwd=lab.root).stdout


def test_a_lane_retired_unstarted_or_by_hand_stays_so_whatever_that_machines_clock_says(lab, far):
    cut(lab, "before")
    start(lab)
    clock(lab, -60)
    (lane,) = sent(lab)
    assert retire(lab, lane).returncode == 0 and kinds(far, lane) == ["lane.retired"]
    clock(lab, 60)  # so the next one's start and exit sort after its retire
    other = start(lab).stdout.strip()
    waits(lab, far, other)
    before = connections(lab)
    assert "by hand: nothing stopped" in retire(lab, other, "--by-hand").stdout
    assert retire(lab, other, "--by-hand").stdout == f"{other} is already retired\n"
    sync(far, lab.root)
    for each in (lane, other):
        assert lab.status(each) == "retired" and "is already retired" in retire(lab, each).stdout
    due = ("--what", "Its done", "--due", "1h", "--lane", lane)
    assert f"no lane {lane}" in steward("expect", "add", *due, cwd=lab.root).stderr
    assert connections(lab) == before
    # One whose start was cut and that another home then retired by hand: the same start is a new lane
    cut(lab, "before")
    start(lab)
    lanes.append(lab.root, sent(lab)[-1], "lane.retired", {"by_hand": True}, os.environ, by="root")
    assert start(lab).stdout.strip() == sent(lab)[-1] and len(sent(lab)) == 4


def test_home_sends_no_secret_and_nothing_without_the_lease_and_a_refused_start_may_be_sent_again(lab, far):
    key = "ghp_" + "a" * 36
    refused = start(lab, brief=f"Use {key}.\n")
    assert refused.returncode == 1 and "GitHub token" in refused.stderr and key not in refused.stderr
    assert "names no fra, so nothing is sent" in start(lab, "--environment", "fra").stderr
    assert "--model \\xff is not UTF-8" in start(lab, "--model", "\udcff").stderr
    assert all(start(lab, option, "").returncode for option in ("--environment", "--head", "--resume"))
    assert not (lab.tmp / "ssh").exists() and sent(lab) == []
    set_memory(100)
    cut(lab, "noise")
    refused = start(lab)
    assert refused.stdout == "\\x1b[2J\n" and "far: \\x1b[2J\n" in refused.stderr
    assert refused.returncode == 1 and "far: steward lane start: the host has 100 MiB" in refused.stderr
    set_memory(60000)
    lane = start(lab).stdout.strip()
    for action in (("send", lane), ("reply", lane, "--ask", "01MADXG6D8P6JNV29DK597HDRA")):
        refused = steward("lane", *action, "--body", f"Use {key}.", cwd=lab.root)
        assert refused.returncode == 1 and "GitHub token" in refused.stderr
    hold(lab.origin, "third-0000", epoch=2)
    assert "LEASE: held by third-0000" in start(lab).stderr
    assert len(connections(lab)) == 2 and sent(lab) == [lane]
