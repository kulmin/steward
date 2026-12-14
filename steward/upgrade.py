"""`steward watch orca` and `steward upgrade-orca`: this host's Orca moves to the version steward is proven on
(`orca.PROVEN`) by itself, when that is safe (DESIGN §2, "Orca moves to the proven version", #586).

Three processes take part. The watcher, which each `steward root` arms, looks whether the move may be made and
fetches both packages, the proven one and the installed one to go back to. A systemd unit of its own
(`steward upgrade-orca --now`), which outlives Orca and every coordinator, then makes it: under the host's
lock, which every lane start of every project here takes too (`starting`), it tries all that can refuse, ends
each coordinator in an Orca terminal, stops Orca by its own unit, installs, starts Orca, and starts each
coordinator again. Whatever fails, it leaves a working Orca if it can and says so once. What it does is in
`state.json` from before the first coordinator ends until each runs again, so a unit that was killed, which
systemd starts again, or a reboot's next watcher ends what it began. All it keeps is in `local/orca/` of the
project that holds steward's checkout.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import dispatch, events, lanes, log, orca, orcabackend, plain, pr, process, watch
from steward.config import AGENTS
from steward.dispatch import Marked, Refusal, Refused, Written, parts
from steward.project import registered, resolve

REPO, PACKAGE = "stablyai/orca", "orca-ide"  # whose releases hold each version's package, and its name
UNIT = "steward-orca"  # the systemd unit that makes the move, so one at a time
PASSED = ("PATH", "HOME", "XDG_CONFIG_HOME", "ORCA_CLI_COMMAND", "ORCA_USER_DATA_PATH")  # what it is given
# The variables that show a command runs for the coordinator in the terminal they name (`orca.coordinator`)
EVIDENCE = ("ORCA_WORKTREE_ID", "ORCA_TERMINAL_HANDLE", "ORCA_PANE_KEY")
APT = ("-y", "--no-remove", "--allow-change-held-packages", "-o", "DPkg::Lock::Timeout=120")
AGAIN = 3600  # seconds until what failed before Orca was stopped is tried again
FETCH_WAIT = 1800  # seconds a package's download may take
APT_WAIT = 900  # seconds one apt-get may take
STOP_WAIT = 120  # seconds Orca's unit may take to stop, past systemd's own 90 s until it kills
READY_WAIT = 120.0  # seconds a started Orca may take to answer as ready
ANSWER_WAIT = 15.0  # seconds one that should run may take to answer
SETTLE = 25.0  # seconds a started Orca gets to bring its terminals back, maybe with a session in one
END_WAITS = (
    (signal.SIGTERM, 30.0),
    (signal.SIGKILL, 10.0),
)  # how a coordinator ends, and how long each may take
STAYS = 5.0  # seconds a coordinator must run on once it started, as its agent may refuse to
ROOT_WAIT = 120.0  # seconds a coordinator's start may take, its terminal's too
PROMPT = (
    "Steward started this root again after it restarted Orca. Coordinate the project: follow the "
    "steward-coordinator skill from its Start."
)
STATE = {
    "target": str,
    "old": str,
    "held": bool,
    "digests": [str],  # of the proven version's package, and of the old one's
    "argv": [events.ARGUMENT],  # how Orca was started
    "roots": [{"root": Path, "agent": str, "pid": int, "orca": dict.fromkeys(EVIDENCE, events.ARGUMENT)}],
    "why": str,  # why the last move failed: it is over
    "stopped": bool,  # whether it failed past the first coordinator's end, so only a hand tries it again
    "at": float,
}


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--now",
        nargs=3,
        metavar=("<old>", "<digest>", "<old digest>"),
        help=f"make the move in this process: what the systemd unit {UNIT} runs, never a hand",
    )


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        if args.now:
            _move(root, environ, *args.now)
            return 0
        if not _older(version := orca.version(environ)):
            shown = Written(version) if version else "of no known version"
            raise Refusal(f"steward moves only an older Orca to {orca.PROVEN}, and this host's is ", shown)
        if why := cannot(environ):
            raise Refusal(*why)
        if busy := lanes.on_host(environ):
            raise Refusal("lanes are live on this host, which a restart of Orca would end: ", _shown(busy))
        _begin(root, environ)
        print(f"the systemd unit {UNIT} moves Orca to {orca.PROVEN}; `journalctl --user -u {UNIT}` shows it")
    except watch.ERRORS as error:
        print(log.inert(f"steward upgrade-orca: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    return 0


def _older(version: str | None) -> bool:
    """Whether `version` is a release before the proven one: never a newer, a pre-release's or an unknown."""
    if not re.fullmatch(r"\d+(\.\d+)+", version or ""):
        return False
    one, proven = (tuple(map(int, each.split("."))) for each in (version, orca.PROVEN))
    return one < proven


# What the host holds: the lock, the packages and the state.


def _kept() -> Path | None:
    """`local/orca/` of the project whose `src/<name>` steward runs from, the one place every project of this
    host finds; by the path alone, as a project.toml being edited must not hide the lock. None elsewhere."""
    tool = dispatch.CHECKOUT
    project = tool.parent.parent
    there = tool.parent.name == "src" and (project / "project.toml").is_file()
    return events.local_dir(project) / "orca" if there else None


def _lock(kept: Path, name: str = "lock", shared: bool = False) -> contextlib.AbstractContextManager[int]:
    """The lock of the move, or of its fetch by `name`; 0 at once while another holds it."""
    cause = "steward cannot take the lock of Orca's upgrade, so it cannot tell whether one runs"
    return watch.locked(kept / name, top=kept.parent, cause=cause, timeout=0, shared=shared)


@contextlib.contextmanager
def starting() -> Iterator[None]:
    """Where a lane starts: no move begins until it has a launch record or refused, and it refuses while one
    is under way. The kernel frees a killed move's lock, so none holds lane starts off for good."""
    if (kept := _kept()) is None:  # no move runs from here
        yield
        return
    with _lock(kept, shared=True) as free:
        if not free:
            raise Refused(
                f"steward moves this host's Orca to {orca.PROVEN} now, which restarts it, so no lane starts "
                "until each coordinator runs again, a few minutes: start the lane again then"
            )
        yield


def _state(kept: Path | None) -> dict:
    return (kept and events.stored(kept / "state.json", STATE, top=kept.parent)) or {}


def _save(kept: Path, state: dict) -> None:
    events.replace(kept / "state.json", json.dumps(state), top=kept.parent)


def _under_way(state: dict) -> bool:
    return state.get("roots") is not None


# Whether the move may be made.


def _said(*argv: str, wait: float = 30.0) -> str:
    """What `argv` printed; Refused when it cannot run, fails or takes over `wait` seconds."""
    shown = f"`{shlex.join(argv)}`"
    pipes = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
    try:
        with process.group([*argv], **pipes) as child:
            said = child.communicate(timeout=wait)[0].decode(errors="replace").strip()
    except (OSError, ValueError) as error:
        raise Refusal(
            *Marked((f"{shown} could not run",)).marked("The system said", Written(str(error)))
        ) from None
    except subprocess.TimeoutExpired:
        raise Refused(f"{shown} gave no answer in {wait:g} s") from None
    if child.returncode:
        raise Refusal(*Marked((f"{shown} failed",)).marked("It said", Written(said[-500:] or "nothing")))
    return said


_sudo = functools.partial(_said, "sudo", "-n")


class Package(NamedTuple):
    wants: str  # `hold` while the owner holds it
    version: str
    arch: str


def _owned(path: str) -> bool:
    """Whether Orca's package installed the file at `path`."""
    try:
        return _said("dpkg-query", "--search", path).split(":")[0] == PACKAGE
    except Refused:  # no dpkg here, or no package's file
        return False


def _package(environ: Mapping[str, str]) -> Package | None:
    """The package that installed the Orca whose CLI this is, or None when none did."""
    cli = orca.cli(environ)
    if not (cli and _owned(os.path.realpath(cli))):
        return None
    shown = "--showformat=${db:Status-Want} ${Version} ${Architecture}"
    return Package(*_said("dpkg-query", "--show", shown, PACKAGE).split())


def _app() -> tuple[str, int] | None:
    """The scope the running Orca is in and its main process, or None unless there is exactly one. Orca's
    Chromium puts each Orca into a scope of its own as it starts, `app-orca-<its pid>.scope`, however it was
    started; the GNOME screen reader of that name may have one too, which is no file of the package's."""
    listed = _said(
        *("systemctl", "--user", "list-units", "--type=scope", "--state=running", "--plain", "--no-legend"),
        "app-orca-*.scope",
    )
    found = []
    for line in listed.splitlines():
        if named := re.fullmatch(r"app-orca-(\d+)\.scope", line.split()[0]):
            with contextlib.suppress(OSError):  # it has ended
                if _owned(os.readlink(f"/proc/{named[1]}/exe")):
                    found.append((named[0], int(named[1])))
    return found[0] if len(found) == 1 else None


def _environ(pid: int) -> dict[str, str]:
    """The environment process `pid` was started with; empty once it ended."""
    try:
        entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:  # gone, or another user's
        return {}
    return dict(os.fsdecode(entry).split("=", 1) for entry in entries if b"=" in entry)


def _sessions(root: Path) -> dict[int, dict[str, str]]:
    """Each process of a coordinator's session of `root` in an Orca terminal, by its PID, with its
    environment: the root `steward root` recorded, and every agent that runs in an Orca terminal at the root,
    so one Orca or a hand started too. One outside Orca, as in a tmux, outlives Orca's restart: none."""
    recorded, found = (watch.armed(root) or {}).get("pid"), {}
    for name in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError):
            if int(name) == recorded or Path(f"/proc/{name}/comm").read_text().strip() in AGENTS:
                environ = _environ(int(name))
                if "STEWARD_LANE" not in environ and orca.in_terminal(environ, root)[0]:
                    found[int(name)] = environ
    return found


def _strangers(root: Path) -> list[int]:
    """The sessions (`_sessions`) in another terminal than the root `steward root` recorded."""
    sessions, recorded = _sessions(root), (watch.armed(root) or {}).get("pid")
    own = sessions.get(recorded, {}).get("ORCA_TERMINAL_HANDLE")
    return sorted(pid for pid, environ in sessions.items() if environ["ORCA_TERMINAL_HANDLE"] != own)


def cannot(environ: Mapping[str, str]) -> tuple[str, ...]:
    """Why this host cannot move its Orca by itself, with the step that does (a refusal's parts), or none."""
    page = f"https://github.com/{REPO}/releases/tag/v{orca.PROVEN}"
    step = f"install Orca {orca.PROVEN} from {page}, then quit Orca and start it again"
    if not sys.platform.startswith("linux") or _package(environ) is None:
        return (f"steward moves only an Orca its .deb package installed on Linux, which this is not: {step}",)
    if _kept() is None:
        return (f"the steward that runs is no project's src/<name>, where it would keep the package: {step}",)
    try:
        for harmless in (("apt-get", "--version"), ("apt-mark", "showhold")):
            _sudo(*harmless)
    except Refused:
        allow = "or let `sudo` run apt-get and apt-mark without a password, and steward does it"
        return (f"`sudo` asks for a password here: {step}; {allow}",)
    if _app() is None:
        return (f"no Orca runs in a systemd scope of its own, by which steward would stop it: {step}",)
    for root in registered(environ):
        if found := _strangers(root):
            pids = ", ".join(map(str, found))
            return (
                f"a session `steward root` did not start runs in an Orca terminal at {root} (pid {pids}), "
                "which steward could not start again as it was: end it there",
            )
    return ()


def _shown(busy: list[tuple[Path, str]]) -> str:
    return ", ".join(f"{lane} of {root}" for root, lane in busy)


def outlook(environ: Mapping[str, str], version: str | None) -> tuple[str, ...]:
    """What happens to an Orca other than the proven one, as doctor's `orca.cli` line says it: an older one
    moves by itself, or the step that moves it; any other is a lane's to prove steward on."""
    if not _older(version):
        return ("re-prove it on ", Written(version) if version else "this Orca")
    itself = "steward moves it there by itself while a root runs"
    state = _state(_kept())
    try:
        if why := cannot(environ):
            return why
        if state.get("why") and state.get("target") == orca.PROVEN:  # the last try's, its step in it
            return (Written(state["why"]),)
        busy = lanes.on_host(environ)
    except watch.ERRORS as error:
        return Marked((f"{itself}, but cannot tell now whether it may",)).marked("Why", *parts(error))
    return (f"{itself}, once no lane is live on this host; live: {_shown(busy)}" if busy else itself,)


# The watcher: look, fetch, and start the unit.


def _tick(root: Path, environ: dict[str, str], *_) -> None:
    """Begin the move when it is due and may be made, or end one a kill or a reboot cut off. What fails
    before Orca is stopped is tried again after AGAIN, as a download may pass then; what failed past that
    only by a hand, as each try restarts Orca and every coordinator."""
    kept = _kept()
    state = _state(kept)
    if not _under_way(state):
        if not _older(orca.version(environ)):
            return
        waits = state.get("stopped") or 0 <= time.time() - state.get("at", 0.0) < AGAIN
        if state.get("target") == orca.PROVEN and waits:
            return
        if cannot(environ) or lanes.on_host(environ):  # doctor says which
            return
    try:
        _begin(root, environ)
    except watch.ERRORS as error:
        if not _under_way(state):
            _refused(kept, root, environ, error)
            return
        _tell([root], environ, _why("the move of Orca that was cut off cannot be ended yet", error))


def _begin(root: Path, environ: dict[str, str]) -> None:
    """Fetch both packages and start the unit that makes the move, unless it runs or another project's
    watcher does this now."""
    kept = _kept()
    if kept is None:
        raise Refused("steward's checkout is no longer a project's src/<name>")
    with _lock(kept, "fetch.lock") as alone:
        idle = _said("systemctl", "--user", "show", "--property=ActiveState", "--value", UNIT) == "inactive"
        if alone and idle:
            _launch(root, environ, *_fetch(environ, kept))


def _fetch(environ: dict[str, str], kept: Path) -> tuple[str, str, str]:
    """The version the move goes back to, and the digests of the proven package and of that one's, once
    `kept` holds both; of a move that was cut off, those it began with."""
    state = _state(kept)
    if _under_way(state):
        return state["old"], *state["digests"]
    if (package := _package(environ)) is None:
        raise Refused("this host's Orca is no longer from its package")
    return package.version, *(_fetched(each, package.arch, kept) for each in (orca.PROVEN, package.version))


def _launch(root: Path, environ: dict[str, str], *move: str) -> None:
    """Start the unit that makes the `move`, its old version and the two digests."""
    unit = ["systemd-run", "--user", "--quiet", "--collect", f"--unit={UNIT}", f"--working-directory={root}"]
    # Orca outlives the unit that starts it, and a killed move is started again to end what it began
    properties = ("KillMode=process", "Restart=on-failure", "RestartSec=5")
    properties += ("StartLimitIntervalSec=3600", "StartLimitBurst=3")
    unit += [f"--property={each}" for each in properties]
    unit += [f"--setenv={name}" for name in PASSED if name in environ]
    steward = [sys.executable, str(dispatch.CHECKOUT / "bin" / "steward"), "--project", str(root)]
    _said(*unit, *steward, "upgrade-orca", "--now", *move)


def _file(version: str, arch: str) -> str:
    return f"{PACKAGE}_{version}_{arch}.deb"


def _verified(path: Path, digest: str) -> bool:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == digest


def _fetched(version: str, arch: str, kept: Path) -> str:
    """The digest Orca's release of `version` publishes of its package, once `kept` holds that package."""
    name, tag = _file(version, arch), f"v{version}"
    pick = f'.assets[] | select(.name == "{name}") | .digest'
    said = pr._gh("api", f"repos/{REPO}/releases/tags/{tag}", "--jq", pick).strip()
    if not (digest := re.fullmatch(r"sha256:([0-9a-f]{64})", said)):
        raise Refused(f"Orca's release {tag} publishes no digest of {name}, so steward does not install it")
    path = kept / name
    if not (path.is_file() and _verified(path, digest[1])):
        fetch = ["release", "download", tag, "--repo", REPO, "--pattern", name]
        fetch += ["--dir", str(kept), "--clobber"]
        pr._gh(*fetch, wait=FETCH_WAIT)
    if not _verified(path, digest[1]):
        path.unlink()
        raise Refused(f"the {name} that arrived is not the one whose digest Orca's release {tag} publishes")
    return digest[1]


# The unit: make the move.


def _move(root: Path, environ: dict[str, str], old: str, digest: str, old_digest: str) -> None:
    """Make the move, or end one that was cut off, under the host's lock: never while a lane starts."""
    kept, package = _kept(), _package(environ)
    if kept is None or package is None:
        raise Refused("this host's Orca is no longer from its package, or steward's checkout moved")
    new, back = (kept / _file(version, package.arch) for version in (orca.PROVEN, old))
    with _lock(kept) as alone:
        if not alone:
            return
        state = _state(kept)
        if cut := _under_way(state):  # Orca's environment went with the killed unit, so the session's
            start = functools.partial(_start, state.get("argv") or [], environ, str(Path.home()), environ)
            proven = _ready(environ, ANSWER_WAIT) == orca.PROVEN
            failed = () if proven else ("it was cut off, as by a kill or a reboot",)
        else:
            if not _older(package.version) or lanes.on_host(environ):
                return  # since the watcher looked: its next tick looks again
            try:
                state, start = _tried(environ, package, {new: digest, back: old_digest})
            except watch.ERRORS as error:
                _refused(kept, root, environ, error)
                return
            _save(kept, state)
            failed = _swapped(state, environ, new, start)
        if failed and not _ready(environ, ANSWER_WAIT) and (worse := _restored(back, old_digest, start)):
            failed = Marked(failed).then("; going back failed too: ", *worse)
        _settled(kept, root, environ, state, failed, cut)


def _tried(
    environ: dict[str, str], package: Package, packages: dict[Path, str]
) -> tuple[dict, Callable[[], None]]:
    """Try all that can refuse while Orca still runs: whether the host can, each package's digest, the
    install, the download of what else it needs, and the hold. Returns the move's state, and what starts
    Orca again as it was started, with its environment, kept in memory alone as it may hold a secret."""
    if why := cannot(environ):
        raise Refusal(*why)
    for path, digest in packages.items():
        if not (path.is_file() and _verified(path, digest)):
            raise Refused(f"{path} is not the package whose digest Orca's release publishes")
    for trial in ("--simulate", "--download-only"):
        _sudo("apt-get", "install", trial, *APT, str(next(iter(packages))), wait=APT_WAIT)
    held = package.wants == "hold"
    if held:  # as it is already, so that it can be held again
        _sudo("apt-mark", "hold", PACKAGE)
    proc = Path(f"/proc/{_app()[1]}")
    given = [os.fsdecode(each) for each in (proc / "cmdline").read_bytes().split(b"\0")[:-1]]
    argv = [os.readlink(proc / "exe"), *given[1:]]
    start = functools.partial(_start, argv, _environ(int(proc.name)), os.readlink(proc / "cwd"), environ)
    roots = []
    for root in registered(environ):
        recorded = watch.armed(root) or {}
        if at := _sessions(root).get(recorded.get("pid")):
            evidence = {name: at[name] for name in EVIDENCE}
            roots.append({"root": str(root), **{k: recorded[k] for k in ("agent", "pid")}, "orca": evidence})
    state = {"target": orca.PROVEN, "old": package.version, "held": held, "argv": argv, "roots": roots}
    return {**state, "digests": list(packages.values())}, start


def _swapped(state: dict, environ: dict[str, str], new: Path, start: Callable[[], None]) -> tuple[str, ...]:
    """End each coordinator, stop Orca, install and start the proven one; why that failed, or nothing. The
    coordinators first: one that does not end stops the move while Orca still runs."""
    try:
        for each in state["roots"]:
            _end(Path(each["root"]))
        _stop()
        _sudo("apt-get", "install", *APT, str(new), wait=APT_WAIT)
        start()
        if (runs := _ready(environ, ANSWER_WAIT)) != orca.PROVEN:
            raise Refusal("the Orca that runs afterwards is ", Written(runs or "none"))
    except watch.ERRORS as error:
        return parts(error)
    return ()


def _restored(back: Path, digest: str, start: Callable[[], None]) -> tuple[str, ...]:
    """Install and start the Orca the move began with; why that failed, or nothing."""
    try:
        if _app():  # one that started and never got ready
            _stop()
        if not (back.is_file() and _verified(back, digest)):
            raise Refused(f"{back} is not the package whose digest Orca's release publishes")
        _sudo("apt-get", "install", "--allow-downgrades", *APT, str(back), wait=APT_WAIT)
        start()
    except watch.ERRORS as error:
        return parts(error)
    return ()


def _stop() -> None:
    """Stop Orca by its own unit alone, whose every process systemd ends."""
    if (app := _app()) is None:
        raise Refused("Orca no longer runs in a systemd scope of its own, so steward did not stop it")
    _said("systemctl", "--user", "stop", app[0], wait=STOP_WAIT)
    if _app():
        raise Refused(f"Orca still runs, or runs again, after systemd stopped {app[0]}")


def _start(argv: list[str], given: dict[str, str], cwd: str, environ: dict[str, str]) -> None:
    """Start Orca and wait until it answers as ready and has brought its terminals back."""
    quiet = {name: subprocess.DEVNULL for name in ("stdin", "stdout", "stderr")}
    subprocess.Popen(argv, env=given, cwd=cwd, start_new_session=True, **quiet)
    if _ready(environ, READY_WAIT) is None:
        raise Refused(f"the Orca steward started was not ready within {READY_WAIT:g} s")
    time.sleep(SETTLE)


def _ready(environ: dict[str, str], wait: float) -> str | None:
    """The version of the Orca that runs, once it answers as ready, or None when none did in `wait` seconds:
    a busy one may leave one call unanswered."""
    deadline = time.monotonic() + wait
    while (version := orca.running(environ)) is None and time.monotonic() < deadline:
        time.sleep(0.5)
    return version


def _end(root: Path) -> None:
    """End each session of the root's coordinator (`_sessions`): asked, then killed, through a descriptor of
    the process that was just identified, so no other under its PID is ever signalled. Never by typing
    `/exit`, which Claude Code asks to confirm while a Monitor runs, as a coordinator's always does."""
    for number, wait in END_WAITS:
        for pid in _sessions(root):
            with contextlib.suppress(ProcessLookupError):
                descriptor = os.pidfd_open(pid)
                try:
                    if pid in _sessions(root):
                        signal.pidfd_send_signal(descriptor, number)
                finally:
                    os.close(descriptor)
        deadline = time.monotonic() + wait
        while left := _sessions(root):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        else:
            return
    raise Refused(f"the coordinator of {root} (pid {', '.join(map(str, left))}) did not end, even killed")


def _settled(
    kept: Path, root: Path, environ: dict[str, str], state: dict, failed: tuple[str, ...], cut: bool
) -> None:
    """Say how the move ended, start each coordinator again, then close the move. Said first, so a
    coordinator's watchers give it the line as it starts; and what left one down once more, on the desktop
    too, as that project may have no one to read its log."""
    runs = _ready(environ, ANSWER_WAIT)
    old, roots = state.get("old"), state["roots"]
    told = list(dict.fromkeys([root, *(Path(each["root"]) for each in roots)]))
    if failed:
        now = f"Orca {runs} runs" if runs else "no Orca runs, so start it"
        step = "steward does not try again by itself: clear the cause, then run `steward upgrade-orca`"
        why = _why(f"the move from Orca {old} to {orca.PROVEN} failed; {now}; {step}. The cause", failed)
        _tell(told, environ, why)
        ended = {"target": orca.PROVEN, "why": plain.fitted(*why), "stopped": True, "at": time.time()}
    else:
        for each in told:
            _log(each, environ, "orca.moved", {"text": f"Orca moved from {old} to {orca.PROVEN}"})
        ended = {}
    if state.get("held"):  # an install takes the package off it
        try:
            _sudo("apt-mark", "hold", PACKAGE)
        except Refused as error:
            hold = f"{PACKAGE} is no longer on hold: run `sudo apt-mark hold {PACKAGE}`. The cause"
            _tell(told, environ, _why(hold, error))
    for each in roots:
        try:
            if not runs:
                raise Refused("no Orca runs")
            _again(each, environ, cut)
        except watch.ERRORS as error:
            start = f"`steward root --agent {each['agent']}`"
            step = f"look at its terminals in Orca, and start it with {start} if none runs it"
            down = _why(f"the coordinator of {each['root']} may be down: {step}. The cause", error)
            _tell(told, environ, down)
            _notify(Path(each["root"]), plain.fitted(*down))
    _save(kept, ended)
    if not failed:
        for package in kept.glob("*.deb"):
            package.unlink()


def _again(each: dict, environ: dict[str, str], cut: bool) -> None:
    """Start the coordinator of one root again, as the agent it was, in a terminal of its own, unless one
    runs; Refused unless it then runs alone. What runs there unrecorded is the old session, which Orca
    brought back, and ends first; after a move that was `cut` off, maybe long ago, it may be a hand's."""
    root = Path(each["root"])
    if (recorded := watch.armed(root)) and recorded["pid"] != each["pid"]:
        return  # the owner started one
    if cut and (found := _strangers(root)):
        raise Refused(f"a session `steward root` did not start runs there (pid {', '.join(map(str, found))})")
    _end(root)
    os.chdir(root)  # where a coordinator's Orca calls run (`orca.coordinator`)
    given = {**environ, **each["orca"]}
    launch = [str(dispatch.CHECKOUT / "bin" / "steward"), "--project", str(root), "root"]
    command = shlex.join([*launch, "--agent", each["agent"], "--prompt", PROMPT])
    deadline = time.monotonic() + ROOT_WAIT
    while True:
        try:
            orca.create_terminal(given, root, f"{root.name} coordinator", command)
            break
        except orca.Unanswered:  # it may have opened one: a second would start a second coordinator
            break
        except orca.OrcaError as error:  # it opened none: it may not have found the root yet
            if time.monotonic() >= deadline:
                raise Refusal("Orca: ", *orcabackend.said(error)) from None
            time.sleep(1.0)
    while not watch.armed(root):
        if time.monotonic() >= deadline:
            raise Refused(f"it did not start within {ROOT_WAIT:g} s")
        time.sleep(0.2)
    time.sleep(STAYS)
    if not watch.armed(root):
        raise Refused("it ended as it started")
    if found := _strangers(root):
        raise Refused(f"another session runs beside it (pid {', '.join(map(str, found))}): end that one")


# What steward says of it.


def _why(what: str, error: Exception | tuple[str, ...]) -> Marked:
    """A line's parts: `what`, then why, the words that are not steward's last."""
    return Marked((f"{what}: ",)).then(*(parts(error) if isinstance(error, Exception) else error))


def _refused(kept: Path | None, root: Path, environ: dict[str, str], error: Exception) -> None:
    """Say why the move failed before anything was stopped, and leave it for AGAIN."""
    again = f"steward tries again every {AGAIN // 60} minutes"
    why = _why(
        f"Orca could not be moved to {orca.PROVEN}; nothing was stopped, and {again}. The cause", error
    )
    _tell([root], environ, why)
    if kept and not _under_way(_state(kept)):  # which another project's watcher may have begun since
        state = {"target": orca.PROVEN, "why": plain.fitted(*why), "stopped": False, "at": time.time()}
        _save(kept, state)


def _tell(roots: list[Path], environ: dict[str, str], why: Marked) -> None:
    """Log why in each project of `roots`, whose watcher gives its coordinator the line, once per cause:
    steward's own words, as what a tool said may differ each time."""
    data = {"cause": plain.fitted(*why.split()[0]), "text": plain.fitted(*why)}
    for root in roots:
        with _logged():
            if data["cause"] not in watch.told(root, environ, "orca"):
                _log(root, environ, "orca.stuck", data)


def _log(root: Path, environ: dict[str, str], kind: str, data: dict[str, str]) -> None:
    with _logged():
        who = {"actor": "monitor:orca", "subject": f"orca:{orca.PROVEN}"}
        events.append(root, kind, **who, data=data, environ=environ, inline=("cause",))


@contextlib.contextmanager
def _logged() -> Iterator[None]:
    """Where a write that fails is only said: it must not keep a coordinator from starting again."""
    try:
        yield
    except watch.ERRORS as error:
        watch.say("the log", error, "orca")


def _notify(root: Path, body: str) -> None:
    from steward import doctor  # which imports this module

    doctor.notify(f"steward: {root.name}'s coordinator does not run", body)


watch.WATCHERS["orca"] = watch.Watcher(
    "ORCA once when the move of this host's Orca to the version steward is proven on failed, with the step; "
    "else it makes that move by itself once no lane is live on this host",
    {"orca.stuck": "ORCA"},
    _tick,
    interval=300.0,
)
