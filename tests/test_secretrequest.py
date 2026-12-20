"""What a request for vault entries names and leaves (`secretrequest`): the lane its event names, an entry
outside the prefix refused before any read, the file a `--file` binding reads, made by the agent or where its
caller may write, and the file `get --to-file` writes."""

import contextlib
import ctypes
import errno
import os
import select
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import secretfixtures
from helpers import CHECKOUT, TIMEOUT, soon, steward
from rootfixtures import old_host_id
from secretagentfixtures import LANDLOCK, keepassxc, unlocked
from secretfixtures import (
    OTHER,
    SHAPED,
    TOKEN,
    VALUE,
    configure,
    given,
    kinds,
    logged,
    scanned,
    secret_events,
)
from systemfixtures import needs, write_script

from steward import cli, lanerecord, secret

# The fixture of secret's tests
vault = secretfixtures.vault


@pytest.mark.parametrize("backend", ["secret-service", "keepassxc"])
def test_a_lane_s_reads_are_logged_as_the_lane_and_make_no_host_id(vault, project, tmp_path, backend):
    # The actor decides whether a write may make the host id (#400): steward logs a Secret Service read as
    # its caller, and the agent each keepassxc read and list as the lane its caller names.
    configure(project, backend)
    lanerecord.write_record(project, "lane_a", {"backend": "plain", "kind": "author"})
    commands = [["run", "--env", "T=agents/app/api", "--", "true"]]  # Secret Service has no list
    commands += [["list", "agents/app/"]] if backend == "keepassxc" else []
    host_id = project / "local" / "host-id"
    with unlocked(project, tmp_path) if backend == "keepassxc" else contextlib.nullcontext():
        host_id.unlink()  # after `unlock`, which runs as root
        old_host_id()
        for argv in commands:
            done = steward("secret", *argv, cwd=project, env={"STEWARD_LANE": "lane_a"})
            assert done.returncode == 0, done.stderr
        assert not host_id.exists()
    logged = [event["actor"] for event in kinds(project) if event["kind"] in ("secret.read", "secret.list")]
    assert logged == ["lane:lane_a"] * len(commands)


@pytest.mark.parametrize(
    "macos",
    [False, True],
    ids=["Linux", "macOS, faked: no O_TMPFILE, and an open of the path shares the offset"],
)
def test_a_file_binding_is_a_file_of_its_own_that_no_name_reaches(vault, project, monkeypatch, capfd, macos):
    # Each `--file` value is in a file of mode 600 the command inherits on a descriptor above 0-2, read from
    # its start, beside an `--env` value of another entry, each name with its own entry's value. The file is
    # in local/secret/, outside every root a Codex lane may write (test_plainargv pins those), and no name
    # reaches it while the command runs, so nothing is left once it ends. On Linux the command reads it at the
    # path in its NAME as often as it likes, as each open there opens the file anew. Without O_TMPFILE, as on
    # macOS, mkstemp names it until the unlink that follows; and an open of /dev/fd/<n> there is a dup that
    # shares the descriptor's offset, so the value reads once, as DESIGN states. A leftover of a dead run and
    # a folder named for the run's PID stay as they were, and stop nothing. The exec is faked, so it runs
    # in-process.
    if not macos and not hasattr(os, "O_TMPFILE"):
        pytest.skip("this system has no O_TMPFILE")
    folder = project / "local" / "secret"
    (folder / str(os.getpid())).mkdir(mode=0o700, parents=True)
    (folder / str(os.getpid()) / "0").write_text("a dead run's")
    (folder / "tmpdeadrun").write_text("a dead run's")
    left = sorted(path.relative_to(folder) for path in folder.rglob("*"))
    monkeypatch.setattr(tempfile, "_O_TMPFILE_WORKS", not macos)
    seen = {}

    def execed(file, argv, env):
        descriptor = int(env["K"].removeprefix("/dev/fd/"))

        def opened():  # what an open of the path reads there
            with open(os.dup(descriptor), "rb") if macos else open(env["K"], "rb") as file:
                return file.read()

        seen["fd"], seen["inherited"] = descriptor, os.get_inheritable(descriptor)
        seen["read"] = os.read(descriptor, 1 << 16) + opened() + opened()
        seen["T"], seen["mode"] = env["T"], stat.S_IMODE(os.stat(env["K"]).st_mode)
        if sys.platform == "linux":  # macOS names the file of no descriptor there
            seen["where"] = os.readlink(f"/proc/self/fd/{descriptor}")
        seen["named"] = sorted(path.relative_to(folder) for path in folder.rglob("*"))
        os.close(descriptor)
        raise FileNotFoundError(errno.ENOENT, "faked")

    monkeypatch.setattr(os, "execvpe", execed)
    bindings = ["--env", "T=agents/app/api", "--file", "K=agents/app/db/main"]
    assert cli.main(["secret", "run", *bindings, "--", "cmd"]) == 1
    assert capfd.readouterr() == (
        "",
        "steward secret run: refused: the command could not be exec'd (ENOENT). The command: cmd\n",
    )
    assert seen.pop("fd") > 2 and seen.pop("inherited")
    if sys.platform == "linux":
        where = Path(seen.pop("where"))
        assert where.parent == folder.resolve() and where.name.endswith(" (deleted)")
        assert where.name.startswith("tmp" if macos else "#")  # which of the two made it
    read = OTHER.encode() * (1 if macos else 3)
    assert seen == {"read": read, "T": VALUE, "mode": 0o600, "named": left}
    assert sorted(path.relative_to(folder) for path in folder.rglob("*")) == left
    assert (folder / "tmpdeadrun").read_text() == "a dead run's"
    assert VALUE.encode() not in logged(project) and OTHER.encode() not in logged(project)


SANDBOXED = (
    LANDLOCK
    + """
landlocked(filter(None, sys.argv[1].split(os.pathsep)))
os.execv(sys.argv[2], sys.argv[2:])
"""
)


def sandboxed(*writable):
    """`steward` in that sandbox, which lets it write beneath the folders `writable` and /dev/null alone."""
    folders = os.pathsep.join(str(folder) for folder in writable)
    return [sys.executable, "-c", SANDBOXED, folders, sys.executable, str(CHECKOUT / "bin" / "steward")]


def test_a_caller_that_may_write_nowhere_gets_its_file_from_the_agent(vault, project, tmp_path):
    # A lane's sandbox may not write local/secret/, as a Codex lane's may not: the agent makes each `--file`'s
    # file there and sends it over the socket, and the caller execs the command with it without writing the
    # folder. The command reads the value, beside an `--env` value of another entry, each its own; nothing
    # but the agent's socket and lock stays in the folder.
    needs("Landlock")
    configure(project, "keepassxc")
    folder = project / "local" / "secret"
    script = f'(: > "{folder / "probe"}") 2>&- || printf "unwritable "; printf "%s " "$T"; cat "$K"'
    run = ["secret", "run", "--env", "T=agents/app/api", "--file", "K=agents/app/db/main", "--", "sh", "-c"]
    with unlocked(project, tmp_path):
        done = subprocess.run(
            [*sandboxed(), *run, script], cwd=project, capture_output=True, text=True, timeout=TIMEOUT
        )
        assert sorted(os.listdir(folder)) == ["agent.lock", "agent.sock"]
    assert (done.returncode, done.stdout, done.stderr) == (0, f"unwritable {VALUE} {OTHER}", "")
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {
        "reads": [{"entry": e, "field": "password"} for e in ("agents/app/api", "agents/app/db/main")]
    }


@pytest.mark.parametrize("linked", [False, True], ids=["a folder", "a link to a folder"])
def test_a_lane_s_own_run_makes_its_file_in_its_temp_dir(vault, project, tmp_path, linked):
    # With no agent between, as on Secret Service, a lane's run makes its `--file`'s file in the lane's own
    # temp dir, as $TMPDIR names it, never in local/secret/, which a Codex lane's sandbox may not write and
    # which holds an owner-side run's files: under a sandbox that lets it write only that dir and what a Codex
    # lane may (state/, local/cache/), the command reads each value, its own. No name is made in the dir at
    # any point, so no end of the run can leave one, even where $TMPDIR is a link (inotify sees each name).
    needs("inotify")
    lanerecord.write_record(project, "lane_a", {"backend": "plain", "kind": "author"})
    temp, cache = tmp_path / "lane-tmp", project / "local" / "cache"
    temp.mkdir()
    cache.mkdir(exist_ok=True)
    named = tmp_path / "linked-tmp" if linked else temp
    if linked:
        named.symlink_to(temp)
    libc = ctypes.CDLL(None, use_errno=True)
    watch = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    assert (
        watch >= 0 and libc.inotify_add_watch(watch, os.fsencode(temp), 0x100 | 0x80) >= 0
    )  # CREATE, MOVED_TO
    run = ["secret", "run", "--env", "T=agents/app/api", "--file", "K=agents/app/db/main", "--", "sh", "-c"]
    try:
        done = subprocess.run(
            [*sandboxed(temp, project / "state", cache), *run, 'printf "%s " "$T"; cat "$K"'],
            cwd=project,
            env={**os.environ, "STEWARD_LANE": "lane_a", "TMPDIR": str(named)},
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        made = select.select([watch], [], [], 0)[0]
    finally:
        os.close(watch)
    assert (done.returncode, done.stdout, done.stderr) == (0, f"{VALUE} {OTHER}", "")
    assert not made, "a name was made in the temp dir"
    assert not list(temp.iterdir())
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["actor"] == "lane:lane_a"


@pytest.mark.parametrize(
    "count, cap, settings, refusal",
    [
        (secret.FILES, secret.FILES, {}, "the command could not be exec'd (ENOENT). The command: cmd"),
        (2, secret.FILES, {"full": True}, "the command could not be exec'd (ENOENT). The command: cmd"),
        (secret.FILES + 1, secret.FILES, {}, f"a run takes {secret.FILES} --file bindings at most"),
        (254, 254, {}, "the agent could not send the files (EINVAL)"),
        (2, secret.FILES, {"unsent": errno.EMSGSIZE}, "the agent could not send the files (EMSGSIZE)"),
    ],
    ids=[
        "the stated maximum",
        "the agent at its open-file limit",
        "one more",
        "more than one message carries, the maximum raised",
        "a send macOS refuses, faked",
    ],
)
def test_a_run_takes_its_stated_maximum_of_file_bindings_and_the_agent_says_why_it_cannot_send(
    vault, project, tmp_path, monkeypatch, capfd, count, cap, settings, refusal
):
    # The agent sends every `--file`'s descriptor with its answer, which carries no more than the system's
    # limit for one message (Linux's SCM_MAX_FD, 253). A run takes a stated maximum, well below it: one more
    # is refused before any event and any read. An answer the agent cannot send, as one past that limit or
    # one macOS refuses (EMSGSIZE where it exceeds the socket's buffer, faked), is refused by the system's
    # reason, never left as no answer. An agent at its open-file limit when it sends still sends them: the
    # send imports nothing then (`socket.send_fds` imports `array` when called, #425). The exec is faked, so
    # it runs in-process.
    configure(project, "keepassxc")
    if cap > secret.FILES:
        needs("SCM_MAX_FD")
    monkeypatch.setattr(secret, "FILES", cap)
    seen = []

    def execed(file, argv, env):
        for n in range(count):
            seen.append(Path(env[f"K{n}"]).read_text())
            os.close(int(env[f"K{n}"].removeprefix("/dev/fd/")))
        raise FileNotFoundError(errno.ENOENT, "faked")

    monkeypatch.setattr(os, "execvpe", execed)
    bindings = [part for n in range(count) for part in ("--file", f"K{n}=agents/app/api")]
    with unlocked(project, tmp_path, **settings):
        assert cli.main(["secret", "run", *bindings, "--", "cmd"]) == 1
    assert capfd.readouterr() == ("", f"steward secret run: refused: {refusal}\n")
    assert seen == ([VALUE] * count if refusal.startswith("the command") else [])
    assert len([event for event in kinds(project) if event["kind"] == "secret.read"]) == (count <= cap)
    assert (vault.read_text() == keepassxc(project, "ls", "")) == (count > cap)  # the unlock's check alone


@pytest.mark.parametrize("during", ["the read", "the command"])
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGKILL], ids=["TERM", "KILL"])
def test_no_end_of_a_run_leaves_its_file(vault, project, tmp_path, during, number):
    # The command reads the value from the descriptor it inherits and at its path. A SIGTERM or a SIGKILL of
    # steward during the read, when its file is made, or of the command steward became, leaves no file in
    # local/secret/, and no value anywhere but the command.
    pid, ready, got = tmp_path / "pid", tmp_path / "ready", tmp_path / "got"
    if during == "the read":
        write_script(
            tmp_path / "trusted" / "secret-tool", f'echo $$ > "{pid}"; touch "{ready}"; exec sleep 60'
        )
    script = f'cat <&"${{K#/dev/fd/}}" > "{got}"; cat "$K" >> "{got}"; touch "{ready}"; '
    script += "while :; do sleep 0.05; done"
    command = [str(CHECKOUT / "bin" / "steward"), "secret", "run", "--file", "K=agents/app/api", "--"]
    pipes = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    with subprocess.Popen([*command, "sh", "-c", script], cwd=project, env=os.environ, **pipes) as child:
        soon(lambda: ready.exists() or child.poll() is not None, "the run's read, command or refusal")
        assert ready.exists(), "the run did not reach its read or its command"
        child.send_signal(number)
        out, err = child.communicate(timeout=TIMEOUT)
    if during == "the read":
        with contextlib.suppress(ProcessLookupError):  # the lookup SIGKILLed steward leaves
            os.kill(int(pid.read_text()), signal.SIGKILL)
    else:
        # macOS's open of the path shares the descriptor's offset, so there the value reads once
        assert got.read_bytes() == (1 if sys.platform == "darwin" else 2) * VALUE.encode()
    assert child.returncode == -number
    assert not list((project / "local" / "secret").iterdir())
    assert VALUE.encode() not in out + err + logged(project)


@pytest.mark.parametrize(
    "argv, prefix, refusal",
    [
        (
            ["run", "--env", "A=agents/app/api", "--env", "B=personal/bank"],
            "agents/app/",
            "refused: the entry is outside secrets.agent_prefix. The entry: personal/bank. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["run", "--env", "A=agents/app/api", "--file", "B=personal/bank"],
            "agents/app/",
            "refused: the entry is outside secrets.agent_prefix. The entry: personal/bank. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["run", "--env", "A=agents/app/api"],
            "",
            "refused: the entry is outside secrets.agent_prefix, which project.toml leaves empty. "
            "The entry: agents/app/api",
        ),
        (  # Secret Service would read the vault's `agents/app/api` for it, and the log name `app/api`
            ["run", "--env", "A=app/api"],
            "app/",
            "{toml}: secrets.agent_prefix must be a group path under agents/ ending in /, not 'app/'",
        ),
        # Under the prefix, but the run's event cannot be written: so no entry is read, an earlier one neither
        (
            ["run", "--env", "A=agents/app/api", "--env", f"B=agents/app/{TOKEN}"],
            "agents/app/",
            "refused: the content holds a secret-shaped string (GitHub token)",
        ),
        (
            ["get", "personal/bank", "--to-file", "out"],
            "agents/app/",
            "refused: the entry is outside secrets.agent_prefix. The entry: personal/bank. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["set", "personal/bank"],
            "agents/app/",
            "refused: the entry is outside secrets.agent_prefix. The entry: personal/bank. "
            "secrets.agent_prefix: agents/app/",
        ),
    ],
    ids=[
        "run",
        "run --file",
        "run with none set",
        "a prefix outside agents/",
        "run whose event the log refuses",
        "get",
        "set",
    ],
)
def test_a_name_outside_the_agent_prefix_is_refused_before_any_read(
    vault, project, tmp_path, argv, prefix, refusal
):
    configure(project, "secret-service", prefix)
    said = f"steward secret {argv[0]}: {refusal.format(toml=project / 'project.toml')}\n"
    command = [*argv, "--", "sh", "-c", f'touch "{tmp_path / "ran"}"'] if argv[0] == "run" else argv
    done = steward("secret", *command, cwd=project, stdin=SHAPED)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", said)
    assert not vault.exists() and not (tmp_path / "ran").exists() and not (project / "out").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


@pytest.mark.parametrize("backend", ["secret-service", "keepassxc"])
def test_get_writes_a_new_file_of_mode_600_and_logs_its_path(vault, project, tmp_path, backend):
    # The value alone lands in the file, which the read's event names by its absolute path beside the entry,
    # and this host's record holds, by the agent for keepassxc, so doctor flags it while it is left; no record
    # holds the value.
    configure(project, backend)
    given(tmp_path)
    with unlocked(project, tmp_path) if backend == "keepassxc" else contextlib.nullcontext():
        done = steward("secret", "get", "agents/app/api", "--to-file", "out", cwd=project)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    out = project / "out"
    assert (out.read_text(), stat.S_IMODE(out.stat().st_mode)) == (SHAPED, 0o600)
    [read] = secret_events(project)
    assert (read["kind"], read["data"]) == (
        "secret.read",
        {"reads": [{"entry": "agents/app/api", "field": "password"}], "file": str(out)},
    )
    assert SHAPED.encode() not in logged(project)
    remove = "`steward secret get --to-file` wrote this file, still there: remove it once its command is done"
    assert scanned(project) == [("WARN", f"{remove}. The file: {out}")]


@pytest.mark.parametrize("case", ["a file", "a link", "a read that refuses"])
def test_get_never_writes_where_a_name_is_taken_and_leaves_no_file_when_its_read_refuses(
    vault, project, tmp_path, case
):
    # O_EXCL: a file or a link, a dangling one too, at the path refuses before any event and any read, and
    # nothing is written through the link. A read that refuses removes the file it made.
    out, target = project / "out", tmp_path / "target"
    if case == "a file":
        out.write_text("kept")
    if case == "a link":
        out.symlink_to(target)
    entry = "agents/app/gone" if case == "a read that refuses" else "agents/app/api"
    done = steward("secret", "get", entry, "--to-file", str(out), cwd=project)
    if case == "a read that refuses":
        refusal = f"refused: secret-tool could not read it (exit 1). The entry: {entry}"
        assert not os.path.lexists(out)
    else:
        refusal = f"refused: the file exists already; `--to-file` makes a new one. The file: {out}"
        assert not vault.exists() and not secret_events(project) and not target.exists()
        assert out.read_text() == "kept" if case == "a file" else out.is_symlink()
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret get: {refusal}\n")
