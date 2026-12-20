"""A Codex root on Orca: each line a watcher `steward root` arms logs as an inbox entry, woken in the
root's Orca terminal by a message to its Run, and a wake Orca refuses given up, against the fake `orca-ide`
(`fakeorca.py`)."""

import json
import os
import re
import shlex
import signal
import subprocess

import orcafixtures
from helpers import CHECKOUT, TIMEOUT, steward, unbound
from logfixtures import LATER, T0
from rootfixtures import Session
from systemfixtures import write_script
from wording import ADOPT

from steward import cache, inbox, log, orcabackend, watch

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def wakes(lab):
    """The wakes Orca holds: each message to the coordinator's Run whose payload names a line's entry."""
    state = lab.orca / "state.json"
    mailbox = json.loads(state.read_text())["messages"].values() if state.exists() else []
    return [message for message in mailbox if "line" in json.loads(message["payload"] or "{}")]


def waking(lab, watcher, until, what, env=None):
    """Run `steward watch <watcher> --wake` as this process's child, as `steward root` arms it, until `until`
    holds; its stdout and stderr."""
    argv = [CHECKOUT / "bin" / "steward", "watch", *watcher, "--interval", "0.1", "--wake", str(os.getpid())]
    env = {**os.environ, **LATER, **(env or {})}
    child = subprocess.Popen(argv, cwd=lab.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        lab.wait(until, what=what)
    finally:
        child.send_signal(signal.SIGTERM)
        out, err = child.communicate(timeout=TIMEOUT)
    return out.decode(), err.decode()


def lined(lab):
    """The lines a watcher logged as inbox entries, in the log's order."""
    return [event["data"]["line"] for event in lab.events() if event["kind"] == "inbox.line"]


def expect(lab, what, due):
    added = steward("expect", "add", "--what", what, "--due", due, cwd=lab.root, env={"STEWARD_CLOCK": T0})
    assert added.returncode == 0, added.stderr
    return added.stdout.strip()


def test_a_watcher_line_reaches_a_codex_root_on_orca_once_by_its_entry_and_its_wake(lab):
    # C5 (#519): Orca wakes an idle Codex root only for a message to its Run (C1), and once the root's agent
    # quit, its nudge, typed into the terminal's shell, takes that message and discards it (the spike). So a
    # watcher `steward root` arms logs each line as an inbox entry, then sends the Run a wake naming it, which
    # Orca nudges the root for: a drain delivers the line once, and the pull takes the wake and logs nothing
    # of it, however often it is sent, as a watcher re-armed before it saved its cursor sends it again.
    late = expect(lab, "the gate", "30m")
    out, err = waking(lab, ["expectations"], lambda: wakes(lab), "the wake")
    assert out.splitlines() == ["START expectations -"], err  # the line goes to the root alone
    line = f'OVERDUE {late} "the gate" was due 2026-10-16T10:30:00.000Z'
    (entry,) = [event for event in lab.events() if event["kind"] == "inbox.line"]
    assert entry["data"] == {"line": line} and entry["actor"] == "monitor:expectations"
    (wake,) = wakes(lab)
    shown = orcabackend.cut(log.shown(line))
    assert (wake["to_handle"], wake["type"], wake["subject"]) == ("run:run_test", "status", shown)
    assert wake["nudged"] and json.loads(wake["payload"]) == {"line": entry["id"]}
    drained = steward("inbox", "drain", cwd=lab.root)
    (heading, *entries) = drained.stdout.splitlines()
    assert re.fullmatch(r"DELIVERY d_\w+ 1 line", heading) and entries == [f"  {line}"], drained.stderr
    assert steward("inbox", "drain", "--ack", heading.split()[1], cwd=lab.root).stdout == ""
    inbox.wake(lab.root, dict(os.environ), event=entry["subject"][5:], line=line, actor=entry["actor"])
    assert len(wakes(lab)) == 2 and [e["kind"] for e in lab.events()].count("inbox.line") == 1
    assert steward("inbox", "drain", cwd=lab.root).stdout == ""
    assert all(message["read"] for message in wakes(lab))
    assert "inbox.message" not in [event["kind"] for event in lab.events()]


def test_an_owner_request_s_met_and_owner_lines_reach_a_codex_root_on_orca(lab):
    # The watcher gives an owner request's lines from this host's record, with no event behind them, and
    # still delivers each to a Codex root as an inbox entry, as its other lines (#541).
    requested = []
    for check in [(), ("--check", "true")]:
        argv = ["owner", "request", "--need", "a key", "--why", "the backup", "--step", "set it", *check]
        made = steward(*argv, cwd=lab.root, env={"STEWARD_CLOCK": T0})
        assert made.returncode == 0, made.stderr
        requested.append(made.stdout.strip())
    out, err = waking(lab, ["expectations"], lambda: len(wakes(lab)) == 2, "both wakes")
    assert out.splitlines() == ["START expectations -"], err
    reminded, met = requested
    assert lined(lab) == [f"OWNER {reminded} a key: set it", f'MET {met} "a key": its check passed']


def test_steward_root_arms_a_codex_root_s_watchers_but_inbox_which_end_with_it_and_resume_at_its_restart(
    lab, fake_bin
):
    # A Codex root has no Monitor: `steward root` arms every watcher that wakes the coordinator, a group's
    # checks too, as its own children, but `inbox`, whose waiter would keep Orca from nudging it (C1). They
    # end with that root, so the next start arms them again, and each resumes after the last line it
    # delivered: no line is lost while no root runs, and none is delivered twice.
    check = '\n[[checks]]\nname = "health"\ngroup = "prod"\ncommand = ["false"]\ninterval = 1\n'
    lab.configure(agent="codex", extra=check)
    first = expect(lab, "the gate", "30m")
    quit_flag = lab.tmp / "quit"
    session = f'while [ ! -e "{quit_flag}" ]; do sleep 0.05; done'
    write_script(fake_bin / "codex", f'[ "$1" = --version ] && exit\n{session}')  # as Codex: no session
    armed = [name for name in watch.instances(lab.root) if name != "inbox"]
    assert armed == ["checks prod", "expectations", "github", "lanes", "restart", "sync", "tool"]

    def running():  # each watcher a root arms takes its lock in its own time, after or before a wake
        return [name for name in watch.instances(lab.root) if watch.running(lab.root, name)]

    def root():
        return subprocess.Popen(
            [CHECKOUT / "bin" / "steward", "root", "--agent", "codex"],
            cwd=lab.root,
            env={**os.environ, **LATER},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    def lines():  # but `watch tool`'s, that the suite's checkout is no repo of a project
        return sorted(each["subject"] for each in wakes(lab) if not each["subject"].startswith("TOOL "))

    def watchers():  # doctor's line, by the root's agent, never the caller's: here a plain shell's (#582)
        report = json.loads(steward("doctor", "--json", cwd=lab.root).stdout)
        (line,) = (check for check in report["checks"] if check["name"] == "watchers")
        return line["status"], line["detail"]

    # Before any root, by the agent `steward root` starts (`dispatch.agent`)
    assert watchers() == ("WARN", f"not running: {', '.join(armed)}; {ADOPT}")
    started = root()
    try:
        lab.wait(lambda: len(lines()) == 2, what="the first root's two wakes")
        lab.wait(lambda: running() == armed, what="every watcher armed")
        assert watchers() == ("OK", f"{', '.join(armed)} run detached")  # no `inbox`, no relay
    finally:
        quit_flag.touch()
        assert started.wait(timeout=TIMEOUT) == 0, started.stderr.read().decode()
    unbound(started.pid)
    alert, overdue = lines()
    assert alert.startswith("ALERT health ") and overdue.startswith(f"OVERDUE {first} ")
    second = expect(lab, "the merge", "20m")  # overdue while no root runs
    quit_flag.unlink()
    again = root()
    try:
        lab.wait(lambda: len(lines()) == 3, what="the restarted root's wake")
        lab.wait(lambda: running() == armed, what="every watcher armed")
    finally:
        quit_flag.touch()
        assert again.wait(timeout=TIMEOUT) == 0, again.stderr.read().decode()
    unbound(again.pid)
    overdue = sorted(line.split()[1] for line in lines() if line.startswith("OVERDUE "))
    assert overdue == sorted([first, second])
    drained = steward("inbox", "drain", cwd=lab.root).stdout.splitlines()
    assert sorted(line.strip() for line in drained if line.startswith("  ")) == sorted(lined(lab))


def test_an_adopted_codex_session_is_woken_in_the_root_s_orca_terminal_and_says_why_not_elsewhere(lab):
    # #593: a Codex session the owner started, told that it coordinates, gets the watchers `steward root
    # --agent codex` arms, for as long as it lives; where nothing wakes an idle Codex it says so.
    names = [name for name in watch.instances(lab.root) if name != "inbox"]

    def running():
        return [name for name in watch.instances(lab.root) if watch.running(lab.root, name)]

    prompt = "fix the app-server crash"  # which is no shared server's command line
    outside = Session(lab.tmp / "agents", "codex", lab.root, prompt, env={"ORCA_TERMINAL_HANDLE": ""})
    code, said = outside.steward("adopt")
    assert code == 0 and "where nothing wakes an idle Codex" in said and "watchers:" not in said, said
    assert running() == []
    outside.end()
    session = Session(lab.tmp / "agents", "codex", lab.root, env=LATER)
    try:
        code, said = session.steward("adopt")
        assert code == 0 and f"watchers: {', '.join(names)} run for as long as it lives" in said, said
        assert str(lab.root / "memory" / "MEMORY.md") in said and "steward watch relay" not in said
        assert running() == names
        late = expect(lab, "the gate", "30m")
        lab.wait(lambda: any(late in each["subject"] for each in wakes(lab)), what="the line's wake")
    finally:
        session.end()
    lab.wait(lambda: not running(), what="the watchers to end with their session")


def test_a_line_with_a_nul_reaches_a_codex_root_and_so_does_every_later_line_of_its_group(lab):
    # A check's output is the check's own: a NUL in it, which no argv carries, must neither fail the wake
    # nor hold the watcher before its line, so the group's next ALERT still reaches the root (#519). Orca
    # shows the wake's subject as `log.shown` renders the line, cut as a lane message's subject.
    flag = lab.tmp / "failing"
    nul = ["sh", "-c", r"printf 'disk\000full\n'; exit 1"]
    later = ["sh", "-c", f"test ! -e {shlex.quote(str(flag))}"]
    checks = "".join(
        f'\n[[checks]]\nname = "{name}"\ngroup = "prod"\ncommand = {json.dumps(command)}\ninterval = 1\n'
        for name, command in (("disk", nul), ("later", later))
    )
    lab.configure(extra=checks)

    def arrived(count):
        return len(lined(lab)) == count and len(wakes(lab)) == count

    def later_too():
        if arrived(1):  # the NUL line's entry and wake: the later check now fails
            flag.touch()
        return arrived(2)

    waking(lab, ["checks", "prod"], later_too, "the later line's entry and wake")
    first, second = lined(lab)
    assert first.startswith("ALERT disk disk\x00full") and second.startswith("ALERT later")
    subjects = [message["subject"] for message in wakes(lab)]
    assert subjects == [orcabackend.cut(log.shown(line)) for line in lined(lab)]
    assert "\\x00" in subjects[0]


def test_a_wake_orca_refuses_is_given_up_and_never_holds_a_later_line_from_its_entry(lab):
    # A wake is best effort: the line is an inbox entry first, which the next drain delivers, so a wake Orca
    # refuses for good is retried a bounded number of times, then given up with a note in the watcher's log,
    # and the watcher goes on to its next line (#519).
    first, second = expect(lab, "the gate", "30m"), expect(lab, "the merge", "20m")
    refused = {"FAKE_ORCA_FAILS": "orchestration send: Orca is down"}

    def passed():  # both lines are entries, and the watcher's cursor is past the second, its wake given up
        events = [event for event in lab.events() if event["kind"] == "inbox.line"]
        if len(events) < 2:  # the watcher saved its file before it logged the first
            return False
        monitor = json.loads((cache.monitors_dir(lab.root) / "expectations.json").read_text())
        return monitor["last_event"] == events[1]["subject"].removeprefix("line:")

    _, err = waking(lab, ["expectations"], passed, "the watcher past both lines", refused)
    assert sorted(line.split()[1] for line in lined(lab)) == sorted([first, second])
    assert wakes(lab) == [] and err.count("gave up waking the root") == 2, err
    sends = [json.loads(line)["argv"][:2] for line in (lab.orca / "calls.jsonl").open()]
    assert sends.count(["orchestration", "send"]) == 2 * inbox.WAKE_TRIES
