"""The root on record and the lease: an adopted session takes only a lease no machine holds, a root started
during an adoption is the root, and a session on record stays the root while origin is away (`adopt`,
`arming`)."""

import argparse
import os
import re
import subprocess
import threading

import leasefixtures
import pytest
from helpers import steward
from lanefixtures import git, hold
from leasefixtures import OTHER, SINCE, T0, commit, host
from rootfixtures import Session

from steward import adopt, arming, config, doctor, environment, events, handoff, launch, lease, relay, watch

# The fixture of the lease's tests
lab = leasefixtures.lab


@pytest.mark.parametrize("last", ["none", "another's", "released", "unreadable"])
def test_an_adopted_session_takes_only_a_lease_no_machine_held_and_never_steals_one(lab, last):
    # #593: one another machine holds refuses the adoption; one a handoff released stays, as a plain take
    # would give up the lanes it parked, which `steward resume` takes over. An unreadable one refuses too.
    if last == "unreadable":
        lab.origin.rename(lab.tmp / "away")
    elif last != "none":
        hold(lab.origin, OTHER, epoch=2, released_at=T0 if last == "released" else None)
        before = commit(lab.origin)
    session = Session(lab.tmp / "agents", "claude", lab.root)
    try:
        code, said = session.steward("adopt")
        if last == "another's":
            assert code == 1 and re.fullmatch(
                "steward adopt: you are not the coordinator: "
                f"LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n",
                said,
            )
            assert arming.armed(lab.root) is None and commit(lab.origin) == before
            assert not [name for name in watch.instances(lab.root) if watch.running(lab.root, name)]
            return
        if last == "unreadable":
            assert code == 1 and said.startswith("steward adopt: ") and arming.armed(lab.root) is None, said
            return
        assert code == 0 and arming.armed(lab.root)["pid"] == session.process.pid, said
        if last == "none":
            assert f"host: {host(lab.root)}" in commit(lab.origin)[1]
        else:
            assert f"lease: released by {OTHER}" in said and "`steward resume`" in said
            assert "\nwatchers: none started: this machine does not hold the lease" in said, said
            assert commit(lab.origin) == before
    finally:
        session.end()


@pytest.mark.parametrize("step", ["lease", "write"])
def test_a_steward_root_started_during_an_adoption_is_the_root_and_the_log_says_so(
    lab, monkeypatch, capsys, step
):
    # #593: `steward root` waits for no lease step, and the adoption it overtakes then refuses, naming the
    # lease that stays this machine's, with no start logged, which a relay would start after. One that comes
    # as the adoption writes goes after it, so its record is never written over.
    append, take = events.append, adopt._lease
    root = threading.Thread(
        target=launch.run_root, args=[argparse.Namespace(project=str(lab.root), agent="claude", again=None)]
    )

    def leased(*args):
        found = take(*args)
        if step == "lease":
            root.start()
            root.join()
        return found

    def writing(folder, kind, **given):
        if step == "write" and given.get("data", {}).get("adopted"):
            root.start()
            root.join(1)  # in vain, as it waits for this write
        return append(folder, kind, **given)

    monkeypatch.setattr(adopt, "_lease", leased)
    monkeypatch.setattr(events, "append", writing)
    monkeypatch.setattr(launch, "_arm", lambda *_: [])
    monkeypatch.setattr(os, "execvpe", lambda *_: None)
    session = subprocess.Popen(["sleep", "60"], cwd=lab.root)
    monkeypatch.setattr(environment, "session", lambda: ("claude", "", [session.pid]))
    try:
        code = adopt.run(argparse.Namespace(project=str(lab.root)))
        root.join()
    finally:
        session.kill()
        session.wait()
    assert arming.armed(lab.root)["pid"] == os.getpid()
    starts = [
        event["data"].get("adopted", False) for event in lab.events() if event["kind"] == "root.started"
    ]
    said = capsys.readouterr().err
    if step == "write":
        assert (code, starts) == (0, [True, False]), said
        return
    assert (code, starts) == (1, [False]), said
    assert said.startswith("steward adopt: you are not the coordinator: another session coordinates "), said
    assert f"; lease: took the lease: held by {host(lab.root)} " in said, said


def test_a_session_on_record_stays_the_root_while_origin_is_away_and_arms_nothing_after_a_handoff(
    lab, monkeypatch
):
    # #593: the coordinator runs `steward adopt` at every start and compaction, so a network fault is a note
    # and never stands it down; and neither that nor its relay brings back what a handoff stopped here.
    names = watch.instances(lab.root)

    def running():
        return [name for name in names if watch.running(lab.root, name)]

    session = Session(lab.tmp / "agents", "claude", lab.root)
    try:
        assert session.steward("adopt")[0] == 0
        lab.origin.rename(lab.tmp / "away")
        code, said = session.steward("adopt")
        assert code == 0 and said.startswith("ready: ") and "\nwarning: the lease was not read: " in said, (
            said
        )
        (lab.tmp / "away").rename(lab.origin)

        handoff._stop_watchers(lab.root)
        assert steward("lease", "release", cwd=lab.root).returncode == 0
        code, said = session.steward("adopt")
        assert code == 0 and "\nwatchers: none started: this machine does not hold the lease" in said, said
        report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
        details = {check["name"]: check["detail"] for check in report["checks"]}
        assert "this machine does not hold the lease" in details["watchers"]
        assert "take it with `steward resume` after a handoff" in details["lease"]
        with monkeypatch.context() as patched:
            patched.setattr(os, "fork", lambda: pytest.fail("the relay armed what the handoff stopped"))
            relay._rearm(lab.root, dict(os.environ))
        assert running() == []
        # A lease this host takes again ends a handoff too: the step adopt's own `lease:` line names
        events.append(lab.root, "handoff", actor="root", data={"to": "peer"}, environ=dict(os.environ))
        assert steward("lease", "take", cwd=lab.root).returncode == 0
        assert session.steward("adopt")[0] == 0 and running() == names
        # One another machine stole refuses even the session on record: one machine coordinates
        mine = git("rev-parse", lease.REF, cwd=lab.origin).strip()
        hold(lab.origin, OTHER, epoch=9, parent=mine)
        code, said = session.steward("adopt")
        assert code == 1 and "you are not the coordinator: LEASE: held by " + OTHER in said, said
        git("update-ref", lease.REF, mine, cwd=lab.origin)
        # One this host released keeps no watcher from its start once the project has no lease to take
        handoff._stop_watchers(lab.root)
        assert steward("lease", "release", cwd=lab.root).returncode == 0
        toml, slug = lab.root / "project.toml", 'slug = "kulmin/app"\n'
        toml.write_text(toml.read_text().replace(slug, f'{slug}role = "reference"\n'))
        assert lease.arbiter(config.load(lab.root)) is None
        code, said = session.steward("adopt")
        assert code == 0 and "none started" not in said and running() == names, said
    finally:
        session.end()
