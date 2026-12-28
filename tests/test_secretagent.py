"""The vault's agent (`secretagent`): unlocked at the owner's terminal, it answers each request on its socket,
drops one not whole in time, refuses one it does not know, and ends at a lock, a logout, its idle hour or a
kill."""

import contextlib
import json
import os
import signal
import socket
import stat
import time
from pathlib import Path

import pytest
import secretfixtures
from helpers import TIMEOUT, soon, steward
from secretagentfixtures import OLDER, keepassxc, nowhere, terminal, unlocked
from secretfixtures import PASSWORD, READ, SHAPED, VALUE, agents, configure, kinds, located
from wording import LOCKED

from steward import cli, process, secretclient, secretsocket
from steward.keepassxc import EARLIER
from steward.refusals import Refusal

# The fixture of secret's tests
vault = secretfixtures.vault


SPOKEN = {
    "protocol": secretsocket.PROTOCOL
}  # what a request a row sends by hand and each answer of the agent hold


def connected(project):
    """A connection to the agent's socket, or None once nothing listens there."""
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(TIMEOUT)
    try:
        with secretsocket.within(project / "local" / "secret"):
            client.connect(secretsocket.SOCKET)
    except OSError:
        client.close()
        return None
    return client


def pestered(project, running, seconds, fed=b""):
    """Whether the agent still runs after `seconds` of a connection every 0.1 s that sends nothing and closes;
    or, with `fed`, of one connection kept open and fed it a byte at a time, a new one once the agent drops
    it."""
    client, deadline = None, time.monotonic() + seconds
    while time.monotonic() < deadline and process.alive(*running):
        client = client or connected(project)
        if client and fed:
            try:
                client.send(fed)
            except OSError:  # dropped
                client.close()
                client = None
        elif client:
            client.close()
            client = None
        time.sleep(0.1)
    if client:
        client.close()
    return process.alive(*running)


def answered(client):
    """What the agent said on `client` until it closed, nothing when it dropped it."""
    said = b""
    with contextlib.suppress(ConnectionResetError):
        while chunk := client.recv(65536):
            said += chunk
    client.close()
    return said


def test_unlock_then_a_keepassxc_read_delivers_the_value_and_never_the_password(vault, project, tmp_path):
    # The owner types the password once into `unlock` at their terminal, which checks it and forks the agent.
    # The agent runs the keepassxc-cli it was unlocked with, the password on its stdin, even after
    # project.toml names the impostors; `secret run` gets the value alone, and the agent logs the read by
    # name. The password is in no file, argv, environment or output, and was never echoed. A Ctrl-C at the
    # terminal as the agent starts neither ends it nor takes it back into the command.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path, struck=True):
        located(project, tmp_path / "bin")
        script = f'printf %s "$T" > "{tmp_path / "got"}"'
        done = steward("secret", "run", "--env", "T=agents/app/api", "--", "sh", "-c", script, cwd=project)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert (tmp_path / "got").read_text() == VALUE
    assert vault.read_text() == keepassxc(project, "ls", "") + keepassxc(
        project, "show", "-s", "-a", "password", "agents/app/api"
    )
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {"reads": [{"entry": "agents/app/api", "field": "password"}]}
    assert read["actor"] == "root"
    nowhere(tmp_path, done.stdout, done.stderr)


@pytest.mark.parametrize(
    "argv, refusal",
    [
        (
            ["run", "--env", "K=agents/other/key", "--", "sh", "-c", "touch ran"],
            f"refused: the entry is outside secrets.agent_prefix{EARLIER}. The entry: agents/other/key. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["list", "agents/other"],
            f"refused: the group is outside secrets.agent_prefix{EARLIER}. The group: agents/other/. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["set", "agents/other/key"],
            f"refused: the entry is outside secrets.agent_prefix{EARLIER}. The entry: agents/other/key. "
            "secrets.agent_prefix: agents/app/",
        ),
    ],
    ids=["run", "list", "set"],
)
def test_the_agent_refuses_an_entry_outside_the_prefix_it_was_unlocked_with(
    vault, project, tmp_path, argv, refusal
):
    # A lane may widen agent_prefix in project.toml, which the caller checks: the agent checks the one it was
    # unlocked with, before any event and any read.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path):
        configure(project, "keepassxc", "agents/")
        done = steward("secret", *argv, cwd=project, stdin=SHAPED)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret {argv[0]}: {refusal}\n")
    assert vault.read_text() == keepassxc(project, "ls", "") and not (tmp_path / "written").exists()
    assert not (project / "ran").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


@pytest.mark.parametrize("ending", ["lock", "a lock its caller left", "logout", "idle", "killed"])
def test_a_lock_a_logout_an_idle_agent_and_a_kill_each_clear_the_vault(vault, project, tmp_path, ending):
    # `steward secret lock`, the end of the session the owner unlocked in (its leader ended), and IDLE
    # seconds without a request each end the agent and remove its socket: a read refuses again, as locked. A
    # version request, which `steward watch tool` sends at each tick, leaves the idle time as it was.
    # A lock whose caller left before its answer, as at a Ctrl-C, ends it too, though that answer's send
    # fails (EPIPE). A killed agent leaves its socket, which refuses every connection, so the vault is locked
    # then too, and the next unlock removes it and starts.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path, **({"idle": 1} if ending == "idle" else {})) as (session, running):
        if ending == "lock":
            assert steward("secret", "lock", cwd=project).returncode == 0
        if ending == "a lock its caller left":
            client = connected(project)
            client.sendall(json.dumps({"lock": True}).encode())
            client.close()  # before the agent reads to its end, so it answers no one
        if ending == "logout":
            session.close()
        if ending == "killed":
            os.kill(running[0], signal.SIGKILL)

        def ended():
            if ending == "idle":  # asked its code before each look, more often than its idle time
                with contextlib.suppress(Refusal):  # unanswered, as taken when its idle time ran out
                    assert not secretclient.stale(project)
            return not process.alive(*running)

        soon(ended, "end of the agent")
        assert (project / "local" / "secret" / "agent.sock").exists() == (ending == "killed")
        done = steward("secret", "run", "--env", "T=agents/app/api", "--", "true", cwd=project)
        assert (done.returncode, done.stderr) == (1, f"steward secret run: {LOCKED}\n")
        locked = steward("secret", "lock", cwd=project)  # with none to end
        assert (locked.returncode, locked.stdout, locked.stderr) == (0, "", "")
    if ending == "killed":
        with unlocked(project, tmp_path):
            assert secretclient.asked(project, READ, None) == {"values": [VALUE], "files": []}


@pytest.mark.parametrize(
    "connections",
    ["empty", "trickled", "open at the logout", "a logout in a read", "a logout in the first read"],
)
def test_only_a_whole_request_in_time_keeps_the_agent_and_none_is_answered_after_its_end(
    vault, project, tmp_path, connections
):
    # A connection that sends nothing, or a request a byte at a time, never renews the idle time, and the
    # trickle is dropped (WATCH seconds for a whole request), so the agent still ends; an answered read does
    # renew it. A request that comes whole after the session's end gets no answer and no read; one whose
    # session ends during a read gets no answer, and no read after that one.
    configure(project, "keepassxc")
    idle = {"empty": {"idle": 4}, "trickled": {"idle": 2}}.get(connections, {})
    with unlocked(project, tmp_path, **idle) as (session, running):
        if connections == "empty":
            assert pestered(project, running, 2)
            assert secretclient.asked(project, READ, None) == {"values": [VALUE], "files": []}
            assert pestered(project, running, 3), "an answered read did not renew the idle time"
            assert not pestered(project, running, TIMEOUT), "empty connections kept the agent"
        if connections == "trickled":
            assert not pestered(project, running, TIMEOUT, fed=b" "), "a trickled request kept the agent"
        if connections == "open at the logout":
            client = connected(project)
            client.sendall(
                json.dumps({**READ, "by": time.monotonic() + secretsocket.WAIT, **SPOKEN}).encode()
            )
            session.close()
            client.shutdown(socket.SHUT_WR)
            assert answered(client) == b""
            soon(lambda: not process.alive(*running), "end of the agent with its session")
            assert vault.read_text() == keepassxc(project, "ls", "")
        if connections.startswith("a logout in"):
            os.mkfifo(tmp_path / "held")
            held = keepassxc(project, "show", "-s", "-a", "password", "agents/app/held")
            entries = ["agents/app/held", *(["agents/app/api"] if connections.endswith("first read") else [])]
            client = connected(project)
            reads = [{"entry": entry, "field": "password"} for entry in entries]
            client.sendall(
                json.dumps(
                    {**READ, "reads": reads, "by": time.monotonic() + secretsocket.WAIT, **SPOKEN}
                ).encode()
            )
            client.shutdown(socket.SHUT_WR)
            soon(lambda: vault.read_text().endswith(held), "start of the read")
            session.close()
            (tmp_path / "held").write_text("")  # which lets the read end
            assert answered(client) == b""
            soon(lambda: not process.alive(*running), "end of the agent with its session")
            assert vault.read_text() == keepassxc(project, "ls", "") + held


def test_one_agent_holds_the_vault_and_lock_says_whether_it_ended(
    vault, project, tmp_path, monkeypatch, capfd
):
    # `unlock` takes the vault's lock before its prompt, and the agent holds it for its life, though unlock
    # ran with stdout and stderr closed: another unlock, while one prompts or an agent runs, refuses before
    # any prompt (OWNER's raises). `lock` succeeds only once no agent holds it, so it fails while an unlock
    # prompts.
    configure(project, "keepassxc")
    held = (
        "steward secret unlock: refused: an agent holds the vault already, or another unlock is at its "
        "prompt; `steward secret lock` ends the agent\n"
    )
    with terminal(project, tmp_path, "secret", "unlock", closed=[1, 2]) as first:
        first.asked()
        with terminal(project, tmp_path, "secret", "unlock", prompt=False) as second:
            assert second.done() == (1, "", held)
        with monkeypatch.context() as patched:  # the lock's wait, not the agent's for a read
            patched.setattr(secretsocket, "WAIT", 1)
            assert cli.main(["secret", "lock"]) == 1
        assert capfd.readouterr() == (
            "",
            "steward secret lock: refused: the agent did not end, or an unlock is still at its prompt; "
            "ending the session it was unlocked in ends it\n",
        )
        first.type(PASSWORD)
        assert first.done() == (0, "", "")
        [pid] = agents(tmp_path)
        running = pid, process.start_time(pid)
        with terminal(project, tmp_path, "secret", "unlock", prompt=False) as third:
            assert third.done() == (1, "", held)
        assert secretclient.asked(project, READ, None) == {"values": [VALUE], "files": []}
        assert cli.main(["secret", "lock"]) == 0
        soon(lambda: not process.alive(*running), "end of the agent at a lock that succeeded")


def test_a_request_the_agent_does_not_know_refuses_by_name(vault, project, tmp_path):
    # A kind the agent does not serve, a part its kind does not hold and one it lacks each refuse by name,
    # never as a bare KeyError, before any event and any read; a request in no protocol or another, as from
    # a steward older than the agent, refuses before all of them. Each refusal states the agent's protocol,
    # so the caller takes none for an older agent's.
    configure(project, "keepassxc")
    unknown = "refused: the vault's agent serves no request of these names. The request names: "
    requests = [
        ({"frob": True, "lane": None}, f"{unknown}frob"),
        ({"write": "agents/app/api", "value": VALUE, "notes": VALUE, "lane": None}, f"{unknown}notes"),
        (
            {"reads": [{"entry": "agents/app/api"}], "lane": None},
            "refused: the request lacks a part the agent reads. It lacks: field",
        ),
    ]
    with unlocked(project, tmp_path):
        for request, refusal in requests:
            with pytest.raises(Refusal) as refused:
                secretclient.asked(project, request, None)
            assert type(refused.value) is Refusal and str(refused.value) == refusal
        client = connected(project)
        client.sendall(json.dumps({**READ, "by": time.monotonic() + secretsocket.WAIT}).encode())
        client.shutdown(socket.SHUT_WR)
        assert json.loads(answered(client)) == {"refused": [[False, OLDER]], **SPOKEN}
    assert vault.read_text() == keepassxc(project, "ls", "")
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


def test_a_request_that_fails_is_dropped_and_the_agent_serves_the_next(vault, project, tmp_path):
    # One request's failure, such as JSON nested past Python's recursion limit, drops that request alone; a
    # SIGTERM ends the agent through its one exit, which removes its socket.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path) as (_, running):
        client = connected(project)
        client.sendall(b"[" * 1_000_000)  # within `secretsocket.LIMIT`
        client.shutdown(socket.SHUT_WR)
        assert answered(client) == b""
        assert secretclient.asked(project, READ, None) == {"values": [VALUE], "files": []}
        os.kill(running[0], signal.SIGTERM)
        soon(lambda: not process.alive(*running), "end of the agent at a SIGTERM")
        assert not (project / "local" / "secret" / "agent.sock").exists()


def test_only_the_owner_s_uid_reaches_the_agent(vault, project, tmp_path):
    # Its socket is mode 600 in a mode-700 folder under local/, one made before as well; no process of the
    # owner's uid reads its memory or environment (not dumpable); and a peer of another uid than the agent
    # takes for the owner's gets no answer.
    configure(project, "keepassxc")
    folder = project / "local" / "secret"
    folder.mkdir(mode=0o755, parents=True)
    with unlocked(project, tmp_path) as (_, (pid, _)):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        held = (folder / "agent.sock").stat()
        assert stat.S_ISSOCK(held.st_mode) and stat.S_IMODE(held.st_mode) == 0o600
        for name in ("environ", "mem") if Path("/proc").is_dir() else ():
            with pytest.raises(PermissionError):
                (Path("/proc") / str(pid) / name).read_bytes()
    with unlocked(project, tmp_path, uid=os.getuid() + 1):
        done = steward("secret", "run", "--env", "T=agents/app/api", "--", "true", cwd=project)
    said = f"steward secret run: {secretsocket.UNANSWERED}\n"
    assert (done.returncode, done.stderr) == (1, said)
    assert vault.read_text() == 2 * keepassxc(project, "ls", "")


def test_a_caller_queued_behind_a_read_that_never_answers_gets_its_own_refusal_in_time(
    vault, project, tmp_path, monkeypatch
):
    # The agent serves one request at a time, each to the deadline its caller sent less MARGIN, never later
    # than WAIT from its accept: so a caller queued behind a read that never answers (`held`, which nothing
    # writes) still gets the agent's refusal by name while it waits, as the first caller does, though that
    # one sent a deadline far ahead; and a request taken up once its caller's time is all but up is refused
    # with no event and no read.
    configure(project, "keepassxc")
    monkeypatch.setattr(secretsocket, "WAIT", 6)
    os.mkfifo(tmp_path / "held")
    held = {**READ, "reads": [{"entry": "agents/app/held", "field": "password"}]}
    shown = keepassxc(project, "show", "-s", "-a", "password", "agents/app/held")
    timed_out = (
        "refused: keepassxc-cli gave no answer in time; it may be locked or waiting on a prompt. "
        "The entry: agents/app/held"
    )
    with unlocked(project, tmp_path, wait=secretsocket.WAIT, margin=2):
        first = connected(project)  # a caller that would lengthen the agent's time
        first.sendall(json.dumps({**held, "by": time.monotonic() + 1000, **SPOKEN}).encode())
        first.shutdown(socket.SHUT_WR)
        soon(lambda: vault.read_text().endswith(shown), "start of the first read")
        late = connected(project)  # a caller whose time is up
        late.sendall(json.dumps({**held, "by": time.monotonic(), **SPOKEN}).encode())
        late.shutdown(socket.SHUT_WR)
        time.sleep(1)
        with pytest.raises(Refusal) as second:
            secretclient.asked(project, held, None)
        assert str(second.value) == timed_out
    assert "".join(text for _, text in json.loads(answered(first))["refused"]) == timed_out
    assert json.loads(answered(late)) == {
        "refused": [
            [
                False,
                "refused: keepassxc-cli was busy with an earlier request until this one's time ran out; it "
                "may be locked or waiting on a prompt",
            ]
        ],
        **SPOKEN,
    }
    assert vault.read_text().count(shown) == 2
    assert [event["kind"] for event in kinds(project)].count("secret.read") == 2
