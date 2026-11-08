import errno
import json
import os
import re
import resource
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest
from helpers import FIXTURES, GITHUB_TOKEN, ORCA_FAKES, STEP, WITHHELD, initialised, steward, write_script
from lanefixtures import GIT_ENV, git

from steward import dispatch, doctor, environment, events, inbox, init, lanes, orca, plain, watch
from steward.dispatch import RESTORE
from steward.project import register, registry_path

IN_ORCA = {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "pane_1"}
FIXTURE_RUN = "run_a4c0d8f625be"  # the Run `run-current.json` names
READS = (  # what doctor says whenever it needs Orca (#233), with what can refuse under the backend in use
    "Orca's own process and the git it runs read files lanes write in a repo's git directory and trees "
    "(a registration's, a tree's .git file, the ref a HEAD names) without steward's bounds: made sparse, "
    "one can take all of the host's memory, and made a FIFO, it can block Orca's reads, so {} in that repo "
    "can refuse (#233)"
)


@pytest.fixture
def project(tmp_path, made, monkeypatch):
    """A freshly initialised project root whose path needs quoting, so each hint naming it shows it quoted,
    and the cwd, as the coordinator's; its Claude memory linked, as `steward init` links it."""
    root = initialised(tmp_path / "my project", made)
    init.link_memory(root, os.environ)
    monkeypatch.chdir(root)
    return root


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


def test_doctor_passes_on_a_fresh_project_and_reports_the_environment(project, fake_bin):
    result = steward("doctor", "--json", cwd=project)
    assert result.returncode == 0, result.stdout
    report = json.loads(result.stdout)
    assert report["project"] == {"root": str(project), "source": "cwd"}
    assert report["orca"] == {"cli": str(fake_bin / "orca-ide"), "reachable": False, "in_terminal": False}
    assert report["agent"] == "none"
    assert report["role"] == "coordinator"
    assert report["backend"] == {
        "chosen": "plain",
        "reason": "dispatch.backend = auto, not in an Orca terminal: "
        "ORCA_TERMINAL_HANDLE and ORCA_PANE_KEY are not set",
    }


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
    [("worker-list", "dispatchStatus", "FAIL"), ("check-all", "type", "FAIL"), ("worker-list", None, "WARN")],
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
        rows.clear()  # nothing to read the fields from: unchecked, never OK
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


@pytest.mark.parametrize(
    ("error", "own"),
    [(PermissionError, f"; make {{local}}{RESTORE}"), (OSError, "")],
    ids=["permission", "loop"],
)
def test_a_watcher_lock_doctor_cannot_read_gives_steward_s_cause_first(project, monkeypatch, error, own):
    # The system's words, shaped as a step, come behind their marker, after steward's cause and, for a
    # permission bit, the owner's bits back on `local/` (#356).
    code, beneath = errno.EACCES if error is PermissionError else errno.ELOOP, events.beneath

    def refused(top, directory, **kwargs):  # the watchers' locks' directory, as the system refuses it
        if directory == events.local_dir(project) / "monitors":
            raise error(code, STEP)
        return beneath(top, directory, **kwargs)

    events.local_dir(project).mkdir(exist_ok=True)  # as it is when the system refuses what lies below it
    monkeypatch.setattr(events, "beneath", refused)
    report = doctor.diagnose(str(project), dict(os.environ), project)
    (check,) = [check for check in report["checks"] if check["name"] == "watchers"]
    first = watch.instances(project)[0]
    cause = f"steward cannot read the lock of `steward watch {first}`, so it cannot tell whether it runs"
    told = f"{cause}{own.format(local=project / 'local')}. The system said: [Errno {code}] {STEP}"
    assert (check["status"], check["detail"]) == ("WARN", told)


@pytest.mark.skipif(os.geteuid() == 0, reason="root looks past every mode")
@pytest.mark.parametrize(
    ("unread", "named", "status"),
    [
        ("launch record", "lanes", "FAIL"),
        ("lane's own record", "role", "FAIL"),
        ("kept Runs", "inbox", "FAIL"),
        ("lane worktree", "role", "WARN"),
        ("terminal worktree", "orca.in_terminal", "WARN"),
        ("memory", "memory", "WARN"),
        ("memory listing", "memory", "WARN"),
        ("scan memo", "secret.scan", "FAIL"),
        ("agent's temporary directory", "lane.tmp", "WARN"),
        ("local's Syncthing marker", "local", "WARN"),
        ("registry", "host-id", "WARN"),
        ("registry's directory", "host-id", "WARN"),
        ("root's git directory", "root.repo", "WARN"),
        ("root's Syncthing marker", "root.repo", "WARN"),
        ("project", "project", "FAIL"),
        ("Orca terminal's root", "inbox", "FAIL"),
    ],
)
def test_what_doctor_cannot_look_at_is_its_checks_line_never_a_traceback(
    project, fake_bin, tmp_path, unread, named, status
):
    # The shared readers refuse what they cannot look at (#421): doctor names it, by its path and cause, on
    # the line of the check that reads it, never passing on it, and goes on; with a secret scan's memo it
    # cannot read, each file is scanned anew, so a lane's log that holds a secret is still found. And so do
    # doctor's own looks: ef44dbb read a memory/ it could not list as no notes init moved aside, a local/ it
    # could not search as in no Syncthing folder, and a registry it could not read as no root to keep the old
    # host id for. Python 3.11's pathlib raises where 3.14's reads nothing there: d9ff59c's root.repo raised
    # on a link at `.git` or at a `.stfolder` steward cannot follow, and both name the path and cause now, as
    # do a `--project` and the root `ORCA_WORKTREE_ID` names, before an Orca call.
    hidden, environ, flag = tmp_path / "hidden", dict(os.environ), str(project)
    hidden.mkdir()
    looked = closed = hidden / "tree"
    if unread in ("launch record", "lane's own record"):  # the lane's own, as its write gate reads it
        lanes.write_record(project, "lane_1", {"backend": "plain", "kind": "author"})
        looked = closed = lanes.record_path(project, "lane_1")
        environ |= {"STEWARD_LANE": "lane_1"} if unread == "lane's own record" else {}
    elif unread == "kept Runs":
        inbox.keep(project, "run_1", True)
        looked = closed = events.local_dir(project) / "monitors" / inbox.KEPT
    elif unread == "lane worktree":
        lanes.write_record(project, "lane_1", {"backend": "plain", "kind": "author", "worktree": str(looked)})
        closed = hidden
    elif unread == "terminal worktree":
        environ |= {**IN_ORCA, "ORCA_WORKTREE_ID": f"repo::{looked}"}
        closed = hidden
    elif unread == "agent's temporary directory":  # a retired lane's, which its retire may have left
        record = {"backend": "plain", "kind": "author", "retired": True, "tmp": [str(looked)]}
        lanes.write_record(project, "lane_1", record)
        closed = hidden
    elif unread == "memory":
        looked = init.claude_memory(project, environ)
        looked.unlink()
        looked.symlink_to(hidden / "memory")
        closed = hidden
    elif unread == "memory listing":
        looked = closed = project / "memory"
    elif unread == "local's Syncthing marker":
        closed = events.local_dir(project)
        looked = closed / ".stfolder"
    elif unread == "registry":  # while the old host id beside it is there
        looked = closed = registry_path(environ)
        looked.with_name("host-id").write_text("oldhost-0123abcd\n")
    elif unread == "registry's directory":  # which the old host id is in
        looked = registry_path(environ).with_name("host-id")
        looked.write_text("oldhost-0123abcd\n")
        closed = looked.parent
    elif unread == "root's git directory":  # through a link at `.git`
        (project / ".git").rename(looked)
        (project / ".git").symlink_to(looked)
        looked, closed = project / ".git", hidden
    elif unread == "root's Syncthing marker":
        looked, closed = project / ".stfolder", hidden
        looked.symlink_to(hidden / "tree")
    elif unread == "project":
        flag, looked, closed = str(looked), looked / "project.toml", hidden
    elif unread == "Orca terminal's root":  # which the inbox pulls through, for its kept Run
        write_script(fake_bin / "orca-ide", ORCA_FAKES["answers"])
        record = {"backend": "orca", "kind": "author", "run": FIXTURE_RUN, "retired": True}
        lanes.write_record(project, "lane_1", record)
        inbox.keep(project, FIXTURE_RUN, True)
        environ |= {**IN_ORCA, "ORCA_WORKTREE_ID": f"repo::{looked}"}
        looked, closed = looked / ".git", hidden
    else:
        closed = events.local_dir(project) / doctor.SCANNED
        closed.write_text("[]")
        looked = dispatch.worktrees_dir(project) / "lane_1.log"
        looked.parent.mkdir(parents=True, exist_ok=True)
        looked.write_text(f"token {GITHUB_TOKEN}\n")
    mode = stat.S_IMODE(closed.stat().st_mode)
    closed.chmod(0)
    try:
        report = doctor.diagnose(flag, environ, project)
    finally:
        closed.chmod(mode)
    (check,) = [check for check in report["checks"] if check["name"] == named and check["status"] != "OK"]
    assert check["status"] == status
    if unread == "scan memo":
        assert check["detail"].startswith(f"{looked} holds a secret-shaped string (GitHub token)")
    else:
        assert f"[Errno 13] Permission denied: '{looked}'" in check["detail"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root looks past every mode")
def test_a_launch_record_steward_cannot_read_is_named_by_each_check_it_feeds_none_passing_on_less(project):
    # Records steward cannot read are never no lanes (#421): each check that needs them says it cannot tell,
    # by the record's path and cause, and none passes on less. Whether the inbox needs Orca is unknown, and a
    # cwd under local/ may be a lane's. The scan needs no record (the next row).
    # A lane's own terminal check reads its own record, which it can.
    tree = dispatch.worktrees_dir(project) / "lane_1"
    tree.mkdir(parents=True)
    lanes.write_record(project, "lane_1", {"backend": "plain", "kind": "author", "worktree": str(tree)})
    lanes.write_record(project, "lane_2", {"backend": "plain", "kind": "author"})
    closed = lanes.record_path(project, "lane_2")
    closed.chmod(0)
    try:
        coordinator = doctor.diagnose(str(project), dict(os.environ), project)
        below = doctor.diagnose(str(project), dict(os.environ), events.local_dir(project))
        lane = doctor.diagnose(
            str(project), {**os.environ, **IN_ORCA, "ORCA_WORKTREE_ID": f"r::{tree}"}, tree
        )
    finally:
        closed.chmod(0o644)
    cause = f"[Errno 13] Permission denied: '{closed}'"
    assert {
        (check["name"], check["status"]) for check in coordinator["checks"] if cause in check["detail"]
    } == {
        ("lanes", "FAIL"),
        ("orca.reachable", "WARN"),
        ("lane.worktree", "WARN"),
        ("lane.tmp", "WARN"),
        ("backend", "WARN"),
        ("inbox", "FAIL"),
    }
    (role,) = [check for check in below["checks"] if check["name"] == "role"]
    assert role["status"] == "WARN" and cause in role["detail"], role
    (terminal,) = [check for check in lane["checks"] if check["name"] == "orca.in_terminal"]
    assert terminal["detail"] == f"yes (term_1 at {tree})"


@pytest.mark.parametrize("record", ["garbled", "missing", "claude's, then garbled"])
def test_a_lane_logs_escaped_secret_is_found_unless_its_record_says_claude_printed_it(project, record):
    # A Codex lane's log is JSON, whose escapes its scrub read (`_scanned`), and a lane log with no record
    # steward can use (garbled, planted, gone) may be a Codex lane's: so it is scanned as JSON too (#421).
    # ef44dbb scanned one whose record read as none as text alone, and missed the token. A Claude lane's is
    # text (test_secret's `test_doctor_reads_json_a_claude_lane_or_a_text_blob_quotes_as_it_is`), and the
    # memo never serves that scan once its record reads as none.
    if record != "missing":
        lanes.write_record(project, "lane_1", {"backend": "plain", "kind": "author", "agent": "claude"})
    log = dispatch.worktrees_dir(project) / "lane_1.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('{"text": "\\u0067' + GITHUB_TOKEN[1:] + '"}\n')

    def found():
        report = doctor.diagnose(str(project), dict(os.environ), project)
        held = f"{log} holds a secret-shaped string (GitHub token)"
        return any(check["detail"].startswith(held) for check in report["checks"])

    if record.startswith("claude"):
        assert not found()
    if record != "missing":
        lanes.record_path(project, "lane_1").write_text("{")
    assert found()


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
    # own path), could not be made; never one whose start has not launched its agent yet (`launched`).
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
        f"lane_01R is retired, but its agent's temporary directory {left} {then.format('lane_01R')}",
        f"lane_01S is stopped, its worktree removed, but its agent's temporary directory {tmp} "
        + then.format("lane_01S"),
    ]
    missing = [check["detail"] for check in report["checks"] if check["name"] == "lane.worktree"]
    assert [detail.split("'")[0] for detail in missing] == ["lane_01L"], missing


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
    link, shared = init.claude_memory(project, os.environ), project / "memory"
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


@pytest.mark.parametrize(
    "override",
    [
        "user settings",
        "cowork user settings",
        "a malformed user settings.json",
        "a user settings.json holding an array",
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
    monkeypatch.setattr(init, "MANAGED", tmp_path / "managed")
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
    link, shared = init.claude_memory(project, environ), project / "memory"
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
    if os.geteuid() == 0:
        return  # root looks past every mode
    broken.chmod(0)  # a clone steward cannot look at is named, never read as none: ef44dbb skipped it (#421)
    try:
        unread = orca_repos()
    finally:
        broken.chmod(0o755)
    denied = f"[Errno 13] Permission denied: '{broken / '.git'}'"
    assert unread == [("WARN", f"steward cannot look for the repos' clones: {denied}")]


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
    f"this Orca answers in a shape steward does not read (it reads {orca.READS}'s), so `lane start` refuses "
    "too; run that orca-ide, or a steward that reads this one"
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
