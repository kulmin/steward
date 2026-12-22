import contextlib
import errno
import json
import os
import time
import zoneinfo

import doctorfixtures
import pytest
from doctorfixtures import FIXTURE_RUN, READS, in_orca
from faketools import FIXTURES, ORCA_FAKES
from rootfixtures import limit_lanes
from systemfixtures import set_memory, write_script
from wording import ADOPT, STEP

from steward import (
    arming,
    cache,
    clock,
    doctor,
    eventread,
    events,
    inbox,
    lanelock,
    lanerecord,
    lanes,
    locks,
    now,
    orcainbox,
    process,
    safefiles,
    watch,
)
from steward.config import load
from steward.project import register, registry_path
from steward.refusals import RESTORE

# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


def test_now_and_doctor_show_the_lane_slots_and_the_memory_limit_the_projects_on_the_host_share(
    project, tmp_path, request
):
    # Only a live lane takes a slot, never a settled one, and doctor warns while `lane start` refuses (#543).
    # The other projects' live lanes are named, and so is a project that moved away or lies in a directory
    # steward cannot search, neither of which refuses a start (#595).
    for name in ("busy", "gone", "shut/unread"):
        register(tmp_path / name, os.environ)
    (tmp_path / "busy" / "local").mkdir(parents=True)
    (tmp_path / "shut" / "unread").mkdir(parents=True)
    (tmp_path / "shut").chmod(0)
    request.addfinalizer(lambda: (tmp_path / "shut").chmod(0o700))
    lanerecord.write_record(tmp_path / "busy", "lane_d", {"backend": "plain", "kind": "author"})
    limit_lanes(project, max=2, min_available_mb=15000)
    for lane in ("lane_a", "lane_b", "lane_c"):
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "plain"}, os.environ, by="root")
    settled = {"outcome": "succeeded", "body": "ok"}
    lanes.append(project, "lane_c", "lane.done", settled, os.environ, by=lanes.actor("lane_c"))
    set_memory(12000)
    limit = "a lane starts with 17048 MiB of memory available: a floor of 15000 MiB ([lanes] "
    limit += "min_available_mb), 2048 for the lane"
    shown = [
        "2 of 2 lane slots in use",
        limit,
        f"live lanes of other projects on this host: {tmp_path / 'busy'}: 1, {tmp_path / 'gone'}: not "
        f"there, {tmp_path / 'shut' / 'unread'}: lanes steward cannot read",
        "12000 MiB of memory available",
    ]
    refuses = (
        "every lane slot is in use (2 of [lanes] max 2): wait for one to settle; the host has 12000 MiB "
    )
    refuses += f"of memory available, and {limit}"
    with lanelock.locked(tmp_path / "busy", "lane_d"):  # as its start holds it
        with contextlib.closing(cache.refresh(project)) as connection:
            found = now.sections(project, connection, zoneinfo.ZoneInfo("UTC"), os.environ)
        checks = doctor.diagnose(None, dict(os.environ), project)["checks"]
    assert found["Lane budget"] == shown
    detail = f"{'; '.join(shown)}; so `lane start` refuses: {refuses}"
    assert [check for check in checks if check["name"] == "lanes"] == [
        {"name": "lanes", "status": "WARN", "detail": detail}
    ]


CANNOT = (
    "and this process cannot pull it: this terminal coordinates another Run. The Run it coordinates: "
    + FIXTURE_RUN
)


@pytest.mark.parametrize(
    ("runs", "fake", "status", "detail"),
    [
        (
            [FIXTURE_RUN],
            "answers",
            "OK",
            f"orca (Run {FIXTURE_RUN}, of lane_01O); this terminal coordinates it, so its pulls read it",
        ),
        (
            [FIXTURE_RUN],
            "fails",
            "FAIL",
            f"orca (Runs {FIXTURE_RUN}); Orca does not answer, so every pull fails",
        ),
        (["run_other"], "answers", "FAIL", f"orca; Run run_other: lane_01O report there, {CANNOT}"),
        (
            ["run_older", FIXTURE_RUN],
            "answers",
            "FAIL",
            f"orca (Run {FIXTURE_RUN}, of lane_01P); Run run_older: lane_01O report there, {CANNOT}",
        ),
        (
            [FIXTURE_RUN, "run_newer"],
            "answers",
            "FAIL",
            f"orca (Run {FIXTURE_RUN}, of lane_01O); Run run_newer: lane_01P report there, {CANNOT}",
        ),
    ],
    ids=["its-coordinator", "orca-does-not-answer", "another-runs-terminal", "an-older-run", "a-newer-run"],
)
def test_doctor_says_whether_this_process_can_pull_the_run_of_a_live_orca_lane(
    project, fake_bin, runs, fake, status, detail
):
    # `lane start` picks plain, but the inbox pulls the Run a live Orca lane recorded at its start (#25),
    # which Orca gives only to that Run's coordinator's terminal (#55): doctor needs Orca, and says whether
    # this process is that terminal. A coordinator that moved terminals has lanes on several Runs: each
    # other one is named, whichever lane is newer.
    write_script(fake_bin / "orca-ide", ORCA_FAKES[fake])
    toml = project / "project.toml"
    toml.write_text(toml.read_text().replace('backend = "auto"', 'backend = "plain"'))
    for lane, run in zip(["lane_01O", "lane_01P"], runs, strict=False):
        lanerecord.write_record(project, lane, {"backend": "orca", "kind": "author", "run": run})
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    checks = {check["name"]: check for check in report["checks"]}
    assert report["ok"] is (status == "OK")
    assert report["backend"]["chosen"] == "plain"
    assert checks["backend"]["detail"].endswith("`lane start` does not need Orca, the inbox does")
    assert checks["orca.reachable"]["status"] == ("OK" if fake == "answers" else "FAIL")
    assert (checks["inbox"]["status"], checks["inbox"]["detail"]) == (status, detail)
    reads = READS.format("the Orca lanes' retires")  # a plain start never waits for Orca
    assert (checks["orca.reads"]["status"], checks["orca.reads"]["detail"]) == ("WARN", reads)


@pytest.mark.parametrize(
    ("live", "named"), [(False, "kept with no live lane"), (True, "of lane_live")], ids=["kept", "live"]
)
def test_doctors_inbox_line_names_only_the_live_lanes_of_a_run_however_many_it_had(
    project, fake_bin, live, named
):
    # A coordinator's Run kept once its last lane retired named every lane it ever had, some 300 on one line
    # (#149): the line names the Run's live lanes, or says it is kept with none.
    write_script(fake_bin / "orca-ide", ORCA_FAKES["answers"])
    for n in range(300):
        record = {"backend": "orca", "kind": "author", "run": FIXTURE_RUN, "retired": True}
        lanerecord.write_record(project, f"lane_{n:03}", record)
    if live:
        lanerecord.write_record(
            project, "lane_live", {"backend": "orca", "kind": "author", "run": FIXTURE_RUN}
        )
    inbox.keep(project, FIXTURE_RUN, True)
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    checks = {check["name"]: check for check in report["checks"]}
    pulled = f"orca (Run {FIXTURE_RUN}, {named}); this terminal coordinates it, so its pulls read it"
    assert (checks["inbox"]["status"], checks["inbox"]["detail"]) == ("OK", pulled)


@pytest.mark.parametrize(
    ("since", "run", "watches", "status"),
    [
        (240, FIXTURE_RUN, False, "OK"),
        (360, FIXTURE_RUN, False, "FAIL"),
        (360, "run_dropped", False, "OK"),
        (3600, FIXTURE_RUN, True, "OK"),
    ],
    ids=["waits", "stuck", "left by a dropped Run", "slept in the watcher's wait"],
)
def test_doctors_inbox_line_fails_while_no_pull_of_the_run_ends(
    project, fake_bin, since, run, watches, status
):
    # Orca refused the watcher's check on record for hours while every doctor read OK, as the one NOPULL had
    # gone to the restart before it (#772). A check inside its wait and the calls around it is no failure,
    # nor is one of a Run nothing pulls any more, which stays on record, nor one a running watcher put there
    # since its last beat, however old: its wait goes on, and the host slept in it or its clock stepped.
    write_script(fake_bin / "orca-ide", ORCA_FAKES["answers"])
    lanerecord.write_record(project, "lane_01O", {"backend": "orca", "kind": "author", "run": FIXTURE_RUN})
    record = cache.monitors_dir(project) / orcainbox.REQUEST
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({run: [events.uuid4(), 120_000]}))
    os.utime(record, (time.time() - since,) * 2)
    beat = record.with_name("inbox.json")
    beat.touch()
    os.utime(beat, (time.time() - since - 1,) * 2)
    lock = locks.locked(watch.lock_file(project, "inbox"), top=safefiles.local_dir(project), cause="held")
    with lock if watches else contextlib.nullcontext():
        report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    (check,) = [check for check in report["checks"] if check["name"] == "inbox"]
    said = "no pull of it ended for 6 min, so messages may wait there: run `steward inbox" in check["detail"]
    assert (check["status"], said) == (status, status == "FAIL")


@pytest.mark.parametrize("answer", ["refused", "another Run"])
def test_doctors_inbox_line_names_the_remedy_before_what_orca_said(project, fake_bin, tmp_path, answer):
    # What Orca said of this terminal's Run, an error or the Run's id, shaped as a step, comes after the
    # owner's remedy for each kept Run, behind its marker (#356).
    error = {"code": "bad", "message": STEP}
    current = tmp_path / "run-current.json"
    current.write_text(
        json.dumps(
            {"ok": False, "error": error}
            if answer == "refused"
            else {"ok": True, "result": {"run": {"id": STEP}}}
        )
    )
    workers = FIXTURES / "orca" / "worker-list.json"
    write_script(
        fake_bin / "orca-ide", f'case "$*" in *run-current*) cat "{current}";; *) cat "{workers}";; esac'
    )
    for run in ("run_a", "run_b"):
        lanerecord.write_record(project, f"lane_{run}", {"backend": "orca", "run": run, "retired": True})
        inbox.keep(project, run, True)
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    (check,) = [check for check in report["checks"] if check["name"] == "inbox"]
    why, said = (
        ("orchestration run-current", f"Orca said: bad: {STEP}")
        if answer == "refused"
        else ("this terminal coordinates another Run", f"The Run it coordinates: {STEP}")
    )
    cannot = "it is kept with no live lane, and this process cannot pull it"
    runs = "; ".join(
        f"Run {run}: {cannot}: {why}{inbox._remedy(run, [], None)}" for run in ("run_a", "run_b")
    )
    assert (check["status"], check["detail"]) == ("FAIL", f"orca; {runs}. {said}")


@pytest.mark.parametrize("runs", [True, False], ids=["running", "ended"])
def test_doctor_judges_the_watchers_by_the_agent_of_the_root_steward_root_armed_them_for(project, runs):
    # A root `steward root --agent codex` armed, in a project whose lanes start Claude (`dispatch.agent`), and
    # doctor run from a plain shell: while that root runs, its watchers line names no `inbox` and the Codex
    # remedy; once it ended (here a start time not its pid's), the root to come is `dispatch.agent`'s (#582).
    started = process.start_time(os.getpid()) if runs else "0"
    armed = {"pid": os.getpid(), "started": started, "agent": "codex"}
    safefiles.replace(
        cache.monitors_dir(project) / arming.ROOT, json.dumps(armed), top=safefiles.local_dir(project)
    )
    assert load(project).agent == "claude"
    report = doctor.diagnose(str(project), dict(os.environ), project)
    (check,) = [check for check in report["checks"] if check["name"] == "watchers"]
    names = ", ".join(name for name in watch.instances(project) if not (runs and name == "inbox"))
    remedy = "`steward adopt` arms each, run by the root in its Orca terminal" if runs else ADOPT
    assert check["status"] == "WARN" and check["detail"].startswith(f"not running: {names}; {remedy}")


@pytest.mark.parametrize(
    ("code", "own"),
    [(errno.EACCES, f"; make {{local}}{RESTORE}"), (errno.EPERM, ""), (errno.ELOOP, "")],
    ids=["permission", "macOS privacy", "loop"],
)
def test_a_watcher_lock_doctor_cannot_read_gives_steward_s_cause_first(project, monkeypatch, code, own):
    # The system's words, shaped as a step, come behind their marker, after steward's cause and, for a
    # permission bit, the owner's bits back on `local/` (#356). No bit of the owner's clears the EPERM of
    # macOS privacy controls, faked here, so it gets no step (#440).
    beneath = safefiles.beneath

    def refused(top, directory, **kwargs):  # the watchers' locks' directory, as the system refuses it
        if directory == safefiles.local_dir(project) / "monitors":
            raise OSError(code, STEP)  # PermissionError for EACCES and EPERM
        return beneath(top, directory, **kwargs)

    safefiles.local_dir(project).mkdir(exist_ok=True)  # as it is when the system refuses what lies below it
    monkeypatch.setattr(safefiles, "beneath", refused)
    report = doctor.diagnose(str(project), dict(os.environ), project)
    (check,) = [check for check in report["checks"] if check["name"] == "watchers"]
    first = watch.instances(project)[0]
    cause = f"steward cannot read the lock of `steward watch {first}`, so it cannot tell whether it runs"
    told = f"{cause}{own.format(local=project / 'local')}. The system said: [Errno {code}] {STEP}"
    assert (check["status"], check["detail"]) == ("WARN", told)


def test_doctor_warns_when_the_logs_run_more_than_a_day_past_this_hosts_clock(project):
    # Steward skips such a line (#452), so a host whose clock is behind would read none of the logs silently:
    # doctor names the line, the likely cause and the remedy.
    def clock_checks(environ):
        report = doctor.diagnose(str(project), environ, project)
        return [(check["status"], check["detail"]) for check in report["checks"] if check["name"] == "clock"]

    written = events.append(project, "note", actor="root", data={"text": "x"}, environ=os.environ)
    assert clock_checks(dict(os.environ)) == []
    behind = {**os.environ, "STEWARD_CLOCK": "2026-01-01T00:00:00Z"}
    day = eventread.log_dir(project) / written["host"] / f"{clock.Hlc.parse(written['hlc']).date()}.jsonl"
    number = len(day.read_text().splitlines())
    assert clock_checks(behind) == [
        (
            "WARN",
            f"line {number} of {day} has the clock {written['hlc']}, more than a day past this host's"
            " 2026-01-01T00:00:00.000Z, so steward skips it and every line as far ahead until this host's"
            " clock is within a day of it: this host's clock is most likely behind, so sync it (NTP, for"
            " example `timedatectl set-ntp true`), and steward reads them; if it is right, no host wrote that"
            " line, so remove it",
        )
    ]


GONE = "has its own, and the old file is gone"


OTHER_HOST_ID = {
    "has its own host id": "host-0123abcd\n",
    "has an empty one": "",
    "has a non-id": "-\n",
    "has its id past the first 4 KiB": " " * 5000 + "host-0123abcd\n",
    GONE: "host-0123abcd\n",
}


@pytest.mark.parametrize(
    "other", [*OTHER_HOST_ID, "has none yet", "has none, before one with its own", "cannot be read"]
)
def test_doctor_warns_about_the_old_host_id_once_every_registered_root_has_its_own(project, tmp_path, other):
    # The old file beside the registry is never deleted, as a root without its own host id still adopts it
    # (#392): doctor says the owner may remove it only once none does, every root counted, and no more once
    # the owner has. An empty or invalid one is no id of its own, nor one `host_id` does not read within its
    # first line, and a root doctor cannot read (below a directory the owner cannot search, on a stale
    # mount) is named, not a traceback (Python 3.11 and 3.12's `Path.exists` raises there).
    old = registry_path(os.environ).with_name("host-id")
    if other != GONE:
        old.write_text("host-0123abcd\n")
    (tmp_path / "other" / "local").mkdir(parents=True)
    if other in OTHER_HOST_ID:
        (tmp_path / "other" / "local" / "host-id").write_text(OTHER_HOST_ID[other])
    register(tmp_path / "other", os.environ)
    if other == "has none, before one with its own":  # the registry keeps its roots sorted
        (tmp_path / "z" / "local").mkdir(parents=True)
        (tmp_path / "z" / "local" / "host-id").write_text("host-0123abcd\n")
        register(tmp_path / "z", os.environ)
    if other == "cannot be read":
        if os.geteuid() == 0:
            pytest.skip("root searches a mode-000 directory")
        (tmp_path / "other").chmod(0)
    try:
        report = doctor.diagnose(str(project), dict(os.environ), project)
    finally:
        (tmp_path / "other").chmod(0o755)
    checks = [(check["status"], check["detail"]) for check in report["checks"] if check["name"] == "host-id"]
    own = ("OK", (project / "local" / "host-id").read_text().strip())
    said = {
        "has its own host id": f"{old} is read no more: every registered root has its own local/host-id, so"
        " the owner may remove it",
        "cannot be read": f"{tmp_path / 'other'} cannot be read, so {old} is kept for it: [Errno 13]"
        f" Permission denied: '{tmp_path / 'other' / 'local'}'",
    }
    assert checks == [own, *([("WARN", said[other])] if other in said else [])]
    assert other == GONE or old.read_text() == "host-0123abcd\n"
