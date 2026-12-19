import contextlib
import errno
import hashlib
import json
import os
import re
import resource
import shutil
import subprocess
import sys
import time
import zoneinfo
from pathlib import Path

import pytest
from helpers import (
    ADOPT,
    FIXTURES,
    GITHUB_TOKEN,
    ME,
    NO_ORCA,
    ORCA_FAKES,
    STEP,
    WITHHELD,
    initialised,
    limit_lanes,
    needs,
    set_memory,
    steward,
    write_script,
)
from lanefixtures import DEEP, GIT_ENV, accept_bypass, git

from steward import (
    arming,
    cache,
    clock,
    dispatch,
    doctor,
    environment,
    events,
    inbox,
    init,
    lanes,
    move,
    now,
    orca,
    orcabackend,
    plain,
    process,
    syncblock,
    syncplan,
    syncthing,
    watch,
)
from steward.config import load
from steward.dispatch import RESTORE
from steward.memory import claude_memory, link_memory
from steward.project import register, registry_path

IN_ORCA = {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "pane_1"}
FIXTURE_RUN = json.loads((FIXTURES / "orca" / "run-current.json").read_text())["result"]["run"]["id"]
READS = (  # what doctor says whenever it needs Orca (#233), with what can refuse under the backend in use
    "Orca's own process and the git it runs read files lanes write in a repo's git directory and trees "
    "(a registration's, a tree's .git file, the ref a HEAD names) without steward's bounds: made sparse, "
    "one can take all of the host's memory, and made a FIFO, it can block Orca's reads, so {} in that repo "
    "can refuse (#233)"
)


@pytest.fixture
def project(isolated_env, shared, made, monkeypatch):
    """A freshly initialised project root whose path needs quoting, so each hint naming it shows it quoted,
    and the cwd, as the coordinator's; its Claude memory linked, as `steward init` links it, and synced as
    init sets it up: under ~/Projects, a Syncthing folder shared with another device (`shared`), whose
    .stignore holds steward's block. No tmux, as in the lane fixtures: at a root this deep, the host's tmux
    would fail `tmux.server` (#449), whose row in test_lanes runs at a root of a chosen length. The owner
    accepted Claude's Bypass Permissions warning, as in an Orca lab (#572)."""
    root = initialised(isolated_env / "Projects" / "my project", made)
    accept_bypass(isolated_env)
    link_memory(root, os.environ)
    blocked(root)
    monkeypatch.chdir(root)
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    return root


def blocked(root):
    """~/Projects/.stignore with steward's block as init writes it for `root`'s project.toml now."""
    (root.parent / ".stignore").write_bytes(syncplan.planned(root.parent, root)[2])


def in_orca(root):
    """The variables of an Orca terminal at `root`."""
    return {**IN_ORCA, "ORCA_WORKTREE_ID": f"repo_root::{root}"}


def remedy(root):
    """Doctor's remedy for a remote of the root repository, in words: git writes a config through a link, a
    `.git` file or a `commondir`, which a lane may have made, so no command it prints is safe (#169)."""
    return (
        f"remove that remote's section from the git config of {root} by hand, after checking that git does "
        "not reach its git directory or config through a link"
    )


def moved(project, reachable, **environ):
    return doctor._moved(load(project), {**os.environ, **environ}, reachable)


def orca_path(fake_bin):
    """The path of the fake Orca CLI steward finds here. Never `orca.cli`'s answer: the rows that expect this
    are what fails when steward takes one platform's choice on the other."""
    if sys.platform == "darwin":
        return os.path.join(os.environ["ORCA_CLI_BIN_DIR"], "orca")
    return str(fake_bin / "orca-ide")


def test_the_moved_line_says_orca_went_unasked_and_init_too(project, fake_bin, tmp_path):
    # Orca's CLI is here and does not answer: the old repos may be there still, so it is never OK.
    old = tmp_path / "gone"
    (project / "local" / "moved-from").write_text(str(old))
    assert moved(project, False) == [
        ("WARN", f"Orca does not answer, so Orca may still have a repo of {old}; run this again once it does")
    ]
    done = steward("init", cwd=project)
    assert (
        done.returncode == 0
        and f"todo: Orca was not asked, so it may still have a repo of {old}" in done.stdout
    )
    assert moved(project, False, **NO_ORCA)[0][0] == "OK"  # none to ask


def test_the_moved_line_names_a_registry_it_cannot_read(project, tmp_path):
    (project / "local" / "moved-from").write_text(str(tmp_path / "gone"))
    registry_path(os.environ).write_text("not [ toml")
    (status, said, *detail) = moved(project, False, PATH="")[0]
    assert (
        status == "FAIL"
        and "cannot tell whether" in said
        and str(registry_path(os.environ)) in "".join(detail)
    )


def test_the_moved_line_names_syncthing_folders_left_paused_though_the_move_never_came(project):
    (project / "local" / "moved-from").write_text(str(project))
    (project / "local" / move.PAUSED).write_text("projects")
    step = (
        "do the `mv` first, then run `steward init` at the new path; only to abandon it, "
        f"run `steward init {init.quoted(project)}`"
    )
    assert moved(project, False, PATH="") == [
        ("FAIL", f"Syncthing folders projects are paused for the move; {step}")
    ]


def test_doctor_passes_on_a_fresh_project_and_reports_the_environment(project, fake_bin):
    result = steward("doctor", "--json", cwd=project)
    assert result.returncode == 0, result.stdout
    report = json.loads(result.stdout)
    assert report["project"] == {"root": str(project), "source": "cwd"}
    assert report["orca"] == {
        "cli": orca_path(fake_bin),
        "version": orca.PROVEN,
        "reachable": False,
        "in_terminal": False,
    }
    assert report["agent"] == "none"
    assert report["role"] == "coordinator"
    assert report["backend"] == {
        "chosen": "plain",
        "reason": "dispatch.backend = auto, not in an Orca terminal: "
        "ORCA_TERMINAL_HANDLE and ORCA_PANE_KEY are not set",
    }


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
    lanes.write_record(tmp_path / "busy", "lane_d", {"backend": "plain", "kind": "author"})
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
    with lanes.locked(tmp_path / "busy", "lane_d"):  # as its start holds it
        with contextlib.closing(cache.refresh(project)) as connection:
            found = now.sections(project, connection, zoneinfo.ZoneInfo("UTC"), os.environ)
        checks = doctor.diagnose(None, dict(os.environ), project)["checks"]
    assert found["Lane budget"] == shown
    detail = f"{'; '.join(shown)}; so `lane start` refuses: {refuses}"
    assert [check for check in checks if check["name"] == "lanes"] == [
        {"name": "lanes", "status": "WARN", "detail": detail}
    ]


def test_doctor_fails_with_exit_1_when_no_project_resolves(tmp_path):
    # Without a project, ORCA_* name no place doctor can compare them with, so they make no Orca terminal.
    result = steward("doctor", cwd=tmp_path, env=in_orca(tmp_path))
    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert any(line.startswith("FAIL  project") for line in lines)
    assert any(line.startswith("OK    orca.in_terminal  no (no project") for line in lines), lines


@pytest.mark.parametrize("locale", ["C.UTF-8", "en_US.UTF-8"])
def test_a_project_path_that_is_not_utf8_prints_escaped(tmp_path, locale):
    # Python writes such a byte raw under C.UTF-8 (0x9b, a C1 CSI) and refuses it under en_US.UTF-8.
    flag = os.fsdecode(os.fsencode(tmp_path) + b"/\xff\x9b31m")
    result = steward("doctor", "--project", flag, env={"LC_ALL": locale}, text=False)
    assert b"Traceback" not in result.stderr, result.stderr
    line = f"FAIL  project           --project names {tmp_path}/\\xff\\x9b31m, which has no project.toml\n"
    assert line.encode() in result.stdout and b"\x9b" not in result.stdout, result.stdout


@pytest.mark.parametrize(
    ("version", "status", "detail"),
    [
        ("2.31.8", "FAIL", "git version 2.31.8; steward needs git 2.32 or newer"),
        ("2.32.0", "OK", "git version 2.32.0"),
    ],
)
def test_doctor_fails_on_a_git_older_than_steward_needs(project, fake_bin, version, status, detail):
    real = shutil.which("git")
    write_script(
        fake_bin / "git", f'[ "$1" = --version ] && echo "git version {version}" && exit 0\nexec {real} "$@"'
    )
    checks = {
        check["name"]: check for check in doctor.diagnose(str(project), dict(os.environ), project)["checks"]
    }
    assert (checks["git"]["status"], checks["git"]["detail"]) == (status, detail)


@pytest.mark.parametrize("host", ["sets it", "refuses it"])
def test_doctor_says_which_bound_holds_the_heap_of_stewards_gits(project, monkeypatch, host):
    # XNU refuses RLIMIT_DATA below the size of the whole address map, which macOS's shared region alone
    # passes, with EINVAL, which Python raises as this ValueError: there every git of steward's runs without
    # the heap bound, never a traceback, and doctor says that none holds (#216, #229).
    if host == "sets it":
        needs("a heap bound")
    if host == "refuses it":
        real = resource.setrlimit

        def xnu(which, limits):
            if which == resource.RLIMIT_DATA:
                raise ValueError("current limit exceeds maximum limit")
            real(which, limits)

        monkeypatch.setattr(resource, "setrlimit", xnu)
    assert dispatch.git("--version", cwd=Path("/")).startswith("git version ")
    checks = {
        check["name"]: check for check in doctor.diagnose(str(project), dict(os.environ), project)["checks"]
    }
    assert (checks["git.heap"]["status"], checks["git.heap"]["detail"]) == (
        ("OK", "at most 2048 MiB of heap for each git of steward's (RLIMIT_DATA)")
        if host == "sets it"
        else (
            "WARN",
            "this host refuses steward's gits a heap bound, so they run without one: a file of a lane's that "
            "git reads whole, a sparse ref or a commit-graph chain, or an object a lane wrote that inflates "
            "can take all of its memory (#229)",
        )
    )


@pytest.mark.parametrize(
    ("fake", "cli_command", "reachable"),
    [
        ("answers", None, True),
        ("fails", None, False),
        ("garbles", None, False),
        ("hangs", None, False),
        ("answers", "my-orca", True),
    ],
    ids=["answers", "fails", "garbles", "hangs", "ORCA_CLI_COMMAND"],
)
def test_orca_reachability(project, fake_bin, monkeypatch, fake, cli_command, reachable):
    write_script(fake_bin / (cli_command or "orca-ide"), ORCA_FAKES[fake])
    if cli_command:
        monkeypatch.setenv("ORCA_CLI_COMMAND", cli_command)
    monkeypatch.setenv("STEWARD_ORCA_TIMEOUT", "2")  # room for a busy CI runner, still under 5
    started = time.monotonic()
    result = steward("doctor", "--json", "--project", str(project))
    assert time.monotonic() - started < 5
    assert json.loads(result.stdout)["orca"]["reachable"] is reachable


REPROVE = f"; steward was proven on Orca {orca.PROVEN}: re-prove it on "


@pytest.mark.parametrize(
    ("version", "status", "says"),
    [
        (orca.PROVEN, "OK", f", Orca {orca.PROVEN}"),
        ("1.4.256", "WARN", f", Orca 1.4.256{REPROVE}1.4.256"),
        ("", "WARN", f", Orca's version unknown (`--version` said none){REPROVE}this Orca"),
    ],
    ids=["proven", "another", "unsaid"],
)
def test_doctors_orca_line_names_the_installed_orca_and_warns_unless_steward_was_proven_on_it(
    project, fake_bin, monkeypatch, version, status, says
):
    # An Orca upgrade broke the orca backend once (#475): doctor names the Orca installed and, unless
    # steward's suite and last live run proved that one, the version to re-prove (#546), even with Orca down.
    monkeypatch.setenv("FAKE_ORCA_VERSION", version)
    report = doctor.diagnose(str(project), dict(os.environ), project)
    (line,) = (check for check in report["checks"] if check["name"] == "orca.cli")
    assert (line["status"], line["detail"]) == (status, f"{orca_path(fake_bin)}{says}")
    assert report["orca"]["version"] == (version or None)


@pytest.mark.parametrize(
    ("environ", "where", "role"),
    [
        (IN_ORCA, ".", "coordinator"),
        (IN_ORCA, "src/app", "coordinator"),
        ({**IN_ORCA, "STEWARD_LANE": "lane_1"}, "src/app", "lane"),
        ({"STEWARD_LANE": "lane_1"}, "..", "lane"),
        (IN_ORCA, "..", "unknown"),
        ({}, "local/stray", "unknown"),
    ],
    ids=["orca-at-root", "orca-in-src", "lane-in-src", "lane-outside", "orca-outside", "in-local"],
)
def test_role(project, environ, where, role):
    # The role line gives the role's own reason, so an unknown one says why the cwd was refused.
    lanes.write_record(project, "lane_1", {"backend": "plain", "kind": "author"})
    cwd = (project / where).resolve()
    cwd.mkdir(parents=True, exist_ok=True)
    environ = {**os.environ, **environ}
    report = doctor.diagnose(str(project), environ, cwd)
    line = next(check for check in report["checks"] if check["name"] == "role")
    assert (report["role"], line["detail"]) == (
        role,
        f"{role} ({''.join(environment.role(environ, cwd, project, lanes.records(project))[2])})",
    )


def test_role_reads_the_root_of_a_project_whose_toml_does_not_load(project):
    # As the gate on every write reads it: the root resolves, so the cwd at the root is the coordinator's.
    (project / "project.toml").write_text("dispatch = 1\n")
    report = doctor.diagnose(str(project), dict(os.environ), project)
    assert (report["ok"], report["role"]) == (False, "coordinator")


@pytest.mark.parametrize(
    ("environ", "agent"),
    [({"CLAUDECODE": "1"}, "claude"), ({"CODEX_THREAD_ID": "t"}, "codex"), ({}, "none")],
)
def test_agent(project, environ, agent):
    assert doctor.diagnose(str(project), {**os.environ, **environ}, project)["agent"] == agent


@pytest.mark.parametrize("configured", ["auto", "orca", "plain"])
@pytest.mark.parametrize("terminal", [True, False], ids=["in-orca", "outside-orca"])
@pytest.mark.parametrize("fake", ["answers", "fails"])
def test_doctor_explains_the_backend_choice(project, fake_bin, configured, terminal, fake):
    # `auto` reads the terminal, never reachability; an unreachable chosen Orca fails, and so does a chosen
    # Orca outside the coordinator's terminal, which refuses it the Run `lane start` binds (#124).
    write_script(fake_bin / "orca-ide", ORCA_FAKES[fake])
    toml = project / "project.toml"
    toml.write_text(toml.read_text().replace('backend = "auto"', f'backend = "{configured}"'))
    report = doctor.diagnose(str(project), {**os.environ, **(in_orca(project) if terminal else {})}, project)
    chosen = configured if configured != "auto" else "orca" if terminal else "plain"
    checks = {check["name"]: check for check in report["checks"]}
    assert report["backend"]["chosen"] == chosen
    refuses = chosen == "orca" and fake == "fails"
    assert checks["backend"]["status"] == ("FAIL" if refuses else "OK")
    assert report["ok"] is not (refuses or (chosen == "orca" and not terminal))
    assert ("`lane start` refuses" in checks["backend"]["detail"]) is refuses
    assert report["backend"]["reason"] in checks["backend"]["detail"]
    reads = checks.get("orca.reads", {})
    warned = ("WARN", READS.format("lane starts and retires")) if chosen == "orca" else (None, None)
    assert (reads.get("status"), reads.get("detail")) == warned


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
        lanes.write_record(project, lane, {"backend": "orca", "kind": "author", "run": run})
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
        lanes.write_record(project, f"lane_{n:03}", record)
    if live:
        lanes.write_record(project, "lane_live", {"backend": "orca", "kind": "author", "run": FIXTURE_RUN})
    inbox.keep(project, FIXTURE_RUN, True)
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    checks = {check["name"]: check for check in report["checks"]}
    pulled = f"orca (Run {FIXTURE_RUN}, {named}); this terminal coordinates it, so its pulls read it"
    assert (checks["inbox"]["status"], checks["inbox"]["detail"]) == ("OK", pulled)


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
        lanes.write_record(project, f"lane_{run}", {"backend": "orca", "run": run, "retired": True})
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


@pytest.mark.parametrize(
    ("environ", "where", "configured", "started", "fake", "role", "ok"),
    [
        ({"STEWARD_LANE": "lane_01O"}, ".", "plain", "orca", "answers", "lane", True),
        ({"STEWARD_LANE": "lane_01O"}, ".", "plain", "orca", "fails", "lane", False),
        ({"STEWARD_LANE": "lane_01O"}, ".", "orca", "plain", "fails", "lane", True),
        ({}, "local/stray", "orca", "orca", "answers", "unknown", True),
        ({}, "..", "orca", "orca", "fails", "unknown", True),
    ],
    ids=[
        "orca-lane",
        "orca-lane-without-orca",
        "plain-lane-without-orca",
        "out-of-its-worktree",
        "outside-root",
    ],
)
def test_only_the_coordinator_has_an_inbox_line_and_a_lane_needs_the_backend_it_started_on(
    project, fake_bin, environ, where, configured, started, fake, role, ok
):
    # The inbox and the Run `lane start` binds are the coordinator's, so no other doctor checks them: not a
    # lane's, nor one under `local/` or outside the root, even in the coordinator's terminal, where `inbox
    # drain` refuses as a write. A lane's own commands use the backend it started on, whatever
    # dispatch.backend says now, so a lane started on Orca needs Orca, and one started plain does not (#86).
    # A caller of unknown role starts no lane, so it never needs Orca, even when dispatch.backend names it.
    write_script(fake_bin / "orca-ide", ORCA_FAKES[fake])
    toml = project / "project.toml"
    toml.write_text(toml.read_text().replace('backend = "auto"', f'backend = "{configured}"'))
    lanes.write_record(project, "lane_01O", {"backend": started, "kind": "author", "run": "run_x"})
    cwd = (project / where).resolve()
    cwd.mkdir(parents=True, exist_ok=True)
    report = doctor.diagnose(str(project), {**os.environ, **IN_ORCA, **environ}, cwd)
    names = {check["name"] for check in report["checks"]}
    assert (report["role"], report["inbox"], "orca.run" in names, report["ok"]) == (role, None, False, ok)


@pytest.mark.parametrize(
    ("lane", "retired", "refusal"),
    [
        ("lane_01O", True, "lane_01O is retired in {root}, so it writes nothing there"),
        ("lane_01O", False, "lane_01O is no lane in {root}, so it writes nothing there"),
        ("../x", False, "not a lane id: '../x'"),
    ],
    ids=["retired", "no-record", "bad-id"],
)
def test_a_lanes_doctor_fails_while_the_write_gate_refuses_its_commands(
    project, fake_bin, lane, retired, refusal
):
    # A lane retired, with no launch record here, or with an id no record may have, writes nothing, as the
    # write gate refuses it: its doctor says so on its role line, and needs no Orca for commands that cannot
    # run (#89).
    if retired:
        record = {"backend": "orca", "kind": "author", "run": "run_x", "retired": True}
        lanes.write_record(project, lane, record)
    report = doctor.diagnose(str(project), {**os.environ, "STEWARD_LANE": lane}, project)
    checks = {check["name"]: (check["status"], check["detail"]) for check in report["checks"]}
    assert checks["role"] == ("FAIL", f"lane (STEWARD_LANE={lane}); {refusal.format(root=project)}")
    assert checks["orca.reachable"] == ("OK", "no")


def test_doctor_withholds_a_secret_shaped_lane_id_and_keeps_its_own_words(project):
    # A lane sets its own STEWARD_LANE: a secret-shaped one is withheld wherever doctor names it, in the text
    # and the JSON report alike, and doctor's own words around it stay.
    report = doctor.diagnose(str(project), {**os.environ, "STEWARD_LANE": GITHUB_TOKEN}, project)
    checks = {check["name"]: check["detail"] for check in report["checks"]}
    assert GITHUB_TOKEN not in json.dumps(report)
    gate = f"withheld is no lane in {project}, so it writes nothing there"
    assert checks["role"] == f"{WITHHELD}lane (STEWARD_LANE=withheld); {gate}"
    assert checks["backend"].startswith(f"{WITHHELD}plain (no launch record of withheld here); ")
    assert report["backend"]["reason"] == f"{WITHHELD}no launch record of withheld here"


@pytest.mark.parametrize(
    ("variables", "reason"),
    [
        ({}, None),
        ({"TMUX": "/tmp/tmux-1/default,1,0"}, "ORCA_* inherited through tmux ($TMUX is set); "),
        ({"STY": "1.pts-0.host"}, "ORCA_* inherited through screen ($STY is set); "),
        ({"ZELLIJ": "0"}, "ORCA_* inherited through zellij ($ZELLIJ is set); "),
        ({"ORCA_WORKTREE_ID": "repo_other::/elsewhere"}, "ORCA_* are not for {root}; "),
        ({"ORCA_WORKTREE_ID": "repo_root::{link}"}, None),
    ],
    ids=["at-the-root", "tmux", "screen", "zellij", "another-worktree", "through-a-symlink"],
)
def test_orca_variables_count_only_outside_a_multiplexer_and_at_the_project(
    project, fake_bin, tmp_path, variables, reason
):
    # A multiplexer's server started from an Orca terminal hands its ORCA_* to every later session (#50). Orca
    # may know the root by a symlink to it. The backend's reason says why `auto` chose as it did (#57).
    write_script(fake_bin / "orca-ide", ORCA_FAKES["answers"])
    (tmp_path / "link").symlink_to(project)
    variables = {name: value.format(link=tmp_path / "link") for name, value in variables.items()}
    environ = {**os.environ, **in_orca(project), **variables}
    report = doctor.diagnose(str(project), environ, project)
    (checked,) = [check for check in report["checks"] if check["name"] == "orca.in_terminal"]
    path = environ["ORCA_WORKTREE_ID"].partition("::")[2]
    if reason is None:
        why = f"term_1 at {path}"
        assert checked["detail"] == f"yes ({why})"
    else:
        why = f"{reason.format(root=project)}they name term_1 at {path}"
        assert checked["detail"] == f"no ({why})"
    assert report["orca"]["in_terminal"] is (reason is None)
    assert report["backend"] == {
        "chosen": "plain" if reason else "orca",
        "reason": f"dispatch.backend = auto, {'not in' if reason else 'in'} an Orca terminal: {why}",
    }


@pytest.mark.parametrize(
    ("command", "field", "status"),
    [("worker-list", "dispatchStatus", "FAIL"), ("check-all", "type", "FAIL"), ("worker-list", None, "OK")],
    ids=["worker-list", "check", "no-rows"],
)
def test_the_contract_check_names_the_field_the_installed_orca_no_longer_prints(
    project, fake_bin, tmp_path, command, field, status
):
    good = FIXTURES / "orca"
    broken = json.loads((good / f"{command}.json").read_text())
    rows = broken["result"]["workers" if command == "worker-list" else "messages"]
    if field:
        del rows[0][field]
    else:
        rows.clear()  # nothing to read the fields from: unchecked, a root's normal state, no WARN (#580)
    (tmp_path / f"{command}.json").write_text(json.dumps(broken))
    messages = tmp_path / "check-all.json" if command == "check-all" else good / "check-all.json"
    workers = tmp_path / "worker-list.json" if command == "worker-list" else good / "worker-list.json"
    write_script(fake_bin / "orca-ide", f'case "$*" in *check*) cat "{messages}";; *) cat "{workers}";; esac')
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    (contract,) = [check for check in report["checks"] if check["name"] == "orca.contract"]
    assert contract["status"] == status
    assert f".{field} is missing" in contract["detail"] if field else "unchecked" in contract["detail"]


def test_the_contract_check_puts_what_orca_said_behind_its_marker(project, fake_bin, tmp_path):
    # Orca's refusal of `check --all`, shaped as a step, never reads as doctor's own words (#356).
    refused = tmp_path / "check-all.json"
    refused.write_text(json.dumps({"ok": False, "error": {"code": "bad", "message": STEP}}))
    workers = FIXTURES / "orca" / "worker-list.json"
    write_script(fake_bin / "orca-ide", f'case "$*" in *check*) cat "{refused}";; *) cat "{workers}";; esac')
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    (contract,) = [check for check in report["checks"] if check["name"] == "orca.contract"]
    assert (contract["status"], contract["detail"]) == (
        "FAIL",
        f"orchestration check. Orca said: bad: {STEP}",
    )


@pytest.mark.parametrize("runs", [True, False], ids=["running", "ended"])
def test_doctor_judges_the_watchers_by_the_agent_of_the_root_steward_root_armed_them_for(project, runs):
    # A root `steward root --agent codex` armed, in a project whose lanes start Claude (`dispatch.agent`), and
    # doctor run from a plain shell: while that root runs, its watchers line names no `inbox` and the Codex
    # remedy; once it ended (here a start time not its pid's), the root to come is `dispatch.agent`'s (#582).
    started = process.start_time(os.getpid()) if runs else "0"
    armed = {"pid": os.getpid(), "started": started, "agent": "codex"}
    events.replace(
        cache.monitors_dir(project) / arming.ROOT, json.dumps(armed), top=events.local_dir(project)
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
    beneath = events.beneath

    def refused(top, directory, **kwargs):  # the watchers' locks' directory, as the system refuses it
        if directory == events.local_dir(project) / "monitors":
            raise OSError(code, STEP)  # PermissionError for EACCES and EPERM
        return beneath(top, directory, **kwargs)

    events.local_dir(project).mkdir(exist_ok=True)  # as it is when the system refuses what lies below it
    monkeypatch.setattr(events, "beneath", refused)
    report = doctor.diagnose(str(project), dict(os.environ), project)
    (check,) = [check for check in report["checks"] if check["name"] == "watchers"]
    first = watch.instances(project)[0]
    cause = f"steward cannot read the lock of `steward watch {first}`, so it cannot tell whether it runs"
    told = f"{cause}{own.format(local=project / 'local')}. The system said: [Errno {code}] {STEP}"
    assert (check["status"], check["detail"]) == ("WARN", told)


def test_doctor_checks_the_root_is_a_local_repository_orca_can_use(project, tmp_path, monkeypatch):
    def root_repo():
        report = doctor.diagnose(str(project), dict(os.environ), project)
        (check,) = [check for check in report["checks"] if check["name"] == "root.repo"]
        return check["status"], check["detail"]

    assert root_repo()[0] == "OK"
    git("remote", "add", STEP, "git@github.com:o/r", cwd=project)
    status, detail = root_repo()
    assert (status, detail) == (
        "WARN",
        f"a remote, but it stays local; {remedy(project)}. The remote: {STEP}",
    )
    git("remote", "remove", STEP, cwd=project)
    (tmp_path / ".stfolder").mkdir()  # a Syncthing folder above the root that does not exclude its .git
    status, detail = root_repo()
    assert status == "WARN" and f"may sync {project / '.git'}" in detail
    # A repository steward did not make, with no commit or a code checkout's, is not the root's own.
    shutil.rmtree(project / ".git")
    git("init", "--quiet", cwd=project)
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    for _ in range(2):
        status, detail = root_repo()
        assert (
            status == "WARN"
            and "no `steward init` commit" in detail
            and f"`steward init '{project}'`" in detail
        )
        git("commit", "--quiet", "--allow-empty", "-m", "code", cwd=project)
    # The working tree of a repository above the root is not one Orca can host the coordinator in.
    shutil.rmtree(project / ".git")
    git("init", "--quiet", cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "a", cwd=tmp_path)
    status, detail = root_repo()
    assert status == "WARN" and f"`steward init '{project}'`" in detail


@pytest.mark.parametrize(
    "name",
    ["a\tb", f"a{chr(0x200D)}b", f"a{chr(0x202E)}b", "a\nb", "a\n"],
    ids=["tab", "zero-width-joiner", "bidi", "newline", "trailing-newline"],
)
def test_doctors_init_remedy_runs_as_printed_for_a_root_of_any_name(tmp_path, name):
    # A terminal shows a tab as spaces, and doctor each control or zero-width character as its escape, so a
    # remedy naming such a root as it is names another path once pasted: printf writes them instead (#175).
    root = tmp_path / name
    assert steward("init", str(root)).returncode == 0
    shutil.rmtree(root / ".git")
    result = steward("doctor", "--project", str(root))
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("WARN  root.repo")]
    word = line.split("`steward init ")[1].removesuffix("`")
    read = subprocess.run(["sh", "-c", f"printf %s {word}"], capture_output=True, check=True).stdout
    assert line.isprintable() and os.path.samefile(read, root), line


def test_doctors_init_remedy_withholds_a_root_that_holds_a_secret_after_a_newline(tmp_path):
    # The newline's printf run takes the secret's first character, which would hide the rest from the scrub:
    # the root's own text decides, so the line is withheld as the `project` line is.
    root = tmp_path / f"p\n{GITHUB_TOKEN}"
    assert steward("init", str(root)).returncode == 0
    shutil.rmtree(root / ".git")
    result = steward("doctor", "--project", str(root))
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("WARN  root.repo")]
    assert line.endswith("steward withheld the reason, which holds a secret-shaped string (GitHub token)")
    assert "A1b2" not in result.stdout  # no part of the token


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        pytest.param("-bad", "-bad", id="plain"),
        pytest.param(GITHUB_TOKEN, None, id="secret"),
        pytest.param("o\x1b[2J\u202e", "o\\x1b[2J\\u202e", id="control"),
    ],
)
def test_doctor_shows_a_remote_name_git_read_withheld_or_inert_with_its_own_words(project, name, shown):
    # The name is git's text, which a lane may have written (#169): a secret-shaped one is withheld, and a
    # control character shows as its escape. The remedy is words, never a command.
    git("config", f"remote.{name}.url", "git@github.com:o/r", cwd=project)
    result = steward("doctor", cwd=project)
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("WARN  root.repo")]
    if shown is None:
        assert line.endswith(
            f"{WITHHELD}a remote, but it stays local; {remedy(project)}. The remote: withheld"
        )
        assert GITHUB_TOKEN not in result.stdout
    else:
        assert line.endswith(f"a remote, but it stays local; {remedy(project)}. The remote: {shown}"), line
        assert not {"\x1b", "\u202e"} & set(result.stdout), result.stdout


def test_doctor_warns_of_each_agents_temporary_directory_a_retire_left_never_of_lost_work(
    project, tmp_path, monkeypatch
):
    # Doctor names, with the retire that removes it, the agent's temporary directory a retire left: Claude
    # Code's own for a lane retired before #427, whose record names none, and that of a lane stopped once a
    # retire removed its worktree (`removing`), where no work was lost (#427). Never a Codex lane's: it keeps
    # none. A live lane with none of its own in the root is named by what its start recorded (`tmp_own`): a
    # steward before #427 started it, or its own, within the bound (`plain.TMP_MOST`, here the test root's
    # own path), could not be made; never one whose start has not launched its agent yet (`launched`). And a
    # retired lane's session's scratchpad, which its transcript still names (#589), never a live lane's, nor
    # a lane with nothing left there, under a link too; and once, why steward could not look them up.
    top = Path(os.environ["CLAUDE_CODE_TMPDIR"], f"claude-{os.getuid()}")
    tmp = project / "local" / "lanes" / "lane_01S.tmp"
    claude = {
        lane: top / re.sub("[^a-zA-Z0-9]", "-", os.path.realpath(tmp_path / "worktrees" / lane))
        for lane in ("lane_01R", "lane_01L", "lane_01C", "lane_01S", "lane_01M", "lane_01U")
    }
    for lane, agent, more in (
        ("lane_01R", "claude", {"retired": True}),
        ("lane_01L", "claude", {}),
        ("lane_01C", "codex", {"retired": True}),
        ("lane_01S", "claude", {"tmp": [str(tmp)], "removing": "0" * 40}),
        ("lane_01M", "claude", {"tmp": [str(claude["lane_01M"])], "tmp_own": False}),
        ("lane_01U", "claude", {"launched": False}),
    ):
        tree = tmp_path / "worktrees" / lane
        record = {"backend": "plain", "kind": "author", "agent": agent, "worktree": str(tree), **more}
        lanes.write_record(project, lane, record)
        claude[lane].mkdir(parents=True)
    (linked := tmp_path / top.name).symlink_to(top)
    record = {"backend": "orca", "kind": "author", "agent": "claude", "worktree": str(tmp_path / "gone")}
    lanes.write_record(project, "lane_01K", {**record, "tmp": [str(linked / "-gone")], "retired": True})
    scratchpads = {}
    for lane, session in (
        ("lane_01R", f"{0:08}-0000-4000-8000-{1:012}"),
        ("lane_01M", f"{0:08}-0000-4000-8000-{2:012}"),
    ):
        transcript = environment.claude_dir(os.environ) / "projects" / claude[lane].name / f"{session}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.touch()
        number = int.from_bytes(hashlib.sha256(session.encode()).digest()[:8], "big")
        scratchpads[lane] = top / "s" / str(number)[-12:]
        scratchpads[lane].mkdir(parents=True)
    (tmp_path / "worktrees" / "lane_01M").mkdir(parents=True)
    tmp.mkdir()
    own = os.path.realpath(plain.own_tmp(project, "lane_01M"))
    monkeypatch.setattr(plain, "TMP_MOST", len(os.fsencode(own)))
    report = doctor.diagnose(str(project), dict(os.environ), project)
    left = claude["lane_01R"]
    warned = [check["detail"] for check in report["checks"] if check["name"] == "lane.tmp"]
    then = "is still there: make it deletable, then run `steward lane retire {}`, which removes it"
    assert warned == [
        "lane_01L's agent has no temporary directory inside the root, as a steward before #427 started it: "
        "it uses its default",
        f"lane_01M's agent has no temporary directory inside the root, as {own} could not be made: it uses "
        f"its default, {claude['lane_01M']}, which its retire deletes",
        *(
            f"lane_01R is retired, but its agent's temporary directory {each} {then.format('lane_01R')}"
            for each in (scratchpads["lane_01R"], left)
        ),
        f"lane_01S is stopped, its worktree removed, but its agent's temporary directory {tmp} "
        + then.format("lane_01S"),
    ]
    missing = [check["detail"] for check in report["checks"] if check["name"] == "lane.worktree"]
    assert [detail.split("'")[0] for detail in missing] == ["lane_01L"], missing
    left.rmdir()
    os.chmod(unread := environment.claude_dir(os.environ) / "projects" / left.name, 0)
    try:
        report = doctor.diagnose(str(project), dict(os.environ), project)
    finally:
        os.chmod(unread, 0o700)
    (warned,) = [check["detail"] for check in report["checks"] if "lane_01R" in check["detail"]]
    assert warned.startswith("lane_01R is retired, but steward could not tell which scratchpads")
    assert warned.endswith(f"It could not look up: {unread}")


def test_doctor_warns_of_each_folder_in_local_worktrees_no_live_lane_holds_with_what_it_takes(
    project, tmp_path, monkeypatch
):
    # The owner, #687: one project's local/ held 112 GB of finished lanes' folders. Doctor names each folder
    # of a lane no longer live, with what it holds on disk (no file's length past its blocks, nothing through
    # a link, an entry it cannot look at as 0) and the step that frees it: a settled or stopped lane's, which
    # its retire removes, a tree Orca moved aside to delete too, when one lane's record alone has it; or any
    # other, a retired lane's too, as its retire left nothing there, whose name a lane may have chosen, and
    # whose work steward cannot tell, so no step removes it before that work is known saved: neither an
    # uncommitted file nor a detached commit no remote has, which `git status` there does not show. A lane the
    # log still calls running, which a reboot or a kill ended (no lock, supervisor or process), is named with
    # its retire too (#694). Never a running lane whose record an older steward wrote, one starting while
    # doctor lists the folders (its record written, then its tree), and never through a link.
    worktrees = dispatch.worktrees_dir(project)
    uuid = f"{'0' * 8}-{'0' * 4}-{'0' * 4}-{'0' * 4}-{'0' * 12}"
    trash, restored = f".orca-trash-{uuid}", f"lane_01E-orca-restored-{uuid}"
    shared_trash = f".orca-trash-{uuid.replace('0', '1')}"
    for lane in (
        "lane_01A",
        "lane_01D",
        "lane_01S",
        "lane_01R",
        "lane_01C",
        "lane_01X",
        "lane_01G",
        "lane_01O",
        trash,
        shared_trash,
        restored,
    ):
        (worktrees / lane).mkdir(parents=True)
        (worktrees / lane / "pytest-basetemp").write_bytes(os.urandom(3 << 20))
        if lane in ("lane_01X", "lane_01G", trash, shared_trash, restored):
            continue
        record = {"backend": "plain"} if lane != "lane_01O" else {"agent": "claude", "argv": ["claude"]}
        tree = {"worktree": str(worktrees / lane)} if lane != "lane_01C" else {}
        lanes.write_record(project, lane, record | tree)
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "plain"}, os.environ, by="root")
    moved = {"backend": "orca", "worktree": str(worktrees / "lane_01T")}
    lanes.write_record(project, "lane_01T", moved | {"identity": orcabackend._identity(worktrees / trash)})
    # A filesystem may give a gone tree's freed inode to another lane's folder: that one stays its own lane's
    reused = {"backend": "orca", "identity": orcabackend._identity(worktrees / "lane_01S")}
    lanes.write_record(project, "lane_01B", reused | {"worktree": str(worktrees / "lane_01B")})
    # and to two gone trees: the one Orca's moved-aside name says keeps it
    shared = {"backend": "orca", "identity": orcabackend._identity(worktrees / restored)}
    for lane in ("lane_01E", "lane_01F"):
        lanes.write_record(project, lane, shared | {"worktree": str(worktrees / lane)})
    # and to two gone trees Orca moved to its trash, whose name says neither: it stays no lane's
    held_twice = {"backend": "orca", "identity": orcabackend._identity(worktrees / shared_trash)}
    for lane in ("lane_01V", "lane_01W"):
        lanes.write_record(project, lane, held_twice | {"worktree": str(worktrees / lane)})
    orca_lanes = ("lane_01T", "lane_01B", "lane_01E", "lane_01F", "lane_01V", "lane_01W")
    for lane in orca_lanes:
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "orca"}, os.environ, by="root")
    detached = worktrees / "lane_01G"
    git("init", "-q", cwd=detached)
    git("add", "pytest-basetemp", cwd=detached)
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "unsaved", cwd=detached)
    git("checkout", "-q", "--detach", cwd=detached)
    work = git("rev-parse", "HEAD", cwd=detached)
    assert not git("status", "--short", cwd=detached)
    settled = {"outcome": "succeeded", "body": "ok"}
    beat = {"phase": "x"}
    lanes.append(project, "lane_01A", "lane.heartbeat", beat, os.environ, by=lanes.actor("lane_01A"))
    lanes.append(project, "lane_01D", "lane.done", settled, os.environ, by=lanes.actor("lane_01D"))
    for lane in ("lane_01S", *orca_lanes):
        lanes.append(project, lane, "lane.stopped", {"reason": "kept"}, os.environ, by="root")
    for lane in ("lane_01R", "lane_01C"):
        lanes.update_record(project, lane, retired=True)
        lanes.append(project, lane, "lane.retired", {}, os.environ, by="root")
    (tmp_path / "elsewhere").mkdir()
    (worktrees / "lane_01L").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere" / "big").write_bytes(os.urandom(3 << 20))
    (worktrees / "lane_01X" / "linked").symlink_to(tmp_path / "elsewhere" / "big")
    with (worktrees / "lane_01X" / "sparse").open("wb") as sparse:
        sparse.truncate(1 << 30)
    closed = worktrees / "lane_01X" / "closed"
    closed.mkdir()
    (closed / "file").write_bytes(b"x")
    closed.chmod(0o600)
    (worktrees / "lane_01Y").mkdir()

    class Starting:  # doctor's `os`, where a lane's start lands just before the scan lists the folders
        def __getattr__(self, name):
            return getattr(os, name)

        def scandir(self, *where):
            monkeypatch.setattr(doctor, "os", os)
            lanes.write_record(
                project, "lane_01N", {"backend": "plain", "worktree": str(worktrees / "lane_01N")}
            )
            (worktrees / "lane_01N").mkdir()
            return os.scandir(*where)

    scan = doctor._unlive_folders

    def starting(*args):
        monkeypatch.setattr(doctor, "os", Starting())
        return scan(*args)

    monkeypatch.setattr(doctor, "_unlive_folders", starting)
    try:
        report = doctor.diagnose(str(project), dict(os.environ), project)
    finally:
        closed.chmod(0o755)
    warned = [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "lane.folder"
    ]
    settled = (
        "{lane} is {status}, and its worktree {folder} takes 3.0 MiB; run `steward lane retire {lane}`, "
        "which removes it once its work is pushed, or says why not"
    )
    unrecorded = (
        f"a folder in {worktrees} that {{named}} on this host takes {{size}}; steward cannot "
        "tell whether it holds work, so remove it only once its commits and changes are known to be saved, "
        "checked from its source repository and never by git inside the folder: check that no directory "
        "above the folder named below, from / down, is a link, then make the directories in each readable, "
        "writable and searchable by you (u+rwx) and delete it with all it holds, a link alone, never what it "
        "points to. The folder: {lane}"
    )
    ended = "running by the log, but nothing of it runs (no lock, supervisor or process)"
    nobody, twice = "no launch record names", "the launch records of lane_01V, lane_01W all name"
    assert warned == [
        ("WARN", settled.format(lane="lane_01T", status="stopped", folder=worktrees / trash)),
        ("WARN", unrecorded.format(named=twice, size="3.0 MiB", lane=shared_trash)),
        ("WARN", settled.format(lane="lane_01A", status=ended, folder=worktrees / "lane_01A")),
        ("WARN", unrecorded.format(named=nobody, size="3.0 MiB", lane="lane_01C")),
        ("WARN", settled.format(lane="lane_01D", status="done", folder=worktrees / "lane_01D")),
        ("WARN", settled.format(lane="lane_01E", status="stopped", folder=worktrees / restored)),
        ("WARN", unrecorded.format(named=nobody, size=dispatch.disk_use(detached), lane="lane_01G")),
        ("WARN", unrecorded.format(named=nobody, size="3.0 MiB", lane="lane_01R")),
        ("WARN", settled.format(lane="lane_01S", status="stopped", folder=worktrees / "lane_01S")),
        ("WARN", unrecorded.format(named=nobody, size="3.0 MiB", lane="lane_01X")),
        ("WARN", unrecorded.format(named=nobody, size="0 bytes", lane="lane_01Y")),
    ]
    assert git("rev-parse", "HEAD", cwd=detached) == work
    assert (worktrees / "lane_01X" / "pytest-basetemp").stat().st_size == 3 << 20


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
@pytest.mark.parametrize("first", ["retired before #702", "found its tree gone", "left its git directory"])
def test_a_tree_orca_moved_aside_with_a_gone_trees_identity_is_taken_back_by_its_lanes_retire(
    project, monkeypatch, first
):
    # A filesystem gave the freed inode of the first lane's gone tree to the second's, which Orca moves aside
    # to delete as `.orca-trash-<uuid>`, a name of no lane, and leaves what it cannot delete; both lanes stay
    # unretired. Before #702 the first lane's record kept that identity, and the second's retire saw its own
    # tree at its path with it just before Orca moved it; now a retire that finds its tree gone drops it, so
    # also a later retire that never saw the tree, as an earlier one's Orca removal moved it, even one that
    # left its git directory. Either way that retire takes the tree back and names what is left, and doctor
    # gives that lane's step (#702).
    worktrees = dispatch.worktrees_dir(project)
    tree, trash = worktrees / "lane_01B", worktrees / ".orca-trash-0f5a3c1e-8d2b-4e6f-9a7c-1b3d5e7f9a0c"
    gitdir = project / "lane_01A.git"
    for folder in (tree, gitdir) if first == "left its git directory" else (tree,):
        (folder / "ro").mkdir(parents=True)
        (folder / "ro" / "f").touch()
        (folder / "ro").chmod(0o555)
    launch = {"backend": "orca", "identity": orcabackend._identity(tree)}
    for lane in ("lane_01A", "lane_01B"):
        lanes.write_record(project, lane, launch | {"worktree": str(worktrees / lane)})
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "orca"}, os.environ, by="root")
        lanes.append(project, lane, "lane.stopped", {"reason": "kept"}, os.environ, by="root")
    backend, remove = orcabackend.OrcaBackend(project, {}), orcabackend.remove_worktree
    step = (
        "lane_01B is stopped, and its worktree {0} takes {1}; run `steward lane retire lane_01B`, which "
        "removes it once its work is pushed, or says why not"
    )
    try:
        if first != "retired before #702":
            if first == "left its git directory":
                lanes.update_record(project, "lane_01A", gitdir=str(gitdir))
            removed = [
                "".join(leftover)
                for leftover in backend.remove("lane_01A", project, lanes.owned(project, "lane_01A"))
            ]
            kept = [leftover for leftover in removed if "its git directory could not be deleted" in leftover]
            assert removed == kept and len(kept) == (first == "left its git directory"), removed
            tree.rename(trash)
            (said,) = doctor._unlive_folders(project)
            assert "".join(said) == step.format(trash, dispatch.disk_use(trash))
        else:  # Orca moves it aside once, as steward's deletion first looks at its path

            def aside(launch):
                monkeypatch.setattr(orcabackend, "remove_worktree", remove)
                tree.rename(trash)
                return remove(launch)

            monkeypatch.setattr(orcabackend, "remove_worktree", aside)
        (left,) = backend.remove("lane_01B", project, lanes.owned(project, "lane_01B"))
        assert "steward could not delete all of it" in "".join(left), left
        assert (tree / "ro" / "f").exists() and not trash.exists()
        (said,) = doctor._unlive_folders(project)
        assert "".join(said) == step.format(tree, dispatch.disk_use(tree))
    finally:
        for folder in (tree, trash, gitdir):
            if (folder / "ro").exists():
                (folder / "ro").chmod(0o755)


def test_doctor_never_names_a_folder_a_process_works_in_or_whose_lanes_lock_is_held(project, monkeypatch):
    # #687: whatever the log or a record says, a folder something still runs in is never named for removal:
    # an older steward's settled lane whose agent still works there, a folder no record names with a process
    # in it, a retired lane's with one, a stopped lane's whose resume holds its lock, and any while steward
    # cannot list the processes. Nor, #694, a lane the log calls running while its lock is held or its
    # supervisor runs, which is named once neither is. A project with no lane folder yet, as `init` leaves
    # it, gets no line; one whose folder of lane folders steward cannot read gets that said, and no lane's
    # worktree called missing.
    def folder_lines():
        report = doctor.diagnose(str(project), dict(os.environ), project)
        return [
            check["detail"] for check in report["checks"] if check["name"] in ("lane.folder", "lane.worktree")
        ]

    worktrees = dispatch.worktrees_dir(project)
    assert not worktrees.exists()
    assert folder_lines() == []
    for lane in ("lane_01P", "lane_01Q", "lane_01R", "lane_01U", "lane_01A", "lane_01V"):
        (worktrees / lane).mkdir(parents=True)
    older = {"agent": "claude", "argv": ["claude"], "worktree": str(worktrees / "lane_01P")}
    lanes.write_record(project, "lane_01P", older)
    for lane in ("lane_01R", "lane_01U", "lane_01A", "lane_01V"):
        lanes.write_record(project, lane, {"backend": "plain", "worktree": str(worktrees / lane)})
    for lane in ("lane_01P", "lane_01R", "lane_01U", "lane_01A", "lane_01V"):
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "plain"}, os.environ, by="root")
    for lane in ("lane_01A", "lane_01V"):
        lanes.append(project, lane, "lane.heartbeat", {"phase": "x"}, os.environ, by=lanes.actor(lane))
    settled = {"outcome": "succeeded", "body": "ok"}
    lanes.append(project, "lane_01P", "lane.done", settled, os.environ, by=lanes.actor("lane_01P"))
    lanes.update_record(project, "lane_01R", retired=True)
    lanes.append(project, "lane_01R", "lane.retired", {}, os.environ, by="root")
    lanes.append(project, "lane_01U", "lane.stopped", {"reason": "kept"}, os.environ, by="root")
    supervisor = subprocess.Popen(["sleep", "60"])
    workers = [
        subprocess.Popen(["sleep", "60"], cwd=worktrees / lane)
        for lane in ("lane_01P", "lane_01Q", "lane_01R")
    ]
    try:
        lanes.update_record(project, "lane_01V", supervisor=plain._identified(supervisor.pid))
        with lanes.locked(project, "lane_01U"), lanes.locked(project, "lane_01A"):
            assert folder_lines() == []
        for worker in workers:
            worker.kill()
            worker.wait()
        assert [line.split()[0] for line in folder_lines() if "by the log" in line] == ["lane_01A"]
    finally:
        for worker in (*workers, supervisor):
            worker.kill()
            worker.wait()
    assert len(folder_lines()) == 6

    def unlisted(top):
        raise doctor.process.Unlisted("ps failed")

    with monkeypatch.context() as patched:
        patched.setattr(doctor.process, "inside", unlisted)
        assert folder_lines() == []
    if os.geteuid() != 0:  # root lists a mode-000 directory
        worktrees.chmod(0)
        try:
            (unread,) = folder_lines()
        finally:
            worktrees.chmod(0o755)
        assert "Permission denied" in unread


def test_doctor_warns_when_the_logs_run_more_than_a_day_past_this_hosts_clock(project):
    # Steward skips such a line (#452), so a host whose clock is behind would read none of the logs silently:
    # doctor names the line, the likely cause and the remedy.
    def clock_checks(environ):
        report = doctor.diagnose(str(project), environ, project)
        return [(check["status"], check["detail"]) for check in report["checks"] if check["name"] == "clock"]

    written = events.append(project, "note", actor="root", data={"text": "x"}, environ=os.environ)
    assert clock_checks(dict(os.environ)) == []
    behind = {**os.environ, "STEWARD_CLOCK": "2026-01-01T00:00:00Z"}
    day = events.log_dir(project) / written["host"] / f"{clock.Hlc.parse(written['hlc']).date()}.jsonl"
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


def test_doctor_fails_on_a_lane_whose_worktree_is_gone_until_it_is_retired(project, tmp_path):
    # The owner, #59: a lost worktree surfaces in doctor, never first in the lane's escalation.
    def checks(name):
        report = doctor.diagnose(str(project), dict(os.environ), project)
        return report["ok"], [
            (check["status"], check["detail"]) for check in report["checks"] if check["name"] == name
        ]

    kept, gone = tmp_path / "kept", tmp_path / "gone"
    kept.mkdir()
    for lane, worktree in (("lane_01K", kept), ("lane_01G", gone)):
        lanes.write_record(project, lane, {"backend": "plain", "kind": "author", "worktree": str(worktree)})
    # A plain start records its worktree before `git worktree add` makes it, and has launched no agent yet.
    record = {"backend": "plain", "kind": "author", "worktree": str(tmp_path / "starting"), "launched": False}
    lanes.write_record(project, "lane_01S", record)
    ok, found = checks("lane.worktree")
    assert not ok and found == [
        (
            "FAIL",
            f"lane_01G's worktree {gone} is missing, and with it any work no remote has; once that is "
            "accounted for, run `steward lane retire lane_01G`",
        )
    ]
    lanes.update_record(project, "lane_01G", retired=True)
    assert checks("lane.worktree") == (True, [])

    assert checks("local")[1] == [
        (
            "OK",
            f"{project / 'local'}: lane worktrees, logs, locks and launch records, watcher state, the cache",
        )
    ]
    (tmp_path / ".stfolder").mkdir()  # a Syncthing folder above the root that does not exclude its local/
    assert checks("local")[1] == [
        ("WARN", f"a Syncthing folder may sync {project / 'local'}; exclude it in that folder's .stignore")
    ]


# Each line that makes Syncthing refuse the whole .stignore, and what Syncthing 2.2.0 said of it (#678)
UNLOADED = {
    "a pattern that is not UTF-8": (
        b"\xff",
        'invalid pattern "\\xff" in ignore file: parse error: could not read rune',
    ),
    "an #include of a missing file": (
        b"#include missing.txt",
        "parse error: failed to load include file missing.txt: file not found",
    ),
    "an open bracket": (
        b"!/my project/loc[al",
        'invalid pattern "!/my project/loc[al" in ignore file: parse error: unexpected end of input',
    ),
    "an #escape= line below the block": (b"#escape=|", "#escape= line found after patterns in ignore file"),
}


@pytest.mark.parametrize(
    "case",
    [
        "synced",
        "no block",
        "a stale block",
        "a line of a clone that is gone",
        "a checkout's line of one that is gone",
        "a line that keeps the vault from coming here",
        "a checkout's line in a project",
        "a line in the block that lets files out",
        "a line in the block that keeps the log here",
        "an owner's line excludes it",
        "an owner's line without the block",
        "no folder",
        "the home folder",
        "the home folder, with an #escape= line below",
        "the home folder, with an #escape= line above",
        "the home folder, with an #escape= line alone",
        "the home folder, with an #include and an #escape= line above",
        "the home folder, with a ! line above",
        "the home folder, with a ! line alone",
        "the home folder beside ~/Projects",
        "a folder inside ~/Projects",
        "no other device",
        "not answering",
        "a pattern that is not UTF-8",
        "an #include of a missing file",
        "an open bracket",
        "an #escape= line below the block",
        "an #escape= line above the block",
        "paused, with a file Syncthing cannot load",
        "outside ~/Projects",
        "a Mac's name in another case",
        "a project's name in another case",
        "another device's name in another case",
        "another device's name in another case, deleted here",
        "two of the owner's folders by case",
        "two of the owner's folders by case, ignored",
        "another device's folder by case, ignored here",
    ],
)
def test_doctor_fails_naming_why_while_the_root_syncs_to_no_other_machine(
    project, shared, isolated_env, tmp_path, made, monkeypatch, case
):
    # DESIGN §6.3: ~/Projects is the Syncthing folder, shared with another device, its .stignore holding
    # steward's block as steward writes it now; else memory, the log and the vault stay on this machine (#454)
    root, projects = project, isolated_env / "Projects"
    if case.startswith(("two of the owner's", "a project's name")):
        needs("names apart by case", tmp_path)
    # A busy host's Syncthing, whose browse of the folder's whole index takes longer than another call may
    monkeypatch.setattr(syncthing, "TIMEOUT", 1.0)
    shared.slow = 1.5
    run = f"run `steward init '{project}'`"
    lacks = f"{projects / '.stignore'} lacks steward's block as steward writes it now; {run}"
    last = 0  # the number of the owner's line that excludes the root's memory, once written
    if case == "no block":
        (projects / ".stignore").unlink()
    elif case == "a stale block":  # a repo added since, whose clone the block does not exclude yet
        (project / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    elif "a line" in case or "a checkout's line" in case:  # one more than init writes, in its block
        line = {
            "a line of a clone that is gone": "/my project/src/web",
            "a checkout's line of one that is gone": "/shop",  # a project made anew there would not come
            "a line that keeps the vault from coming here": "/my project/vault",
            "a checkout's line in a project": "/my project/src/ref",
            "a line in the block that lets files out": "!/my project/src/ref/dist",
            "a line in the block that keeps the log here": "/my project/state/log",
        }[case]
        (root / "src" / "ref").mkdir(parents=True)
        heading, text = syncblock.OTHERS + "\n", (projects / ".stignore").read_text()
        after = f"{heading}{line}\n" if "checkout" in case else f"{line}\n{heading}"
        (projects / ".stignore").write_text(text.replace(heading, after))
        last = (projects / ".stignore").read_text().splitlines().index(line) + 1
    elif case == "an owner's line excludes it":  # below steward's block, which keeps it as it is
        with (projects / ".stignore").open("a") as file:
            file.write("// the owner's own\n/my project/memory\n")
        last = len((projects / ".stignore").read_text().splitlines())
    elif case == "an owner's line without the block":  # its number is the file's, not the one init writes
        (projects / ".stignore").write_text("// the owner's own\n/my project/memory\n")
        last = 2
    elif case == "no folder":
        shared.folders.clear()
    elif case.startswith("the home folder") and "beside" not in case:  # one around ~/Projects holds the root
        shared.folders[0]["path"] = str(isolated_env)  # which reads no ~/Projects/.stignore
        if ", with " in case:  # its line excluding ~/Projects, which then proves nothing, or none at all
            directed = {
                "an #escape= line below": "/Projects\n#escape=|\n",
                "an #escape= line above": "#escape=|\n/Projects\n",
                "an #escape= line alone": "#escape=|\n",
                "an #include and an #escape= line above": "#include more\n#escape=|\n/Projects\n",
                "a ! line above": "!/Projects/steward\n/Projects\n",
                "a ! line alone": "!/Projects/steward\n",
            }
            (isolated_env / ".stignore").write_text(directed[case.split(", with ")[1]])
    elif case == "the home folder beside ~/Projects":  # it syncs ~/Projects too, past steward's block (#454)
        shared.folders.append({**shared.folders[0], "id": "home", "path": str(isolated_env)})
    elif case == "a folder inside ~/Projects":  # the deepest holds the root, beside ~/Projects
        shared.folders.append({**shared.folders[0], "id": "inside", "path": str(root)})
    elif case == "no other device":
        shared.folders[0]["devices"] = [{"deviceID": ME}]
    elif case == "not answering":
        shared.config.unlink()
    elif case in UNLOADED or case.startswith("paused"):  # below the block, Syncthing's words recorded (2.2.0)
        line, shared.unloaded = UNLOADED.get(case, UNLOADED["an open bracket"])
        with (projects / ".stignore").open("ab") as file:
            file.write(line + b"\n")
        last = len((projects / ".stignore").read_bytes().splitlines())
        shared.folders[0]["paused"] = case.startswith("paused")
        if case == "an #escape= line below the block":  # a project made since: the block to write is longer
            (projects / "second").mkdir()
            (projects / "second" / "project.toml").write_text("")
    elif case == "an #escape= line above the block":
        (projects / ".stignore").write_bytes(b"#escape=|\n" + (projects / ".stignore").read_bytes())
    elif case == "outside ~/Projects":
        root = initialised(tmp_path / "project", made)
        link_memory(root, os.environ)
    elif case.startswith("two of the owner's folders by case"):  # neither a project (#530)
        (projects / "Notes").mkdir()
        (projects / "notes").mkdir()
        if case.endswith("ignored"):  # by a line steward cannot prove, so Syncthing's own matcher decides
            with (projects / ".stignore").open("a") as file:
                file.write("/[Nn]otes\n")
            shared.files |= {"Notes": "ignored", "notes": "ignored"}
    elif case == "another device's folder by case, ignored here":  # its Notes, counted but not needed here
        (projects / "notes").mkdir()
        with (projects / ".stignore").open("a") as file:
            file.write("/Notes\n")
        shared.browsed = json.dumps([{"name": name} for name in ("Notes", "notes", "my project")]).encode()
        shared.held = "ignored"
    elif "in another case" in case:  # one directory on a case-insensitive disk, as a Mac's (#471)
        if not case.startswith("another device's"):  # a folder of the owner's, no checkout
            (projects / "FreightClaims").mkdir()
            (projects / "FreightClaims" / ".mcp.json").write_text("{}\n")
        if case == "a project's name in another case":  # beside it here, as a case-sensitive disk holds them
            (projects / "freightclaims").mkdir()
            (projects / "freightclaims" / "project.toml").write_text("")
            blocked(root)
        else:  # the folder's index, which holds another device's names too
            theirs = "freightclaims" if case == "a Mac's name in another case" else "My Project"
            shared.browsed = json.dumps([{"name": name} for name in (theirs, "my project")]).encode()
            if case.endswith("deleted here"):  # a Mac renamed it; its deleted record counts here (#530)
                shared.held = "deleted"
    report = doctor.diagnose(str(root), dict(os.environ), root)
    found = [(check["status"], check["detail"]) for check in report["checks"] if check["name"] == "sync"]
    memory = next(check for check in report["checks"] if check["name"] == "memory")
    upper, lower = projects / "FreightClaims", projects / "freightclaims"
    clash = (
        ", and a case-insensitive disk, as a Mac's, holds the two as one entry, where Syncthing brings "
        "neither beside the other and reports a case conflict; "
    )
    # The step for each line of the home folder's .stignore steward cannot prove past, after its number
    stignore = isolated_env / ".stignore"
    escaped = (
        "is an `#escape=` line, so steward cannot prove what that file ignores, as Syncthing reads each line "
        "with the escape character it sets, and refuses the whole file where it stands below a pattern; take "
        "that line out and escape with a backslash"
    )
    included = (
        "is an `#include` line, so steward cannot prove what that file ignores, as Syncthing reads the lines "
        "of the file it names in its place, and steward does not follow it; put the lines of its file in "
        "place of that line"
    )
    reincluded = (
        "is a `!` line, so steward cannot prove what that file ignores, as Syncthing's first matching line "
        "decides, and it may bring back what a line below it excludes; put it below every line that "
        f"excludes {projects}, or narrow it so it cannot reach there; either way, what it brings back under "
        f"{projects} stops syncing through this folder"
    )
    nowhere = {
        "no block": [lacks],
        "a stale block": [lacks],
        "a line that keeps the vault from coming here": [
            f"{projects / '.stignore'} line {last} excludes {project / 'vault'} from the sync, so it stays "
            f"on this machine; {run}. The line: /my project/vault"
        ],
        "a checkout's line in a project": [lacks],
        "a checkout's line of one that is gone": [lacks],
        "a line in the block that lets files out": [lacks],
        "a line in the block that keeps the log here": [lacks],
        "an owner's line excludes it": [
            f"{projects / '.stignore'} line {last} excludes {project / 'memory'} from the sync, so it stays "
            "on this machine; remove that line. The line: /my project/memory"
        ],
        "an owner's line without the block": [
            lacks,
            f"{projects / '.stignore'} line {last} excludes {project / 'memory'} from the sync, so it stays "
            "on this machine; remove that line. The line: /my project/memory",
        ],
        "no folder": [
            f"{projects} is no Syncthing folder, so none reads its .stignore; {run}, which makes it one"
        ],
        **{
            case: [
                f"Syncthing folder {name} at {isolated_env} may sync {projects}, and reads no "
                f"{projects / '.stignore'}, so it would send what steward's block excludes; add the "
                f"line /Projects to {isolated_env / '.stignore'} (steward changes no folder of yours), then "
                f"{run}, which makes {projects} a folder of its own"
            ]
            for case, name in [
                ("the home folder", "projects"),
                ("the home folder beside ~/Projects", "home"),
            ]
        },
        **{
            f"the home folder, with {lines}": [
                f"Syncthing folder projects at {isolated_env} may sync {projects}, and reads no "
                f"{projects / '.stignore'}, so it would send what steward's block excludes; {step} (steward "
                f"changes no folder of yours), then {run}, which makes {projects} a folder of its own"
            ]
            for lines, step in {
                "an #escape= line below": f"{stignore} line 2 {escaped}",
                "an #escape= line above": f"{stignore} line 1 {escaped}",
                # Each line's step, then the line to add
                "an #escape= line alone": (
                    f"{stignore} line 1 {escaped}; add the line /Projects to {stignore}"
                ),
                "an #include and an #escape= line above": (
                    f"{stignore} line 1 {included}; {stignore} line 2 {escaped}"
                ),
                "a ! line above": f"{stignore} line 1 {reincluded}",  # not the line it has already
                # The line to add first, so moving the ! line puts it below that line
                "a ! line alone": f"add the line /Projects to {stignore}; {stignore} line 1 {reincluded}",
            }.items()
        },
        "a folder inside ~/Projects": [
            f"Syncthing folder inside at {root} lies inside {projects}, so it never reads "
            f"{projects / '.stignore'}; remove it in Syncthing's GUI (steward changes no folder of yours, "
            f"and its files stay on disk), then {run}, which makes {projects} a folder of its own"
        ],
        "no other device": [
            f"Syncthing folder projects ({projects}) is shared with no other device, so it syncs nowhere; "
            "pair the other machine and share the folder with it"
        ],
        "not answering": ["Syncthing's config.xml is not found, so steward cannot ask Syncthing"],
        **{
            case: [
                f"Syncthing cannot load {projects / '.stignore'}, so it stops folder projects at its next "
                f"scan and syncs nothing of it; correct what Syncthing names. Syncthing said: {said}"
            ]
            for case, (_, said) in UNLOADED.items()
        },
        **{
            f"an #escape= line {where} the block": [
                f"{projects / '.stignore'} line {at}, {where} steward's block, may let {root / '.git'} back "
                "into the sync, as Syncthing reads each line, steward's block too, with the escape character "
                "it sets, and refuses the whole file where it stands below a pattern; take that line out and "
                "escape with a backslash. The line: #escape=|"
            ]
            for where, at in (("above", 1), ("below", last))
        },
        "paused, with a file Syncthing cannot load": [
            f"the Syncthing folder that holds {root} is paused, so it syncs nothing; resume it in Syncthing"
        ],
        "outside ~/Projects": [
            f"{root} is not under {projects}, the Syncthing folder steward sets up (DESIGN §6.1), so it "
            "syncs to no other machine; move the project there",
        ],
        "a Mac's name in another case": [
            f"{upper} differs from {lower}, which another device has in the folder, only by case"
            f"{clash}rename or move {upper} out of {projects}"
        ],
        "a project's name in another case": [
            f"{upper} differs from {lower} only by case{clash}rename or move {upper} out of {projects}"
        ],
        "another device's name in another case": [
            f"{projects / 'My Project'}, which another device has in the folder, differs from {root} only by "
            f"case{clash}on the device that has it, rename or move it out of the folder"
        ],
        "two of the owner's folders by case": [
            f"{projects / 'notes'} differs from {projects / 'Notes'} only by case{clash}rename or move "
            f"{projects / 'notes'} out of {projects}"
        ],
        "another device's folder by case, ignored here": [
            f"{projects / 'notes'} differs from {projects / 'Notes'}, which another device has in the "
            f"folder, only by case{clash}rename or move {projects / 'notes'} out of {projects}"
        ],
    }.get(case.removesuffix(", deleted here"))  # the same name, its record here deleted
    if nowhere is None:
        assert found == [("OK", f"{root} syncs through {projects}")]
        assert (memory["status"], report["ok"]) == ("OK", True)
        # A browse only for two names here that fold alike, as the index then holds no other clash (#530)
        assert bool(shared.asked("/rest/db/browse")) == case.endswith("ignored")
    else:
        assert found == [("FAIL", detail) for detail in nowhere]
        assert not report["ok"]
        # Its memory link is in place, but what it leads to stays on this machine
        assert memory["status"] == "WARN" and memory["detail"].endswith(
            "which syncs to no other machine, as the sync line says"
        )


@pytest.mark.parametrize(
    "state",
    [
        "linked",
        "missing",
        "a directory",
        "a link elsewhere",
        "a dangling link",
        "a conflict copy",
        "a conflict copy in a folder",
        "an unmerged folder",
        "a note named like an unmerged folder",
        "a note named like a sync conflict",
    ],
)
def test_doctor_names_the_state_of_claudes_memory_link_and_each_conflict_copy(project, tmp_path, state):
    link, shared = claude_memory(project, os.environ), project / "memory"
    run, path = f"run `steward init '{project}'`", f"Claude's memory path {link}"
    if state in ("missing", "a directory", "a link elsewhere"):
        link.unlink()
    if state == "a dangling link":
        shared.rmdir()
    if state == "a directory":
        link.mkdir()
    elif state == "a link elsewhere":
        link.symlink_to(tmp_path)
    copy = shared / "fact.sync-conflict-20261105-120000-P6VIFU2.md"
    if state == "a conflict copy in a folder":
        copy = shared / "topics" / copy.name
        copy.parent.mkdir()
    if "conflict copy" in state:
        copy.write_text("the other machine's fact")
    unmerged = shared / "unmerged-laptop-0a1b2c3d-2026-11-05"  # this machine's notes, which init moved aside
    if state == "an unmerged folder":
        unmerged.mkdir()
        (unmerged / "fact.md").write_text("this machine's fact")
    # Claude names its notes by topic, so a note may share a prefix or a part with these, and doctor would
    # tell the user to delete it.
    if state.startswith("a note named like"):
        name = "unmerged-prs.md" if "unmerged" in state else "howto.sync-conflict-resolution.md"
        (shared / name).write_text("a note")
    report = doctor.diagnose(str(project), dict(os.environ), project)
    assert [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "memory"
    ] == {
        "linked": [("OK", f"{link} leads to {shared}")],
        "missing": [("WARN", f"{path} is missing; {run}, which links it to {shared}")],
        "a directory": [
            ("WARN", f"{path} is a directory of its own; {run}, which moves its notes into {shared}")
        ],
        "a link elsewhere": [
            ("WARN", f"{path} does not lead to {shared}; move its notes there and remove it, then {run}")
        ],
        "a dangling link": [
            ("WARN", f"{path} leads to {shared}, which is no directory; {run}, which makes it")
        ],
        "a conflict copy": [
            ("OK", f"{link} leads to {shared}"),
            (
                "WARN",
                f"{copy} is a Syncthing conflict copy: merge what it adds into its note, then delete it",
            ),
        ],
        "an unmerged folder": [
            ("OK", f"{link} leads to {shared}"),
            ("WARN", f"{unmerged} holds notes init moved aside: merge them into {shared}, then delete it"),
        ],
        "a note named like an unmerged folder": [("OK", f"{link} leads to {shared}")],
        "a note named like a sync conflict": [("OK", f"{link} leads to {shared}")],
    }[state.removesuffix(" in a folder")]


@pytest.mark.parametrize("state", ["clean", "a conflict copy"])
def test_doctor_fails_on_a_conflict_copy_of_a_log_day_file(project, state):
    # Two machines that append to one day file before Syncthing reconciles them leave a copy beside it, whose
    # events no view reads; the coordinator, who runs doctor each wake, learns it there, not at resume (#496)
    events.append(project, "note", actor="root", data={"text": "x"}, environ=os.environ)
    (day,) = events.log_files(project)
    copy = day.with_name(f"{day.stem}.sync-conflict-20261106-120000-PEERPEE.jsonl")
    if state == "a conflict copy":
        copy.write_bytes(day.read_bytes())
    report = doctor.diagnose(str(project), dict(os.environ), project)
    found = [(check["status"], check["detail"]) for check in report["checks"] if check["name"] == "log"]
    step = "a Syncthing conflict copy is there, as two machines wrote one file; merge it into that file"
    expected = [("FAIL", f"{step}, then remove the copy. The copy: {copy}")]
    assert found == (expected if state == "a conflict copy" else [])
    assert report["ok"] == (state == "clean")


@pytest.mark.parametrize(
    "override",
    [
        "user settings",
        "cowork user settings",
        "a malformed user settings.json",
        "a user settings.json holding an array",
        "a user settings.json holding NaN",
        "a user settings.json nested too deep",
        "project settings",
        "local settings",
        "managed settings",
        "a managed drop-in",
        "CLAUDE_CODE_PROJECT_DIR_NAME with CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_PROJECT_DIR_NAME alone",
        "CLAUDE_CODE_REMOTE_MEMORY_DIR",
        "CLAUDE_COWORK_MEMORY_PATH_OVERRIDE",
    ],
)
def test_doctor_warns_instead_of_ok_while_an_override_moves_claudes_memory_away(
    project, tmp_path, monkeypatch, override
):
    # Claude Code 2.1.316 then keeps its memory elsewhere, so the link is unused: doctor names the override.
    monkeypatch.setattr(environment, "MANAGED", tmp_path / "managed")
    settings = {
        "user settings": Path.home() / ".claude" / "settings.json",
        "cowork user settings": Path.home() / ".claude" / "cowork_settings.json",
        "project settings": project / ".claude" / "settings.json",
        "local settings": project / ".claude" / "settings.local.json",
        "managed settings": tmp_path / "managed" / "managed-settings.json",
        "a managed drop-in": tmp_path / "managed" / "managed-settings.d" / "10-memory.json",
    }.get(override)
    if settings:
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"autoMemoryDirectory": "/elsewhere"}))
    # Claude skips a user settings file it cannot take as a JSON object, and memory stays at the link.
    skipped = {
        "a malformed user settings.json": '{"autoMemoryDirectory": "/elsewhere",}',
        "a user settings.json holding an array": '["autoMemoryDirectory"]',
        "a user settings.json holding NaN": '{"autoMemoryDirectory": "/elsewhere", "x": NaN}',
        "a user settings.json nested too deep": f'{{"autoMemoryDirectory": "/elsewhere", "x": {DEEP}}}',
    }.get(override)
    if skipped:
        (Path.home() / ".claude" / "settings.json").write_text(skipped)
    environ = dict(os.environ) | {
        "cowork user settings": {"CLAUDE_CODE_USE_COWORK_PLUGINS": "1"},
        "CLAUDE_CODE_PROJECT_DIR_NAME with CLAUDE_CONFIG_DIR": {
            "CLAUDE_CODE_PROJECT_DIR_NAME": "elsewhere",
            "CLAUDE_CONFIG_DIR": str(Path.home() / ".claude"),  # the config home it is in already
        },
        # Without CLAUDE_CONFIG_DIR, Claude ignores it.
        "CLAUDE_CODE_PROJECT_DIR_NAME alone": {"CLAUDE_CODE_PROJECT_DIR_NAME": "elsewhere"},
        "CLAUDE_CODE_REMOTE_MEMORY_DIR": {"CLAUDE_CODE_REMOTE_MEMORY_DIR": "/elsewhere"},
        "CLAUDE_COWORK_MEMORY_PATH_OVERRIDE": {"CLAUDE_COWORK_MEMORY_PATH_OVERRIDE": "/elsewhere"},
    }.get(override, {})
    link, shared = claude_memory(project, environ), project / "memory"
    named = f"autoMemoryDirectory in {settings}" if settings else override
    report = doctor.diagnose(str(project), environ, project)
    assert [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "memory"
    ] == (
        [("OK", f"{link} leads to {shared}")]
        if override == "CLAUDE_CODE_PROJECT_DIR_NAME alone" or skipped
        else [
            (
                "WARN",
                f"{named} moves Claude's memory away from {link}, so it is not shared through {shared};"
                " unset it to share it",
            )
        ]
    )


@pytest.mark.parametrize("damage", ["a missing commit", "no HEAD", "commit text that is not UTF-8"])
def test_doctor_names_the_fix_for_a_root_repository_it_cannot_read(project, monkeypatch, damage):
    # A damaged .git, or one a Syncthing folder synced in part: git fails on it, or does not take it for one.
    # A code checkout whose own config asks for Latin-1 log output: git gives its commit text not as UTF-8.
    if damage == "a missing commit":
        sha = git("rev-parse", "HEAD", cwd=project)
        (project / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
    elif damage == "no HEAD":
        (project / ".git" / "HEAD").unlink()
    else:
        for name, value in GIT_ENV.items():
            monkeypatch.setenv(name, value)
        shutil.rmtree(project / ".git")
        git("init", "--quiet", cwd=project)
        git("commit", "--quiet", "--allow-empty", "-m", "résumé", cwd=project)
        git("config", "i18n.logOutputEncoding", "ISO-8859-1", cwd=project)
    report = doctor.diagnose(str(project), dict(os.environ), project)
    (check,) = [check for check in report["checks"] if check["name"] == "root.repo"]
    assert (
        check["status"] == "WARN"
        and f"move {project / '.git'} away, then run `steward init" in check["detail"]
    )


def test_doctor_registers_a_root_orca_lacks_and_names_the_fix_when_orca_refuses(
    project, fake_bin, tmp_path, monkeypatch
):
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])

    def orca_project(state, **variables):
        monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / state))
        report = doctor.diagnose(str(project), {**os.environ, **in_orca(project), **variables}, project)
        (check,) = [check for check in report["checks"] if check["name"] == "orca.project"]
        return check["status"], check["detail"]

    assert orca_project("orca") == ("OK", f"{project}, registered now")
    assert orca_project("orca") == ("OK", str(project))
    # A lock doctor cannot take is a check line too, never a traceback (#47 F7).
    local = project / "local"
    (local / "orca.lock").unlink()
    if os.geteuid() != 0:  # root creates a file in a mode-500 directory
        local.chmod(0o500)
        try:
            status, detail = orca_project("orca")
        finally:
            local.chmod(0o700)
        cause = (
            f"steward cannot take its Orca lock, so it cannot check {project} in Orca; make {local}{RESTORE}"
        )
        said = f"[Errno 13] Permission denied: '{local / 'orca.lock'}'"
        assert (status, detail) == ("WARN", f"{cause}. The system said: {said}")
    # A link planted there is steward's own refusal, which names its own remedy (`events.planted`).
    (local / "orca.lock").symlink_to(STEP)
    status, detail = orca_project("orca")
    (local / "orca.lock").unlink()
    assert (status, detail) == (
        "WARN",
        f"{local / 'orca.lock'} is a link, so steward does not use it: {events.REMEDY}. It leads to: {STEP}",
    )
    # What Orca said, shaped as a step, comes after doctor's fix, behind its marker (#356).
    monkeypatch.setenv("FAKE_ORCA_FAILS", f"repo list: {STEP}")
    init = f"run `steward init '{project}'`"
    assert orca_project("orca") == ("WARN", f"repo list; {init}. Orca said: fake_failure: {STEP}")
    monkeypatch.delenv("FAKE_ORCA_FAILS")
    # So do what ORCA_* say: from a tmux in the coordinator's terminal, which only a pull may call from (#81).
    status, detail = orca_project("orca", TMUX="x", ORCA_TERMINAL_HANDLE=STEP)
    refused = f"repo list: refused: this is no coordinator's Orca terminal at its root; {init}"
    assert (status, detail) == (
        "WARN",
        f"{refused}. Why: ORCA_* inherited through tmux ($TMUX is set); they name {STEP} at {project}",
    )
    # And the system's words, for a CLI that does not start: its name, which the error names, a step.
    unstartable = fake_bin / STEP
    unstartable.write_text("echo never\n")
    unstartable.chmod(0o755)
    probe = orca.probe
    monkeypatch.setattr(orca, "probe", lambda environ: {})  # so doctor calls it at all
    status, detail = orca_project("orca", ORCA_CLI_COMMAND=str(unstartable))
    unstarted = f"repo list: the Orca CLI did not start; {init}"
    said = f"[Errno 8] Exec format error: {str(unstartable)!r}"  # as OSError names a file
    assert (status, detail) == ("WARN", f"{unstarted}. The system said: {said}")
    monkeypatch.setattr(orca, "probe", probe)
    shutil.rmtree(project / ".git")  # Orca hosts only a git repository
    status, detail = orca_project("fresh-orca")
    assert status == "WARN" and f"`steward init '{project}'`" in detail


def test_doctor_registers_a_clone_orca_lacks_and_warns_when_orca_refuses_or_hides_one(
    project, fake_bin, tmp_path, monkeypatch
):
    repos = "".join(f'[[repos]]\nname = "{name}"\nslug = "o/{name}"\n\n' for name in ("app", "lib", "broken"))
    (project / "project.toml").write_text(f'{repos}[dispatch]\nbackend = "plain"\n')  # Orca may be down
    blocked(project)
    app, lib, broken = (project / "src" / name for name in ("app", "lib", "broken"))
    for clone in (app, lib):
        git("init", "--quiet", str(clone), cwd=project)
    broken.mkdir(parents=True)
    (broken / ".git").write_text("not a gitdir\n")  # a clone git cannot read, which Orca refuses

    def orca_repos():
        report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
        assert report["ok"]
        checks = report["checks"]
        return [(check["status"], check["detail"]) for check in checks if check["name"] == "orca.repo"]

    assert orca_repos() == []  # Orca does not answer
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / "orca"))
    monkeypatch.setenv("FAKE_ORCA_REPOS", json.dumps([str(lib)]))  # Orca has it, hiding its lane worktrees
    (added, hidden, refused) = orca_repos()
    assert added == ("OK", f"{app}, registered now")
    # A diagnostic never overrides the owner's setting of a clone Orca had; it names the fix.
    shows = f"`steward init '{project}'` shows them"
    assert hidden == ("WARN", f"{lib} hides its lane worktrees in Orca; {shows}")
    assert refused[0] == "WARN" and f"Not a valid git repository: {broken}" in refused[1]
    assert orca_repos()[:2] == [("OK", str(app)), hidden]
    calls = [
        json.loads(line)["argv"] for line in (tmp_path / "orca" / "calls.jsonl").read_text().splitlines()
    ]
    assert [argv[3] for argv in calls if argv[:2] == ["repo", "set"]] == [f"path:{app}"]


@pytest.mark.parametrize(
    ("environ", "where", "role"),
    [
        ({}, ".", "coordinator"),
        ({"STEWARD_LANE": "lane_01K"}, ".", "lane"),
        ({}, "local/worktrees/lane_01K", "lane"),
        ({}, "local", "unknown"),
    ],
    ids=["coordinator", "steward-lane", "orca-lane", "unknown"],
)
def test_only_the_coordinators_doctor_registers_in_orca_and_checks_every_lanes_worktree(
    project, fake_bin, tmp_path, monkeypatch, environ, where, role
):
    # Registering the root and the clones changes Orca, which only the coordinator does, and another lane's
    # lost worktree is the coordinator's to retire: a lane's doctor checks only the lane itself, and a caller
    # of unknown role writes no Orca state either. Whether Orca can host the coordinator in the root is no
    # lane's check, as its fix, `steward init`, is the coordinator's (#89).
    (project / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    git("init", "--quiet", str(project / "src" / "app"), cwd=project)
    kept = project / "local" / "worktrees" / "lane_01K"
    kept.mkdir(parents=True)
    for lane, worktree in (("lane_01K", kept), ("lane_01G", tmp_path / "gone")):
        record = {"backend": "plain", "kind": "author", "worktree": str(worktree)}
        lanes.write_record(project, lane, record)
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / "orca"))
    monkeypatch.chdir(project / where)  # in the coordinator's terminal
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project), **environ}, Path.cwd())
    calls = [
        json.loads(line)["argv"] for line in (tmp_path / "orca" / "calls.jsonl").read_text().splitlines()
    ]
    checked = [(check["name"], check["status"]) for check in report["checks"]]
    registered = [argv[:2] for argv in calls if argv[:2] in (["repo", "add"], ["repo", "set"])]
    assert report["role"] == role
    assert ("root.repo" in {name for name, _ in checked}) == (role != "lane")
    if role == "coordinator":
        assert registered == [["repo", "add"], ["repo", "add"], ["repo", "set"]]
        assert ("lane.worktree", "FAIL") in checked
    else:
        assert registered == []
        assert {name for name, _ in checked} & {"lane.worktree", "orca.project", "orca.repo"} == set()


UNREAD = (
    "this Orca answers in a shape steward does not read "
    f"(it reads Orca {orca.PROVEN}'s), so `lane start` refuses too; run that Orca, or a steward that "
    "reads this one"
)


@pytest.mark.parametrize(
    ("run", "status", "detail"),
    [
        ({"run": {"id": "run_1"}}, "OK", "run_1 bound"),
        ({"run": None}, "OK", "`lane start` creates and binds one"),
        # Never read as unbound, which would create a Run every start; nor fixed by binding one.
        ({}, "FAIL", "result.run is missing: this Orca answers in a shape steward does not read"),
        # What Orca said, shaped as a step, comes after doctor's fix, behind its marker (#356).
        (
            json.dumps(STEP, ensure_ascii=False),
            "FAIL",
            f'orchestration run-current: the output is not a JSON object: {UNREAD}. Orca said: "{STEP}"',
        ),
        (
            STEP,
            "FAIL",
            "orchestration run-current exited 0; until Orca answers, `lane start` refuses too. Orca said: "
            + STEP,
        ),
        (
            None,
            "FAIL",
            "orchestration run-current; `lane start` refuses too: run steward from the coordinator's Orca "
            f"terminal. Orca said: stable_pane_required: {STEP}",
        ),
    ],
    ids=["bound", "unbound", "malformed", "no object", "unanswered", "refused"],
)
def test_doctor_tells_whether_lane_start_has_a_run(project, fake_bin, tmp_path, run, status, detail):
    answer, workers = tmp_path / "run-current.json", FIXTURES / "orca" / "worker-list.json"
    error = {"code": "stable_pane_required", "message": STEP}
    answer.write_text(
        run
        if isinstance(run, str)  # Orca's whole answer
        else json.dumps({"ok": True, "result": run} if run is not None else {"ok": False, "error": error})
    )
    write_script(
        fake_bin / "orca-ide", f'case "$*" in *run-current*) cat "{answer}";; *) cat "{workers}";; esac'
    )
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    (checked,) = [check for check in report["checks"] if check["name"] == "orca.run"]
    assert checked["status"] == status and detail in checked["detail"]
    assert "run-create" not in checked["detail"]  # it fixes no failure here, and rebinds a bound Run


@pytest.mark.parametrize(
    "agent, accepted",
    [("claude", False), ("claude", True), ("codex", False), ("claude", DEEP)],
    ids=["never accepted", "accepted", "codex lanes, never accepted", "accepted, nested too deep"],
)
def test_doctor_tells_whether_claude_would_stop_an_orca_lane_at_its_bypass_warning(
    project, isolated_env, agent, accepted
):
    # The coordinator's doctor fails, with `lane start`'s cause and the owner's one-time step, while Claude
    # would stop an Orca lane at its Bypass Permissions warning, and passes once the owner accepted it (#572);
    # it writes no file Claude decides by. A project whose lanes start Codex, which no such warning stops,
    # has no such line. A file steward's reader finds no value in fails it by name, never a traceback.
    if not accepted:
        (isolated_env / ".claude" / "settings.json").unlink()
    if accepted == DEEP:
        (isolated_env / ".claude" / "settings.json").write_text(
            f'{{"skipDangerousModePermissionPrompt": true, "x": {DEEP}}}'
        )
    if agent == "codex":
        (project / "project.toml").write_text('[dispatch]\nagent = "codex"\n')
    files = (isolated_env / ".claude" / "settings.json", isolated_env / ".claude.json")
    before = [path.exists() and path.read_bytes() for path in files]
    environ = {**os.environ, **in_orca(project)}
    report = doctor.diagnose(str(project), environ, project)
    checked = [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "claude.bypass"
    ]
    ok = "the owner accepted Claude's Bypass Permissions warning, so an Orca lane's Claude starts past it"
    if agent == "codex":
        assert checked == []
    else:
        assert checked == [
            ("OK", ok) if accepted is True else ("FAIL", orcabackend.bypass_unaccepted(environ))
        ]
    assert [path.exists() and path.read_bytes() for path in files] == before


def test_doctor_reads_orcas_whole_records_not_its_compact_view(project, fake_bin):
    # Orca-ide 1.4.256 answers an orchestration call in a compact view that leaves out `worker-list`'s
    # `dispatchStatus` and `run-current`'s `run` (recorded: `*-view.json`), and its whole record with
    # `--full`, which steward passes (#475).
    orca = FIXTURES / "orca"
    write_script(
        fake_bin / "orca-ide",
        f'case "$*" in *check*) cat "{orca / "check-all.json"}";; '
        f'*run-current*--full*) cat "{orca / "run-current.json"}";; '
        f'*run-current*) cat "{orca / "run-current-view.json"}";; '
        f'*--full*) cat "{orca / "worker-list.json"}";; *) cat "{orca / "worker-list-view.json"}";; esac',
    )
    report = doctor.diagnose(str(project), {**os.environ, **in_orca(project)}, project)
    checks = {check["name"]: check for check in report["checks"]}
    assert (checks["orca.contract"]["status"], checks["orca.contract"]["detail"]) == (
        "OK",
        "worker-list and check",
    )
    assert (checks["orca.run"]["status"], checks["orca.run"]["detail"]) == ("OK", f"{FIXTURE_RUN} bound")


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
