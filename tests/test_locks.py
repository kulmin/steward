"""What steward says first when the system refuses a lock it takes or probes, whichever module takes it."""

import os
import sys

import pytest
from helpers import steward
from systemfixtures import write_script

from steward import (
    cache,
    inbox,
    inboxlog,
    inboxwatch,
    init,
    lanelock,
    lanerecord,
    safefiles,
    watch,
    watchcmd,
)
from steward.expect import close_lane as expectations_close
from steward.orca import call as orca_call
from steward.orcaworkers import ensure_run
from steward.project import registry_path
from steward.refusals import RESTORE, Refusal

PULLS = "steward cannot take the inbox's pull lock, so it pulls no Orca mailbox"
CACHE = "steward cannot reach its cache"
LOCKS = {  # who takes or probes a lock steward keeps, or reads its cache: what a lane took a bit off (#104),
    # to what mode, the file the system then refuses, each below the directory steward's step names, and the
    # cause steward gives
    "drain": ("monitors", 0o555, "monitors/inbox.pull.lock", PULLS),
    "watcher's tick": ("monitors", 0o555, "monitors/inbox.pull.lock", PULLS),
    "watcher's start": (
        "monitors",
        0o555,
        "monitors/inbox.lock",
        "steward cannot take the lock of `steward watch inbox`, so it does not run",
    ),
    "delivery": (
        "monitors",
        0o555,
        "monitors/inbox.deliver.lock",
        "steward cannot take the inbox's delivery lock, so it delivers nothing",
    ),
    "kept Runs": (
        "monitors",
        0o555,
        "monitors/inbox.kept.lock",
        "steward cannot record which Orca Runs it keeps pulling",
    ),
    "kept file": (  # its lock taken, the kept file's write refused
        "monitors",
        0o555,
        "monitors/.inbox.kept.0000000000000000",
        "steward cannot record which Orca Runs it keeps pulling",
    ),
    "expectations": (
        "monitors",
        0o555,
        "monitors/expectations.state.lock",
        "steward cannot take the expectations' lock, so it neither closes nor judges one",
    ),
    "watcher's probe": (
        "monitors",
        0o000,
        "monitors",
        "steward cannot read the lock of `steward watch inbox`, so it cannot tell whether it runs",
    ),
    "lane's lock": (
        "lanes/lane_a.lock",
        0o000,
        "lanes/lane_a.lock",
        "steward cannot take lane lane_a's lock, so it leaves the lane as it is",
    ),
    "lane's probe": (
        "lanes/lane_a.lock",
        0o000,
        "lanes/lane_a.lock",
        "steward cannot read lane lane_a's lock, so it cannot tell whether a command holds it",
    ),
    "launch record's lock": (
        "lanes/lane_a.launch.lock",
        0o000,
        "lanes/lane_a.launch.lock",
        "steward cannot take the lock of lane lane_a's launch record, so it leaves the record as it is",
    ),
    "Orca lock": (
        "orca.lock",
        0o000,
        "orca.lock",
        "steward cannot take its Orca lock, so it cannot check the coordinator's Run in Orca",
    ),
    "init lock": (
        "init.lock",
        0o000,
        "init.lock",
        "steward cannot take its init lock, so it initialises no project",
    ),
    "first init lock": (  # the config directory holds no steward/ yet, so its bits refused
        ".",
        0o555,
        "steward",
        "steward cannot take its init lock, so it initialises no project",
    ),
    "pull's wait": ("cache", 0o000, "cache", CACHE),
    "cache unsearchable, drain": ("cache", 0o644, "cache/steward.db", CACHE),
    "cache unsearchable, now": ("cache", 0o644, "cache/steward.db", CACHE),
}
COMMANDS = {
    "drain": ("inbox", "drain"),
    "cache unsearchable, drain": ("inbox", "drain"),
    "cache unsearchable, now": ("now",),
}


@pytest.mark.skipif(os.geteuid() == 0, reason="root passes the bits a lane took off")
@pytest.mark.parametrize("taker", LOCKS)
def test_a_lock_the_system_refuses_gives_steward_s_cause_and_step_first(
    project, capsys, tmp_path, monkeypatch, taker
):
    # A lane may take a bit off what it reaches under `local/` (#104): every lock steward takes or probes
    # there then refuses, and so does a read of the cache, and the line that says so, a command's or a
    # watcher's, gives steward's cause and the owner's step before the system's words (#356). So does the
    # lock of the projects' registry, which `steward init` takes. The step names a directory the system lets
    # steward reach, so it recovers.
    tops = {"init lock": registry_path(os.environ).parent, "first init lock": tmp_path / "config"}
    top = tops.get(taker, safefiles.local_dir(project))
    top.mkdir(exist_ok=True)
    bit, mode, refused, cause = LOCKS[taker]
    for directory in (cache.monitors_dir(project), lanerecord.state_dir(project)):
        directory.mkdir(parents=True, exist_ok=True)
    cache.refresh(project).close()
    if not (top / bit).exists():
        (top / bit).touch()
    if taker == "kept file":
        (cache.monitors_dir(project) / "inbox.kept.lock").touch()
        monkeypatch.setattr(os, "urandom", bytes)  # the staging name's random part: zeros
    slow = {**os.environ, "ORCA_CLI_COMMAND": str(write_script(tmp_path / "orca-slow", "exec sleep 60"))}

    def lane_lock():
        with lanelock.locked(project, "lane_a"):
            pass

    take = {
        "watcher's tick": lambda: watch.attempt(
            "inbox", lambda: inboxwatch._tick(project, dict(os.environ), 0.0)
        ),
        "watcher's start": lambda: watchcmd._watch(project, "inbox", None, 0.1, dict(os.environ)),
        "delivery": lambda: inbox.deliver(project, os.environ, actor="root", pull=False),
        "kept Runs": lambda: inbox.keep(project, "run_a", True),
        "kept file": lambda: inbox.keep(project, "run_a", True),
        "expectations": lambda: expectations_close(project, os.environ, "lane_a"),
        "watcher's probe": lambda: watch.running(project, "inbox"),
        "lane's lock": lane_lock,
        "lane's probe": lambda: lanelock.held(project, "lane_a"),
        "launch record's lock": lambda: lanerecord.update_record(project, "lane_a", retired=True),
        "Orca lock": lambda: ensure_run(os.environ, project, "steward project"),
        "init lock": lambda: init.init(project, dict(os.environ)),
        "first init lock": lambda: init.init(project, {**os.environ, "XDG_CONFIG_HOME": str(top)}),
        "pull's wait": lambda: orca_call(  # as the inbox's pull waits for an entry to deliver
            slow, "orchestration", "check", until=lambda: bool(inboxlog.fresh(project)), every=0.01, own=True
        ),
    }
    (top / bit).chmod(mode)
    try:
        if taker in COMMANDS:
            ran = steward(*COMMANDS[taker], cwd=project)
            told = (ran.returncode, ran.stderr)
        elif taker == "watcher's tick":
            take[taker]()
            told = (1, capsys.readouterr().err.removeprefix("steward watch inbox: "))
        else:
            with pytest.raises((Refusal, OSError)) as raised:
                take[taker]()
            told = (1, f"{raised.value}\n")
    finally:
        (top / bit).chmod(0o755 if (top / bit).is_dir() else 0o644)
    said = f"[Errno 13] Permission denied: '{top / refused}'"
    line = f"{cause}; make {top}{RESTORE}. The system said: {said}\n"
    assert told == (1, f"steward {' '.join(COMMANDS[taker])}: {line}" if taker in COMMANDS else line)


ROOTS = "/Users" if sys.platform == "darwin" else ""  # root's own directory, where macOS's / is read-only


@pytest.mark.skipif(os.geteuid() == 0, reason="root makes the missing directories")
@pytest.mark.parametrize(
    "name, value, refused",
    [
        ("HOME", f"{ROOTS}/nonexistent", f"{ROOTS}/nonexistent"),  # a service account's home
        ("XDG_CONFIG_HOME", f"{ROOTS}/mnt/gone/cfg", f"{ROOTS}/mnt" if ROOTS else "/mnt/gone"),  # unmounted
    ],
    ids=["no home", "unmounted"],
)
def test_a_first_init_below_a_directory_the_owner_does_not_own_names_no_directory(
    project, monkeypatch, name, value, refused
):
    # The config home lies below a directory that is not there, in one the owner does not own, such as `/`:
    # no bits of the owner's bring that one back, so the step names none and the system's words name the
    # path (#356).
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv(name, value)
    with pytest.raises(Refusal) as raised:
        init.init(project, dict(os.environ))
    assert str(raised.value) == (
        "steward cannot take its init lock, so it initialises no project; check the permissions on the path"
        " the system names and on each directory above it. The system said:"
        f" [Errno 13] Permission denied: '{refused}'"
    )
