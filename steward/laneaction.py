"""What every `steward lane` action shares: its usage error, what an option may hold (`check_utf8`) and the
repo it names, its voice (`say`), the lane it acts on (`state`) and that lane's backend on the coordinator's
side (`owner_backend`), and the one form of what a refusal names (`joined`, `shown`)."""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Mapping
from pathlib import Path

from steward import config, dispatch, lanerecord, lanes, log, orcabackend, plain
from steward.log import recordable
from steward.refusals import Marked, Refused, Written, escaped


class UsageError(ValueError):
    """An argument is malformed or missing: exit 2, as argparse does."""


def say(action: str, *said: str, lane: str = "") -> None:
    with contextlib.suppress(OSError):  # its reader is gone: what the caller does next is still done
        print(log.inert(f"steward lane {action}: {lane and f'{lane}: '}{recordable(*said)}"), file=sys.stderr)


BACKENDS = {"plain": plain.PlainBackend, "orca": orcabackend.OrcaBackend}


def owner_backend(root: Path, lane: str, environ: Mapping[str, str]) -> dispatch.DispatchBackend:
    """The coordinator's side: the backend of this host's launch record, never one a lane's event names."""
    return BACKENDS[lanerecord.owned(root, lane)["backend"]](root, environ)


def joined(reasons: list[tuple[str, ...]], by: str = "; ") -> Marked:
    """The parts of `reasons`, each a refusal's parts, as one refusal's (`Marked`): steward's words of each,
    joined `by`, semicolons or a list's commas, then what each holds behind its markers, in order."""
    split = [Marked(reason).split() for reason in reasons]
    words = [part for own, _ in split if own for part in (by, *own)][1:]
    return Marked((*words, *(part for _, marked in split for part in marked)))


def check_utf8(args: argparse.Namespace, *options: str) -> None:
    """Refuse an option's value that is not UTF-8, which the log and a command sent to a machine are."""
    for option in options:
        value = str(getattr(args, option))
        if escaped(value) != value:
            raise UsageError(f"--{option} {escaped(value)} is not UTF-8")


def repo(project: config.Config, name: str | None) -> config.Repo:
    if name is None:
        if len(project.repos) != 1:
            raise UsageError(f"pass --repo: the project has {len(project.repos)} repos")
        return project.repos[0]
    for repo in project.repos:
        if repo.name == name:
            return repo
    raise UsageError(f"no repo {name!r} in project.toml ({', '.join(repo.name for repo in project.repos)})")


def state(root: Path, lane: str) -> lanes.Lane:
    found = lanes.read(root, lane)
    if found is None:
        sent = lanes.status(root, lane) == "sent"  # to another machine, whose log is not here yet
        raise Refused(f"the log here holds no start of {lane} yet" if sent else f"no lane {lane} in {root}")
    return found


def shown(names: set[str]) -> Written:
    """`names`, which a lane chose, sorted, at most ten of them."""
    names = sorted(names)
    return Written(", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else ""))
