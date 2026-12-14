"""Orca moves to the version steward is proven on by itself (#586), on a fake host: its own dpkg, apt, sudo,
systemd, gh and Orca, and real processes for Orca and each coordinator, so what ends and runs is real."""

import argparse
import contextlib
import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from helpers import CHECKOUT, ORCA_FAKES, initialised, soon, write_script

from steward import dispatch, doctor, events, lanecmd, lanes, orca, process, upgrade, watch

OLD = "1.4.269"
PYTHON = os.path.realpath(sys.executable)  # what the fake Orca runs: the package's file

# Orca's process: it registers the scope it is in, as Chromium makes one, and may bring a session back
APP = """
import os, pathlib, signal, subprocess
host = pathlib.Path(os.environ["HOST"])
version = (host / "installed").read_text()
if f"start {version}" in (host / "fails").read_text().splitlines():
    raise SystemExit(1)
if (host / "back").exists():
    argv, env = eval((host / "back").read_text())
    subprocess.Popen(argv, env={**os.environ, **env}, start_new_session=True)
(host / "running" / str(os.getpid())).write_text(version)
signal.pause()
"""
# A root's start without its watchers: it records the root as `steward root` does, and execs the agent
LAUNCHER = """
import json, os, pathlib, sys
root, args = pathlib.Path(sys.argv[2]), sys.argv[3:]
agent = args[args.index("--agent") + 1]
started = pathlib.Path("/proc/self/stat").read_text().rpartition(")")[2].split()[19]
(root / "local" / "monitors").mkdir(exist_ok=True)
armed = {"pid": os.getpid(), "started": started, "agent": agent}
(root / "local" / "monitors" / "root.armed").write_text(json.dumps(armed))
os.execvp(agent, [agent, *args[args.index("--agent") + 2:]])
"""
FAKES = {
    "sudo": 'shift; echo "$*" >> "$HOST/calls"\n'
    'while read -r each || [ -n "$each" ]; do case "$*" in *"$each"*) exit 1;; esac; done < "$HOST/fails"\n'
    'exec "$@"',
    "dpkg-query": 'case "$1" in --search) case "$2" in "$HOST"/*|"$APP_EXE") '
    'echo "orca-ide: $2";; *) exit 1;; esac;;'
    ' *) echo "$(cat "$HOST/wants") $(cat "$HOST/installed") amd64";; esac',
    "apt-mark": '[ "$1" = hold ] && printf hold > "$HOST/wants"; exit 0',
    "apt-get": 'case "$*" in --version) exit 0;; esac\n'
    'case "$(cat "$HOST/wants") $*" in hold*--allow-change-held-packages*|install*) ;; *) exit 100;; esac\n'
    'for deb; do :; done\n[ -f "$deb" ] || exit 100\n'
    'case "$*" in *--simulate*|*--download-only*) exit 0;; esac\n'
    'while [ -e "$HOST/hangs" ]; do sleep 0.05; done\n'
    'ls "$HOST/running" | grep -q . && echo "installed under a running Orca" >> "$HOST/calls"\n'
    'deb=${deb##*/orca-ide_}; printf %s "${deb%_amd64.deb}" > "$HOST/installed"\n'
    'printf install > "$HOST/wants"',
    "systemctl": 'case "$2" in list-units) for each in $(ls "$HOST/running"); do '
    'echo "app-orca-$each.scope loaded active running app-orca-$each.scope"; done;;\n'
    'show) echo inactive;;\nstop) echo "stop $3" >> "$HOST/calls"; grep -qx stop "$HOST/fails" && exit 1\n'
    'pid=${3#app-orca-}; kill "${pid%.scope}"; rm "$HOST/running/${pid%.scope}";; esac',
    "systemd-run": 'printf "%s\\n" "$@" > "$HOST/unit"',
    "gh": 'grep -qx "gh $1" "$HOST/fails" && { echo "request $$ failed"; exit 1; }\n'
    'case "$1" in api) version=${2##*/v}; cat "$HOST/release/$version.digest";;\n'
    '*) cp "$HOST/release/$7" "$9/";; esac',
    "notify-send": 'echo "$*" >> "$HOST/notified"',
}


class Host:
    """A coordinating Linux host with Orca OLD from its held package."""

    def __init__(self, tmp, roots):
        self.dir, (self.one, self.two) = tmp / "host", roots
        self.kept = tmp / "tool" / "local" / "orca"

    def write(self, name, text):
        (self.dir / name).write_text(text)

    def read(self, name):
        return path.read_text() if (path := self.dir / name).exists() else ""

    def running(self):
        """The version of each Orca that runs."""
        return [path.read_text() for path in (self.dir / "running").iterdir()]

    def spawn(self, argv, cwd=None, **env):
        return subprocess.Popen(argv, cwd=cwd, env={**os.environ, **env}, start_new_session=True)

    def terminal(self, root, argv, handle="term_old"):
        """What runs in an Orca terminal at `root`."""
        at = {"ORCA_WORKTREE_ID": f"repo::{root}", "ORCA_TERMINAL_HANDLE": handle, "ORCA_PANE_KEY": "pane"}
        return self.spawn(argv, root, **at)

    def root(self, root, agent):
        """A coordinator as `steward root` started it, at work."""
        launcher = dispatch.CHECKOUT / "bin" / "steward"
        child = self.terminal(root, [launcher, "--project", root, "root", "--agent", agent])
        soon(lambda: process.command(child.pid) and f"/{agent}" in process.command(child.pid), "the agent")
        return child.pid

    def coordinators(self, root):
        """The PID of the recorded root of `root`, once it is seen to be the one session there."""
        recorded = watch.armed(root)
        assert list(upgrade._sessions(root)) == ([recorded["pid"]] if recorded else [])
        return recorded and recorded["pid"]

    def tick(self):
        """A tick of the watcher, then the unit it started, if it did."""
        (self.dir / "unit").unlink(missing_ok=True)
        upgrade._tick(self.one, dict(os.environ))
        if unit := self.read("unit"):
            argv = unit.splitlines()
            upgrade._move(self.one, dict(os.environ), *argv[argv.index("--now") + 1 :])
        return bool(unit)

    def told(self, root, kind="orca.stuck"):
        days = events.log_files(root)
        rows = [json.loads(line) for day in days for line in day.read_text().splitlines()]
        return [row["data"]["text"] for row in rows if row["kind"] == kind]

    def doctor(self):
        version = orca.version(os.environ)
        return "".join(doctor._orca_cli("orca-ide", version, True, dict(os.environ)))


@pytest.fixture
def host(tmp_path, made, fake_bin, monkeypatch):
    roots = [initialised(tmp_path / name, made) for name in ("one", "two")]
    host = Host(tmp_path, roots)
    for name in ("running", "release"):
        (host.dir / name).mkdir(parents=True)
    for name, text in {"installed": OLD, "wants": "hold", "fails": "", "app.py": APP}.items():
        host.write(name, text)
    for version in (OLD, orca.PROVEN):
        package = f"orca {version}".encode()
        (host.dir / "release" / f"orca-ide_{version}_amd64.deb").write_bytes(package)
        host.write(f"release/{version}.digest", f"sha256:{hashlib.sha256(package).hexdigest()}\n")
    for name, body in FAKES.items():
        write_script(fake_bin / name, body)
    for agent in ("claude", "codex"):
        write_script(fake_bin / agent, f'printf "%s\\n" "$@" > "$HOST/{agent}"\nwhile :; do sleep 0.05; done')
    status = '{"ok":true,"result":{"runtime":{"state":"ready","appVersion":"%s"}}}'
    write_script(
        host.dir / "orca-ide",
        'case "$1" in --version) cat "$HOST/installed"; exit;;\n'
        """status) for each in "$HOST"/running/*; do [ -f "$each" ] && """
        f"""printf '{status}' "$(cat "$each")"; done; exit;; esac\n"""
        + ORCA_FAKES["stateful"].split("\n", 1)[1],
    )
    (fake_bin / "orca-ide").unlink()
    (fake_bin / "orca-ide").symlink_to(host.dir / "orca-ide")
    tool = tmp_path / "tool" / "src" / "steward"
    (tool / "bin").mkdir(parents=True)
    (tmp_path / "tool" / "project.toml").touch()
    (tool / "bin" / "steward").write_text(f"#!{sys.executable}\n{LAUNCHER}")
    (tool / "bin" / "steward").chmod(0o755)
    monkeypatch.setattr(dispatch, "CHECKOUT", tool)
    given = {
        "HOST": host.dir,
        "APP_EXE": PYTHON,
        "FAKE_ORCA_STATE": tmp_path / "orca",
        "FAKE_ORCA_PATH": fake_bin,
    }
    for name, value in given.items():
        monkeypatch.setenv(name, str(value))
    for name, value in {
        "SETTLE": 0.0,
        "STAYS": 0.3,
        "READY_WAIT": 5.0,
        "ANSWER_WAIT": 1.0,
        "ROOT_WAIT": 30.0,
    }.items():
        monkeypatch.setattr(upgrade, name, value)
    monkeypatch.chdir(host.one)
    host.spawn([PYTHON, host.dir / "app.py", "--flag"], KEPT="as it was")
    soon(host.running, "Orca")
    yield host
    for path in Path("/proc").glob("[0-9]*/environ"):  # all it started, Orca's and the fake terminals' too
        with contextlib.suppress(OSError):
            if f"HOST={host.dir}".encode() in path.read_bytes() and int(path.parent.name) != os.getpid():
                os.kill(int(path.parent.name), signal.SIGKILL)


def test_an_older_orca_moves_to_the_proven_one_and_each_coordinator_runs_again_as_it_was(
    host,
):
    # Through the real `steward root`, Claude's and Codex's, in two projects
    checkout = dispatch.CHECKOUT
    shutil.rmtree(checkout)
    checkout.symlink_to(CHECKOUT)
    before = [host.root(host.one, "claude"), host.root(host.two, "codex")]
    assert host.tick()
    unit = host.read("unit").splitlines()
    assert {"--user", "--unit=steward-orca", "--property=KillMode=process"} <= set(unit)  # it outlives Orca
    assert host.running() == [host.read("installed")] == [orca.PROVEN] and host.read("wants") == "hold"
    (app,) = (host.dir / "running").iterdir()
    assert upgrade._environ(int(app.name))["KEPT"] == "as it was"
    assert Path(f"/proc/{app.name}/cmdline").read_bytes().split(b"\0")[-2] == b"--flag"
    after = [host.coordinators(host.one), host.coordinators(host.two)]
    assert None not in after and not {*before} & {*after}
    assert [watch.armed(root)["agent"] for root in (host.one, host.two)] == ["claude", "codex"]
    for agent in ("claude", "codex"):  # it has something to do: nothing else would wake it
        assert host.read(agent).splitlines()[-1] == upgrade.PROMPT
    calls = host.read("calls").splitlines()
    (stop,) = [at for at, call in enumerate(calls) if call.startswith("stop ")]
    for tried in ("--simulate", "--download-only", "apt-mark hold"):  # all that can refuse, before the stop
        assert any(tried in call for call in calls[:stop])
    assert not [call for call in calls if "under a running Orca" in call]
    for root in (host.one, host.two):
        assert len(host.told(root, "orca.moved")) == 1 and host.told(root) == []
    assert not list(host.kept.glob("*.deb")) and not host.tick()


@pytest.mark.parametrize(
    ("fails", "cause", "stopped"),
    [
        ("gh api", "gh api", False),
        ("gh release", "gh release", False),
        ("digest", "whose digest Orca's release", False),
        ("no digest", "publishes no digest", False),
        ("install --simulate", "--simulate", False),
        ("install --download-only", "--download-only", False),
        ("apt-mark hold", "apt-mark hold", False),
        ("stop", "systemctl --user stop", True),
        ("install -y", "apt-get install", True),
        (f"start {orca.PROVEN}", "was not ready", True),
    ],
)
def test_a_failure_at_any_stage_leaves_a_working_orca_and_its_coordinators_and_is_said_once(
    host, monkeypatch, fails, cause, stopped
):
    before = [host.root(host.one, "claude"), host.root(host.two, "codex")]
    host.write("fails", fails)
    if "digest" in fails:
        host.write(f"release/{orca.PROVEN}.digest", "null" if fails == "no digest" else f"sha256:{'0' * 64}")
    host.tick()
    assert host.running() == [host.read("installed")] == [OLD] and host.read("wants") == "hold"
    after = [host.coordinators(host.one), host.coordinators(host.two)]
    assert None not in after and (not {*before} & {*after} if stopped else after == before)
    (line,) = host.told(host.one)
    assert cause in line and ("nothing was stopped" in line) is not stopped
    assert host.told(host.two) == ([line] if stopped else [])
    calls = host.read("calls")
    assert not host.tick() and host.read("calls").count("stop ") == calls.count("stop ") == int(stopped)
    later = time.time() + upgrade.AGAIN + 1
    monkeypatch.setattr(time, "time", lambda: later)
    host.tick()  # one that stopped Orca is never tried again by itself, another is, and says nothing new
    assert host.told(host.one) == [line] and host.read("calls").count("stop ") == int(stopped)
    assert line.partition(". Gh said")[0] in host.doctor()


def test_a_coordinator_that_cannot_start_again_is_said_in_every_project_and_on_the_desktop(host, monkeypatch):
    host.root(host.one, "claude")
    monkeypatch.setattr(upgrade, "ROOT_WAIT", 0.5)
    monkeypatch.setenv("FAKE_ORCA_FAILS", "terminal create")
    host.tick()
    assert host.running() == [orca.PROVEN] and host.coordinators(host.one) is None
    (line,) = host.told(host.one)
    assert f"the coordinator of {host.one} may be down" in line and "`steward root --agent claude`" in line
    assert line in host.read("notified")


@pytest.mark.parametrize("how", ["ignores", "never ends", "comes back"])
def test_however_the_old_coordinator_ends_one_runs_afterwards_or_it_is_said(host, fake_bin, monkeypatch, how):
    if how == "ignores":  # the request to end, as one that asks to confirm
        write_script(fake_bin / "claude", "trap '' TERM\nwhile :; do sleep 0.05; done")
        monkeypatch.setattr(upgrade, "END_WAITS", ((signal.SIGTERM, 0.3), (signal.SIGKILL, 10.0)))
    if how == "never ends":
        monkeypatch.setattr(upgrade, "END_WAITS", ((0, 0.2),))
    before = host.root(host.one, "claude")
    if how == "comes back":  # in the terminal Orca brings back
        at = {"ORCA_WORKTREE_ID": f"repo::{host.one}", "ORCA_TERMINAL_HANDLE": "t", "ORCA_PANE_KEY": "p"}
        host.write("back", repr(([str(fake_bin / "claude")], at)))
        monkeypatch.setattr(upgrade, "SETTLE", 1.0)
    host.tick()
    after = host.coordinators(host.one)  # one session, never two
    if how == "never ends":
        assert after == before and host.running() == [OLD] and "stop " not in host.read("calls")
        assert [f"(pid {before}) did not end" in line for line in host.told(host.one)] == [True, True]
        assert "may be down" in host.read("notified")
    else:
        assert after and after != before and host.running() == [orca.PROVEN] and host.told(host.one) == []


def test_a_move_killed_midway_holds_no_lane_start_off_and_the_next_run_ends_it(host):
    before = host.root(host.one, "claude")
    host.write("hangs", "")
    upgrade._tick(host.one, dict(os.environ))
    given = host.read("unit").splitlines()[-3:]
    code = (
        "import os, sys\nfrom pathlib import Path\nfrom steward import dispatch, upgrade\n"
        "dispatch.CHECKOUT = Path(sys.argv[1])\nupgrade._move(Path.cwd(), dict(os.environ), *sys.argv[2:])"
    )
    unit = host.spawn([sys.executable, "-c", code, dispatch.CHECKOUT, *given], PYTHONPATH=str(CHECKOUT))
    soon(lambda: "install -y" in host.read("calls"), "the install")
    with pytest.raises(dispatch.Refused, match="so no lane starts"), upgrade.starting():
        pass
    unit.kill()
    unit.wait()
    assert host.running() == [] and host.coordinators(host.one) is None
    with upgrade.starting():
        pass
    (host.dir / "hangs").unlink()
    host.tick()
    assert len(host.running()) == 1 and host.coordinators(host.one) not in (None, before)
    assert host.read("wants") == "hold" and "stopped" in json.loads((host.kept / "state.json").read_text())
    assert ["it was cut off" in line for line in host.told(host.one)] == [True]


def stranger(host, fake_bin, monkeypatch):
    child = host.terminal(host.two, [fake_bin / "claude"])
    soon(lambda: upgrade._sessions(host.two), "the session")
    return f"(pid {child.pid})"


def screen_reader(host, fake_bin, monkeypatch):
    (app,) = (host.dir / "running").iterdir()
    app.rename(app.with_name(str(host.spawn(["sleep", "600"]).pid)))
    return "no Orca runs in a systemd scope of its own"


def mac(host, fake_bin, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("COLUMNS", "60")  # where ps would cut a command line short
    return "only an Orca its .deb package installed on Linux"


def another_install(host, fake_bin, monkeypatch):
    monkeypatch.setenv("ORCA_CLI_COMMAND", "true")  # on PATH, and no file of the package
    return "only an Orca its .deb package installed on Linux"


def no_privilege(host, fake_bin, monkeypatch):
    host.write("fails", "apt-get --version")
    return "`sudo` asks for a password here"


@pytest.mark.parametrize("cause", [mac, another_install, no_privilege, screen_reader, stranger])
def test_a_host_that_cannot_move_its_orca_stops_nothing_and_doctor_names_the_step(
    host, fake_bin, monkeypatch, cause
):
    before = host.root(host.one, "claude")
    says = cause(host, fake_bin, monkeypatch)
    monkeypatch.setattr(orca, "version", lambda environ: OLD)
    assert not host.tick()
    assert "stop " not in host.read("calls") and "install" not in host.read("calls")
    assert "/claude" in process.command(before)  # it still runs
    assert host.told(host.one) == []
    line = host.doctor()
    step = "end it there" if cause is stranger else f"install Orca {orca.PROVEN}"
    assert says in line and step in line


@pytest.mark.parametrize("version", [orca.PROVEN, "1.4.306", "1.10.0", "1.5.0-rc.1", ""])
def test_no_other_orca_than_an_older_release_is_moved(host, version):
    host.write("installed", version)
    assert not host.tick() and not host.read("calls")


def test_no_orca_is_moved_while_a_lane_is_live_or_starts_in_any_project(host, capsys):
    before = host.root(host.one, "claude")
    tree = host.two / "local" / "worktrees" / "lane_A"
    tree.mkdir(parents=True)
    agent = host.spawn(["sleep", "600"], tree)
    launch = {"backend": "orca", "agent": "claude", "kind": "gate", "worktree": str(tree), "launched": True}
    lanes.state_dir(host.two).mkdir(parents=True, exist_ok=True)
    lanes.write_record(host.two, "lane_A", launch)
    assert not host.tick() and f"live: lane_A of {host.two}" in host.doctor()
    agent.kill()  # as a reboot does: its record stays unretired, and holds nothing off
    agent.wait()
    assert lanes.on_host(os.environ) == []
    with lanes.locked(host.two, "lane_A"):  # as its start does until its agent runs
        assert lanes.on_host(os.environ) == [(host.two, "lane_A")]
    unread = lanes.record_path(host.two, "lane_B")
    unread.write_text("{")
    assert not host.tick() and f"live: lane_B of {host.two}" in host.doctor()
    unread.unlink()
    with upgrade.starting():  # since the watcher looked
        assert host.tick()
    assert "stop " not in host.read("calls") and host.coordinators(host.one) == before
    assert host.told(host.one) == []

    with upgrade._lock(host.kept):
        for action in ("start", "redispatch"):
            assert lanecmd.run(argparse.Namespace(action=action, project=str(host.two))) == 1
            assert "no lane starts until each coordinator runs again" in capsys.readouterr().err
    assert shlex.split(host.read("unit"))[-4] == "--now"
