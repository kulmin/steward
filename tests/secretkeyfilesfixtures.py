"""What the tests of `steward secret drop-key-files` share: old vaults and a keepassxc-cli that opens and
changes them (`old`, which takes secret's `vault`), another project's (`second`), and the command at the
owner's terminal (`dropping`)."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import sys

import pytest
from helpers import soon
from secretagentfixtures import terminal
from secretfixtures import PASSWORD, agents, configure, keyfile
from systemfixtures import write_script

from steward import project as registry

XML = (
    "<KeePassFile><Meta><MasterKeyChanged>{}</MasterKeyChanged>{}</Meta>"
    "<Root><Value>{}</Value></Root></KeePassFile>"
)
KDBX3 = bytes.fromhex("03d9a29a67fb4bb5 01000300")  # KDBX 3.1's header
# The condition, in a row's `during`, of the last look at the copy before it takes the vault's place
COMPARED = "sys.argv[1] == 'export' and 'agents.2' in sys.argv[-1]"
# keepassxc-cli as far as `drop` uses it, on vaults that hold, after KDBX's header, the hash of the password
# that opens them, whether they need the key file too, what they hold, their custom data and how often their
# key was changed. As the real one, its export is indented and has custom data in any order, here another once
# changed, with a save's filler and a stamp of the moment it is read, and no element for it where there is
# none. A row's `during` runs first, for each call.
TOOL = r"""#!@python -IS
import hashlib, json, os, sys, time
during = "@row/during.py"
if os.path.exists(during):
    exec(open(during).read())
command, args = sys.argv[1], sys.argv[2:]
lines = sys.stdin.buffer.read().split(b"\n")
path = next(arg for arg in args if arg.endswith(".kdbx"))
held = json.loads(open(path, "rb").read()[12:])
if hashlib.sha256(lines[0]).hexdigest() != held["password"] or held["keyed"] != ("-k" in args):
    sys.exit(1)
if command == "export":
    data = {name: "" for name in held["data"][:: -1 if held["changes"] else 1]}
    if held["changes"]:
        data.update(KPXC_RANDOM_SLUG="ab", _LAST_MODIFIED=time.time_ns())
    item = "\n <Item><Key>{}</Key><Value>{}</Value></Item>"
    items = "".join(item.format(*each) for each in data.items())
    items = f"<CustomData>{items}\n  </CustomData>" if data else ""
    print("@xml".format(held["changes"], items, held["holds"]))
if command == "db-edit":
    assert "--unset-key-file" in args
    held.update(keyed=False, changes=held["changes"] + 1)
    if "-p" in args:
        assert lines[1] == lines[2]
        held["password"] = hashlib.sha256(lines[1]).hexdigest()
    held.update(globals().get("lost", {}))
    open(path, "wb").write(bytes.fromhex("@header") + json.dumps(held).encode())
if command == "edit":  # reads the vault, then saves it once another is there, or after a while
    before = open(path, "rb").read()
    open("@row/opened", "w").close()
    by = time.monotonic() + 2
    while time.monotonic() < by and open(path, "rb").read() == before:
        time.sleep(0.01)
    open(path, "wb").write(before[:12] + json.dumps({**held, "holds": lines[1].decode()}).encode())
"""


def holding(holds, keyed=True, password=PASSWORD, data=("own", "other"), header=KDBX3):
    """A vault's bytes, as TOOL reads them."""
    known = {"password": hashed(password), "keyed": keyed, "holds": holds, "data": data, "changes": 0}
    return header + json.dumps(known).encode()


def hashed(password):
    return hashlib.sha256(password.encode()).hexdigest()


@pytest.fixture
def old(vault, project, tmp_path, fake_bin, monkeypatch):
    """The project's vault, an old one that TOOL opens with its key file, and a `ps` that lists the KeePassXC
    app while the file `app` is there, by its whole path, as macOS's, cut at a narrow terminal's width unless
    told not to."""
    configure(project, "keepassxc")
    tool, names = TOOL, {"@python": sys.executable, "@row": tmp_path, "@xml": XML, "@header": KDBX3.hex()}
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


def storing(system, does):
    """The fake OS keyring in `system` does `does`, in sh, in place of a store, until `os_keyring` makes it
    anew."""
    for tool in ("secret-tool", "security"):
        first, _, rest = (system / tool).read_text().partition("\n")
        (system / tool).write_text(f'{first}\ncase "$1" in store|-i) {does};; esac\n{rest}')


@contextlib.contextmanager
def dropping(project, tmp_path, **settings):
    """The command at the owner's terminal; the agent it leaves for a vault ends with the block."""
    with terminal(project, tmp_path, "secret", "drop-key-files", **settings) as session:
        yield session
        for pid in agents(tmp_path):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
        soon(lambda: not agents(tmp_path), "end of the agents")


def renewed(session):
    """The new password of a vault, once asked for, shown and typed back."""
    session.type("y", b"to keep the present one, for ")
    new = made_password(session)
    session.type("", b"press Enter to hide it")
    session.type(new, b"from where you saved it, for ")
    return new


def made_password(session):
    """The password steward shows on the terminal, which its own screen holds and nothing after it."""
    session.asked(b"press Enter to hide it")
    return re.findall(rb"\n    ((?:[a-z2-9]{5}-){4}[a-z2-9]{5})\r", session.shown)[-1].decode()


def off_screen(shown):
    """What the terminal keeps of `shown` once the screen that shows a password is left."""
    return re.sub(rb"\x1b\[\?1049h.*?\x1b\[\?1049l", b"", shown, flags=re.DOTALL)
