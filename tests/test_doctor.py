import json
import os
from pathlib import Path

import doctorfixtures
import pytest
from doctorfixtures import IN_ORCA, READS, in_orca, orca_path
from faketools import DEEP, HANG, ORCA_FAKES
from helpers import steward
from lanefixtures import git
from systemfixtures import write_script
from wording import GITHUB_TOKEN, WITHHELD

from steward import claudedialogs, doctor, environment, eventread, events, lanerecord, orca

# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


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
    # Half the time the hanging fake sleeps: a doctor that waits on it with no timeout runs past this bound
    # however fast the runner is, and one that gives up at its own timeout runs far inside it however slow.
    result = steward("doctor", "--json", "--project", str(project), timeout=HANG / 2)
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
    lanerecord.write_record(project, "lane_1", {"backend": "plain", "kind": "author"})
    cwd = (project / where).resolve()
    cwd.mkdir(parents=True, exist_ok=True)
    environ = {**os.environ, **environ}
    report = doctor.diagnose(str(project), environ, cwd)
    line = next(check for check in report["checks"] if check["name"] == "role")
    assert (report["role"], line["detail"]) == (
        role,
        f"{role} ({''.join(environment.role(environ, cwd, project, lanerecord.records(project))[2])})",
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
    lanerecord.write_record(project, "lane_01O", {"backend": started, "kind": "author", "run": "run_x"})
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
        lanerecord.write_record(project, lane, record)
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


@pytest.mark.parametrize("state", ["clean", "a conflict copy"])
def test_doctor_fails_on_a_conflict_copy_of_a_log_day_file(project, state):
    # Two machines that append to one day file before Syncthing reconciles them leave a copy beside it, whose
    # events no view reads; the coordinator, who runs doctor each wake, learns it there, not at resume (#496)
    events.append(project, "note", actor="root", data={"text": "x"}, environ=os.environ)
    (day,) = eventread.log_files(project)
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
        lanerecord.write_record(project, lane, record)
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
            ("OK", ok) if accepted is True else ("FAIL", claudedialogs.bypass_unaccepted(environ))
        ]
    assert [path.exists() and path.read_bytes() for path in files] == before
