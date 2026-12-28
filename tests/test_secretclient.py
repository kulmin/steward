"""A caller's request (`secretclient`): Secret Service's reads, an answer refused by its cause unless whole, a
read with no agent, and an agent of older code, ended and started anew from the OS keyring, or named by
doctor."""

import contextlib
import errno
import fcntl
import json
import os
import signal
import socket
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import secretfixtures
from helpers import TIMEOUT, soon, steward
from secretagentfixtures import OLDER, on_path, os_keyring, terminal, unlocked
from secretfixtures import READ, READ_ONLY, VALUE, agents, configure, kinds, located, logged, refused_on
from systemfixtures import needs, write_script
from wording import LOCKED

from steward import cli, doctor, process, renewal, secretagent, secretclient, secretsocket
from steward.refusals import RESTORE, Refusal

# The fixture of secret's tests
vault = secretfixtures.vault


@pytest.mark.parametrize("folder", ["writable", "read-only"])
def test_a_lock_ends_an_agent_unlocked_before_requests_carried_a_deadline(
    vault, project, monkeypatch, capfd, folder
):
    # An agent keeps running the code it was unlocked with when steward's checkout is updated: one from
    # before #410, whose parser this stands in for, ends only on a request that is exactly {"lock": true}
    # and answers any other as a read, refused for want of a lane. So `lock` sends exactly that, first: a
    # folder it then cannot make mode 700 to wait for the agent's end, as on a read-only file system, still
    # lets the agent end, and lock refuses by that cause.
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor() as pool:
        with secretsocket.within(secretsocket.agent_folder(project)):
            listener.bind(secretsocket.SOCKET)
        listener.listen()
        listener.settimeout(TIMEOUT)
        if folder == "read-only":
            refused_on(monkeypatch, "chmod", project / "local" / "secret", errno.EROFS)

        def old_agent():
            with listener.accept()[0] as connection:
                request = json.loads(secretsocket.received(connection, time.monotonic() + TIMEOUT)[0])
                answer = {} if request == {"lock": True} else {"refused": [[False, "'lane'"]]}
                connection.sendall(json.dumps(answer).encode())

        served = pool.submit(old_agent)
        status = cli.main(["secret", "lock"])
        served.result()
    if folder == "writable":
        assert (status, capfd.readouterr()) == (0, ("", ""))
    else:
        refused = f"refused: steward cannot make {project / 'local' / 'secret'} a folder of mode 700"
        assert (status, capfd.readouterr()) == (1, ("", f"steward secret lock: {refused}{READ_ONLY}\n"))


@contextlib.contextmanager
def old_agent(project, answer=None):
    """An agent unlocked before #664, in a thread: it holds the vault's lock and its socket, states no
    protocol, and refuses every request but a lock as its parser's bare KeyError (`'value'`, as #661's
    `set --field url` met one), or gives every such request `answer`; a lock ends it, its socket and lock
    freed. Yields each request it took."""
    took, stop, folder = [], threading.Event(), secretsocket.agent_folder(project)
    lock = os.open(folder / secretsocket.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    listener = socket.socket(socket.AF_UNIX)
    with secretsocket.within(folder):
        listener.bind(secretsocket.SOCKET)
    listener.listen()
    listener.settimeout(0.1)

    def serve():
        try:
            while not stop.is_set():
                try:
                    connection = listener.accept()[0]
                except TimeoutError:
                    continue
                with connection:
                    took.append(json.loads(secretsocket.received(connection, time.monotonic() + TIMEOUT)[0]))
                    locking = took[-1] == {"lock": True}
                    connection.sendall(
                        json.dumps({} if locking else answer or {"refused": [[False, "'value'"]]}).encode()
                    )
                if locking:
                    return
        finally:
            (folder / secretsocket.SOCKET).unlink()
            listener.close()
            os.close(lock)

    with ThreadPoolExecutor(1) as pool:
        served = pool.submit(serve)
        try:
            yield took
        finally:
            stop.set()
            served.result()


@pytest.mark.parametrize(
    "keyring", ["stored", "missing", "stored, the caller Landlocked", "stored, no keepassxc-cli"]
)
def test_a_command_never_gets_a_raw_error_from_an_agent_older_than_itself(
    vault, project, tmp_path, monkeypatch, keyring
):
    # An agent unlocked before #664 runs its old code after an update and refuses a request it does not
    # know with a bare KeyError, stating no protocol. Where the OS keyring starts an agent with no prompt
    # and the start's pre-flight passes, the command ends the old one and the one it starts answers; else
    # it refuses, in one line naming `steward secret lock`, by the lock's cause in a Codex lane's sandbox
    # (Landlock, which governs no chmod), or naming secrets.keepassxc_cli where it names no executable since
    # the old agent's unlock, and the old agent runs on.
    configure(project, "keepassxc")
    system = os_keyring(project, tmp_path, *(["stored"] if keyring.startswith("stored") else []))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    landlocked = {"landlocked": []} if keyring.endswith("Landlocked") else {}
    if landlocked:
        needs("Landlock")
    script = f'printf %s "$T" > "{tmp_path / "got"}"'
    argv = ["secret", "run", "--env", "T=agents/app/api", "--", "sh", "-c", script]
    with old_agent(project) as took:
        if keyring.endswith("keepassxc-cli"):
            located(project, tmp_path / "nowhere")
        with terminal(
            project, tmp_path, *argv, tty=False, prompt=False, system=str(system), **landlocked
        ) as session:
            said = session.done()
        locks = [request == {"lock": True} for request in took]
    if keyring != "stored":
        local = project / "local"
        unopened = f"; make {local}{RESTORE}. The system said: [Errno 13] Permission denied: "
        unopened = f"{secretagent.UNSTARTED}{unopened}'{local / 'secret' / secretsocket.LOCK}'"
        untooled = "refused: secrets.keepassxc_cli names no executable keepassxc-cli; correct that path. "
        untooled = f"{untooled}secrets.keepassxc_cli: {tmp_path / 'nowhere' / 'keepassxc-cli'}"
        refused = {"missing": secretclient.STALE, "stored, the caller Landlocked": unopened}.get(
            keyring, untooled
        )
        assert said == (1, "", f"steward secret run: {refused}\n") and locks == [False]
        assert not (tmp_path / "got").exists() and not agents(tmp_path)
        return
    [pid] = agents(tmp_path)
    try:
        assert said == (0, "", "") and (tmp_path / "got").read_text() == VALUE
        assert locks == [False, True]
    finally:
        os.kill(pid, signal.SIGKILL)


STALE_AGENT = (
    "the vault's agent runs other steward code than this host's, as from before an update; `steward secret "
    "lock` ends it, then the owner unlocks it with `steward secret unlock` at their own terminal"
)


@pytest.mark.parametrize(
    "agent, keyring",
    [
        ("before #664", "stored"),
        ("before #664", "missing"),
        ("before #664", "stored, its folder read-only"),
        ("of a newer protocol", "stored"),
        ("older code", "stored"),
        ("this code", "stored"),
    ],
)
def test_the_update_path_ends_a_stale_agent_the_os_keyring_restarts_and_doctor_warns_of_any_other(
    vault, project, tmp_path, monkeypatch, agent, keyring
):
    # After an update, `steward watch tool`, once it runs this host's code, ends the agent that runs code
    # other than this host's, one from before #664 included, and starts the next on this code from the OS
    # keyring, as one step that only a caller able to do both takes: one only the owner's unlock starts
    # again runs on, as does one whose folder the caller cannot prepare (as in a Codex lane's sandbox), for a
    # command as for the watcher. Doctor warns of each, naming `steward secret lock`, and of an agent it
    # cannot ask.
    configure(project, "keepassxc")
    system = os_keyring(project, tmp_path, *([] if keyring == "missing" else ["stored"]))
    on_path(monkeypatch, system)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    code = {"code": [0]} if agent == "older code" else {}
    if code:  # the files this host has now, which this process did not load
        monkeypatch.setattr(renewal, "_code", lambda: [0])

    def renewed():  # by a watcher on this host's code, in a process of its own, which the agent forks from
        with terminal(
            project, tmp_path, tty=False, prompt=False, system=str(system), renew=True, **code
        ) as run:
            assert run.done() == (0, "", "")

    def line():
        report = doctor.diagnose(None, dict(os.environ), project)
        [found] = [(c["status"], c["detail"]) for c in report["checks"] if c["name"] == "secret.agent"]
        return found

    current = ("OK", "no agent of the vault runs other steward code than this host's")
    if agent != "older code" and agent != "this code":
        newer = {"refused": [[False, OLDER]], "protocol": secretsocket.PROTOCOL + 1}
        with old_agent(project, newer if agent == "of a newer protocol" else None) as took:
            if keyring.endswith("read-only"):
                refused_on(monkeypatch, "chmod", project / "local" / "secret", errno.EROFS)
                environ = dict(os.environ)
                for caller in (
                    secretclient.renew,
                    lambda root, environ: secretclient.asked(root, READ, environ),
                ):
                    with pytest.raises(Refusal) as refused:
                        caller(project, environ)
                    assert str(refused.value).endswith(READ_ONLY)
            elif agent == "before #664":
                renewed()
            left = line()
        locks = [request == {"lock": True} for request in took]
        if agent == "of a newer protocol":
            assert (locks, left) == (
                [False],
                ("WARN", f"steward cannot ask the vault's agent which code it runs: {OLDER}"),
            )
        elif keyring != "stored":  # the watcher's look, the command's read if any, then doctor's
            assert (locks, left) == ([False] * (2 + keyring.endswith("read-only")), ("WARN", STALE_AGENT))
        else:
            [pid] = agents(tmp_path)
            try:
                assert (locks, left) == ([False, True], current)
                assert secretclient.asked(project, READ, None) == {"values": [VALUE], "files": []}
            finally:
                os.kill(pid, signal.SIGKILL)
        if keyring != "stored":
            assert not agents(tmp_path)
        return
    with unlocked(project, tmp_path) as (_, running):
        secretclient.renew(
            project, dict(os.environ)
        )  # by a watcher still on the code it loaded before the update
        assert process.alive(*running)
        renewed()
        assert process.alive(*running) == (agent == "this code")
        [pid] = agents(tmp_path)
        try:
            assert line() == current
            assert secretclient.asked(project, READ, None) == {"values": [VALUE], "files": []}
        finally:
            if pid != running[0]:
                os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize(
    "argv",
    [["run", "--env", "TOKEN=agents/app/api", "--", "cmd"], ["list", "agents/app"]],
    ids=["run", "list"],
)
def test_a_keepassxc_read_with_no_agent_refuses_before_any_prompt(vault, project, tmp_path, capfd, argv):
    # A lane chooses the PATH, the python and the LD_PRELOAD of every steward it starts, so a password prompt
    # there could be its own: with no agent, a keepassxc read refuses in fixed words that name unlock, before
    # any prompt (the vault fixture's raises), any event and any tool.
    configure(project, "keepassxc")
    # A command that cannot be exec'd, so no mutant can replace pytest
    assert cli.main(["secret", *[str(tmp_path / "cmd") if arg == "cmd" else arg for arg in argv]]) == 1
    assert capfd.readouterr() == ("", f"steward secret {argv[0]}: {LOCKED}\n")
    assert not vault.exists()
    assert not [event for event in kinds(project) if event["kind"].startswith("secret.")]


UNHELD = (
    "the agent's answer did not hold, for each --file, a file that no name on disk reaches; one unlocked "
    "before #377 sends none, so lock and unlock again"
)


@pytest.mark.parametrize(
    "sent, refusal",
    [
        ("a removed directory", UNHELD),
        ("a named file", UNHELD),
        ("none", UNHELD),
        ("one of two", UNHELD),
        ("cut off", "the agent's answer ended before it was whole; try again"),
        ("closed unread", secretsocket.UNANSWERED.removeprefix("refused: ")),
        (
            "silent",
            "the agent gave no whole answer in time, as when it is stopped or this machine is overloaded; "
            "try again once that is over",
        ),
    ],
    ids=["a removed directory", "a named file", "none", "one of two", "cut off", "closed unread", "silent"],
)
def test_the_caller_refuses_by_its_cause_an_answer_but_a_whole_one_with_files_no_name_reaches(
    vault, project, tmp_path, monkeypatch, capfd, sent, refusal
):
    # The command gets only, for each `--file`, a regular file that no name on disk reaches: never another
    # kind of file, as a removed directory, which no name reaches either; nor a file another process could
    # open by its name; and an agent unlocked before #377, which answers with the value and no file, is
    # refused too, as is an answer whose control message holds fewer descriptors than the run has `--file`s.
    # An agent that ends after its answer's first bytes and descriptor, one that closes with the request
    # unread (as for another uid: the receive fails with ECONNRESET), and one that never answers each refuse
    # by that cause, never as the parser's text, the open-file limit or Python's `timed out`.
    named, removed = tmp_path / "named", tmp_path / "removed"
    named.write_text(VALUE)
    removed.mkdir()
    configure(project, "keepassxc")
    if sent == "silent":
        monkeypatch.setattr(secretsocket, "WAIT", 0.5)
    gone = threading.Event()  # set once the caller refused
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor() as pool:
        with secretsocket.within(secretsocket.agent_folder(project)):
            listener.bind(secretsocket.SOCKET)
        listener.listen()
        listener.settimeout(TIMEOUT)

        def agent():
            directory = os.open(removed, os.O_RDONLY | os.O_DIRECTORY)
            removed.rmdir()
            with (
                listener.accept()[0] as connection,
                open(named, "rb") as file,
                tempfile.TemporaryFile() as unnamed,
            ):
                if sent == "closed unread":
                    connection.recv(1, socket.MSG_PEEK)  # once it came, so the close leaves it unread
                else:
                    secretsocket.received(connection, time.monotonic() + TIMEOUT)
                if sent == "silent":
                    gone.wait(TIMEOUT)
                elif sent == "cut off":
                    socket.send_fds(connection, [b'{"values": '], [unnamed.fileno()])
                elif sent != "closed unread":
                    fds = {
                        "a removed directory": [directory],
                        "a named file": [file.fileno()],
                        "none": [],
                        "one of two": [unnamed.fileno()],
                    }[sent]
                    said = json.dumps({"values": [VALUE] if sent == "none" else []}).encode()
                    connection.sendall(said[socket.send_fds(connection, [said], fds) if fds else 0 :])
            os.close(directory)

        served = pool.submit(agent)
        # A command that cannot be exec'd, so no mutant can replace pytest
        bindings = ["--file", "K=agents/app/api"] * (2 if sent == "one of two" else 1)
        assert cli.main(["secret", "run", *bindings, "--", str(tmp_path / "cmd")]) == 1
        gone.set()
        served.result()
    assert capfd.readouterr() == ("", f"steward secret run: refused: {refusal}\n")


def test_secret_service_refuses_a_field_but_the_password(vault, project, tmp_path):
    # `secret-tool lookup` returns the password alone, which must never reach a name the caller asked to
    # hold another field. The refusal comes before any event and any read, an earlier binding's too.
    script = f'touch "{tmp_path / "ran"}"'
    bindings = ["--env", "A=agents/app/api", "--env", "U=agents/app/api:username"]
    done = steward("secret", "run", *bindings, "--", "sh", "-c", script, cwd=project)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == (
        "steward secret run: refused: secret-tool reads an entry's password only. The field: username\n"
    )
    assert not vault.exists() and not (tmp_path / "ran").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


def test_a_lookup_that_never_answers_is_stopped_and_refused(vault, project, tmp_path, monkeypatch, capfd):
    # A lookup that matches a locked item waits on the provider's prompt: this one, after part of a value,
    # waits with a member of its group that outlives `soon`'s window. At WAIT seconds the whole group is
    # ended, and the run refuses naming the tool and the entry, before any exec, with nothing the tool
    # printed in any output or the log.
    monkeypatch.setattr(secretsocket, "WAIT", 2)
    pids = tmp_path / "pids"
    write_script(
        tmp_path / "trusted" / "secret-tool",
        f'sleep {3 * TIMEOUT} & echo "$$ $!" > "{pids}"; printf %s "{VALUE}"; wait',
    )
    # A command that cannot be exec'd, so no mutant can replace pytest
    assert cli.main(["secret", "run", "--env", "T=agents/app/api", "--", str(tmp_path / "cmd")]) == 1
    assert capfd.readouterr() == (
        "",
        "steward secret run: refused: secret-tool gave no answer in time; it may be locked "
        "or waiting on a prompt. The entry: agents/app/api\n",
    )
    soon(
        lambda: all(process.start_time(int(pid)) is None for pid in pids.read_text().split()),
        "end of the lookup's group",
    )
    assert VALUE.encode() not in logged(project)
