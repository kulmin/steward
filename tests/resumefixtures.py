"""What the tests of `steward resume` and `steward watch tool` share: the lab, whose root a second root under
the test's `~/Projects` syncs from (`taker`), local bare origins for the project's repo and the tool's, and
the fake Syncthing REST API on loopback (`fakesyncthing.FakeSyncthing`). Each test file binds the fixtures it
takes."""

import json
import shutil
import subprocess

import pytest
from fakesyncthing import FakeSyncthing
from handofffixtures import UNTIL_TOLD
from helpers import CHECKOUT
from lanefixtures import build, git
from leasefixtures import commit, host
from rootfixtures import SAMPLES
from systemfixtures import write_script

from steward import cache, cli, dispatch, lease, park, resumelease
from steward import renewal as renewal_module

TAKER = "taker"  # the second machine's host id
AGAIN = "; `steward resume` again is safe"
HELD = "; this host holds the lease now (epoch 2): correct that on this machine"  # once it is taken


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made, isolated_env):
    """The lab's root, holding the lease at epoch 1, and the tool's checkout at
    `~/Projects/steward/src/steward`, listed by that project, a clean clone of its own origin whose `install`
    records each run in `installs`. `taker` is the second machine's root, `~/Projects/project`: what syncs of
    the lab's root, without its `local/` and its clones, with a host id of its own (`sync`). The fake
    Syncthing's folder is `~/Projects`."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    lab.projects = isolated_env / "Projects"
    lab.tool = lab.projects / "steward" / "src" / "steward"
    lab.tool.parent.mkdir(parents=True)
    (lab.tool.parent.parent / "project.toml").write_text(
        '[[repos]]\nname = "steward"\nslug = "kulmin/steward"\n'
    )
    lab.tool_origin, lab.installs = tmp_path / "tool.git", isolated_env / "installs"
    seed = lab.tool_seed = tmp_path / "tool-seed"
    # The whole URL, in place of the guard's (`isolated_env`): no shorter one sends an update elsewhere
    whole = "https://github.com/kulmin/steward.git"
    git("config", "--global", "--unset", "url.file:///nowhere/.insteadOf", f"^{whole}$", cwd=tmp_path)
    git("config", "--global", f"url.{lab.tool_origin}.insteadOf", whole, cwd=tmp_path)
    repos = {lab.tool_origin: made / "tool.git", seed: made / "tool-seed", lab.tool: made / "tool"}
    if made.joinpath("tool").exists():  # the worker's first lab made them: a copy is the same repos, at once
        for path, template in repos.items():
            shutil.copytree(template, path, symlinks=True)
        git("remote", "set-url", "origin", str(lab.tool_origin), cwd=seed)
    else:
        git("init", "--quiet", "--bare", "--initial-branch=main", str(lab.tool_origin), cwd=tmp_path)
        git("clone", "--quiet", str(lab.tool_origin), str(seed), cwd=tmp_path)
        write_script(seed / "install", 'git rev-parse HEAD >> "$HOME/installs"')  # the test's HOME
        (seed / "bin").mkdir()
        (seed / "bin" / "steward").write_text(f"print({renewal_module.HOLDS!r})")  # one that passes its trial
        git("add", "--all", cwd=seed)
        git("commit", "--quiet", "-m", "tool", cwd=seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=seed)
        git("clone", "--quiet", "https://github.com/kulmin/steward.git", str(lab.tool), cwd=tmp_path)
        for path, template in repos.items():
            shutil.copytree(path, template, symlinks=True, ignore=SAMPLES)
    monkeypatch.setattr(dispatch, "CHECKOUT", lab.tool)
    lab.taker = lab.projects / "project"
    return lab


def sync(lab):
    """What Syncthing brings of the lab's root to the taker's: all but the root's `.git`, `src/app` (a clone)
    and `local/`, which steward's block excludes, and the agents' guards, dot names it need not carry."""
    left = shutil.ignore_patterns("local", "app", ".git", ".claude", ".codex")
    shutil.copytree(lab.root, lab.taker, symlinks=True, dirs_exist_ok=True, ignore=left)
    (lab.taker / "local").mkdir(exist_ok=True)
    (lab.taker / "local" / "host-id").write_text(f"{TAKER}\n")


@pytest.fixture
def syncthing(lab, isolated_env):
    """The fake Syncthing: its folder `~/Projects`, holding the taker's root, shared with a connected PEER."""
    fake = FakeSyncthing(isolated_env, lab.projects)
    yield fake
    fake.stop()


def change(lab, holder, epoch, released=False, hlc=None, parked=()):
    """A lease change on origin after the one there, put there by hand: `holder`'s lease at `epoch`, or its
    release, recording `hlc` as the clock of its event, as each push of steward's does, and vouching for the
    lanes `parked` names, as one of `handoff --park`'s does."""
    left = "2026-01-01T00:01:00.000Z" if released else None
    taken = "2026-01-01T00:00:00.000Z"
    message = lease.Lease("", holder, epoch, "lab", taken, left, hlc, parked).message()

    def run(*args, stdin=""):
        done = subprocess.run(args, cwd=lab.origin, input=stdin, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    sha = run(
        "git", "commit-tree", "-p", run("git", "rev-parse", lease.REF), run("git", "mktree"), stdin=message
    )
    run("git", "update-ref", lease.REF, sha)


@pytest.fixture
def taker(lab, syncthing, monkeypatch):
    """The taker's root, synced from the lab's once the lab's machine released the lease, by a release no push
    of steward's made, run from there (`cli.main` in this process)."""
    change(lab, host(lab.root), 1, released=True)
    sync(lab)
    monkeypatch.chdir(lab.taker)
    return lab.taker


def resume(capsys, *args, code=0):
    assert cli.main(["resume", *args]) == code, capsys.readouterr()
    return capsys.readouterr()


def logged(root, kind=None):
    connection = cache.refresh(root)
    try:
        return [json.loads(row["line"]) for row in cache.query(connection) if kind in (None, row["kind"])]
    finally:
        connection.close()


def vouched(root, *starts):
    """As `steward resume` records what the lease's release it took over from vouched for: each of `starts`,
    a parked lane's `lane.started` data, by its lane id and digest."""
    parked = tuple((started["lane"], park.digested(started)) for started in starts)
    at = "2026-11-08T00:00:00Z"
    resumelease.record_vouched(root, lease.Lease("", "h", 1, "", at, at, parked=parked))


def installs(lab):
    return lab.installs.read_text().split() if lab.installs.exists() else []


# The fake agent of a lane `handoff --park` parks, its first call: once it reads the park's message, it
# commits its work, pushes its branch, writes its report and reports done; each later call, a redispatched
# lane's, ends
PARKS = f"""
case "$1" in 1)
{UNTIL_TOLD}
  echo wip > wip.txt && git add wip.txt && git commit --quiet -m wip && git push --quiet origin HEAD
  id=$(steward report write --kind investigation --title wip)
  echo 'what is left' | steward report append "$id"
  steward lane done --outcome succeeded --body parked ;;
esac
"""


def coordinating(monkeypatch, root):
    """This process, and each steward it runs, in the Orca coordinator terminal of `root`, the fake Orca's."""
    monkeypatch.setenv("ORCA_WORKTREE_ID", f"repo_root::{root}")
    monkeypatch.chdir(root)


def untaken(lab):
    """Nothing after the refusing step happened: origin's lease is still the lab's, and nothing is cloned."""
    return commit(lab.origin)[1][2] == f"host: {host(lab.root)}" and not (lab.taker / "src" / "app").exists()


def toml(lab, old, new):
    path = lab.taker / "project.toml"
    path.write_text(path.read_text().replace(old, new))


class Execed(Exception):
    """`os.execv`'s stand-in: the argv a resume ran itself again with, in place of this test's process."""


def submodule(lab):
    """A submodule `sub` on origin's main, from a bare repo of its own by a relative URL, which holds one of
    its own, `inner`, the same way: each resolves against the remote of the checkout that holds it, GitHub's,
    which the test HOME's git config sends to the bare repo."""
    for name in ("inner", "sub"):
        bare, seed = lab.tmp / f"{name}.git", lab.tmp / f"{name}-seed"
        rewrite = f"url.{bare.with_suffix('')}.insteadOf"
        git("config", "--global", rewrite, f"https://github.com/kulmin/{name}", cwd=lab.tmp)
        git("init", "--quiet", "--bare", "--initial-branch=main", str(bare), cwd=lab.tmp)
        git("config", "uploadpack.allowFilter", "true", cwd=bare)  # as GitHub's origin does
        git("clone", "--quiet", str(bare), str(seed), cwd=lab.tmp)
        (seed / "inside").write_text(f"{name}\n")
        git("add", "inside", cwd=seed)
        if name == "sub":
            add = ("-c", "protocol.file.allow=always", "submodule", "add", "--quiet")
            git(*add, "../inner.git", "inner", cwd=seed)
        git("commit", "--quiet", "-m", name, cwd=seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=seed)
    git("fetch", "--quiet", "origin", "main", cwd=lab.seed)
    git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=lab.seed)
    git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "--quiet",
        "../sub.git",
        "sub",
        cwd=lab.seed,
    )
    git("commit", "--quiet", "-m", "with sub", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)


def moved(lab, *names):
    """The submodule's origin, then the app's main moved to it: a commit of its own of each of `names` (a
    file and its content), then one that removes them, as a fetch by a filter then lacks their blobs."""
    seed = lab.tmp / "sub-seed"
    for name, content in names:
        (seed / name).write_bytes(content)
    git("add", ".", cwd=seed)
    git("commit", "--quiet", "-m", "added", cwd=seed)
    git("rm", "--quiet", *(name for name, _ in names), cwd=seed)
    git("commit", "--quiet", "-m", "removed", cwd=seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=seed)
    git("fetch", "--quiet", "origin", "main", cwd=lab.seed / "sub")
    git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=lab.seed / "sub")
    git("commit", "--quiet", "-am", "sub moved", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)


def pushed(lab, edits, message="a merge"):
    """Merge into the tool's origin: each file of `edits`, by its path, with its text; its commit."""
    for name, text in edits.items():
        (lab.tool_seed / name).write_text(text)
    git("add", "--all", cwd=lab.tool_seed)
    git("commit", "--quiet", "-m", message, cwd=lab.tool_seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.tool_seed)
    return git("rev-parse", "HEAD", cwd=lab.tool_seed)


@pytest.fixture
def launcher(lab):
    """The launcher of the tool's checkout, once that holds this steward's code, its `install` the lab's."""
    skipped = shutil.ignore_patterns("__pycache__")
    for name in ("bin", "catalog", "skills", "steward"):
        shutil.copytree(CHECKOUT / name, lab.tool_seed / name, ignore=skipped, dirs_exist_ok=True)
    (lab.tool_seed / ".gitignore").write_text("__pycache__/\n")
    pushed(lab, {})
    git("pull", "--quiet", "--ff-only", cwd=lab.tool)
    return lab.tool / "bin" / "steward"


def tool_kinds(lab):
    """The kind of each event `watch tool` logged."""
    return [event["kind"] for event in logged(lab.root) if event["actor"] == "monitor:tool"]


def renewing(lab):
    """The tool's `renewal.py`, where a watcher or the relay that goes on with it says NEW."""
    code = (lab.tool_seed / "steward" / "renewal.py").read_text()
    taken = "        if self.handed is not None:\n"
    assert code.count(taken) == 1
    return code.replace(taken, f'{taken}            print("NEW", flush=True)\n')
