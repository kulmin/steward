"""How every git of steward's runs (`git`): in the one repository it is given, with no hook, transport or
setting a lane chose, bounded in time and in heap (`bounded`, `heap`), refusing as `Failed` or `Warned`."""

from __future__ import annotations

import contextlib
import itertools
import os
import re
import resource
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Literal

from steward import children, filesystem
from steward.refusals import Marked, Refusal, Written

SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# githooks(5)'s events, each of which `hook.<event>.enabled=false` turns off whole (git 2.54 and later).
HOOKS = (
    "applypatch-msg pre-applypatch post-applypatch pre-commit pre-merge-commit prepare-commit-msg commit-msg "
    "post-commit pre-rebase post-checkout post-merge pre-push pre-receive update proc-receive post-receive "
    "post-update reference-transaction push-to-checkout pre-auto-gc post-rewrite sendemail-validate "
    "fsmonitor-watchman p4-changelist p4-prepare-changelist p4-post-changelist p4-pre-submit "
    "post-index-change"
)
# What every git steward runs leaves off, as `-c`, which outranks every config file, the owner's too: no
# detached `git maintenance run --auto` (after a commit, fetch or merge), which could still be writing into
# a .git that steward renames or removes, nor an fsmonitor daemon, which outlives the call too (empty is off
# both to the hook path of git 2.35 and before and to the bool since); no hook, in a hooks directory or, from
# git 2.54, in config; no signature check that `log` runs unasked; and no checkout that recurses into a
# submodule, whose git reads that submodule's config, which a lane may write.
OFF = (
    "maintenance.auto=false",
    "core.fsmonitor=",
    "core.hooksPath=/dev/null",
    *(f"hook.{event}.enabled=false" for event in HOOKS.split()),
    "log.showSignature=false",
    "submodule.recurse=false",
)
GIT_WAIT = 60  # seconds a git of steward's may take (`git`)
# And the heap, in bytes (`git`, RLIMIT_DATA): so a file a lane made endless, a ref linked to /dev/zero or a
# sparse HEAD of any size, which git reads to its end, costs the host no more (#216). No git of steward's
# needs near it: a pack, which git maps from its file, never counts, and a fetch's index-pack runs on few
# threads (`git`). A host may refuse it (`heap`).
GIT_MEMORY = 2 << 30
CHECKOUT_WAIT = 3600  # and the one that writes a lane's whole tree (`lanetree.add_worktree`)
# And the span a git that moves a whole repository, a clone, a fetch or a submodule update, may go while its
# git directory does not change at all (`git`'s `grows`): however long it takes while it progresses
GIT_STALL = 120


class Failed(Refusal):
    """A git of steward's that ran and exited non-zero (`git`), in the one form (`Marked`): steward's words,
    the git that failed, then its command behind `The command` when it names what a lane or origin chose,
    and what git said behind `Git said`. The one refusal a bit a lane took off the shared store can cause
    (`startchecks.denied`)."""


class Warned(Refusal):
    """A `quiet` git's refusal (`git`), as `Failed`: its last part is what git said on stderr."""


def git(
    *args: str | tuple[str, ...],
    cwd: Path,
    check: bool = True,
    env: Mapping[str, str] | None = None,
    errors: str = "replace",
    stdin: str = "",
    remote: str | Literal[True] | None = None,
    ok: tuple[int, ...] = (0,),
    wait: int | None = None,
    quiet: bool = False,
    grows: Path | None = None,
) -> str:
    """git in the repository at `cwd`, and no other: git never looks above `cwd` for one, so a directory that
    is no repository (a lane's tree a removal left without its `.git`) refuses, never reaching the project
    root's repository or any other around it. On a lane's repository it runs against steward's own git
    common directory (`owngit.source_git`, `owngit.lane_git`), which holds no config a lane may write, save
    where it reads the repository's config itself: to find that directory (`owngit.common_dir`), to read the
    owner's settings as git resolves them, each file that config includes too (`owngit.settings`), following
    an include only where it gives no power beyond a direct key and refusing one into a file a lane writes
    though it cannot write that config, and as the owner's own git in their checkout (a `True` remote, below).
    It runs no hook nor anything else `OFF` names, and no transport at all (`GIT_ALLOW_PROTOCOL`, which
    outranks every `protocol.*.allow`), so neither a promisor's lazy fetch nor a submodule's. Nor does any
    `GIT_*` variable of the environment steward runs in, which a lane's may set (a `GIT_DIR`, a
    `GIT_CONFIG_*`), reach it: only `env`, steward's own for the call. No replace ref, which any lane may
    write in the shared repository, stands in for an object that it or any git it runs reads (#122). No
    checkout fetches LFS content, so git-lfs asks no host (`lanetree.add_worktree`). A `cwd` that is gone, or
    no directory, refuses as git's failure does. Its input is `stdin`, which holds any count of revisions an
    argv cannot. A `remote` call, the one kind that may reach a host, is given origin's URL, as
    `gitfetch.origin_url` gives it, in `remote`, which it sets as `remote.origin.url`, with origin as the
    promisor, so a partial clone's lazy fetch asks that URL by these settings, never a promisor a lane's
    config names, and writes nothing to steward's config (#144); or, `True`, by the remotes the repository's
    own config names, the owner's, whatever name they give origin, for the owner's own git in their checkout
    (resume's submodule update). It allows https, ssh and file, and runs against steward's own common
    directory (`owngit.source_git`, `owngit.lane_git`, `lanetree.add_worktree`'s checkout), and its fetch's
    index-pack takes 3 threads, whatever the host's CPUs and the owner's `pack.threads`, so it stays within
    `heap` (#230). The owner's global and system config applies, each `includeIf` of theirs matching as in the
    repository, save `"hasconfig:remote.*.url:"`, which git before 2.36 never matches, and
    git 2.36 or newer matches on the remote URLs that config sets and, on a call that may reach origin, the
    URL steward asks origin by (`gitfetch.origin_url`), never one the repository's config sets. No config a
    lane wrote picks its URL or transport, but on a `True` call, which goes by the repository's config as the
    owner's own git there does. It asks no one: no terminal for ssh to ask on, with git's prompt and every
    askpass off. It goes by https or ssh, or to a local repository, whatever transport the owner's config
    names. No call waits on anything for long, a file a lane made neither (a FIFO a lane-written
    `include.path`, its index, a `.gitattributes` or a tree's registration names, #141): each runs in a
    process group of its own and refuses once `wait` seconds pass (`GIT_WAIT`, or `CHECKOUT_WAIT` for the
    checkout that writes a lane's whole tree, `lanetree.add_worktree`), or, for a git that moves a whole
    repository, once `GIT_STALL` seconds pass in which `grows`, its git directory or a clone's whole
    destination, did not change at all (`_changed`: the bytes of its objects and packs, a pack in progress
    too, which git writes as they come, whatever it says, up or down, as the owner's gc may delete there
    meanwhile, and its newest mtime), so one that progresses runs to its end, however long, and one that
    stalls refuses; nor does it outlive its call, however it is left (`children.group`). Nor does any read a
    file a lane made endless to its end: each, and what it runs, takes at most `heap`, past which it fails at
    once (#216), or, on a host that refuses that bound, runs without it (#229). One that exits with a code not
    `ok` refuses as `Failed`, git's words behind a marker. A git that cannot be set up refuses in one line
    too. A `quiet` call refuses as `Warned` on whatever git says on stderr, even when it succeeds, in git's
    own untranslated words (`LC_ALL=C`), so its caller can quote them."""
    wait = GIT_WAIT if wait is None else wait
    fixed = {
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_CEILING_DIRECTORIES": str(Path(cwd).resolve().parent),
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    if quiet:
        fixed["LC_ALL"] = "C"
    if remote:
        fixed |= {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "SSH_ASKPASS_REQUIRE": "never",
            "GIT_ALLOW_PROTOCOL": "https:ssh:file",
        }
    # Each thread of a fetch's index-pack holds a delta base and the object it rebuilds from it, up to 100 MiB
    # each on GitHub, and git's own count is half the CPUs, up to 20: a fetch of 3 million objects and 30
    # files of 64 MiB took 3.6 GiB of heap at 20 threads, and 0.7 GiB, as fast, at 3 (#230).
    # As the promisor, which a lazy fetch the call starts asks with these settings (#144), with the filter
    # that fetch asks by, so it never writes one into steward's own config. Not for a git that moves a whole
    # repository (`grows`), which asks origin for all it needs and whose settings reach each git it runs, a
    # submodule's fetch too, which would then take the filter: what it makes is whole, as the owner's git
    # needs it. Each pack it gets stays a pack, which index-pack writes as it comes, where unpack-objects
    # writes an object only once the whole of it is here (`_changed`). A fetch reads `fetch.unpackLimit`,
    # which the command line sets over any config the owner has, and `transfer.unpackLimit` only without it.
    if grows is None:
        whole = ("remote.origin.promisor=true", "remote.origin.partialclonefilter=blob:none")
    else:
        whole = ("fetch.unpackLimit=1",)
    asked = (f"remote.origin.url={remote}",) if isinstance(remote, str) else ()
    settings = (*OFF, *asked, *whole, "pack.threads=3") if remote else OFF
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    # Commit text and names git cannot give as UTF-8 come back with replacement characters, never a crash,
    # unless the caller reads paths (`errors="surrogateescape"`), which then name the files they are. A
    # refusal's text always has replacements, so it can be printed and recorded whatever git said. Its command
    # is steward's text, but for a name the owner, a lane or origin chose (a branch, a config key), which its
    # caller gives `Written`, alone or as a part of an arg given as its parts (`refs/heads/`, the name). A
    # refusal names a command that holds one by its words before its first option or name alone, and quotes
    # it whole only behind a marker of its own, after any step its caller adds: git takes a branch that reads
    # as a step, such as one with U+00A0 for its spaces (#318).
    words = [(arg,) if isinstance(arg, str) else arg for arg in args]
    command = [part for word in words for part in (" ", *word)][1:]
    named, quoted = ("git ", *command), Marked(())
    if any(isinstance(part, Written) for part in command):
        quoted = quoted.marked("The command", *named)
        mine = itertools.takewhile(
            lambda word: len(word) == 1 and type(word[0]) is str and word[0][:1] != "-", words
        )
        named = (" ".join(("git", *(word for (word,) in mine))),)

    try:  # its group too: the ssh or credential helper it started, which would outlive it
        with children.group(
            ["git", *(word for setting in settings for word in ("-c", setting)), *map("".join, words)],
            starting=bounded,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**environment, **(env or {}), **fixed},
        ) as child:
            # Retried while that changes: `communicate` loses no output
            last = _changed(grows) if grows else None
            while True:
                try:
                    stdout, stderr = child.communicate(
                        stdin.encode(errors="surrogateescape"), timeout=wait if grows is None else GIT_STALL
                    )
                    break
                except subprocess.TimeoutExpired:
                    if grows is None:
                        raise Refusal(*named, f" in {cwd} gave no answer in {wait} s", *quoted) from None
                    if (now := _changed(grows)) == last:
                        stalled = f" in {cwd} made no progress in {GIT_STALL} s: {grows} did not change"
                        raise Refusal(*named, stalled, *quoted) from None
                    last = now
    except OSError as error:
        raise Refusal(*named, f" could not run in {cwd}: {error.strerror}", *quoted) from None
    except subprocess.SubprocessError as error:  # its start failed (`bounded`)
        raise Refusal(*named, f" could not be set up in {cwd}: ", Written(str(error)), *quoted) from None
    if check and child.returncode not in ok:
        said = (stderr.strip() or stdout.strip()).decode(errors="replace")
        raise Failed(*Marked((*named, " failed", *quoted)).marked("Git said", Written(said)))
    if quiet and (warned := stderr.decode(errors="surrogateescape").strip()):
        raise Warned(*Marked((*named, " warned", *quoted)).marked("Git said", Written(warned)))
    # Only the trailing newline: a name may start or end with other whitespace, such as U+00A0.
    return stdout.decode(errors=errors).removesuffix("\n")


def _changed(top: Path) -> tuple[int, int]:
    """The bytes of the files under `top`, a git directory or a clone's, and the newest mtime of it and all in
    it, by one walk that follows no link and recurses at no depth (`filesystem.directories`): what changes as
    a git that moves a whole repository progresses (`git`'s `grows`), its loose objects, its packs, the one it
    receives (`objects/pack/tmp_pack_*`) and its submodules' (`modules/`). A file gone, or one steward cannot
    look at, as the walk reaches it counts nothing: a pack renamed whole counts under its new name."""
    total, newest = 0, 0
    with contextlib.suppress(OSError):  # each directory below it counts by its entry in the one above it
        newest = os.lstat(top).st_mtime_ns
    for _, fd, entries, *_ in filesystem.directories(str(top)):
        for entry in entries if fd is not None else ():
            with contextlib.suppress(OSError):
                found = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                total += 0 if entry.is_dir(follow_symlinks=False) else found.st_size
                newest = max(newest, found.st_mtime_ns)
    return total, newest


@contextlib.contextmanager
def bounded() -> Iterator[bool]:
    """Where every git of steward's starts: within it steward's own soft RLIMIT_DATA is its gits' heap bound
    (`heap`), which a git started there keeps, as a child keeps every limit of the process that starts it, and
    however it is left, steward's own is back. A `preexec_fn` would set the bound in the child instead, but
    makes Python fork the whole of steward and run Python there, where without one it vforks: 2.8 ms of CPU
    for each git against 0.95 (#416). It holds the lock of every start (`children.STARTING`) from its set to
    its restore, so no other start, on any thread, interleaves them or keeps the bound. It yields whether the
    bound holds: a host may refuse it, as XNU does, and a git then starts without it (`doctor`); any other
    failure to set it is the git's failure to be set up, as SubprocessError."""
    with children.STARTING:
        own = resource.getrlimit(resource.RLIMIT_DATA)
        try:
            resource.setrlimit(resource.RLIMIT_DATA, heap())
        except (ValueError, OSError):  # XNU's refusal
            own = None
        except Exception as error:
            unset = f"its heap bound could not be set ({type(error).__name__})"
            raise subprocess.SubprocessError(unset) from None
        try:
            yield own is not None
        finally:
            if own is not None:
                resource.setrlimit(resource.RLIMIT_DATA, own)


def heap() -> tuple[int, int]:
    """The heap bound each git of steward's runs with (`bounded`), RLIMIT_DATA's soft and hard limits:
    `GIT_MEMORY`, or the owner's lower limit. XNU refuses it, as any RLIMIT_DATA below the size of the whole
    address map, which macOS's shared region alone passes, so there git runs without it (`doctor`)."""
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)  # the owner's own, when lower, stays
    return (GIT_MEMORY if soft == resource.RLIM_INFINITY else min(soft, GIT_MEMORY), hard)
