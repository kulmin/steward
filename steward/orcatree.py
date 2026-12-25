"""An Orca lane's worktree (DESIGN §2): the plain backend's, shown in Orca (`OrcaTree.prepare`), and its
removal, which Orca's `worktree rm` takes part in (`OrcaTree.remove`), with a tree an Orca removal moved aside
to delete put back at its path (`restored`, `owners`)."""

from __future__ import annotations

import contextlib
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path

from steward import codexhome, lanerecord, orca, orcarepos, orcaterminals, safefiles, samefile
from steward.dispatch import Target, new_tree, resolved
from steward.lanetree import add_worktree, counts_as_worktrees, left, remove_worktree
from steward.owngit import lane_git
from steward.refusals import Marked, Refused, Written, parts

RETRY = "wait until Orca answers and is done removing it"  # the step, with `left`'s, of a removal Orca held


class OrcaTree:
    """The worktree's part of `orcabackend.OrcaBackend`, which gives it `root`, `environ` and `_orca`."""

    def prepare(self, lane: str, source: Path, target: Target) -> Path:
        """The plain backend's worktree, in its repo's Orca project: a repo added to project.toml since Orca
        last saw it is registered, and shows the worktree. A Codex lane's home (`codexhome.codex_home`) is
        made once the tree is, on its record as its agent's own directory (`tmp`), which every removal of the
        tree deletes (`laneremove.remove`), its login a link to the owner's (`codexhome.link_login`)."""
        self._orca(orcarepos.ensure_repo, self.root, source)
        worktree = new_tree(self.root, lane)
        resolved = os.path.realpath(worktree)  # first, as plain's
        lanerecord.update_record(self.root, lane, worktree=str(worktree), resolved=resolved)
        add_worktree(source, worktree, target)
        lanerecord.update_record(self.root, lane, identity=_identity(Path(resolved)))  # for `restored`
        if lanerecord.owned(self.root, lane)["agent"] == "codex":
            home = codexhome.codex_home(self.root, lane)
            lanerecord.update_record(self.root, lane, tmp=[str(home)])  # first, so a removal deletes it
            codexhome.link_login(self.environ, home)
        return worktree

    def remove(self, lane: str, source: Path, launch: dict) -> list[tuple[str, ...]]:
        """While Orca may still remove the worktree, steward deletes none of it, though a `worktree rm` that
        failed may have taken part of it, its git link too, so a `lane retire` asks Orca again rather than
        leave it registered there. Orca lists the trees git lists (orca-ide 1.4.223 reads `git worktree
        list`), one whose directory is gone too, until git prunes it, and drops its own record of one only in
        its `worktree rm`: so Orca removes every tree git still lists, whatever is left of its directory, and
        git one Orca never discovered. Orca's `worktree rm` deleted the branch checked out there once it could
        tell it was merged (before 1.4.305, which keeps it unless asked), so the worktree leaves its branch
        first, through the git directory its launch record names (`lane_git`), never the one its `.git`
        names, which a lane may redirect; one git cannot detach stays, as a dirty one does: steward never
        deletes a lane's branch. A tree with no git directory
        (none on record, as `git worktree add` never finished, one whose removal could not delete a file, as
        steward takes its git directory all the same, or one the owner removed with `git worktree remove`) is
        one git no longer lists, so no Orca list shows it once Orca rescans, and steward's deletion alone
        removes what is left.
        Orca still keeps its record of a tree it had found, which no list shows and only `worktree rm` by
        Orca's worktree id would purge; steward leaves it. Steward's deletion alone also removes what a
        removal could not delete of a git directory, its HEAD or `gitdir` gone, which steward counts as no
        worktree's (`counts_as_worktrees`): without HEAD git cannot read it, so there is no branch to detach,
        and without `gitdir` git neither lists it nor keeps it. Orca's `worktree rm` answers once its removal
        is done (`orcarepos.remove_worktree`), so steward's deletion never runs while Orca's git still could
        find no such tree, as once steward's took it, and prune every tree of the repo whose directory is gone
        (#118). Orca refuses a tree whose `.git` the lane redirected or made a link, at every retry, so
        steward first puts back the one git made (`_relink`), and Orca then ends the tree's terminals, removes
        it and drops its record (#841). Any refusal of Orca's may pass, so steward keeps the tree and names
        it, unless it sees that the removal took something of it (`_held`): Orca, which ends the tree's
        terminals first, was then deleting it, and could not delete a file. One of a tree whose `.git` is gone
        Orca answers as done, what is in it left. Steward then deletes what is left, once no terminal runs
        there (`_occupied`), and names whatever neither deletion took, as when a lane's read-only build
        stopped them (#275), at the tree's path, where `restored` puts back a tree Orca moved aside to delete,
        after every deletion that found nothing there, whether or not Orca is asked: an earlier removal Orca
        went on with after steward stopped waiting may have moved it, and taken its git directory, before or
        while steward deletes."""
        worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"]) if launch.get("gitdir") else None
        tree = resolved(launch)[0]
        identity, seen = launch.get("identity"), _identity(tree)  # before Orca may move the tree aside
        # Another record naming the identity the tree has now is of a tree gone before, whose freed inode
        # this one took, so it owns none of what Orca moves aside; one recorded later still may (#702).
        gone = {
            other
            for other, record in lanerecord.records(self.root).items()
            if seen and record.get("identity") == seen
        }
        # A start before #574 recorded none: its first retire records it, before Orca may move the tree aside
        if identity is None and (identity := seen):
            lanerecord.update_record(self.root, lane, identity=identity)
        if counts_as_worktrees(gitdir):
            # A tree whose directory is gone has no index to check out, and one with no index may hold the
            # `index.lock` of a git killed in its checkout (#608): its HEAD alone leaves the branch. The
            # checkout reads HEAD's trees with no transport, which a git of steward's fetched from origin at
            # its URL before every path here, so a partial clone lacks none (#144): a retire's `lanework.work`
            # (`changes.changed`), a refused start's own checkout (`add_worktree`), whose failed fetch this
            # checkout then fails on too, naming the tree for a retire, and, once a removal took the git link,
            # one of those two before that removal.
            detach = (
                ("checkout", "--quiet", "--detach")
                if worktree.is_dir() and os.path.lexists(gitdir / "index")
                else ("update-ref", "--no-deref", "HEAD", "HEAD")
            )
            try:
                lane_git(source, launch, *detach)
            except Refused as error:
                return [left(worktree, gitdir, "git could not detach it from its branch: ", *parts(error))]
            try:
                _relink(tree, gitdir)
            except OSError as error:
                cause = Marked(("steward could not put back the `.git` git made there",))
                return [left(worktree, gitdir, *cause.marked("The system said", *parts(error)))]
            held = _held(source, launch, tree, gitdir)
            try:
                orcarepos.remove_worktree(self.environ, worktree)
            except orca.OrcaError as error:
                ended = (error.said or "").startswith(orca.REFUSED)
                began = ended and not all(map(os.path.lexists, held))
                if error.code != orca.NOT_FOUND and not began:
                    failed = Marked(("Orca's `worktree rm` failed (", *orca.said(error))).then(")")
                    return [left(worktree, gitdir, *failed, remedy=_retried(error))]
        # An Orca removal a retire stopped waiting for may still run. It moves the lane's tree at most twice:
        # aside, only while the tree is at its path with its `.git`, then, when its look after that move
        # fails (as once steward's deletion took that `.git` in the tree it moved), back to the path, or
        # beside it as `-orca-restored-`. So a retire ends only after one round found nothing at the path,
        # then nothing Orca moved aside, then nothing at the path again (#574). A leftover of its git
        # directory alone, the tree not at its path, ends such a round too.
        launches = {
            other: record for other, record in lanerecord.records(self.root).items() if other not in gone
        }
        launches[lane] = {**launch, "identity": identity}  # with this one's
        while True:
            if os.path.lexists(tree) and (occupied := self._occupied(tree)):
                return [left(worktree, gitdir, *occupied[0], remedy=occupied[1])]
            leftover = remove_worktree(launch)  # what Orca left
            if leftover and os.path.lexists(tree):
                return leftover
            if moved := restored(tree, lane, launches):
                return [left(worktree, gitdir, *moved)]
            if not os.path.lexists(tree):
                # Its tree is gone, so its record names no tree a later one may take the inode of (#702)
                lanerecord.update_record(self.root, lane, identity=None)
                return leftover

    def _occupied(self, tree: Path) -> tuple[Marked, str] | None:
        """Why steward deletes nothing of the lane's `tree` yet, and the step: a terminal of Orca's runs
        there, as one opened since Orca's removal ended the others, or Orca cannot say (#841)."""
        try:
            running = orcaterminals.running_at(self.environ, tree)
        except orca.OrcaError as error:
            why = Marked(("steward cannot tell whether a terminal runs there (", *orca.said(error))).then(")")
            return why, _retried(error)
        if not running:
            return None
        return Marked(("a terminal still runs there",)).marked("The terminal", running[0]), "close it"


def _relink(tree: Path, gitdir: Path) -> None:
    """Put back the `.git` git made in the lane's `tree`, the file that names its git directory, when another
    is there, whatever it is, never through a link. One that is gone stays so: Orca removes such a tree."""
    link, top = tree / ".git", tree.parent
    with contextlib.suppress(OSError, ValueError):  # a link, a FIFO, no file; a name that holds a NUL
        prefix, _, named = os.fsdecode(safefiles.contents(link, top=top)).partition("gitdir: ")
        if not prefix and samefile.same(tree / named.rstrip("\n"), gitdir):
            return
    if os.path.lexists(link):
        safefiles.replace(link, f"gitdir: {gitdir}\n", top=top)


def _held(source: Path, launch: dict, tree: Path, gitdir: Path) -> list[Path]:
    """What of the lane's `tree` and git directory only a removal takes, as it is there now: its git link,
    git's own files and the files git tracks. Git deletes in the order its filesystem lists, and stops at the
    first it cannot delete, so any of them may be the only one gone (#841)."""
    tracked = ""
    with contextlib.suppress(Refused):  # then the others tell
        tracked = lane_git(source, launch, "ls-files", "-z")
    own = [tree / ".git", *(gitdir / name for name in ("HEAD", "gitdir", "commondir", "index"))]
    return [path for path in (*own, *(tree / name for name in tracked.split("\0"))) if os.path.lexists(path)]


def _identity(path: Path) -> str | None:
    """The directory at `path` as `<st_dev>:<st_ino>`, as Orca names a tree it deletes, or None when there is
    none."""
    with contextlib.suppress(OSError):
        if stat.S_ISDIR((found := os.lstat(path)).st_mode):
            return f"{found.st_dev}:{found.st_ino}"
    return None


# A UUID as Node's `randomUUID` writes it, in the names orca-ide 1.4.305 gives a tree it deletes (its source)
UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def moved_aside(tree: Path, name: str) -> bool:
    """Whether `name` is one orca-ide 1.4.305 gives `tree` as it moves it aside to delete it (`restored`)."""
    return bool(re.fullmatch(rf"\.orca-trash-{UUID}|{re.escape(tree.name)}-orca-restored-{UUID}", name, re.I))


def owners(launches: Mapping[str, Mapping], folder: Path) -> list[str]:
    """The unretired lanes of `launches` (lane → launch record) whose tree Orca may have moved aside to
    delete as `folder`: their records have its directory identity (`_identity`), and Orca gives their trees
    its name (`moved_aside`). A filesystem may give a gone tree's freed inode to another lane's tree, and
    `.orca-trash-` names no lane, so `folder` is a lane's only when that lane is the one owner (#696); a
    retired lane's tree is gone, so its record names none, and so is the tree of one whose retire found it
    gone, which drops its identity (`OrcaTree.remove`, #702)."""
    identity = _identity(folder)
    return [
        lane
        for lane, launch in launches.items()
        if identity
        and not launch.get("retired")
        and launch.get("identity") == identity
        and moved_aside(Path(launch["worktree"]), folder.name)
    ]


def restored(tree: Path, lane: str, launches: Mapping[str, Mapping]) -> tuple[str, ...] | None:
    """Move the lane's tree back to its path when an Orca removal moved it aside and left it: orca-ide
    1.4.305 renames a tree whose `.git` git's removal left to `.orca-trash-<uuid>` beside it, deletes it
    there and leaves what it cannot delete, or moves it back as `<name>-orca-restored-<uuid>` (recorded:
    `worktree-rm-trashed.json`, its source). Found by those names and the directory identity the lane's
    record of `launches` has, the lane its one owner (`owners`), so steward's deletion deletes what is left
    and names the tree where the owner looks for it. None once it is back, or when no such directory is
    there; else why it is where it is, as a refusal's cause, where it is behind its marker (#574): one
    another unretired lane's record names too stays there, as it may be that lane's (#696)."""
    found = None
    try:
        with os.scandir(tree.parent) as entries:
            named = [Path(entry.path) for entry in entries if moved_aside(tree, entry.name)]
        for found in named:
            if (held := owners(launches, found)) == [lane]:
                os.rename(found, tree)
                break
            if lane in held:
                others = ", ".join(owner for owner in held if owner != lane)
                why = (
                    f"the record of {others} names the tree Orca moved aside to delete too, so steward "
                    "cannot tell whose it is and leaves it there, where `steward doctor` names the step "
                    "that removes it"
                )
                return Marked((why,)).marked("It is at", Written(str(found)))
    except FileNotFoundError:  # no folder of trees, so nothing Orca moved there
        return None
    except OSError as error:
        why = f"steward could not move back the tree Orca moved aside to delete ({error.strerror or error})"
        return Marked((why,)).marked("It is at", *((Written(str(found)),) if found else ()))
    return None


def _retried(error: orca.OrcaError) -> str:
    """The step for a removal `error` stopped: when Orca gave no answer (`Unanswered`, #71), wait for one,
    then retry; when it answered in a shape steward does not read (`ContractError`), which every retry gets
    again, run the Orca steward reads; else clear what it names."""
    if isinstance(error, orca.ContractError):
        return f"run Orca {orca.PROVEN}, whose answers steward reads, or a steward that reads this Orca's"
    return RETRY if isinstance(error, orca.Unanswered) else "clear that"
