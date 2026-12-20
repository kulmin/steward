import json
import os
import shutil
import subprocess
from pathlib import Path

import doctorfixtures
import pytest
from faketools import DEEP, NO_ORCA
from helpers import steward
from lanefixtures import GIT_ENV, git
from wording import GITHUB_TOKEN, STEP, WITHHELD

from steward import doctor, doctorsetup, environment, init, move
from steward.config import load
from steward.memory import claude_memory
from steward.project import registry_path

# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


def remedy(root):
    """Doctor's remedy for a remote of the root repository, in words: git writes a config through a link, a
    `.git` file or a `commondir`, which a lane may have made, so no command it prints is safe (#169)."""
    return (
        f"remove that remote's section from the git config of {root} by hand, after checking that git does "
        "not reach its git directory or config through a link"
    )


def moved(project, reachable, **environ):
    return doctorsetup.moved(load(project), {**os.environ, **environ}, reachable)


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


def test_doctor_names_init_at_the_root_for_a_root_that_is_no_git_repository(project):
    shutil.rmtree(project / ".git")
    assert doctorsetup.root_repo(project) == (
        "WARN",
        "not a git repository of its own, so Orca cannot host the coordinator here; "
        f"run `steward init '{project}'`",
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
