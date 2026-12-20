import os
import re
import resource
import subprocess

import pytest
from helpers import CHECKOUT, TIMEOUT, steward
from rootfixtures import old_host_id
from test_events import log_lines

from steward import doctor, eventread, events, lanerecord, safefiles
from steward.project import registry_path


@pytest.mark.parametrize("config", ["XDG_CONFIG_HOME", "~/.config"])
def test_the_first_owner_append_adopts_the_old_host_id_so_the_host_keeps_its_log_directory(
    project, monkeypatch, config
):
    # The host id moved from beside the registry into the root (#392). Its first owner-side command there
    # adopts the old value, so this host's log directory stays the same, and leaves the old file for the
    # other roots registered here.
    path = safefiles.local_dir(project) / "host-id"
    path.unlink(missing_ok=True)
    if config == "~/.config":
        monkeypatch.delenv("XDG_CONFIG_HOME")
    old = old_host_id()
    event = events.append(project, "note", actor="root", environ=os.environ)
    assert (event["host"], path.read_text(), old.read_text()) == ("host-0123abcd", *["host-0123abcd\n"] * 2)
    assert [file.parent.name for file in eventread.log_files(project)] == ["host-0123abcd"]


UNAME = os.uname()  # the system's own, before a row replaces it


def named(node):
    """`os.uname()` as the system answers it, with `node` for its host name."""
    return os.uname_result((UNAME.sysname, node, UNAME.release, UNAME.version, UNAME.machine))


@pytest.mark.parametrize("command", ["init", "an append", "doctor"])
def test_a_fresh_host_generates_its_id_into_the_root(project, monkeypatch, command):
    # With no old id, the first owner-side command generates `<hostname>-<8 hex>`, of the hostname's first
    # label (macOS's `.local` dropped), into `local/host-id`, and nothing beside the registry.
    path = safefiles.local_dir(project) / "host-id"
    path.unlink(missing_ok=True)
    if command == "init":
        assert steward("init", str(project)).returncode == 0
        made = path.read_text()
    else:
        monkeypatch.setattr(os, "uname", lambda: named("Owner's-Mac.local"))
        if command == "an append":
            events.append(project, "note", actor="root", environ=os.environ)
        else:
            doctor.diagnose(str(project), dict(os.environ), project)
        made = path.read_text()
        assert made.startswith("owner-s-mac-")
    assert events.HOST_ID.fullmatch(made.strip()) and re.fullmatch(r".*-[0-9a-f]{8}\n", made)
    assert not registry_path(os.environ).with_name("host-id").exists()


def test_two_first_owner_commands_at_once_agree_on_the_host_id(project, monkeypatch):
    # A link never replaces a name: the loser of two first commands reads the winner's id.
    path = safefiles.local_dir(project) / "host-id"
    path.unlink()
    won, names = [], iter(["loser", "winner"])

    def uname():  # the other command makes the file between this one's read and its create
        name = next(names)
        if name == "loser":
            won.append(events.host_id(project, os.environ, create=True))
        return named(name)

    monkeypatch.setattr(os, "uname", uname)
    assert events.host_id(project, os.environ, create=True) == won[0] == path.read_text().strip()
    assert won[0].startswith("winner-")


# What another command, or the owner, does with host-id's names as this one runs: what is there first (its
# id, a staging name linked to it, neither, or a staging name a maker killed before its link left), and, where
# the other removes this command's staging name, whether it does so before or after this one's link.
OTHERS = {
    # a maker that linked host-id in and has yet to remove its staging name, or was killed there
    "keeps its staging name": ("linked", None),
    # 72a9997: the maker's own cleanup raised FileNotFoundError; the owner removing a staging name
    "removes this command's staging name after its link": ("missing", "after"),
    "removes this command's staging name before its link": ("missing", "before"),
    "was killed before its link": ("killed", None),
}


@pytest.mark.parametrize(
    ("actor", "other"), [("lane:lane_1", "keeps its staging name"), *(("root", other) for other in OTHERS)]
)
def test_host_id_is_read_whatever_another_command_does_with_its_names(project, monkeypatch, actor, other):
    # `_created` syncs the id to a staging name, links host-id to it and removes that name, so whatever
    # another command or the owner does with either name, at any moment, this one reads the id, or makes it
    # where host-id is missing, and never raises a traceback. b2e2a15, 8067125 and 72a9997 refused a second
    # name and then took a second look at it, which another command could change under them (#392).
    path = safefiles.local_dir(project) / "host-id"
    staging = path.with_name(".host-id.0123456789abcdef")
    first, during = OTHERS[other]
    if first == "linked":
        path.write_text("host-0123abcd\n")
        os.link(path, staging)
    else:
        path.unlink()
    if first == "killed":
        staging.write_text("host-89abcdef\n")
    left = sorted(os.listdir(path.parent))
    if during:
        real = os.link

        def hooked(staged, *args, **kwargs):
            monkeypatch.setattr(os, "link", real)  # once
            if during == "before":
                os.unlink(staged)
            done = real(staged, *args, **kwargs)
            if during == "after":
                os.unlink(staged)
            return done

        monkeypatch.setattr(os, "link", hooked)
    read = events.append(project, "note", actor=actor, environ=os.environ)["host"]
    if first == "linked":
        assert read == "host-0123abcd"
    else:  # made, and only a killed maker's staging name left
        assert read == path.read_text().strip() != "host-89abcdef"
        assert [name for name in os.listdir(path.parent) if name.startswith(".host-id")] == (
            [staging.name] if first == "killed" else []
        )
    if actor.startswith("lane"):  # which writes nothing in local/
        assert sorted(os.listdir(path.parent)) == left


def test_a_host_id_create_cut_off_by_a_full_disk_leaves_none_and_the_next_owner_command_makes_it(project):
    # The id is written whole before the file takes its name, so a first owner command that fails while
    # writing it (the file size limit stands in for a full disk) leaves no empty `local/host-id` behind, which
    # every later append, the owner's and each lane's, would refuse as no host id.
    path = safefiles.local_dir(project) / "host-id"
    path.unlink()
    full = subprocess.run(
        [CHECKOUT / "bin" / "steward", "note", "lost", "--project", str(project)],
        capture_output=True,
        text=True,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0)),
        timeout=TIMEOUT,
    )
    assert (full.returncode, "File too large" in full.stderr, os.path.lexists(path)) == (1, True, False)
    assert steward("note", "kept", "--project", str(project), timeout=30).returncode == 0
    assert events.HOST_ID.fullmatch(path.read_text().strip())
    assert [name for name in os.listdir(path.parent) if name.startswith(".host-id")] == []


def test_a_lane_without_the_roots_host_id_reads_the_old_one_and_makes_none(project):
    # A lane never makes the file: it reads the old id, so its events land where the owner's next ones do.
    path = safefiles.local_dir(project) / "host-id"
    path.unlink()
    old_host_id()
    lane = events.append(project, "note", actor="lane:lane_1", environ=os.environ)
    assert (lane["host"], path.exists()) == ("host-0123abcd", False)
    root = events.append(project, "note", actor="root", environ=os.environ)
    assert (root["host"], path.read_text()) == ("host-0123abcd", "host-0123abcd\n")


def test_a_lane_with_no_host_id_refuses_and_makes_none(project):
    path = safefiles.local_dir(project) / "host-id"
    path.unlink()
    with pytest.raises(events.EventError) as refused:
        events.append(project, "note", actor="lane:lane_1", environ=os.environ)
    assert str(refused.value) == (
        f"{path} is missing, and a lane never makes it: the coordinator's `steward doctor` at the project"
        " root does"
    )
    assert not path.exists() and not registry_path(os.environ).with_name("host-id").exists()
    assert eventread.log_files(project) == []


def test_a_lane_notes_as_itself_and_makes_no_host_id(project):
    # The actor decides whether a write may make the host id (#400), so a lane's note logged as root would.
    lanerecord.write_record(project, "lane_01X", {"backend": "plain", "kind": "author"})
    host_id = safefiles.local_dir(project) / "host-id"
    host_id.unlink()
    old_host_id()
    assert (
        steward("note", "lane says", "--project", str(project), env={"STEWARD_LANE": "lane_01X"}).returncode
        == 0
    )
    assert not host_id.exists()
    assert steward("note", "root says", cwd=project).returncode == 0
    assert [event["actor"] for event in log_lines(project)] == ["lane:lane_01X", "root"]
