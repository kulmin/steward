"""Step 4 of `steward resume`, the code (`resumecode`): each repo cloned or fetched under init's lock, its
submodules initialised and its setup run, each git bounded by its progress, and each virtualenv a moved root
left named."""

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import resumefixtures
from handofffixtures import linked
from lanefixtures import git
from resumefixtures import AGAIN, HELD, moved, pushed, resume, submodule, toml
from systemfixtures import needs, write_script

from steward import dispatch, filesystem, gitrun, init, lanerecord, move, project, repositories

# `gitrun.GIT_STALL`, scaled. Each row it bounds runs gits that change nothing on disk (a submodule update
# with nothing to move), which it bounds too: 0.03-0.05 s here, unloaded, but more than 0.5 s once on CI's
# slow runner model (AMD EPYC 7763, run 42388537801), where the CPU part of a row takes 2.3x as long. 2 s is
# four times that and twenty times their cost there; each row's timeline is scaled to it
STALL = 2

# The fixtures of resume's tests
lab = resumefixtures.lab
syncthing = resumefixtures.syncthing
taker = resumefixtures.taker


@pytest.mark.parametrize(
    "state",
    [
        "cloned",
        "fetched",
        "decoy",
        "included",
        "moved",
        "owners",
        "setup",
        "unlooked",
        "file",
        "renamed",
        "unnamed",
        "mirrored",
    ],
)
def test_a_resume_clones_or_fetches_each_repo_initialises_its_submodules_and_runs_its_setup(
    lab, taker, capsys, state
):
    app = taker / "src" / "app"
    submodule(lab)
    fork = f"file://{lab.tmp / 'fork.git'}"
    if state in ("fetched", "decoy", "unnamed", "mirrored"):  # here already, its submodule not initialised
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
        git("commit", "--quiet", "--allow-empty", "-m", "later", cwd=lab.seed)  # behind origin
    if state == "unnamed":  # the owner named origin otherwise: refused by the command that names it again
        git("remote", "rename", "origin", "upstream", cwd=app)
        set_url = f"git -C {app} config remote.origin.url https://github.com/kulmin/app.git"
        assert resume(capsys, code=1).err == (
            f"steward resume: the config git reads in {app} names no URL for origin, which steward asks "
            f"GitHub by; set GitHub's, `{set_url}`{AGAIN}\n"
        )
        git(*set_url.split()[1:], cwd=app)  # which then passes
    elif state == "mirrored":  # a second URL, against which git would resolve a submodule's relative URL
        git("remote", "set-url", "--add", "origin", f"file://{lab.tmp / 'mirror'}", cwd=app)
        assert resume(capsys, code=1).err == (
            f"steward resume: origin has 2 URLs in the config git reads in {app}, so which one a submodule's "
            f"relative URL resolves against is ambiguous; keep one, `git -C {app} config --show-origin "
            f"--get-all remote.origin.url` naming the file of each{HELD}{AGAIN}\n"
        )
        assert not (app / "sub" / "inside").exists()
        return
    elif state == "renamed":  # the owner's git names a clone's remote otherwise
        git("config", "--global", "clone.defaultRemoteName", "upstream", cwd=lab.tmp)
    elif state == "fetched":  # which the owner points at their fork in a file their config includes
        git("clone", "--quiet", "--bare", str(lab.tmp / "sub.git"), str(lab.tmp / "fork.git"), cwd=lab.tmp)
        (lab.tmp / "owner.inc").write_text(f'[submodule "sub"]\n\turl = {fork}\n')
        git("config", "include.path", str(lab.tmp / "owner.inc"), cwd=app)
        git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    elif state == "decoy":  # origin's branch gone, and a tag whose name ends in the branch's full name
        before = git("rev-parse", "refs/remotes/origin/main", cwd=app)
        git("push", "--quiet", "origin", "HEAD:refs/tags/refs/heads/main", cwd=lab.seed)
        git("update-ref", "-d", "refs/heads/main", cwd=lab.origin)
        assert resume(capsys, code=1).err == (
            "steward resume: origin has no ref of the exact name steward fetches; push it, or name one "
            f"origin has{HELD}{AGAIN}. The ref: refs/heads/main\n"
        )
        assert git("rev-parse", "refs/remotes/origin/main", cwd=app) == before
        return
    elif state == "included":  # resumed, then the owner's submodule config takes its origin from an include
        # of theirs, and the submodule's own is gone, as never initialised: its git asks that origin
        resume(capsys)
        git("submodule", "deinit", "--quiet", "--force", "inner", cwd=app / "sub")
        shutil.rmtree(app / ".git" / "modules" / "sub" / "modules" / "inner")
        url = git("config", "remote.origin.url", cwd=app / "sub")
        git("config", "--unset", "remote.origin.url", cwd=app / "sub")
        (lab.tmp / "sub.inc").write_text(f'[remote "origin"]\n\turl = {url}\n')
        git("config", "include.path", str(lab.tmp / "sub.inc"), cwd=app / "sub")
    elif state == "moved":  # resumed, then the submodule moves on origin, which the owner merges
        resume(capsys)
        moved(lab, ("gone", b"gone\n"))
        resume(capsys)
        git("merge", "--quiet", "--ff-only", "origin/main", cwd=app)
    elif state == "owners":  # resumed, then the owner points the submodule at their fork and turns it off
        resume(capsys)
        owners = {"submodule.sub.url": fork, "submodule.sub.active": "false"}
        for key, value in owners.items():
            git("config", key, value, cwd=app)
    setup = "echo it failed >&2; exit 4" if state == "setup" else 'touch "$PWD/ran"'
    toml(lab, 'setup = ""', f"setup = {json.dumps(setup)}")
    locked = lab.projects / "locked"
    if state == "unlooked":
        locked.mkdir(mode=0)
    elif state == "file":  # the arbiter's place, a link, which the block excludes by its path alone
        app.parent.mkdir(exist_ok=True)
        app.symlink_to(lab.tmp / "nowhere")
    try:
        said = resume(capsys, code=1 if state in ("setup", "unlooked", "file") else 0)
    finally:
        if state == "unlooked":
            locked.chmod(0o755)
    again = "; `steward resume` again is safe"
    if state == "setup":
        assert said.err == (
            f"steward resume: repo app's setup exited 4 in {app}; correct what it said above{HELD}{again}. "
            f"Its setup: {setup}\n"
        )
        return
    if state == "file":
        assert said.err == f"steward resume: {linked(app)}{again}\n"
        assert app.is_symlink() and not (lab.tmp / "nowhere").exists()
        return
    if state == "unlooked":
        assert said.err == (
            f"steward resume: steward cannot look at {locked} (Permission denied), so it cannot tell what is "
            f"there; make it readable by you{again}\n"
        )
        assert taker not in project.registered(os.environ)
        return
    if state == "owners":  # each as the owner set it
        assert {key: git("config", key, cwd=app) for key in owners} == owners
        return
    main = git("rev-parse", "main", cwd=lab.origin)
    assert git("rev-parse", "refs/remotes/origin/main", cwd=app) == main
    assert (app / "sub" / "inside").read_text() == "sub\n" and (app / "ran").exists()
    assert (app / "sub" / "inner" / "inside").read_text() == "inner\n"  # each of its own too
    assert not git("submodule", "status", cwd=app).startswith("-")  # initialised, as the owner's git sees it
    assert not (app.parent / ".app.clone").exists()
    for each in (app, app / "sub"):  # whole, with no filter: the owner's git reads every object
        git("status", cwd=each)
        git("log", "--patch", "--all", cwd=each)
    assert git("rev-parse", "HEAD", cwd=app / "sub") == git("rev-parse", "main", cwd=lab.tmp / "sub.git")
    if (
        state == "renamed"
    ):  # origin, as each read of steward's names it, and the submodule's as the owner's git
        assert (git("remote", cwd=app), git("remote", cwd=app / "sub")) == ("origin", "upstream")
    if state == "fetched":  # cloned from the owner's fork, as their git reads it, which stays theirs
        assert git("config", "remote.origin.url", cwd=app / "sub") == fork
        assert git("config", "submodule.sub.url", cwd=app) == fork
    else:  # each relative URL resolved against the remote of the checkout that holds it, by the owner's git
        assert git("config", "submodule.sub.url", cwd=app) == "https://github.com/kulmin/sub.git"
        assert git("config", "submodule.inner.url", cwd=app / "sub") == "https://github.com/kulmin/inner.git"


@pytest.mark.parametrize(
    ("case", "clones", "named"),
    [  # where the old path is, against the root; where the clone's venvs were made; which venvs resume names
        ("old path gone", "old", "all"),
        ("old path holds another directory", "old", "all"),
        ("made here", "root", "parked"),
        ("old path a link to the root", "old", "none"),
        ("root below the old path", "root", "parked"),
        ("root above the old path", "root", "parked"),
    ],
)
def test_a_resume_on_a_moved_root_names_each_virtualenv_made_at_the_old_path_and_skips_its_clones_setup(
    lab, taker, capsys, case, clones, named
):
    # The root moved here from `old` (#626), carrying the virtualenvs made there, whose scripts name their
    # interpreter at the old path: the clone's, where made there, by pip's `#!/bin/sh` trampoline, as for
    # a path with a space, in `.venv`, a `#!` line in the owner's `docs/.venv` and `activate` alone in
    # `docs/my api/.venv`, below it, whose line quotes it; a parked lane's, its whole tree, which only
    # `activate` names, with no `/` after it, as one made `--without-pip` or by uv, and another inside it;
    # and one outside, which a lane's worktree that is a link and a link in the clone lead to. A lane
    # started since has its own, made here. The setup makes `.venv` again in place, which leaves its script
    # as it is, then runs it: before #626 it ended in a bare exit 127. Resume changes no venv and prints no
    # command: it names each made under the old path, and skips the setup of a clone that holds one; else
    # it runs it. Where the old path leads to the root, every script made there runs, so it names none.
    # Where it is above or below the root, a venv made here names a path under it too, and is never named
    old, app = Path("/", *taker.parts[-2:]), taker / "src" / "app"  # a whole-path suffix of the root
    if case == "old path a link to the root":
        (old := lab.tmp / "was").symlink_to(taker)
    elif case == "old path holds another directory":
        (old := lab.tmp / "was").mkdir()
    elif case == "root below the old path":
        old = taker.parent
    elif case == "root above the old path":
        old = taker / "src"
    clones = old if clones == "old" else taker
    git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
    (taker / "local" / move.MOVED).write_text(str(old))
    parked, live = (dispatch.worktrees_dir(taker) / lane for lane in ("lane_parked", "lane_live"))
    for lane in (parked, live):
        lanerecord.write_record(taker, lane.name, {"backend": "plain", "kind": "author", "repo": "app"})
    trampoline = "#!/bin/sh\n'''exec' \"{}/bin/python3\" \"$0\" \"$@\"\n' '''\n"
    stale = (app / ".venv", app / "docs" / ".venv", app / "docs" / "my api" / ".venv", parked, parked / "sub")
    activate = "VIRTUAL_ENV='{}'\nexport VIRTUAL_ENV\n"
    for env, made, name, script in (
        (stale[0], clones, "tool", trampoline),
        (stale[1], clones, "tool", "#!{}/bin/python3\n"),
        (stale[2], clones, "activate", activate),
        (stale[3], old, "activate", activate),
        (stale[4], old, "tool", "#!{}/bin/python3\n"),
        (live / ".venv", taker, "tool", "#!{}/bin/python3\n"),
    ):
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env)], check=True)
        (env / "bin" / name).write_text(script.format(made / env.relative_to(taker)))
        (env / "bin" / name).chmod(0o755)
    shutil.copytree(stale[3], elsewhere := lab.tmp / "elsewhere" / ".venv", symlinks=True)
    (dispatch.worktrees_dir(taker) / "lane_link").symlink_to(elsewhere.parent)
    (app / "linked").symlink_to(elsewhere.parent)
    lanerecord.write_record(taker, "lane_link", {"backend": "plain", "kind": "author", "repo": "app"})
    setup = f"{sys.executable} -m venv --without-pip .venv && .venv/bin/tool"
    toml(lab, 'setup = ""', f"setup = {json.dumps(setup)}")

    def venvs():  # every file of each, by its bytes, and every link, by where it leads
        envs = (*stale, live / ".venv", elsewhere)
        paths = (path for env in envs for path in env.rglob("*") if not path.is_dir() or path.is_symlink())
        return {path: os.readlink(path) if path.is_symlink() else path.read_bytes() for path in paths}

    before = venvs()
    said = resume(capsys).out
    assert [line for line in said.splitlines() if "a virtualenv made under" in line] == [
        f"todo: {init.quoted(env)}, a virtualenv made under {old}, where the root was, so its scripts fail "
        "here: make it again, with the repo's setup or by hand"
        for env in {"all": stale, "parked": stale[3:], "none": ()}[named]
    ]
    assert "`" not in said  # no printed line gives a command, as steward prints each in backquotes
    if named != "all":
        assert f"setup: ran repo app's in {app}\n" in said
        return
    assert (
        f"setup: skipped repo app's in {app}, as it may run the scripts of a virtualenv named above, whose "
        "interpreter is gone\n"
    ) in said
    assert "its setup run, but for each setup skipped above\n" in said
    assert venvs() == before


def test_a_resume_makes_each_repository_and_clone_under_inits_lock(lab, taker, capsys, monkeypatch):
    # An init on this host stages the same clone, or the root's repository, under the same name: each of
    # resume's makes holds init's lock, so neither deletes the other's staging nor renames it into place
    # (#573).
    lock = project.registry_path(os.environ).with_name("init.lock")
    made = []

    def locked(make):
        def probed(*args):
            with lock.open("rb") as file:  # a second open's flock conflicts with this process's own
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    made.append((make.__name__, True))
                else:
                    made.append((make.__name__, False))
            return make(*args)

        return probed

    monkeypatch.setattr(repositories, "clone", locked(repositories.clone))
    monkeypatch.setattr(repositories, "make_root", locked(repositories.make_root))
    resume(capsys)
    assert {name for name, _ in made} == {"clone", "make_root"}
    assert all(held for _, held in made), made


def test_a_resume_walks_a_chain_of_directories_deeper_than_pythons_recursion_limit(lab, taker, capsys):
    # Python 3.11's os.walk, which CI runs, recurses once per level: each walk of resume's goes by a stack, of
    # the root's synced files and its rules/ (init's), of ~/Projects, of the tool's git directory, which a
    # lane writes, and of each clone for a virtualenv made where a moved root was
    # (`resumecode.stale_virtualenvs`), so none raises
    needs("paths past 1024 bytes")
    app = taker / "src" / "app"
    git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
    (taker / "local" / move.MOVED).write_text(str(lab.tmp / "gone"))
    chains = [taker / "rules" / "deep", lab.projects / "elsewhere", lab.tool / ".git" / "deep", app / "deep"]
    try:
        for at in chains:
            os.mkdir(at)
            for _ in range(1500):  # one level at a time: pathlib's and os's mkdir recurse on 3.11 too
                os.mkdir(at := at / "d")
        resume(capsys)
    finally:
        for at in chains:
            filesystem.delete(at)


@pytest.mark.parametrize("limit", [None, "1000"])
def test_a_resume_runs_each_git_that_progresses_to_its_end_however_little_git_says(
    lab, taker, capsys, monkeypatch, limit
):
    # Every pack origin sends comes at about 600 KB/s (`uploadpack.packObjectsHook`), which upload-pack passes
    # on in bursts of about 45 KB, one each 0.075 s, so each transfer below takes about 6 s, three bounds,
    # with git silent through the fetches but for the remote's first lines (`STALL`); and with the owner's
    # `fetch.unpackLimit` past each pack's count, which would send it to unpack-objects
    submodule(lab)
    if limit:
        git("config", "--global", "fetch.unpackLimit", limit, cwd=lab.tmp)
    big = [(f"big{n}", os.urandom(3_600_000)) for n in range(2)]
    (lab.seed / "big").write_bytes(big[0][1])
    git("add", "big", cwd=lab.seed)
    git("commit", "--quiet", "-m", "big", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    throttle = lab.tmp / "throttle.py"
    throttle.write_text(
        "import os, time\nwhile chunk := os.read(0, 4096):\n    os.write(1, chunk)\n    time.sleep(0.0068)\n"
    )
    hook = write_script(lab.tmp / "throttled", f'"$@" | {sys.executable} {throttle}')
    git("config", "--global", "uploadpack.packObjectsHook", str(hook), cwd=lab.tmp)
    monkeypatch.setattr(gitrun, "GIT_STALL", STALL)
    app = taker / "src" / "app"
    resume(capsys)  # the app's clone
    (lab.seed / "big").write_bytes(big[1][1])
    git("commit", "--quiet", "-am", "bigger", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    moved(lab, big[0])
    resume(capsys)  # the app's fetch
    git("merge", "--quiet", "--ff-only", "origin/main", cwd=app)
    resume(capsys)  # the submodule's
    assert (app / "big").read_bytes() == big[1][1]
    assert git("rev-parse", "HEAD", cwd=app / "sub") == git("rev-parse", "main", cwd=lab.tmp / "sub.git")


@pytest.mark.parametrize("state", ["clone", "fetch", "tool", "submodule"])
def test_a_resume_bounds_each_git_that_moves_a_whole_repository_by_its_progress(
    lab, taker, capsys, monkeypatch, fake_bin, state
):
    # A git whose git directory does not grow for a bound stalls, after it grew once in the first too
    # (`STALL`): its fake outlives two
    monkeypatch.setattr(gitrun, "GIT_STALL", STALL)
    if state == "submodule":  # one to update, as resume updates none where there is none
        submodule(lab)
    if state == "tool":  # a commit to fetch, as resume fetches none while the tool is at origin's
        pushed(lab, {"more": "theirs\n"})
    on = {
        "clone": '*" clone "*kulmin/app*',
        "fetch": '*" fetch "*kulmin/app*',
        "tool": '*" fetch "*kulmin/steward*',
        "submodule": '*" submodule update "*',
    }[state]
    grown = (
        'for at; do :; done; [ "$at" = "${at%.clone}" ] && at=$PWD; mkdir -p "$at/.git/objects"; sleep 0.2; '
        f'head -c 4096 /dev/zero > "$at/.git/objects/once"; exec sleep {4 * STALL}'
    )
    write_script(fake_bin / "git", f'case " $* " in {on}) {grown} ;; esac\nexec {shutil.which("git")} "$@"')
    said = resume(capsys, code=1).err
    cwd = {"clone": taker / "src", "tool": lab.tool}.get(state, taker / "src" / "app")
    grows = {"clone": taker / "src" / ".app.clone", "tool": lab.tool / ".git"}.get(state, cwd / ".git")
    held = HELD if state in ("fetch", "submodule") else ""
    assert f" in {cwd} made no progress in {STALL} s: {grows} did not change{held}{AGAIN}" in said
    assert {"tool": "kulmin/steward", "submodule": "git submodule update"}.get(state, "kulmin/app") in said


def test_a_resume_counts_any_change_of_a_git_directory_as_progress(lab, taker, capsys, monkeypatch, fake_bin):
    # In fifths of a bound (`STALL`): before git's own fetch, one file of a size that stays is written anew
    # each fifth for 24, and 2 MB come at 2, which the owner's gc deletes at 8: the directory grows, shrinks,
    # then only its mtime moves; then for 13 each only a rename moves a directory's mtime, as git's rename of
    # a whole pack does: in the git directory itself, then in one in it
    monkeypatch.setattr(gitrun, "GIT_STALL", STALL)
    changes = (
        'g="$PWD/.git"; o="$g/objects"; n=0; while [ $n -lt 52 ]; do '
        '[ $n = 2 ] && head -c 2000000 /dev/zero > "$o/old"; [ $n = 8 ] && rm "$o/old"; '
        'if [ $n -lt 24 ]; then head -c 4096 /dev/zero > "$o/same"; '
        'elif [ $n = 24 ]; then mv "$o/same" "$g/same"; '
        'elif [ $n -lt 38 ]; then mv "$g/same" "$g/moved"; mv "$g/moved" "$g/same"; '
        'elif [ $n = 38 ]; then mv "$g/same" "$o/same"; '
        f'else mv "$o/same" "$o/moved"; mv "$o/moved" "$o/same"; fi; sleep {STALL / 5}; n=$((n + 1)); done'
    )
    on = '*" fetch "*kulmin/app*'
    write_script(fake_bin / "git", f'case " $* " in {on}) {changes} ;; esac\nexec {shutil.which("git")} "$@"')
    resume(capsys)
    main = git("rev-parse", "main", cwd=lab.origin)
    assert git("rev-parse", "refs/remotes/origin/main", cwd=taker / "src" / "app") == main
