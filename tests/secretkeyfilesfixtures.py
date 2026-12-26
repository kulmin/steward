"""What the tests of `steward secret drop-key-files` share: old vaults and a keepassxc-cli that opens and
changes them (`old`, which takes secret's `vault`), another project's (`second`), and the command at the
owner's terminal (`dropping`)."""

import hashlib
import json
import os
import re
import shutil
import sys

import pytest
from secretagentfixtures import terminal
from secretfixtures import ALONE, PASSWORD, configure, keyfile
from systemfixtures import write_script

from steward import project as registry

XML = (
    "<KeePassFile><Meta><MasterKeyChanged>{}</MasterKeyChanged>{}</Meta>"
    "<Root>{}<Value>{}</Value></Root></KeePassFile>"
)
# keepassxc-cli as far as `drop` uses it, on vaults that hold, after KDBX's header, the hash of the password
# that opens them, whether they need the key file too, what they hold and how often their key was changed. As
# the real one, its export is indented and has custom data in any order, here another once changed, dated by
# the moment it is read, and no element for it where there is none, as in `Meta` here until a save's stamp;
# and its dry-run merge tells what an export does not show (`unseen`, an attachment's content) by a warning
# alone, on stderr only where Qt is told so. A row's `during` runs first, for each call.
TOOL = r"""#!@python -IS
import hashlib, json, os, sys, time
during = "@row/during.py"
if os.path.exists(during):
    exec(open(during).read())
command, args = sys.argv[1], sys.argv[2:]
lines = sys.stdin.buffer.read().split(b"\n")
flags = [arg for arg in args if arg in ("--unset-key-file", "-p", "--dry-run")]
keys = {arg: args[at + 1] for at, arg in enumerate(args) if arg in ("-k", "--key-file-from")}
paths = [arg for arg in args if arg.endswith(".kdbx")]
def opened(path, password, key):
    held = json.loads(open(path, "rb").read()[12:])
    if hashlib.sha256(password).hexdigest() != held["password"] or held["keyed"] != bool(key):
        sys.exit(1)
    return held
held = opened(paths[0], lines[0], keys.get("-k"))
if command == "export":
    def data(*names):
        item = "\n <Item><Key>{}</Key><Value>{}</Value><LastModificationTime>{}</LastModificationTime></Item>"
        now = time.time_ns()
        items = "".join(item.format(name, now if name == "_LAST_MODIFIED" else "", now) for name in names)
        return "<CustomData>" + items + "\n  </CustomData>" if names else ""
    stamp, own = data(*["_LAST_MODIFIED"][: held["changes"]]), ["own", "other", "_LAST_MODIFIED"]
    print("@xml".format(held["changes"], stamp, data(*own[:: -1 if held["changes"] else 1]), held["holds"]))
if command == "db-edit":
    assert "--unset-key-file" in flags
    held.update(keyed=False, changes=held["changes"] + 1)
    if "-p" in flags:
        assert lines[1] == lines[2]
        held["password"] = hashlib.sha256(lines[1]).hexdigest()
    held.update(globals().get("lost", {}))
    open(paths[0], "wb").write(bytes.fromhex("@header") + json.dumps(held).encode())
if command == "edit":  # reads the vault, then saves it once another is there, or after a while
    before = open(paths[0], "rb").read()
    open("@row/opened", "w").close()
    by = time.monotonic() + 2
    while time.monotonic() < by and open(paths[0], "rb").read() == before:
        time.sleep(0.01)
    open(paths[0], "wb").write(before[:12] + json.dumps({**held, "holds": lines[1].decode()}).encode())
if command == "merge":
    assert "--dry-run" in flags
    other = opened(paths[1], lines[1], keys.get("--key-file-from"))
    if other["unseen"] != held["unseen"] and os.environ.get("QT_FORCE_STDERR_LOGGING"):
        print("Entry of api[1] contains conflicting changes", file=sys.stderr)
"""


def holding(holds, keyed=True, password=PASSWORD):
    """A vault's bytes, as TOOL reads them."""
    known = {"password": hashlib.sha256(password.encode()).hexdigest(), "keyed": keyed, "holds": holds}
    return ALONE + json.dumps({**known, "changes": 0, "unseen": "file"}).encode()


@pytest.fixture
def old(vault, project, tmp_path, fake_bin, monkeypatch):
    """The project's vault, an old one that TOOL opens with its key file, and a `ps` that lists the KeePassXC
    app while the file `app` is there, by its whole path, as macOS's, cut at a narrow terminal's width unless
    told not to."""
    configure(project, "keepassxc")
    tool, names = TOOL, {"@python": sys.executable, "@row": tmp_path, "@xml": XML, "@header": ALONE.hex()}
    for name, value in names.items():
        tool = tool.replace(name, str(value))
    (tmp_path / "trusted" / "keepassxc-cli").write_text(tool)
    row = f"{os.getuid()} /Applications/KeePassXC.app/Contents/MacOS/KeePassXC"
    listed = f'case "$*" in *"-o uid=,comm=") [ ! -e "{tmp_path / "app"}" ] || case "$*" in'
    listed += f' *-ww*) echo "{row}";; *) echo "{row[:40]}";; esac;;'
    write_script(fake_bin / "ps", f'{listed} *) exec "{shutil.which("ps", path=os.defpath)}" "$@";; esac')
    monkeypatch.setenv("TERM", "xterm")
    kdbx = project / "vault" / "agents.kdbx"
    kdbx.write_bytes(holding("first"))
    keyfile(project)
    return kdbx


def second(project, content):
    """Another project of this machine, `other`, with `content` as its vault."""
    root = project.parent / "other"
    (root / "vault").mkdir(parents=True)
    shutil.copy(project / "project.toml", root)
    keyfile_folder = root / "local" / "keys"
    keyfile_folder.mkdir(parents=True)
    (keyfile_folder / "agents.keyx").write_bytes(b"key")
    (root / "vault" / "agents.kdbx").write_bytes(content)
    registry.register(root, os.environ)
    return root / "vault" / "agents.kdbx"


def held(kdbx):
    """What the vault at `kdbx` holds, as TOOL reads it."""
    return json.loads(kdbx.read_bytes()[12:])


def originals(kdbx):
    return [path.read_bytes() for path in (kdbx.parents[1] / "local" / "keys").glob("agents.2*.kdbx")]


def dropping(project, tmp_path, **settings):
    return terminal(project, tmp_path, "secret", "drop-key-files", **settings)


def made_password(session):
    """The password steward shows on the terminal, which its own screen holds and nothing after it."""
    session.asked(b"press Enter to hide it")
    return re.findall(rb"\n    ((?:[a-z2-9]{5}-){4}[a-z2-9]{5})\r", session.shown)[-1].decode()
