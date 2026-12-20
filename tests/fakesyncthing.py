"""The fake Syncthing (`FakeSyncthing`): its REST API as steward asks it, the devices it knows (`ME`,
`PEER`), its API key (`KEY`) and where each platform keeps its config (`SYNCTHING`)."""

import datetime
import json
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ME, PEER = "MEMEMEM-AAAAAAA", "PEERPEE-BBBBBBB"
KEY = "test-api-key"
# Below HOME, where each platform's Syncthing keeps its config.xml
SYNCTHING = {"darwin": "Library/Application Support/Syncthing", "linux": ".config/syncthing"}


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
    `browsed`, when set, is what each `/rest/db/browse` answers, as it is, after `slow` seconds, as on a busy
    host; `unscanned` the same until a scan ends, as a folder resumed answers from the index it kept across
    the pause. `/rest/db/status` counts the index, and what this device needs, one item more than this device
    has for each name of `need` and while `browsed` is set, as both hold another device's names. `held` is
    how this device holds the browsed one, as Syncthing v2.1.7 counts it: `deleted`, as a deleted record,
    which this device counts too, and still needs; `ignored`, as an ignored row at the other device's
    version, which this device neither counts nor needs. With `scan_fails` a scan answers HTTP 500. `unloaded`
    is why `/rest/db/ignores` says Syncthing cannot load the folder's `.stignore`, in its words. A folder
    POSTed is added to `folders`, and to `posted` with what its `.stignore` held then (None for none). A PATCH
    sets a folder's fields, by its ID, and adds to `patched` its ID, its `paused` and what the `.stignore`
    held then."""

    def __init__(self, home, folder):
        self.top, self.requests, self.completion, self.files, self.posted = folder, [], [(100.0, 0)], {}, []
        self.connected, self.remote, self.need, self.browsed, self.patched = True, "valid", [], None, []
        self.unscanned, self.scan_fails, self.slow, self.held, self.unloaded = None, False, 0.0, None, None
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
                    time.sleep(fake.slow)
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
                    "/rest/db/ignores": {"ignore": [], "expanded": [], "error": fake.unloaded},
                    "/rest/db/status": {
                        "localTotalItems": 4 + (fake.held == "deleted"),
                        "globalTotalItems": 4 + len(fake.need) + (fake.browsed is not None),
                        "needTotalItems": (
                            len(fake.need) + (fake.browsed is not None) - (fake.held == "ignored")
                        ),
                    },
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
        self.config = home / SYNCTHING[sys.platform] / "config.xml"
        self.config.parent.mkdir(parents=True, exist_ok=True)
        gui = f'<gui enabled="true" tls="false"><address>{address}</address><apikey>{KEY}</apikey></gui>'
        self.config.write_text(f"<configuration>{gui}</configuration>\n")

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
