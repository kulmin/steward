import json
import os
import time

import pytest
from helpers import FIXTURES, ORCA_FAKES, steward, write_script
from lanefixtures import git

from steward import doctor

IN_ORCA = {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "pane_1"}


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
        "reason": "dispatch.backend = auto, not in an Orca terminal",
    }


def test_doctor_fails_with_exit_1_when_no_project_resolves(tmp_path):
    result = steward("doctor", cwd=tmp_path)
    assert result.returncode == 1
    assert any(line.startswith("FAIL  project") for line in result.stdout.splitlines())


@pytest.mark.parametrize(
    ("fake", "cli_command", "reachable"),
    [("answers", None, True), ("fails", None, False), ("hangs", None, False), ("answers", "my-orca", True)],
    ids=["answers", "fails", "hangs", "ORCA_CLI_COMMAND"],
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
    ],
    ids=["orca-at-root", "orca-in-src", "lane-in-src", "lane-outside", "orca-outside"],
)
def test_role(project, environ, where, role):
    cwd = (project / where).resolve()
    cwd.mkdir(parents=True, exist_ok=True)
    assert doctor.diagnose(str(project), {**os.environ, **environ}, cwd)["role"] == role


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
    # `auto` reads the terminal, never reachability; an unreachable chosen Orca fails, and only then.
    write_script(fake_bin / "orca-ide", ORCA_FAKES[fake])
    toml = project / "project.toml"
    toml.write_text(toml.read_text().replace('backend = "auto"', f'backend = "{configured}"'))
    report = doctor.diagnose(str(project), {**os.environ, **(IN_ORCA if terminal else {})}, project)
    chosen = configured if configured != "auto" else "orca" if terminal else "plain"
    checks = {check["name"]: check for check in report["checks"]}
    assert report["backend"]["chosen"] == chosen
    refuses = chosen == "orca" and fake == "fails"
    assert (checks["backend"]["status"], report["ok"]) == (("FAIL", False) if refuses else ("OK", True))
    assert ("`lane start` refuses" in checks["backend"]["detail"]) is refuses
    assert report["backend"]["reason"] in checks["backend"]["detail"]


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
    report = doctor.diagnose(str(project), {**os.environ, **IN_ORCA}, project)
    (contract,) = [check for check in report["checks"] if check["name"] == "orca.contract"]
    assert contract["status"] == status
    assert f".{field} is missing" in contract["detail"] if field else "unchecked" in contract["detail"]


def test_doctor_registers_a_clone_orca_lacks_and_warns_when_orca_refuses_one(
    project, fake_bin, tmp_path, monkeypatch
):
    (project / "project.toml").write_text(
        '[[repos]]\nname = "app"\nslug = "o/app"\n\n[[repos]]\nname = "broken"\nslug = "o/broken"\n'
    )
    app, broken = project / "src" / "app", project / "src" / "broken"
    git("init", "--quiet", str(app), cwd=project)
    (broken / ".git").mkdir(parents=True)  # a clone that is no git repository, which Orca refuses

    def orca_repos():
        report = doctor.diagnose(str(project), dict(os.environ), project)
        assert report["ok"]
        checks = report["checks"]
        return [(check["status"], check["detail"]) for check in checks if check["name"] == "orca.repo"]

    assert orca_repos() == []  # Orca does not answer
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / "orca"))
    (added, refused) = orca_repos()
    assert added == ("OK", f"{app}, registered now")
    assert refused[0] == "WARN" and f"Not a valid git repository: {broken}" in refused[1]
    assert orca_repos()[0] == ("OK", str(app))


@pytest.mark.parametrize(
    ("run", "status", "detail"),
    [
        ({"run": {"id": "run_1"}}, "OK", "run_1 bound"),
        ({"run": None}, "OK", "`lane start` creates and binds one"),
        ({}, "FAIL", "result.run is missing"),  # never read as unbound, which would create a Run every start
        (None, "FAIL", "stable_pane_required"),
    ],
    ids=["bound", "unbound", "malformed", "refused"],
)
def test_doctor_tells_whether_lane_start_has_a_run(project, fake_bin, tmp_path, run, status, detail):
    answer, workers = tmp_path / "run-current.json", FIXTURES / "orca" / "worker-list.json"
    error = {"code": "stable_pane_required", "message": "The caller has no stable pane."}
    answer.write_text(
        json.dumps({"ok": True, "result": run} if run is not None else {"ok": False, "error": error})
    )
    write_script(
        fake_bin / "orca-ide", f'case "$*" in *run-current*) cat "{answer}";; *) cat "{workers}";; esac'
    )
    report = doctor.diagnose(str(project), {**os.environ, **IN_ORCA}, project)
    (checked,) = [check for check in report["checks"] if check["name"] == "orca.run"]
    assert checked["status"] == status and detail in checked["detail"]
