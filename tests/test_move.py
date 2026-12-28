"""A root's move on this machine (`move`), then `steward init` at the new path: Claude's directories of the
old path moved whole or not at all, never under a process that works in the root (`process.inside`), the
Syncthing folders the handoff paused resumed, a move that cannot finish refused before any change, and a
rename only of case, or an old name that still opens the root, taken for a move."""

import os
import shutil
import subprocess
import sys

import pytest
from faketools import NO_ORCA
from helpers import CHECKOUT, steward
from systemfixtures import folds, write_script

from steward import config, doctorsetup, init, move, process, project, samefile
from steward.memory import claude_memory
from steward.project import registered


@pytest.mark.parametrize("refusal", ["there", "working"])
def test_init_at_a_moved_roots_path_moves_claudes_directory_whole_never_into_one_there_or_under_a_process(
    tmp_path, refusal
):
    # Claude's project directory of the path the root moved from, its sessions and its link to the old
    # memory/, moves by one rename or not at all: never into one at the new path, which would merge them, nor
    # while another process works in the root, as a Claude session started at the old path writes there still
    root, old = tmp_path / "project", tmp_path / "was"  # two names on a disk that folds case too
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(old))
    gone, new = (claude_memory(at, os.environ).parent for at in (old, root))
    gone.mkdir(parents=True)
    (gone / "memory").symlink_to(old / "memory")
    (gone / "session.jsonl").write_text("a session\n")
    blocker = None
    if refusal == "there":  # as init left it at the new path
        said = f"Claude's project directory {new} is there already"
    else:
        shutil.rmtree(new)
        blocker = subprocess.Popen(["sleep", "60"], cwd=root / "drop")
        said = f"process {blocker.pid} (sleep 60) works in {root}"
    try:
        refused = steward("init", str(root))
        assert refused.returncode == 1 and said in refused.stderr
        assert (gone / "session.jsonl").is_file()
    finally:
        if blocker:
            blocker.terminate()
            blocker.wait()
    if refusal == "there":
        shutil.rmtree(new)
    moved = steward("init", str(root))
    assert moved.returncode == 0, moved.stderr
    assert f"moved: {gone} to {new}\n" in moved.stdout
    assert not os.path.lexists(gone) and (new / "session.jsonl").is_file()
    assert samefile.same(new / "memory", root / "memory")


def moved_root(tmp_path, old="was", new="project"):
    """A root at `new`, as init left it, whose `moved-from` names `old`, and Claude's directory of `old`, with
    a session and a dangling link to the old memory/, where the keys differ (returned with that of `new`)."""
    root, previous = tmp_path / new, tmp_path / old
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(previous))
    gone, key = (claude_memory(at, os.environ).parent for at in (previous, root))
    if gone != key:
        shutil.rmtree(key)
    gone.mkdir(parents=True, exist_ok=True)
    (gone / "memory").unlink(missing_ok=True)
    (gone / "memory").symlink_to(previous / "memory")
    (gone / "session.jsonl").write_text("a session\n")
    return root, previous, gone, key


@pytest.mark.parametrize("launcher", ["session", "shell"])
def test_init_at_a_moved_root_refuses_a_session_that_runs_it_but_never_the_shell_that_ran_it(
    tmp_path, launcher
):
    # A Claude session keeps its cwd through the `mv` and runs init through its Bash tool: it is the process
    # the check exists for. The shell init runs in is no session, so it alone is exempt.
    root, _, gone, key = moved_root(tmp_path)
    tool = CHECKOUT / "bin" / "steward"
    if launcher == "session":
        wrapper = "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)"
        argv = [sys.executable, "-c", wrapper, tool, "init"]
    else:
        argv = ["sh", "-c", f"'{tool}' init; exit $?"]  # no exec of the last command
    done = subprocess.run(argv, cwd=root, capture_output=True, text=True)
    if launcher == "session":
        # named by what it runs: a framework Python on macOS runs on as another binary than `sys.executable`
        assert done.returncode == 1 and f" -c {wrapper}" in done.stderr
        assert (gone / "session.jsonl").is_file() and not key.exists()
    else:
        assert done.returncode == 0, done.stderr
        assert (key / "session.jsonl").is_file() and not gone.exists()


def test_init_off_linux_names_each_process_in_a_moved_root_but_its_own_and_what_ran_it(
    tmp_path, monkeypatch, fake_bin
):
    # #627: on a Mac, a Claude session's Bash tool runs init through a shell, all three in the root, beside a
    # process of another's there. lsof and ps tell it all, faked here, on no real Mac: init names the session
    # and the other, never itself or the shell, and says what it looked at above itself.
    root, _, gone, _ = moved_root(tmp_path)
    shell, session, other = 99991, 99992, 99993
    at = samefile.real(root)
    rows = "".join(f"p{pid}\nfcwd\nn{at}\n" for pid in (os.getpid(), shell, session, other))
    write_script(fake_bin / "lsof", f"cat <<'ROWS'\n{rows}ROWS")
    table = {
        f"-o ppid= -p {shell}": session,
        f"-ww -o command= -p {shell}": "-zsh",
        f"-ww -o command= -p {session}": "claude --resume",
        f"-ww -o command= -p {other}": "sleep 60",
    }
    cases = "".join(f'"{args}") echo "{said}" ;;\n' for args, said in table.items())
    write_script(fake_bin / "ps", f'case "$*" in\n{cases}*) exec {shutil.which("ps")} "$@" ;;\nesac')
    monkeypatch.setattr(os, "getppid", lambda: shell)
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(project.ProjectError) as refused:
        init.init(root, dict(os.environ))
    said = str(refused.value)
    named = f"process {session} (claude --resume) and process {other} (sleep 60) work in "
    assert said.startswith(named), said
    assert f"its parent first: {shell} (-zsh), {session} (claude --resume))" in said, said
    assert (gone / "session.jsonl").is_file()


def test_init_refuses_with_a_step_when_it_cannot_list_the_processes_in_a_moved_root(tmp_path, monkeypatch):
    root, _, gone, _ = moved_root(tmp_path)

    def unlisted(top):
        raise process.Unlisted("lsof cannot run")

    monkeypatch.setattr(process, "inside", unlisted)
    with pytest.raises(project.ProjectError, match="make that list work"):
        init.init(root, dict(os.environ))
    assert (gone / "session.jsonl").is_file()


@pytest.mark.parametrize("lsof", ["lists", "exits non-zero", "empty", "absent"])
def test_the_process_check_reads_lsof_off_linux_and_never_takes_a_failed_list_for_none(
    tmp_path, monkeypatch, fake_bin, lsof
):
    # macOS has no /proc. A check that cannot run must not pass as "nothing runs there".
    root = tmp_path / "root"
    (root / "drop").mkdir(parents=True)
    other = subprocess.Popen(["sleep", "60"], cwd=root / "drop")
    rows = f"p{os.getpid()}\nfcwd\nn/\np{other.pid}\nfcwd\nn{root / 'drop'}\n"
    if lsof == "lists":  # lsof lists itself too, as run from the root as init's caller is
        monkeypatch.chdir(root)
        itself = "printf 'p%s\\nfcwd\\nn%s\\n' $$ \"$PWD\""
        write_script(fake_bin / "lsof", f"printf '{rows}'\n{itself}")
    elif lsof == "exits non-zero":  # its rows say this process is listed, so only the status tells
        write_script(fake_bin / "lsof", f"printf '{rows}'\necho no such thing >&2\nexit 1")
    elif lsof == "empty":
        write_script(fake_bin / "lsof", "exit 0")
    else:
        monkeypatch.setenv("PATH", str(fake_bin))
    monkeypatch.setattr(process.sys, "platform", "darwin")
    try:
        if lsof == "lists":
            assert process.inside(str(root))[0] == [(other.pid, "sleep 60")]
        else:
            with pytest.raises(process.Unlisted):
                process.inside(str(root))
    finally:
        other.terminate()
        other.wait()


def test_init_where_the_old_and_new_paths_share_claudes_key_renames_nothing_and_links_the_memory(tmp_path):
    # `my_project` and `my-project` have one slug: there is nothing to rename, nothing to refuse and no
    # leftover, and the link init made at the old path still has to lead to the root's memory/.
    root, _, gone, key = moved_root(tmp_path, "my_project", "my-project")
    assert gone == key
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "moved:" not in done.stdout and (key / "session.jsonl").is_file()
    assert samefile.same(key / "memory", root / "memory")
    assert doctorsetup.moved(config.load(root), {**os.environ, **NO_ORCA}, False)[0][0] == "OK"


def test_a_move_that_never_came_is_none_and_init_there_resumes_syncthing_and_forgets_it(tmp_path, shared):
    # `handoff --here`, then no `mv`: the record names the root itself, so nothing moved; init resumes what
    # the handoff paused, and leaves the root's registration and its own git directories alone. The record
    # goes, also where a folder stays paused, or no update of steward would run here again (#902).
    root = tmp_path / "project"
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(root))
    (root / "local" / move.PAUSED).write_text("projects\nkept")
    shared.folders[0]["paused"] = True
    shared.folders.append({"id": "kept", "path": str(tmp_path), "type": "sendreceive", "paused": True})
    assert move.under_way(root)
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "abandoned: the move" in done.stdout and not move.under_way(root)
    assert "unregistered" not in done.stdout and registered(os.environ) == [root]
    assert "resumed: Syncthing folders projects" in done.stdout
    assert shared.folders[0]["paused"] is False and move.paused(root) == ["kept"]


def test_init_keeps_a_folder_paused_that_would_send_what_the_block_excludes(isolated_env, shared):
    # Moved into a folder inside ~/Projects, which never reads ~/Projects/.stignore: resuming it would send
    # the root's local/ and its clones to that folder's peers, whatever `_synced` wrote.
    other = isolated_env / "Projects" / "Other"
    root = other / "Moved"
    assert steward("init", "--new", str(root)).returncode == 0
    (root / "local" / move.PAUSED).write_text("projects\nother")
    shared.folders[0]["paused"] = True
    inner = {"id": "other", "path": str(other), "type": "sendreceive", "paused": True}
    shared.folders.append(inner)
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "resumed: Syncthing folders projects" in done.stdout
    assert f"todo: Syncthing folder other stays paused: it holds {root}" in done.stdout
    assert shared.folders[0]["paused"] is False and inner["paused"] is True
    assert (root / "local" / move.PAUSED).read_text() == "other"
    # The step init printed: a line in that folder's own .stignore excluding the root
    (other / ".stignore").write_text("/Moved/\n")  # with a slash at its end, all below it
    done = steward("init", str(root))
    assert done.returncode == 0 and "resumed: Syncthing folders other" in done.stdout
    assert inner["paused"] is False and not (root / "local" / move.PAUSED).exists()


def test_init_with_syncthing_down_keeps_the_pause_and_says_so(isolated_env, shared):
    root = isolated_env / "Projects" / "project"
    assert steward("init", "--new", str(root)).returncode == 0
    (root / "local" / move.PAUSED).write_text("projects")
    shared.folders[0]["paused"] = True
    shared.configure(isolated_env, "127.0.0.1:1")  # no Syncthing answers there
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "todo: Syncthing folders stay paused for the move; start Syncthing" in done.stdout
    assert (root / "local" / move.PAUSED).read_text() == "projects"


def test_init_names_the_step_when_a_folder_it_resumed_does_not_finish_its_scan(isolated_env, shared):
    root = isolated_env / "Projects" / "project"
    assert steward("init", "--new", str(root)).returncode == 0
    (root / "local" / move.PAUSED).write_text("projects")
    shared.folders[0]["paused"] = True
    shared.scan_fails = True
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "todo: Syncthing did not finish scanning folder projects" in done.stdout
    assert "run `steward resume`" in done.stdout
    assert shared.folders[0]["paused"] is False and not (root / "local" / move.PAUSED).exists()


@pytest.mark.parametrize(
    "was, new, said",
    [
        ("Projects/foo", "Elsewhere/Foo", "is not under"),  # out of ~/Projects
        (
            "Projects/foo",
            "Projects/held/Foo",
            "does not reach",
        ),  # inside another project, where the scan stops
        ("Elsewhere/foo", "Projects/held/Foo", "does not reach"),  # and into one from outside
    ],
)
def test_init_refuses_a_move_that_cannot_finish_before_it_changes_anything(isolated_env, was, new, said):
    # Refused once the Claude directories moved, the old path would be left in the block, with no step
    (isolated_env / "Projects" / "held").mkdir(parents=True)
    (isolated_env / "Projects" / "held" / "project.toml").touch()
    old, root = isolated_env / was, isolated_env / new
    assert steward("init", "--new", str(old)).returncode == 0
    (old / "local" / move.MOVED).write_text(str(old))
    root.parent.mkdir(parents=True, exist_ok=True)
    gone = claude_memory(old, os.environ).parent
    os.rename(old, root)
    done = steward("init", str(root))
    assert done.returncode == 1 and said in done.stderr
    assert gone.is_dir() and old in registered(os.environ) and root not in registered(os.environ)


def test_a_root_whose_old_name_still_opens_it_moved(tmp_path):
    # As a filesystem that folds case opens a root by its old name: a link does the same on any other.
    root, old = tmp_path / "Project", tmp_path / "project"
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(old))
    if not folds(tmp_path):
        old.symlink_to(root)
    assert move.moved_from(root) == old


@pytest.mark.folding
def test_a_case_only_rename_on_a_filesystem_that_folds_case_is_a_move(tmp_path, folding):
    # Linux's rename between two names of one directory there is a no-op, so the record names the other case
    # (APFS's does rename): the directory answers to both names, and one directory holds both Claude keys.
    root, old = tmp_path / "project", tmp_path / "Project"
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(old))
    (claude_memory(old, os.environ).parent / "session.jsonl").write_text("a session\n")
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "moved:" not in done.stdout and registered(os.environ) == [root]
    assert (claude_memory(root, os.environ).parent / "session.jsonl").is_file()
    assert doctorsetup.moved(config.load(root), {**os.environ, **NO_ORCA}, False) == [
        ("OK", f"{root} moved from {old}; nothing here leads there")
    ]
