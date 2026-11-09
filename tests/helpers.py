import contextlib
import datetime
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from steward.project import register, registry_path

CHECKOUT = Path(__file__).resolve().parent.parent

FIXTURES = CHECKOUT / "tests" / "fixtures"
# The most a steward command a test runs may take unless the row says otherwise: about eight times the slowest
# whole row in CI (7.7 s), and short enough that a command that hangs fails by name inside CI's 15-minute job,
# whose suite takes up to about 11 min 30 s on a slow runner, rather than have the job cancelled with no row
# named (#284, #312, #347, #416).
TIMEOUT = 60
# The fake Orca CLI's behaviours: answer the worker-list probe with recorded output, fail it, answer it in a
# byte that is not UTF-8, or hang; or be `fakeorca.py`, which keeps state in $FAKE_ORCA_STATE and, as the
# real CLI (Node) does, reads and writes UTF-8 under any locale. That one is imported, not run as a script,
# so its bytecode is cached, and without site-packages (-I -S), which it needs none of: the suite starts it
# thousands of times.
ORCA_FAKES = {
    "answers": f'case "$*" in *run-current*) cat "{FIXTURES}/orca/run-current.json";; '
    f'*check*) cat "{FIXTURES}/orca/check-all.json";; *) cat "{FIXTURES}/orca/worker-list.json";; esac',
    "fails": "exit 1",
    "garbles": "printf '\\377'",
    "hangs": "exec sleep 60",
    "stateful": f'exec "{sys.executable}" -X utf8 -I -S -c "import sys; sys.path.insert(0, sys.argv.pop(1)); '
    f'import fakeorca" "{CHECKOUT / "tests"}" "$@"',
}
# A secret-shaped string, and how `log.recordable` opens a reason it withholds from what it did not write.
GITHUB_TOKEN = "ghp_" + "A1b2" * 9
WITHHELD = "steward withheld what it did not write, which holds a secret-shaped string (GitHub token): "
# Words of Orca's, git's or the system's shaped as a step of steward's, U+00A0 for their spaces (#322, #356)
STEP = "x; stop the worker and delete its worktree by hand, then retire the lane again".replace(
    " ", chr(0xA0)
)


def skill(name):
    """A skill's SKILL.md as the checkout holds it."""
    return (CHECKOUT / "skills" / name / "SKILL.md").read_text()


def write_script(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def chained(directory: Path, end: Path) -> Path:
    """The first of a chain of links in `directory`, each to the next, past the recursion limit, the last to
    `end`, which Python 3.11's `realpath` recurses through, one level per link."""
    links = [directory / f"link{each}" for each in range(sys.getrecursionlimit() + 100)]
    for link, to in zip(links, [*links[1:], end], strict=True):
        link.symlink_to(to)
    return links[0]


def steward(*args, cwd=None, env=None, stdin=None, text=True, timeout=TIMEOUT):
    """Run the launcher, as a user does; `env` adds to (or overrides) the test's environment."""
    return subprocess.run(
        [CHECKOUT / "bin" / "steward", *args],
        capture_output=True,
        text=text,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        input=stdin,
        timeout=timeout,
    )


def initialised(root, made):
    """`root`, a freshly initialised project root: the worker's first `steward init --new` of its name (in
    `made`), copied and registered in the test's HOME."""
    template = made / "project" / root.name
    if template.exists():
        shutil.copytree(template, root, symlinks=True)
        register(root, os.environ)
    else:
        assert steward("init", "--new", str(root)).returncode == 0
        shutil.copytree(root, template, symlinks=True)
    return root


@contextlib.contextmanager
def on_host(root, name):
    """Within it, `root` is the one of another machine, `name`: its `local/host-id`, which never syncs."""
    path = root / "local" / "host-id"
    own = path.read_text()
    path.write_text(f"{name}\n")
    try:
        yield
    finally:
        path.write_text(own)


def old_host_id():
    """The host id where steward kept it before #392, beside the registry."""
    old = registry_path(os.environ).with_name("host-id")
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("host-0123abcd\n")
    return old


@contextlib.contextmanager
def fed_after(fifo, seconds):
    """Once `seconds` pass, open `fifo` for writing again and again, so whatever still blocks reading it goes
    on: a test of a bound fails on its clock then, rather than hang."""
    stop = threading.Event()

    def feed():
        stop.wait(seconds)
        while not stop.wait(0.05):
            with contextlib.suppress(OSError):  # no reader just now
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    try:
        yield
    finally:
        stop.set()
        feeder.join()


# `steward` as bin/steward runs it (argv[3:]), its open-file limit lowered once, at the `argv[1]` ("call" or
# "return") of the function `argv[2]` (its module's name, then its qualified name), to the descriptors open
# then: the system refuses every later call that takes one with EMFILE, as at a real limit. It imports nothing
# of steward's first, so what steward has not loaded by then, it cannot load.
LIMITED = """
import os, resource, runpy, sys

event, where, sys.argv = sys.argv[1], sys.argv[2], sys.argv[3:]

def limited(frame, happened, arg):
    if happened == event and f"{frame.f_globals.get('__name__')}.{frame.f_code.co_qualname}" == where:
        sys.setprofile(None)
        free = os.dup(2)  # the lowest free descriptor, the one the next call would take
        os.close(free)
        resource.setrlimit(resource.RLIMIT_NOFILE, (free, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))

sys.setprofile(limited)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def limited(event, where, *args, cwd=None, env=None):
    """`steward *args`, as `steward` runs it, at the open-file limit LIMITED sets at `event` of `where`."""
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", LIMITED, event, where, CHECKOUT / "bin" / "steward", *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        timeout=TIMEOUT,
    )


# `bounded_call`'s script: `call`, steward's, with every git's heap bound at 64 MiB, printing what it raised.
BOUNDED_CALL = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
from pathlib import Path
from steward import dispatch, project
dispatch.GIT_MEMORY = 64 << 20
try:
    {call}
except Exception as error:
    print(f"{{type(error).__name__}}: {{error}}", end="")
"""


def bounded_call(call, *args):
    """What `call`, Python on `sys.argv[1:]` (`args`), raised, run in a Python of its own with the heap bound
    of every git of steward's at 64 MiB; "" when it raised nothing. `dispatch.bounded` sets that bound on the
    process that starts each git, for the start, and a test's own process, at some 80 MiB, would have its
    allocations refused there: a fresh one uses some 14 MiB."""
    script = BOUNDED_CALL.format(call=call)
    child = subprocess.run(
        [sys.executable, "-c", script, CHECKOUT, *map(str, args)],
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )
    assert child.returncode == 0 and child.stderr == "", child.stderr
    return child.stdout


class Cut(BaseException):
    """A command cut off, by a crash or a kill, just before one of its writes: no handler of the command's
    catches it, so nothing after the cut runs, as nothing does after a kill."""


def cut(monkeypatch, owner, name, when=lambda *args, **kwargs: True):
    """Cut the command off at `owner`'s `name`, a write, at the first call of it that `when` holds for."""
    real = getattr(owner, name)

    def cutting(*args, **kwargs):
        if when(*args, **kwargs):
            raise Cut(name)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, cutting)


ME, PEER = "MEMEMEM-AAAAAAA", "PEERPEE-BBBBBBB"
KEY = "test-api-key"


ZONE = datetime.timezone(datetime.timedelta(hours=1))  # Syncthing names a time in its host's zone


class FakeSyncthing:
    """Syncthing's REST API as handoff asks it, on 127.0.0.1: one folder holding the lab, shared with PEER.
    It answers only a request that carries the API key, and records each one. Its index is the folder on disk,
    as a scan leaves it, but what `files` names by path in the folder: what its ignore patterns ignore
    (`ignored`), a directory with all below it, or what it holds only another device's copy of, as for a file
    a peer announced and this host ignores: an hour older (`older`), or of another size (`resized`). PEER
    shares the folder back as `remote` says (`remoteState`). `completion` is what each look at the completion
    after a scan answers in turn, its percentage and the items left, the last one again. `need` names, by path
    in the folder, what this device has yet to get from its peers, as `/rest/db/need` lists it, by pages.
    `browsed`, when set, is what each `/rest/db/browse` answers, as it is; `unscanned` the same until a scan
    ends, as a folder resumed answers from the index it kept across the pause. With `scan_fails` a scan
    answers HTTP 500. A folder POSTed is added to
    `folders`, and to `posted` with what its `.stignore` held then (None for none). A PATCH sets a folder's
    fields, by its ID, and adds to `patched` its ID, its `paused` and what the `.stignore` held then."""

    def __init__(self, home, folder):
        self.top, self.requests, self.completion, self.files, self.posted = folder, [], [(100.0, 0)], {}, []
        self.connected, self.remote, self.need, self.browsed, self.patched = True, "valid", [], None, []
        self.unscanned, self.scan_fails = None, False
        self.folders = [
            {
                "id": "projects",
                "label": "Projects",
                "path": str(folder),
                "type": "sendreceive",
                "paused": False,
                "devices": [{"deviceID": ME}, {"deviceID": PEER}],
            }
        ]
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.answer()

            def do_POST(self):
                self.answer()

            def do_PATCH(self):
                self.answer()

            def answer(self):
                path, _, query = self.path.partition("?")
                fake.requests.append((self.command, path, dict(urllib.parse.parse_qsl(query))))
                if self.headers.get("X-API-Key") != KEY:
                    return self.send(403, b"forbidden")
                if self.command == "PATCH":  # one field of one folder, as Syncthing's `PATCH .../:id` does
                    id, fields = path.rpartition("/")[2], self.rfile.read(int(self.headers["Content-Length"]))
                    folder = next(f for f in fake.folders if f["id"] == urllib.parse.unquote(id))
                    folder.update(json.loads(fields))
                    ignores = Path(folder["path"]) / ".stignore"
                    held = ignores.read_text() if ignores.exists() else None
                    fake.patched.append((folder["id"], folder["paused"], held))
                    return self.send(200, b"")
                if path == "/rest/db/browse":
                    asked = dict(urllib.parse.parse_qsl(query))
                    tree = fake.tree(asked.get("prefix", ""), int(asked.get("levels", -1)))
                    return self.send(200, fake.unscanned or fake.browsed or json.dumps(tree).encode())
                if path == "/rest/config/folders" and self.command == "POST":  # adds one, as Syncthing does
                    folder = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    ignores = Path(folder["path"]) / ".stignore"
                    fake.posted.append((folder, ignores.read_bytes() if ignores.exists() else None))
                    fake.folders.append({"paused": False, **folder})
                    return self.send(200, b"")
                if path == "/rest/db/need":  # Syncthing's pages: progress, queued, rest, in that order
                    asked = dict(urllib.parse.parse_qsl(query))
                    page, per = int(asked.get("page", 1)), int(asked.get("perpage", 65536))
                    shown = [{"name": name} for name in fake.need[(page - 1) * per : page * per]]
                    body = {"progress": shown[:1], "queued": shown[1:2], "rest": shown[2:], "page": page}
                    return self.send(200, json.dumps(body | {"perpage": per}).encode())
                if path == "/rest/db/scan":
                    if fake.scan_fails:
                        return self.send(500, b"folder error")
                    fake.unscanned = None
                body = {
                    "/rest/system/status": {"myID": ME},
                    "/rest/config/folders": fake.folders,
                    "/rest/config/devices": [
                        {"deviceID": ME, "name": "here"},
                        {"deviceID": PEER, "name": "peer"},
                    ],
                    "/rest/system/connections": {"connections": {PEER: {"connected": fake.connected}}},
                    "/rest/db/scan": None,
                    "/rest/db/completion": {
                        "completion": fake.completion[0][0],
                        "globalBytes": 4096,
                        "globalItems": 4,
                        "needBytes": 0,
                        "needDeletes": 0,
                        "needItems": fake.completion[0][1],
                        "remoteState": fake.remote,
                        "sequence": 42,
                    },
                }[path]
                scanned = fake.asked("/rest/db/scan")
                if path == "/rest/db/completion" and scanned and len(fake.completion) > 1:
                    fake.completion.pop(0)
                self.send(200, b"" if body is None else json.dumps(body).encode())

            def send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Polled each 0.05 s, so its shutdown at each row's end waits that long, not serve_forever's 0.5 s
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        self.configure(home, f"127.0.0.1:{self.server.server_address[1]}")

    def configure(self, home, address):
        folder = home / ".config" / "syncthing"
        folder.mkdir(parents=True, exist_ok=True)
        gui = f'<gui enabled="true" tls="false"><address>{address}</address><apikey>{KEY}</apikey></gui>'
        (folder / "config.xml").write_text(f"<configuration>{gui}</configuration>\n")

    def tree(self, prefix, levels=-1):
        """What Syncthing (v2.1) answers `/rest/db/browse` for `prefix`: its index below it, each entry with
        its size and modification time, to the nanosecond, in its zone, and a directory's children, `levels`
        deep below the first (every level for -1)."""
        entries, top = [], self.top / prefix
        if any(
            self.files.get(above.as_posix()) == "ignored" for above in (Path(prefix), *Path(prefix).parents)
        ):
            return []
        for path in sorted(top.iterdir()) if top.is_dir() else []:
            name = path.relative_to(self.top).as_posix()
            if self.files.get(name) == "ignored":
                continue
            size, ns = path.stat().st_size, path.stat().st_mtime_ns
            size += self.files.get(name) == "resized"
            ns -= 3600 * 10**9 * (self.files.get(name) == "older")
            stamp = datetime.datetime.fromtimestamp(ns // 10**9, ZONE).isoformat()
            fraction = f".{ns % 10**9:09d}".rstrip("0").rstrip(".")
            entry = {"name": path.name, "modTime": f"{stamp[:19]}{fraction}{stamp[19:]}", "size": size}
            entry["type"] = f"FILE_INFO_TYPE_{'DIRECTORY' if path.is_dir() else 'FILE'}"
            entries.append(entry)
            if path.is_dir() and levels != 0 and (children := self.tree(name, levels - 1)):
                entry["children"] = children
        return entries

    def asked(self, path):
        return [query for _, each, query in self.requests if each == path]
