"""`steward alarm` where this host leases a project: it notifies the desktop when the project's coordinator
looks down, by the lease on origin, else the one the log holds (`alarmcheck`)."""

import argparse
import datetime
import json
import os
import pathlib
import sys
import time
import zoneinfo

import leasefixtures
import pytest
from lanefixtures import hold
from leasefixtures import OTHER, T0, host, read
from systemfixtures import write_script

from steward import alarm, alarmcheck, cache, clock, config, events, inbox, lease, log
from steward.project import register

# The fixture of the lease's tests
lab = leasefixtures.lab


# The runs of the alarm, of four 5 minutes apart, that notify in each state
ALARMS = {
    "beating": (),
    # Each run's lease read takes 20 seconds, and the watchers beat during it
    "slow reads": (),
    "stopped": (2, 3),
    # The second run's lease read takes 90 seconds, which moves neither clock's lead
    "stopped, one slow read": (2, 3),
    "stopped on darwin": (2, 3),
    "unacknowledged": (2, 3),
    # A Claude root's inbox watcher delivers each entry at once: a usage limit's state. Its inbox watcher was
    # re-armed after the first run, which leaves the others' start
    "delivered": (2, 3),
    "acknowledged": (),
    # The entry waited over DOWN at the first run, as across a suspend, and is acknowledged after the second
    "acknowledged late": (),
    # Restarted after the first run, which found it stopped; an entry logged before then waits over DOWN from
    # its log time at the last
    "recovered": (),
    # Stopped through two runs with an entry delivered before the stop and one logged meanwhile, then
    # restarted, its backlog not acknowledged yet
    "restarted": (),
    # The host slept 2 minutes between the first two runs; the entry is acknowledged after the third
    "slept": (),
    # Stopped, the clock set back 30 minutes between the first two runs, which leaves its last beat ahead
    "set back": (3,),
    # The lease is elsewhere at the second run and here again after it; the entry is acknowledged after the
    # third
    "returned": (),
    "elsewhere": (),
    "offline": (2, 3),  # origin cannot be read: the log's lease is this host's
    "offline, elsewhere": (),
}


@pytest.mark.parametrize("state", ALARMS)
def test_the_alarm_notifies_the_desktop_where_this_host_leases_a_project_whose_coordinator_looks_down(
    lab, state, monkeypatch, capsys
):
    # #545: a usage limit leaves the root's process, so its watchers, beating; only its inbox shows it idle.
    # Every limit counts from when a live root could first act: only runs that have found a root down in a
    # row across DOWN, awake and on an unset clock, notify, and an entry waits from its watchers' start
    here = host(lab.root)
    holder = OTHER if "elsewhere" in state else here
    hold(lab.origin, holder)
    taken = {"host": holder, "epoch": 1, "reason": "lab", "taken_at": T0, "released_at": None}
    events.append(
        lab.root,
        "lease.taken",
        actor="root",
        subject="lease:1",
        data=taken,
        environ=dict(os.environ),
        epoch=1,
    )
    if "offline" in state:
        lab.origin.rename(lab.tmp / "away")
    first = clock.now(os.environ) + datetime.timedelta(seconds=alarmcheck.DOWN + 60)
    minutes = {"set back": (0, -25, -20, -15)}.get(state, (0, 5, 10, 15))  # each run's wall clock
    runs = [first + datetime.timedelta(minutes=each) for each in minutes]
    awake = {"slept": (0, 3, 8, 13)}.get(state, (0, 5, 10, 15))  # each run's monotonic clock, in minutes
    reads = {"slow reads": (20, 20, 20, 20), "stopped, one slow read": (0, 90, 0, 0)}.get(state, (0,) * 4)
    real, base = time.monotonic, time.monotonic()
    inboxed = state in ("unacknowledged", "delivered", "acknowledged", "acknowledged late")
    inboxed = inboxed or state in ("restarted", "slept", "returned")
    # From which run, at what start, the watchers beat: a run before it finds the beat it left DOWN before
    started = {"recovered": (1, runs[0] + datetime.timedelta(minutes=1))}
    started["restarted"] = (2, runs[1] + datetime.timedelta(minutes=1))
    beats, start = started.get(
        state, (0 if inboxed or state in ("beating", "slow reads") else 4, first - datetime.timedelta(1))
    )

    def beat(name: str, at: datetime.datetime, since: datetime.datetime) -> None:
        cache.monitors_dir(lab.root).mkdir(parents=True, exist_ok=True)
        monitor = {"host": here, "pid": 1, "started_at": clock.iso(since), "last_beat": clock.iso(at)}
        (cache.monitors_dir(lab.root) / f"{name}.json").write_text(json.dumps(monitor))

    def acknowledge() -> None:
        (delivery,) = [
            row["subject"].removeprefix("delivery:")
            for row in read(lab.root, lambda connection: cache.query(connection, kind="inbox.delivery"))
        ]
        events.append(
            lab.root, "inbox.acked", actor="root", data={"deliveries": [delivery]}, environ=dict(os.environ)
        )

    stale = first - datetime.timedelta(seconds=alarmcheck.DOWN + 60)
    beat("lanes", stale, stale)
    if inboxed:  # logged now, so DOWN and a minute before the first run
        entry = events.append(
            lab.root, "inbox.message", actor="monitor:inbox", data={}, environ=dict(os.environ)
        )
    if inboxed and state != "unacknowledged":
        inbox.deliver(lab.root, os.environ, actor="root", pull=False)
    if state == "acknowledged":
        acknowledge()
    register(lab.tmp / "gone", os.environ)
    notified = lab.tmp / "notified"
    for name in ("notify-send", "osascript"):
        write_script(lab.bin / name, f'printf "%s\\0" "$(basename "$0")" "$@" >> "{notified}"')
    darwin = state.endswith("darwin")
    monkeypatch.setattr(sys, "platform", "darwin" if darwin else "linux")
    why = "no watcher has beaten for 10m"
    if inboxed:
        since = log.local(entry["ts"], zoneinfo.ZoneInfo(config.load(lab.root).timezone))
        why = f"an inbox entry has waited unacknowledged since {since}"
    body = f"{lab.root}: {why}; look at its terminal, or start it again there with `steward root`"
    elapsed, held = [0.0], lease.hold

    def hold_slowly(root: pathlib.Path, environ: dict[str, str], **options) -> lease.Lease | None:
        """Both clocks run on through each run's lease read, and beating watchers beat during it."""
        if root == lab.root:
            elapsed[0] += reads[index]
            environ["STEWARD_CLOCK"] = clock.iso(run + datetime.timedelta(seconds=reads[index]))
            if index >= beats:
                beat("lanes", clock.now(environ), start)
        return held(root, environ, **options)

    monkeypatch.setattr(lease, "hold", hold_slowly)
    monkeypatch.setattr(time, "monotonic", lambda: real() - base + elapsed[0])
    for index, run in enumerate(runs):
        if index >= beats:
            beat("lanes", run, start)
        if state == "delivered" and index:
            beat("inbox", run, first + datetime.timedelta(minutes=1))
        monkeypatch.setenv("STEWARD_CLOCK", clock.iso(run))
        elapsed[0] = awake[index] * 60
        assert alarmcheck.run(argparse.Namespace(project=None)) == 0
        out, err = capsys.readouterr()
        assert err.startswith(f"steward alarm: {lab.tmp / 'gone'}: ")  # a root moved away, named and passed
        assert out == (f"DOWN {body}\n" if index in ALARMS[state] else "")
        if (state, index) in (("acknowledged late", 1), ("slept", 2), ("returned", 2)):
            acknowledge()
        if state == "returned" and index < 2:
            hold(lab.origin, OTHER if index == 0 else here)
        if state in ("recovered", "restarted") and index == 0:  # logged before the restart
            monkeypatch.setenv("STEWARD_CLOCK", clock.iso(run + datetime.timedelta(seconds=1)))
            events.append(lab.root, "inbox.message", actor="monitor:inbox", data={}, environ=dict(os.environ))
    notify = list(alarm.NOTIFY) if darwin else ["notify-send", "--app-name=steward"]
    title = f"steward: {lab.root.name}'s coordinator looks down"
    calls = notified.read_text().split("\0")[:-1] if notified.exists() else []
    assert calls == [*notify, title, body] * len(ALARMS[state])
    if state == "stopped":  # #594: a notification that cannot show fails the timer's run
        write_script(lab.bin / "notify-send", "echo 'no service' >&2; exit 1")
        assert alarmcheck.run(argparse.Namespace(project=None)) == 1
        assert "steward alarm: notify-send: no service; it shows only in" in capsys.readouterr().err
