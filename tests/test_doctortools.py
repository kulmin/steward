import json
import os
import resource
import shutil
from pathlib import Path

import doctorfixtures
import pytest
from doctorfixtures import FIXTURE_RUN, blocked, in_orca, orca_path
from faketools import FIXTURES, ORCA_FAKES
from lanefixtures import git
from systemfixtures import needs, write_script
from wording import STEP

from steward import doctor, gitrun, orca, safefiles
from steward.refusals import RESTORE

# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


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
    assert gitrun.git("--version", cwd=Path("/")).startswith("git version ")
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
    # A link planted there is steward's own refusal, which names its own remedy (`safefiles.planted`).
    (local / "orca.lock").symlink_to(STEP)
    status, detail = orca_project("orca")
    (local / "orca.lock").unlink()
    assert (status, detail) == (
        "WARN",
        f"{local / 'orca.lock'} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to:"
        f" {STEP}",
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
    shows = f"run `steward init '{project}'`, which shows them"
    assert hidden == ("WARN", f"{lib} hides its lane worktrees in Orca; {shows}")
    assert refused[0] == "WARN" and f"Not a valid git repository: {broken}" in refused[1]
    assert orca_repos()[:2] == [("OK", str(app)), hidden]
    calls = [
        json.loads(line)["argv"] for line in (tmp_path / "orca" / "calls.jsonl").read_text().splitlines()
    ]
    assert [argv[3] for argv in calls if argv[:2] == ["repo", "set"]] == [f"path:{app}"]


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
