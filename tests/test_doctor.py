import json
import os
import time

import pytest
from helpers import ORCA_FAKES, steward, write_script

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
    monkeypatch.setenv("STEWARD_ORCA_TIMEOUT", "0.5")
    started = time.monotonic()
    result = steward("doctor", "--json", "--project", str(project))
    assert time.monotonic() - started < 5
    assert json.loads(result.stdout)["orca"]["reachable"] is reachable


def test_an_unreachable_orca_fails_doctor_only_when_dispatch_needs_it(project):
    in_orca = doctor.diagnose(str(project), {**os.environ, **IN_ORCA}, project)
    assert in_orca["backend"]["chosen"] == "orca"
    assert not in_orca["ok"]
    assert doctor.diagnose(str(project), dict(os.environ), project)["ok"]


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


@pytest.mark.parametrize(
    ("configured", "environ", "chosen"),
    [("auto", IN_ORCA, "orca"), ("auto", {}, "plain"), ("plain", IN_ORCA, "plain")],
    ids=["auto-in-orca", "auto-outside-orca", "plain-in-orca"],
)
def test_backend(project, configured, environ, chosen):
    toml = project / "project.toml"
    toml.write_text(toml.read_text().replace('backend = "auto"', f'backend = "{configured}"'))
    assert doctor.diagnose(str(project), {**os.environ, **environ}, project)["backend"]["chosen"] == chosen
