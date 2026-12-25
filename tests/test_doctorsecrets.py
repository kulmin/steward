"""Doctor's `secret` and `secret.scan` lines (`doctorsecrets`): where it finds the backend's tool, a
secret-shaped string in the logs or blobs, and a file `get --to-file` left."""

import contextlib
import json
import os
import re

import pytest
import secretfixtures
from helpers import steward
from secretagentfixtures import unlocked
from secretfixtures import READ, TOKEN, configure, located, scanned, secret_events
from systemfixtures import needs

from steward import (
    doctor,
    doctorsecrets,
    eventread,
    events,
    lanerecord,
    safefiles,
    scrub,
    secretclient,
    secretrequest,
)
from steward.refusals import Refusal

# The fixture of secret's tests
vault = secretfixtures.vault


def test_doctor_names_the_backend_and_where_it_finds_secret_tool(vault, project, tmp_path, monkeypatch):
    # secret-tool where `secret run` finds it, not the impostor first on PATH; a missing one, naming the path
    # project.toml gives when it gives one; and keepassxc locked
    def checks():
        report = doctor.diagnose(None, dict(os.environ), project)
        return [(check["name"], check["status"], check["detail"]) for check in report["checks"]]

    named, tool = "secret-service (secrets.backend): ", tmp_path / "trusted" / "secret-tool"
    assert ("secret", "OK", f"{named}secret-tool at {tool}") in checks()
    tool.unlink()
    wrong = "secrets.secret_tool names no executable secret-tool, so `steward secret run` refuses; correct"
    wrong += f" that path: {tool}"
    assert ("secret", "FAIL", named + wrong) in checks()
    located(project, None)
    confstr, empty = os.confstr, str(tool.parent)
    monkeypatch.setattr(os, "confstr", lambda name: empty if name == "CS_PATH" else confstr(name))
    missing = (
        "secret-tool not found, so `steward secret run` refuses; secrets.secret_tool takes its absolute path"
    )
    assert ("secret", "FAIL", named + missing) in checks()
    configure(project, "keepassxc")
    named, tool = "keepassxc (secrets.backend): ", tmp_path / "trusted" / "keepassxc-cli"
    assert ("secret", "OK", f"{named}keepassxc-cli at {tool}") in checks()


# The arguments of a Claude lane that prints JSON, as `plain.claude_args` may give them
JSON_CLAUDE = {
    "a Claude lane log, stream-json": ["--verbose", "--output-format", "stream-json"],
    "a Claude lane log, =stream-json": ["--verbose", "--output-format=stream-json"],
    "a Claude lane log, json last": ["--output-format=text", "--output-format", "json"],
}
FOUND = [
    "a day file",
    "a blob",
    "a lane log",
    "a colored lane log",
    "a Codex lane log",
    *JSON_CLAUDE,
    "a moved list's blob",
    "a blob of JSON lines",
    "a line cut short",
    "a duplicate key",
    "an escaped letter after a token",
    "an escaped color",
    "an escaped ESC",
    "an escaped C1",
    "a new pattern",
    "a new view",
    "a new escape view",
    "a file left",
    "a long path",
    "a path through a link",
]
ESC = chr(0x1B)
# What stands right before a token in a stored line, which JSON writes as an escape
BEFORE = {"an escaped color": f"{ESC}[1m", "an escaped ESC": ESC, "an escaped C1": chr(0x9B)}
# A day file's line whose token its JSON escape's letter guards, cut short or whole; one whose token a
# duplicate key's later value hides from a parse; one whose token only the text as stored shows, as the letter
# an escape there stands for makes it too long
STORED = {
    "a line cut short": json.dumps({"kind": "note", "data": {"text": f"a\n{TOKEN}"}})[:-2],
    "a new escape view": json.dumps({"kind": "note", "data": {"text": f"a\n{TOKEN}"}}),
    "a duplicate key": json.dumps({"kind": "note", "data": {"text": TOKEN}})[:-2] + ', "text": "x"}}',
    "an escaped letter after a token": '{"kind": "note", "data": {"text": "AKIA'
    + 'IOSFODNN7EXAMPLE\\u0041"}}',
}


def clean(project):
    [(status, detail)] = scanned(project)
    return status == "OK" and detail.endswith("and no file `secret get --to-file` left")


@pytest.mark.parametrize("found", FOUND)
def test_doctor_flags_a_secret_in_the_logs_or_blobs_and_a_file_get_left(
    vault, project, tmp_path, monkeypatch, found
):
    # A secret-shaped string no write of steward's makes, though a JSON escape's letter stands right before
    # it, by the file and the pattern alone, at every scan, also once the file is read no more; one appended
    # to a file scanned before; one a lane's agent printed into its log, also right after a color or in a
    # Codex lane's JSON lines, whether or not steward can read its launch record, or in a Claude lane's whose
    # arguments make it print JSON, also once a scan read that log as text and saw it clean (#852); one in a
    # moved list's blob, in a blob of JSON lines, which is no one JSON value but starts as one, or in a line
    # cut short or behind a duplicate key; one right after a color, ESC or a C1 in a stored line, as the write
    # path refuses it; one a pattern or a view added since a scan saw the file clean finds. And a file `get
    # --to-file` of this host made while it is there, however long its path, by this host's record, which
    # names it by the path it resolves to.
    if found == "a long path":
        needs("paths past 1024 bytes")
    rotate = "rotate that secret, and remove it there"
    why = "which no write of steward's makes"
    if found == "a day file":
        path = eventread.log_dir(project) / "otherhost" / "2026-11-06.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"kind": "note", "data": {"text": "a"}}) + "\n")
        assert clean(project)
        with path.open("a") as day:
            day.write(json.dumps({"kind": "note", "data": {"text": f"a\n{TOKEN}"}}) + "\n")
    if found in BEFORE:
        data = {"text": BEFORE[found] + TOKEN}
        with pytest.raises(scrub.SecretError):
            events.append(project, "note", actor="root", data=data, environ=os.environ)
        path = eventread.log_dir(project) / "otherhost" / "2026-11-06.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"kind": "note", "data": data}) + "\n")
    if found in STORED:
        path = eventread.log_dir(project) / "otherhost" / "2026-11-06.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(STORED[found] + "\n")
    if found == "a moved list's blob":  # as `events.append` would move it, which refuses it
        items = ["x" * 5000, f"\n{TOKEN}"]
        with pytest.raises(scrub.SecretError):
            events.append(project, "note", actor="root", data={"items": items}, environ=os.environ)
        path = project / "state" / "blobs" / "ab" / ("ab" + "0" * 62)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(items, ensure_ascii=False, separators=(",", ":")))
    if found == "a blob of JSON lines":
        path = project / "state" / "blobs" / "ab" / ("ab" + "0" * 62)
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps({"text": text}) + "\n" for text in ("a", f"a\n{TOKEN}")))
    if found in ("a blob", "a new pattern", "a new view"):
        path = project / "state" / "blobs" / "ab" / ("ab" + "0" * 62)
        path.parent.mkdir(parents=True)
        path.write_text(
            {"a blob": f"KEY={TOKEN}\n", "a new view": f"KEY=x{TOKEN}\n"}.get(found, "KEY=new-shape\n")
        )
    if found == "a new pattern":
        assert clean(project)
        monkeypatch.setattr(scrub, "PATTERNS", (*scrub.PATTERNS, ("new key", re.compile(rb"new-shape"))))
    if found == "a new view":
        assert clean(project)
        monkeypatch.setattr(scrub, "CONTROL", re.compile(rb"(x)"))
    if found == "a new escape view":
        with monkeypatch.context() as patched:
            patched.setattr(doctorsecrets, "ESCAPE", re.compile(rb"(?!)"))
            assert clean(project)
    if found in ("a lane log", "a colored lane log", "a Codex lane log", *JSON_CLAUDE):
        path = project / "local" / "worktrees" / "lane_x.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"KEY={TOKEN}\n" if found == "a lane log" else f"KEY={ESC}[31m{TOKEN}{ESC}[0m\n")
        why = "which its lane's agent printed"
    if found == "a Codex lane log":  # `codex exec --json`
        printed = {"type": "item.completed", "item": {"aggregated_output": f"# deploy token\n{TOKEN}\n"}}
        path.write_text(json.dumps(printed) + "\n")
    if found in JSON_CLAUDE:
        printed = {"type": "result", "result": f"# deploy token\n{TOKEN}\n"}
        path.write_text(json.dumps(printed) + "\n")
        lanerecord.write_record(project, "lane_x", {"backend": "plain", "agent": "claude"})
        assert clean(project)
        lanerecord.update_record(project, "lane_x", argv=["claude", "-p", *JSON_CLAUDE[found]])
    if found not in ("a file left", "a long path", "a path through a link"):
        named = {"a new pattern": "new key", "an escaped letter after a token": "AWS access key id"}
        pattern = named.get(found, "GitHub token")
        flagged = [("FAIL", f"{path} holds a secret-shaped string ({pattern}), {why}: {rotate}")]
        assert scanned(project) == flagged and scanned(project) == flagged
        if found == "a Codex lane log":  # so far without its launch record; then with it, damaged, deleted
            lanerecord.write_record(project, "lane_x", {"backend": "plain", "agent": "codex"})
            assert scanned(project) == flagged
            lanerecord.record_path(project, "lane_x").write_text("{")
            assert scanned(project) == flagged
            lanerecord.record_path(project, "lane_x").unlink()
            assert scanned(project) == flagged
        return
    out = project / "out"
    if found == "a long path":  # past MAX_LINE once in the event, which then holds it in a blob
        out = project
        while len(str(out)) < 3900:  # at most 3901 bytes, under PATH_MAX however long the basetemp
            out /= "d" * min(200, 3900 - len(str(out)))
        out.mkdir(parents=True)
        out /= "out"
    given = out
    if found == "a path through a link":  # as a temp dir on macOS is, below the link /var
        (project / "real").mkdir()
        (project / "linked").symlink_to("real")
        given, out = project / "linked" / "out", project / "real" / "out"
    assert steward("secret", "get", "agents/app/api", "--to-file", str(given), cwd=project).returncode == 0
    [read] = secret_events(project)
    assert read["data"]["file"].startswith("blob:") == (found == "a long path")
    remove = "`steward secret get --to-file` wrote this file, still there: remove it once its command is done"
    assert scanned(project) == [("WARN", f"{remove}. The file: {out}")] == scanned(project)
    out.unlink()
    assert clean(project)


def test_a_scan_cut_off_part_of_the_way_keeps_what_it_read_and_the_next_goes_on_from_there(
    project, monkeypatch
):
    # At the third of four blobs, by what a signal raises: neither a first scan nor one after a blob changed
    # makes the next one read again a blob that was done, before the cut, by a scan before it or by one that
    # ran while it did, which also read one that changed after the first scan had, cut or whole. Nor is one
    # whose time went back read twice, and the outdated entries of blobs that change do not pile up
    blobs = [project / "state" / "blobs" / "ab" / ("ab" + f"{number:062}") for number in range(4)]
    blobs[0].parent.mkdir(parents=True)
    for blob in blobs:
        blob.write_text(f"{blob.name}\n")
    blobs[0].write_text(f"KEY={TOKEN}\n")
    monkeypatch.setattr(doctorsecrets, "KEEP_EVERY", 0)
    contents = safefiles.contents

    def reads(cut=None, meanwhile=None):
        read = []

        def reading(path, **options):
            if path in blobs:
                if path == cut:
                    raise KeyboardInterrupt
                read.append(path)
                if path == meanwhile:  # another scan, whole, while this one reads that blob
                    blobs[0].write_text(f"NEW_KEY={TOKEN}\n")
                    with monkeypatch.context() as other:
                        other.setattr(safefiles, "contents", contents)
                        doctorsecrets.scan(project, {})
            return contents(path, **options)

        with monkeypatch.context() as patched:
            patched.setattr(safefiles, "contents", reading)
            with pytest.raises(KeyboardInterrupt) if cut else contextlib.nullcontext():
                [(status, detail)] = doctorsecrets.scan(project, {})
                assert status == "FAIL" and detail.startswith(f"{blobs[0]} holds ")
        return read

    assert reads(cut=blobs[2]) == blobs[:2]
    assert reads() == blobs[2:]
    for blob in blobs[1:3]:
        blob.write_text("changed since\n")
    assert reads(cut=blobs[2]) == [blobs[1]]
    assert reads() == [blobs[2]]
    for cut, read in ((blobs[2], [blobs[1]]), (None, blobs[1:])):
        for blob in blobs[1:]:
            blob.write_text(f"changed again, then cut at {cut}\n")
        assert reads(cut=cut, meanwhile=blobs[1]) == read
        assert reads() == []
    for blob in blobs:
        os.utime(blob, (0, 0))
    assert reads(cut=blobs[2]) == blobs[:2]
    assert reads(cut=blobs[3]) == [blobs[2]]
    for length in range(1, 4):
        for blob in blobs[:2]:
            blob.write_text(f"KEY={TOKEN}\n" + "x" * length)
        assert reads(cut=blobs[1]) == [blobs[0]]
    assert len(json.loads((project / "local" / doctorsecrets.SCANNED).read_text())) == len(blobs)


@pytest.mark.parametrize(
    "forged",
    [
        "a day file's lines",
        "a request without a descriptor",
        "a read-only one",
        "another file's",
        "a reused inode behind a link",
    ],
)
def test_doctor_tells_the_owner_to_remove_no_file_a_lane_names(vault, project, tmp_path, forged):
    # A lane may write this host's day file and send the agent any request, so neither a `secret.read` line
    # there nor a request naming the vault, project.toml or the agent's empty lock makes doctor tell the owner
    # to remove them: the agent records a `--to-file` path only with a descriptor, open for writing, of the
    # file at that path, and doctor reads that record alone, in `local/`, where no lane writes (#451). Nor
    # does a path a lane recorded for its own file once it swaps a directory on that path for a link to
    # `vault/`, even while the vault holds that file's inode, as the vault's next save may take it once the
    # file is gone.
    kept = [project / "vault" / "agents.kdbx", project / "project.toml"]
    if forged == "a reused inode behind a link":
        own = tmp_path / "lane" / "d"
        own.mkdir(parents=True)
        out = own / "agents.kdbx"
        assert steward("secret", "get", "agents/app/api", "--to-file", str(out), cwd=project).returncode == 0
        out.replace(kept[0])
        own.rmdir()
        own.symlink_to(project / "vault")
        assert clean(project)
        return
    if forged == "a day file's lines":
        own = (
            eventread.log_dir(project) / events.host_id(project, os.environ, create=True) / "2026-11-06.jsonl"
        )
        own.parent.mkdir(parents=True, exist_ok=True)
        lines = [{"kind": "secret.read", "data": {"reads": [], "file": str(path)}} for path in kept]
        own.write_text("".join(json.dumps(line) + "\n" for line in lines))
    else:
        configure(project, "keepassxc")
        with unlocked(project, tmp_path):
            lock = project / "local" / "secret" / "agent.lock"
            assert lock.stat().st_size == 0
            for path in [*kept, lock]:
                with path.open("rb") as file, (tmp_path / "lane-file").open("wb") as other:
                    held = {"a read-only one": file.fileno(), "another file's": other.fileno()}.get(forged)
                    with pytest.raises(Refusal) as refused:
                        secretclient.asked(project, {**READ, "file": str(path)}, None, held=held)
                assert refused.value.args == (secretrequest.UNHELD,)
            assert clean(project)  # while the agent's lock is there
        return
    assert clean(project)


@pytest.mark.parametrize(
    "argv",
    [["claude", "-p"], ["claude", "-p", "--output-format", "json", "--output-format=text"]],
    ids=["plain", "text last"],
)
def test_doctor_reads_json_a_claude_lane_or_a_text_blob_quotes_as_it_is(vault, project, argv):
    # Quoted JSON in the log of a Claude lane that prints text, and in a blob of text, is text, where `\n` is
    # two characters: a token-shaped word after one is no finding, as its write passed. A blob is never
    # removed, so a false FAIL there would stay; the log's, scanned before its launch record is there, goes
    # once it is (#847).
    quoted = '{"x":"a\\nsk-learn-compatible-estimators"}'
    log = project / "local" / "worktrees" / "lane_x.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(quoted + "\n")
    [(status, _)] = scanned(project)
    assert status == "FAIL"
    lanerecord.write_record(project, "lane_x", {"backend": "plain", "agent": "claude", "argv": argv})
    assert steward("blob", "put", stdin=f"run: {quoted}\n", cwd=project).returncode == 0
    assert clean(project)


@pytest.mark.parametrize(
    "case",
    [
        "a lone surrogate",
        "a malformed memo",
        "a time past 2262",
        "a name not UTF-8",
        "an inode past 63 bits",
        "a fan-out",
        "a host's log",
    ],
)
def test_doctor_scans_past_a_malformed_line_and_warns_for_a_place_it_cannot_read(
    vault, project, tmp_path, monkeypatch, case
):
    # A line with a lone surrogate's escape is scanned past; a memo entry without every key, or with a null or
    # a wrong value, is no result, and its file is read again; a file with an odd time, name or inode is
    # stored as any other, so neither it nor another is read again; a directory doctor cannot read is a WARN
    # by its path. None stops doctor.
    own = eventread.log_dir(project) / events.host_id(project, os.environ, create=True) / "2026-11-06.jsonl"
    own.parent.mkdir(parents=True, exist_ok=True)
    why = "which no write of steward's makes: rotate that secret, and remove it there"
    flagged = ("FAIL", f"{own} holds a secret-shaped string (GitHub token), {why}")
    if case == "a lone surrogate":
        lines = [chr(0xD800), {"kind": "note", "data": {"text": TOKEN}}]
        own.write_text("".join(json.dumps(line) + "\n" for line in lines))
        assert scanned(project) == [flagged]
        return
    if case == "a malformed memo":
        own.write_text(json.dumps({"kind": "note", "data": {"text": TOKEN}}) + "\n")
        monkeypatch.setattr(doctorsecrets, "KEEP_EVERY", 0)
        assert scanned(project) == [flagged]
        memo = project / "local" / doctorsecrets.SCANNED
        [entry] = json.loads(memo.read_text())
        clean_entry = {**entry, "found": None}
        for wrong in (
            [{}, {key: entry[key] for key in entry if key != "found"}],
            [{**clean_entry, "mtime": None}],
            [{**clean_entry, "mtime": str(entry["mtime"])}],
        ):
            memo.write_text(json.dumps(wrong))
            assert scanned(project) == [flagged]
        return
    if case in ("a time past 2262", "a name not UTF-8", "an inode past 63 bits"):
        if case == "a name not UTF-8":
            needs("names of any bytes", tmp_path)
        fan_out = project / "state" / "blobs" / "ab"
        fan_out.mkdir(parents=True)
        blobs = [fan_out / "abc", fan_out / os.fsdecode(b"ab\xff" if case == "a name not UTF-8" else b"abd")]
        for blob in blobs:
            blob.write_text("text\n")
        if case == "a time past 2262":
            os.utime(blobs[1], ns=(0, 2**63))
        lstat, contents, read = os.lstat, safefiles.contents, []

        def numbered(path, **options):  # no disk here gives such an inode
            status = lstat(path, **options)
            if case != "an inode past 63 bits" or path != blobs[1]:
                return status
            return os.stat_result((status[0], 2**63, *status[2:]), {"st_mtime_ns": status.st_mtime_ns})

        def reading(path, **options):
            if path in blobs:
                read.append(path)
            return contents(path, **options)

        monkeypatch.setattr(os, "lstat", numbered)
        monkeypatch.setattr(safefiles, "contents", reading)
        assert clean(project) and read == blobs
        assert clean(project) and read == blobs
        return
    if os.geteuid() == 0:
        pytest.skip("root reads a mode-000 directory")
    unread = (
        (project / "state" / "blobs" / "ab")
        if case == "a fan-out"
        else eventread.log_dir(project) / "otherhost"
    )
    unread.mkdir(parents=True)
    unread.chmod(0)
    try:
        assert scanned(project) == [("WARN", f"{unread} cannot be scanned for secrets: Permission denied")]
    finally:
        unread.chmod(0o755)
