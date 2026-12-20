"""A project root as tests make and run it: freshly initialised (`initialised`), its lane limits
(`limit_lanes`), as another host's (`on_host`), with the host id where steward kept it before (`old_host_id`),
an agent's session at it (`Session`), and the environment its `steward root` hands Codex
(`codex_root_env`)."""

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from helpers import CHECKOUT, TIMEOUT, steward, unbound
from systemfixtures import write_script

from steward.project import register, registry_path


def limit_lanes(root, **values):
    """`root`'s project.toml with the `[lanes]` keys of `steward init`'s skeleton, commented out there, set to
    `values`."""
    toml = root / "project.toml"
    text = toml.read_text()
    for key, value in values.items():
        text = re.sub(rf"(?m)^# {key} = \d+$", f"{key} = {value}", text)
    toml.write_text(text)


def codex_root_env(root: Path, directory: Path, env=None) -> dict[str, str]:
    """The environment `steward root --agent codex` at `root`, run in `env` (as `steward` takes it), hands its
    Codex: a `codex` of `directory`, first on PATH, records it. With the test's PATH, so a steward command run
    in it finds the test's fakes."""
    recorded = directory / "environ.json"
    directory.mkdir()
    write_script(
        directory / "codex",
        f"import json, os\njson.dump(dict(os.environ), open({str(recorded)!r}, 'w'))",
        interpreter=sys.executable,
    )
    path = {"PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}
    started = steward("root", "--agent", "codex", cwd=root, env={**(env or {}), **path})
    assert started.returncode == 0, started.stderr
    return {**json.loads(recorded.read_text()), "PATH": os.environ["PATH"]}


# What no template of a repository holds: git's sample hooks, which would be most of the files a row copies
SAMPLES = shutil.ignore_patterns("*.sample")


def initialised(root, made):
    """`root`, a freshly initialised project root: the worker's first `steward init --new` of its name (in
    `made`), copied and registered in the test's HOME."""
    template = made / "project" / root.name
    if template.exists():
        shutil.copytree(template, root, symlinks=True)
        register(root, os.environ)
    else:
        assert steward("init", "--new", str(root)).returncode == 0
        shutil.copytree(root, template, symlinks=True, ignore=SAMPLES)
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


class Session:
    """An agent's session at `cwd`: a process named as its agent's, which runs each command it is given
    through a shell of its own, as the agent's tool does, until it `end`s. Started by `launcher` (`steward
    root`) when one is given, which execs it. With `wrapped`, as npm's `codex`: one waits for the other."""

    def __init__(self, directory, agent, cwd, *args, launcher=(), env=None, wrapped=False):
        directory.mkdir(exist_ok=True)
        loop = 'while read -r line; do sh -c "$line"; done'
        starts = f'if [ -z "$INNER" ]; then INNER=1 "$0" "$@"; exit; fi\n{loop}' if wrapped else loop
        script = self.script = write_script(directory / agent, starts)
        env = {**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}", **(env or {})}
        pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
        self.process = subprocess.Popen(
            [*(launcher or [script]), *args], cwd=cwd, env=env, text=True, **pipes
        )

    def steward(self, *args):
        """Run `steward` with `args` in the session: its exit status and what it printed."""
        launcher = shlex.quote(str(CHECKOUT / "bin" / "steward"))
        self.process.stdin.write(f"{launcher} {shlex.join(args)}; echo exit $?\n")
        self.process.stdin.flush()
        said = []
        while not (line := self.process.stdout.readline()).startswith("exit "):
            assert line, f"the session ended: {said}"
            said.append(line)
        return int(line.split()[1]), "".join(said)

    def nest(self, *args, script=None):
        """Run an agent of the same name, or `script`, with `args` directly under the session, no shell left
        between, as `bash -lc '<one command>'` leaves none: it runs each later command until the session
        ends."""
        self.process.stdin.write(f"INNER=1 exec {shlex.join([str(script or self.script), *args])}\n")

    def end(self):
        """End the session, then wait for the watchers its `steward adopt` or `steward root` armed
        (`unbound`)."""
        self.process.stdin.close()
        self.process.wait(timeout=TIMEOUT)
        self.process.stdout.close()
        unbound(self.process.pid)
