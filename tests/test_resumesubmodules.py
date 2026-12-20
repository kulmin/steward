"""The submodules of step 4 of `steward resume` (`resumecode._submodules`): each the owner keeps is left as it
is and named with why, and one moves only by the update mode git takes."""

import pytest
import resumefixtures
from lanefixtures import git
from resumefixtures import moved, resume, submodule

# The fixtures of resume's tests
lab = resumefixtures.lab
syncthing = resumefixtures.syncthing
taker = resumefixtures.taker


@pytest.mark.parametrize("state", ["off", "unmatched", "none", "branch", "local", "nested"])
def test_a_resume_leaves_each_submodule_the_owner_keeps_as_it_is_and_says_why(lab, taker, capsys, state):
    app = taker / "src" / "app"
    sub = app / "sub"
    submodule(lab)
    # Each setting as the owner's git reads it, from a file their config includes too
    included = lab.tmp / "owner.inc"
    if state in ("unmatched", "branch", "local"):  # beside another, which this run updates: that one alone
        add = ("-c", "protocol.file.allow=always", "submodule", "add", "--quiet")
        git(*add, f"file://{lab.tmp / 'inner.git'}", "two", cwd=lab.seed)
        git("commit", "--quiet", "-m", "with two", cwd=lab.seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    if state in ("off", "unmatched"):  # here already, never initialised, which the owner turned off
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
        if state == "off":  # by a conditional include of theirs
            included.write_text('[submodule "sub"]\n\tactive = false\n')
            git("config", f"includeIf.gitdir:{app}/.git.path", str(included), cwd=app)
        else:
            git("config", "submodule.active", "two", cwd=app)
        why = {
            "off": "the owner turned it off (submodule.sub.active is false)",
            "unmatched": "the owner's submodule.active does not match it",
        }[state]
        assert f"submodules: {sub} is left as it is: {why}\n" in resume(capsys).out
        assert not (sub / "inside").exists()
        if state == "off":  # and the owner's setting still decides, with no key of steward's after it
            assert git("config", "--type=bool", "submodule.sub.active", cwd=app) == "false"
        else:  # by the owner's pathspec alone: no key of its own outranks it
            assert (app / "two" / "inside").read_text() == "inner\n"
            assert "submodule.two.active" not in git("config", "--list", cwd=app)
        return
    resume(capsys)  # checked out at the commit the app records
    if state == "nested":  # the owner's setting in the submodule's own config, for its own submodule
        git("config", "submodule.inner.update", "none", cwd=sub)
        own = git("rev-parse", "--path-format=absolute", "--git-path", "config", cwd=sub)
        why = f"submodule.inner.update is none in {own}"
        assert f"submodules: {sub / 'inner'} is left as it is: {why}\n" in resume(capsys).out
        return
    if state == "none":  # by an include of theirs, the value the .gitmodules one is too
        included.write_text('[submodule "sub"]\n\tupdate = none\n')
        git("config", "include.path", str(included), cwd=app)
        git("config", "--file", ".gitmodules", "submodule.sub.update", "none", cwd=app)
    elif state == "branch":  # with a tag of its name: the branch is `mine`, never `heads/mine`
        git("switch", "--quiet", "--create", "mine", cwd=sub)
        git("tag", "mine", cwd=sub)
    else:  # a commit of the owner's own, on no branch
        git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=sub)
    held = git("rev-parse", "HEAD", cwd=sub)
    moved(
        lab, ("gone", b"gone\n")
    )  # the app's main records the submodule's next commit, which the owner merges
    git("fetch", "--quiet", "--no-recurse-submodules", "origin", cwd=app)
    git("merge", "--quiet", "--ff-only", "origin/main", cwd=app)
    why = {
        "none": f"submodule.sub.update is none in {included}",
        "branch": "its HEAD is on the owner's branch mine",
        "local": f"its HEAD, {held[:12]}, holds commits no remote-tracking branch there has",
    }[state]
    assert f"submodules: {sub} is left as it is: {why}\n" in resume(capsys).out
    head = (git("rev-parse", "HEAD", cwd=sub), git("rev-parse", "--symbolic-full-name", "HEAD", cwd=sub))
    assert head == (held, "refs/heads/mine" if state == "branch" else "HEAD")


@pytest.mark.parametrize(
    "state",
    [
        "merge",
        "rebase",
        "overridden",
        "command",
        "nested",
        "fresh merge",
        "fresh rebase",
        "fresh owned rebase",
        "fresh none",
    ],
)
def test_a_resume_moves_a_submodule_only_by_the_update_mode_git_takes(lab, taker, capsys, state):
    # Git's update takes the owner's submodule.<name>.update, else the .gitmodules one, and checks out one it
    # clones for merge or rebase, never for none: resume runs no merge, rebase or command of theirs in one
    # that is checked out, and names the key, its value and the file git reads it from, never who wrote it
    app = taker / "src" / "app"
    level, name = (app / "sub", "inner") if state == "nested" else (app, "sub")
    mode = {"command": "!false", "fresh none": "none"}.get(state, "rebase" if "rebase" in state else "merge")
    gitmodules, sub = level / ".gitmodules", level / name  # the .gitmodules of the checkout that holds it
    submodule(lab)
    if state.startswith("fresh"):  # here already, its submodule not yet checked out
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
        git("config", "--file", ".gitmodules", "submodule.sub.update", mode, cwd=app)
        if state == "fresh owned rebase":  # the owner's own key, which git's --init leaves as it is
            git("config", "submodule.sub.update", mode, cwd=app)
        said = resume(capsys).out
        if mode == "none":
            assert (
                f"submodules: {sub} is left as it is: submodule.sub.update is none in {gitmodules}\n" in said
            )
            assert not (sub / "inside").exists()
            return
        assert (sub / "inside").read_text() == "sub\n"  # git's --init copied the mode, unless one was there
        if state == "fresh merge":  # which stays there as upstream's .gitmodules moves on
            git("config", "--file", ".gitmodules", "submodule.sub.update", "rebase", cwd=app)
    else:
        resume(capsys)
        git("config", "--file", ".gitmodules", f"submodule.{name}.update", mode, cwd=level)
    if state in ("overridden", "command"):  # by the owner's key, which git takes before the .gitmodules one
        git("config", f"submodule.{name}.update", "checkout" if state == "overridden" else mode, cwd=level)
    # The level records a commit the submodule's HEAD has diverged from, which a remote-tracking branch holds
    base, made = git("rev-parse", "HEAD", cwd=sub), {}
    for each in ("recorded", "held"):
        git("checkout", "--quiet", "--detach", base, cwd=sub)
        (sub / each).write_text(f"{each}\n")
        git("add", each, cwd=sub)
        git("commit", "--quiet", "-m", each, cwd=sub)
        made[each] = git("rev-parse", "HEAD", cwd=sub)
    git("update-ref", "refs/remotes/origin/held", made["held"], cwd=sub)
    git("update-index", "--cacheinfo", f"160000,{made['recorded']},{name}", cwd=level)
    said = resume(capsys).out
    if state == "overridden":
        assert git("rev-parse", "HEAD", cwd=sub) == made["recorded"]
        return
    where = app / ".git" / "config" if state == "command" or state.startswith("fresh") else gitmodules
    assert f"submodules: {sub} is left as it is: submodule.{name}.update is {mode} in {where}\n" in said
    assert git("rev-parse", "HEAD", cwd=sub) == made["held"]  # no merge or rebased commit, none begun
