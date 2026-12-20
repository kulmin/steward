"""The root and its clones in Orca, as init and a lane's start register them (`orcarepos`): each clone Orca
lacks added once and set to show its lane worktrees, a clone named by its project and repo and the root by its
primary repo unless the owner or another root named it, and a refusal of Orca's printed with a secret in it
withheld."""

import concurrent.futures
import contextlib
import json
import os
import socket
from pathlib import Path

import orcafixtures
import pytest
from faketools import ORCA_FAKES
from helpers import steward
from initfixtures import origin
from lanefixtures import git
from orcafixtures import commands, flag, orca_calls, raw
from systemfixtures import write_script

from steward import orcarepos, orcaworkers

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def test_init_registers_the_root_and_each_clone_orca_lacks_and_needs_no_orca(tmp_path, fake_bin, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    repos = "".join(f'[[repos]]\nname = "{name}"\nslug = "o/{name}"\n\n' for name in ("app", "lib", "docs"))
    (root / "project.toml").write_text(repos)
    for name in ("app", "lib"):  # docs is not cloned on this machine yet: init clones it, then registers it
        git("init", "--quiet", str(root / "src" / name), cwd=root)
    origin(tmp_path, monkeypatch, "docs")
    terminal = {
        "ORCA_TERMINAL_HANDLE": "term_1",
        "ORCA_PANE_KEY": "pane_1",
        "ORCA_WORKTREE_ID": f"repo::{root}",
    }
    for name, value in terminal.items():  # the coordinator's Orca terminal
        monkeypatch.setenv(name, value)
    assert steward("init", str(root), cwd=root).returncode == 0  # Orca does not answer

    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / "orca"))
    # Orca holds lib by another name of it, a link's, and is asked about it by that name.
    (tmp_path / "linked").symlink_to(root)
    monkeypatch.setenv("FAKE_ORCA_REPOS", json.dumps([str(tmp_path / "linked" / "src" / "lib")]))
    first, again = steward("init", str(root), cwd=root), steward("init", str(root), cwd=root)
    assert first.returncode == again.returncode == 0, first.stderr + again.stderr
    # Init, the owner's setup step, is the one command that sets a clone Orca had, and says so.
    assert f"set to show its lane worktrees in Orca: {root / 'src' / 'lib'}" in first.stdout
    lines = (tmp_path / "orca" / "calls.jsonl").read_text().splitlines()
    calls = [json.loads(line)["argv"] for line in lines]
    assert [argv[3] for argv in calls if argv[:2] == ["repo", "add"]] == [
        str(root),
        str(root / "src" / "app"),
        str(root / "src" / "docs"),
    ]
    # Each clone, also the one Orca had, shows the lane worktrees steward makes under the root; the root not.
    assert [argv[3] for argv in calls if argv[:2] == ["repo", "set"]] == [
        f"path:{root / 'src' / 'app'}",
        f"path:{tmp_path / 'linked' / 'src' / 'lib'}",
        f"path:{root / 'src' / 'docs'}",
    ]


def coordinators_icon(label):
    return {"repoIcon": {"type": "image", "source": "github", "label": label}}


@pytest.mark.parametrize(
    ("given", "named"),
    [
        ({}, "o/app coordinator"),
        ({"root": coordinators_icon("o/old coordinator")}, "o/app coordinator"),
        ({"slug": f"o/{'a' * 98}"}, f"o/{'a' * 66} coordinator"),  # Orca keeps 80 characters
        ({"root": {"repoIcon": {"type": "emoji", "emoji": "x"}}}, None),
        ({"root": {"repoIcon": None}}, None),
        ({"root": {"upstream": {"owner": "o", "repo": "own"}}}, None),
        ({"other": coordinators_icon("o/app coordinator")}, None),
        ({"other": coordinators_icon("O/App coordinator")}, None),
        ({"mode": 0o777}, None),
        ({"transports": [{"kind": "unix", "endpoint": "/x\0/y"}]}, None),
    ],
    ids=[
        "none-yet",
        "its-primary-repo-changed",
        "a-slug-too-long-for-orca",
        "the-owners",
        "the-owner-reset-it",
        "the-owners-identity",
        "another-root-has-it",
        "another-root-has-it-in-another-case",
        "others-may-write-beside-the-socket",
        "an-endpoint-that-is-no-path",
    ],
)
def test_init_names_the_root_in_orca_by_its_primary_repo_unless_the_owner_or_another_root_did(
    tmp_path, fake_bin, monkeypatch, given, named
):
    # Orca groups repos by that name, so a project's coordinators on two machines share one heading (#592)
    root, other = tmp_path / "project", tmp_path / "other"
    git("init", "--quiet", str(other), cwd=tmp_path)
    root.mkdir()
    slugs = {"ops": "o/ops", "app": given.get("slug", "o/app")}
    repos = [f'[[repos]]\nname = "{name}"\nslug = "{slug}"\n' for name, slug in slugs.items()]
    (root / "project.toml").write_text(f'{repos[0]}role = "ops"\n\n{repos[1]}')
    for name in ("ops", "app"):
        git("init", "--quiet", str(root / "src" / name), cwd=root)
    runtime = Path(os.environ["TMUX_TMPDIR"])  # a short path, as a socket's is bounded
    runtime.chmod(given.get("mode", 0o700))
    for name, value in {
        "ORCA_TERMINAL_HANDLE": "term_1",
        "ORCA_PANE_KEY": "pane_1",
        "ORCA_WORKTREE_ID": f"repo::{root}",
        "ORCA_USER_DATA_PATH": runtime,
        "FAKE_ORCA_STATE": tmp_path / "orca",
        "FAKE_ORCA_REPOS": json.dumps([str(root), str(other)]),
    }.items():
        monkeypatch.setenv(name, str(value))
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    ids = {"root": str(root).encode().hex(), "other": str(other).encode().hex()}
    (tmp_path / "orca").mkdir()
    state = {"fields": {ident: given.get(which, {}) for which, ident in ids.items()}}
    (tmp_path / "orca" / "state.json").write_text(json.dumps(state))
    transport = {"kind": "unix", "endpoint": str(runtime / "orca.sock")}
    written = {"authToken": "t", "transports": [transport, *given.get("transports", [])]}
    (runtime / "orca-runtime.json").write_text(json.dumps(written))
    asked = []
    with (
        socket.socket(socket.AF_UNIX) as server,
        concurrent.futures.ThreadPoolExecutor() as pool,
    ):
        server.bind(transport["endpoint"])
        server.listen()
        server.settimeout(0.1)
        running = pool.submit(steward, "init", str(root), cwd=root)
        while not running.done():
            with contextlib.suppress(TimeoutError):
                connection, _ = server.accept()
                with connection, connection.makefile() as lines:
                    asked.append(json.loads(lines.readline()))
                    connection.sendall(b"{}\n")
    assert running.result().returncode == 0, running.result().stderr
    icon = {"type": "image", "source": "github", "src": "https://github.com/o.png?size=64", "label": named}
    params = {"repo": f"id:{ids['root']}", "updates": {"repoIcon": icon}}
    request = {"id": "steward", "authToken": "t", "method": "repo.update", "params": params}
    assert asked == ([request] if named else [])


def test_init_prints_a_refusal_of_orcas_withheld_with_its_own_words(tmp_path, fake_bin, monkeypatch):
    # What Orca said is its text, so a key in it is withheld and steward's words stay (#186).
    root = tmp_path / "project"
    for name, value in {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "pane_1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ORCA_WORKTREE_ID", f"repo::{root}")
    key = "AIza" + "b" * 35
    refused = json.dumps(
        {"id": "x", "ok": False, "error": {"code": "internal_error", "message": f"no {key}"}}
    )
    fake = f"case \"$1 $2\" in 'repo add') echo '{refused}'; exit 1;; esac\n{ORCA_FAKES['stateful']}"
    write_script(fake_bin / "orca-ide", fake)
    monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / "orca"))
    root.mkdir()
    result = steward("init", str(root), cwd=root)
    withheld = "steward withheld what it did not write, which holds a secret-shaped string (Google API key)"
    assert result.returncode == 1 and key not in result.stdout + result.stderr
    assert result.stderr.startswith(f"steward init: {withheld}: repo add"), result.stderr


def test_two_starts_at_once_add_the_repo_and_bind_a_run_only_once(lab, monkeypatch, isolated_env):
    # Each start checks Orca before it creates: were the two checks not one after the other, both would see
    # nothing, Orca would add the clone twice, and the second `run-create` would rebind the coordinator,
    # stranding the first lane's messages in a Run the coordinator no longer reads. The lock that orders them
    # is the project's, under its root (#59).
    monkeypatch.setenv("FAKE_ORCA_OVERLAP", "1")

    def start():  # what a `lane start` creates in Orca, in its order, and whether it bound the Run
        orcarepos.ensure_repo(dict(os.environ), lab.root, lab.source)
        return orcaworkers.ensure_run(dict(os.environ), lab.root, "steward project")

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        started = [pool.submit(start) for _ in range(2)]
    assert sorted(each.result() for each in started) == [("run_test", False), ("run_test", True)]
    order = commands(lab)
    assert order.count("repo add") == order.count("repo set") == order.count("orchestration run-create") == 1
    assert not (isolated_env / ".local").exists() and not (isolated_env / ".cache").exists()


@pytest.mark.parametrize("case", ["new", "old default", "owner's", "refused", "root"])
def test_orca_names_a_clone_by_its_project_and_repo_once_and_keeps_the_owners_name(lab, monkeypatch, case):
    # Orca names a repo by its folder alone, which every project's `app` shares (#443). Steward names a clone
    # it adds, and one it added before, still under that name, `<project>/<repo>`, once; the owner's own name
    # stays, and so does the root's. A refused rename still registers the clone and shows its worktrees, and
    # the next check tries again.
    path = lab.root if case == "root" else lab.source
    if case in ("old default", "owner's"):
        monkeypatch.setenv("FAKE_ORCA_REPOS", json.dumps([str(path)]))
    if case == "owner's":
        (repo,) = raw("repo", "list")["repos"]
        raw("project", "setup-update", "--setup", repo["id"], "--display-name", "mine")
    if case == "refused":
        monkeypatch.setenv("FAKE_ORCA_FAILS", "project setup-update")
    for _ in range(2):
        orcarepos.ensure_repo(dict(os.environ), lab.root, path)
    (repo,) = raw("repo", "list")["repos"]
    names = {"owner's": "mine", "refused": "app", "root": lab.root.name}
    assert repo["displayName"] == names.get(case, f"{lab.root.name}/app")
    if case == "refused":
        assert repo["externalWorktreeVisibility"] == "show"
    assert commands(lab).count("project setup-update") == {"refused": 2, "root": 0}.get(case, 1)


def test_a_lane_start_registers_a_clone_orca_lacks_once_shown_and_waits_until_orca_found_the_tree(
    lab, monkeypatch
):
    # The lab's repo was added to project.toml after `steward init`, so Orca does not have its clone yet. Orca
    # hides a repo's worktrees it did not make until the repo shows them, and finds a new one only when it
    # rescans, refusing `worker-start` on it until then. A clone Orca has keeps the owner's setting, even
    # `hide`.
    monkeypatch.setenv("FAKE_ORCA_AWAIT", "scan")  # found only once steward was refused it (#431)
    lab.started("--kind", "investigate")
    raw("repo", "set", "--repo", f"path:{lab.source}", "--external-worktree-visibility", "hide")
    lab.started("--kind", "investigate")
    argvs = [call["argv"] for call in orca_calls(lab)]
    assert [flag(argv, "--path") for argv in argvs if argv[:2] == ["repo", "add"]] == [str(lab.source)]
    shown = [argv for argv in argvs if argv[:2] == ["repo", "set"]]
    assert [(flag(argv, "--repo"), flag(argv, "--external-worktree-visibility")) for argv in shown] == [
        (f"path:{lab.source}", "show"),
        (f"path:{lab.source}", "hide"),
    ]
