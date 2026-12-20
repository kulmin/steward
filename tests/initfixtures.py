"""What the tests of `steward init` and of steward's block of `~/Projects/.stignore` share: a snapshot that
proves a run changed nothing, a GitHub repo served from a local bare one (`origin`), a project.toml as sync
brings one (`synced_in`), the block's lines (`ours`, `block_of`), a write no person ran (`unattended`), a
directory or link put in place (`put`) and a comment of the owner's that quotes the block's markers
(`QUOTED`)."""

import functools
import os
import shutil

from lanefixtures import GIT_ENV, git

from steward import syncblock, syncplan


def snapshot(*roots):
    """Every file and directory under `roots` with its content and mtime, to prove a run changed nothing."""
    state = {}
    for root in roots:
        for path in [root, *root.rglob("*")] if root.exists() else []:
            state[path] = (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
    return state


def origin(tmp_path, monkeypatch, name):
    """GitHub's `o/<name>`, which the test HOME's git config sends to a local bare repo here, never GitHub,
    with one commit on main, by the test identity: that commit's SHA."""
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    bare, seed = tmp_path / f"{name}.git", tmp_path / f"{name}-seed"
    git("init", "--quiet", "--bare", "--initial-branch=main", str(bare), cwd=tmp_path)
    git("config", "--global", f"url.{bare}.insteadOf", f"https://github.com/o/{name}.git", cwd=tmp_path)
    git("init", "--quiet", "--initial-branch=main", str(seed), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", name, cwd=seed)
    git("push", "--quiet", str(bare), "HEAD:main", cwd=seed)
    return git("rev-parse", "HEAD", cwd=seed)


def synced_in(root, *repos):
    """A project.toml listing `repos` at `root`, as Syncthing brings one another machine wrote."""
    root.mkdir(parents=True, exist_ok=True)
    tables = [f'[[repos]]\nname = "{name}"\nslug = "o/{name}"\n' for name in repos]
    (root / "project.toml").write_text("\n".join(tables))


def ours(projects):
    """The lines of each project's and checkout's own in `.stignore`, the owner's `/mine` aside."""
    lines = (projects / ".stignore").read_text(errors="replace").split("\n")
    return [line for line in lines if line.startswith("/") and not line.startswith(("//", "/mine"))]


def block_of(name, *repos):
    """The lines steward's block holds for the project `name` that lists `repos`."""
    clones = [f"/{name}/src/{each}" for repo in repos for each in (repo, f".{repo}.clone")]
    return [f"/{name}/.git", f"/{name}/.git.partial", *clones, f"/{name}/local"]


def unattended(root, projects=None):
    """What the watcher of `root` writes in ~/Projects/.stignore (its parent, unless `projects` says), as
    resume and install's init do."""
    projects = projects or root.parent
    return syncplan.write(projects, os.environ, functools.partial(syncplan.added, projects, root))


def put(at, *, link=None, shut=False):
    """`at` a link to `link`, else a directory, one steward cannot list where `shut`."""
    if at.is_symlink():
        at.unlink()
    elif link and at.exists():
        shutil.rmtree(at)
    if link:
        at.parent.mkdir(parents=True, exist_ok=True)
        at.symlink_to(link)
    else:
        at.mkdir(parents=True, exist_ok=True)
        at.chmod(0 if shut else 0o755)


# A comment of the owner's that quotes both marker lines, which are steward's only as whole lines
QUOTED = b"// mine, above `" + syncblock.BEGIN + b"` and `" + syncblock.END + b"`\n/mine/above\n"
