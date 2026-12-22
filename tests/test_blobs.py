import contextlib
import errno
import hashlib
import os
import re
import resource
import shutil
import socket
import subprocess

import pytest
from helpers import CHECKOUT, TIMEOUT, steward
from systemfixtures import needs

from steward import blobs, safefiles


def stored(root):
    return {
        path.relative_to(root): path.read_bytes()
        for path in (root / "state" / "blobs").rglob("*")
        if path.is_file()
    }


def test_put_then_cat_returns_the_same_bytes(project):
    content = bytes(range(256)) * 4
    put = steward("blob", "put", stdin=content, text=False, cwd=project)
    assert put.returncode == 0
    ref = put.stdout.decode().strip()
    assert ref == "blob:" + hashlib.sha256(content).hexdigest()
    assert steward("blob", "cat", ref, "--project", str(project), text=False).stdout == content


def test_the_same_blob_from_two_hosts_is_one_file_with_identical_bytes(tmp_path):
    # Each host writes into its own copy of the project; Syncthing then sees the same path and the same bytes.
    first, second = tmp_path / "host-a", tmp_path / "host-b"
    for root in (first, second):  # two project roots, which `put` writes below
        root.mkdir()
    assert blobs.put(first, b"the brief") == blobs.put(second, b"the brief")
    assert blobs.put(first, b"the brief") == blobs.put(second, b"the brief")
    assert stored(first) == stored(second)
    assert len(stored(first)) == 1


@pytest.mark.parametrize("entry", ["symlink", "tampered"])
def test_put_replaces_an_entry_under_its_hash_that_does_not_hold_its_bytes(project, tmp_path, entry):
    # A synced entry under the hash must not make `put` report a blob that `cat` then refuses or misreads.
    sha = hashlib.sha256(b"the brief").hexdigest()
    target = blobs.path(project, sha)
    target.parent.mkdir()
    if entry == "symlink":
        (tmp_path / "outside").write_bytes(b"the brief")
        target.symlink_to(tmp_path / "outside")
    else:
        target.write_bytes(b"not the brief")
    assert blobs.put(project, b"the brief") == "blob:" + sha
    assert blobs.get(project, sha) == b"the brief"


@pytest.mark.parametrize("link", ["store", "fan-out"])
def test_a_symlinked_store_is_refused_for_reads_and_writes_and_its_remedy_brings_in_nothing(
    project, tmp_path, link
):
    # A lane may link the store or a fan-out directory to another tool's content-addressed files: 4f1035d's
    # remedy had the owner copy each file named by the sha256 of its contents into the synced store, a secret
    # there too. No remedy copies from what a link names (`safefiles.REMEDY`).
    plan, secret = hashlib.sha256(b"the plan").hexdigest(), b"GITHUB_TOKEN=ghp_" + b"0" * 36  # a stand-in
    sha, store, other = hashlib.sha256(secret).hexdigest(), project / "state" / "blobs", tmp_path / "other"
    if link == "store":  # a cache of <xx>/<sha256> files
        linked, target, held = store, other, other / sha[:2] / sha
        store.rmdir()
    else:  # an OCI layout's flat blobs/sha256/
        linked, target, held = store / plan[:2], other / "sha256", other / "sha256" / sha
    held.parent.mkdir(parents=True)
    held.write_bytes(secret)
    linked.symlink_to(target)
    line = f"{linked} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: {target}"
    for refused in (lambda: blobs.get(project, plan), lambda: blobs.put(project, b"the plan")):
        with pytest.raises(OSError) as said:
            refused()
        assert str(said.value) == line
    linked.unlink()  # the remedy
    assert blobs.get(project, blobs.put(project, b"the plan")) == b"the plan"
    assert [file for file in project.rglob("*") if file.is_file() and secret in file.read_bytes()] == []
    assert held.read_bytes() == secret


@pytest.mark.parametrize("link", ["store", "fan-out"])
def test_a_store_swapped_for_a_link_after_steward_opened_it_takes_no_blob(
    project, tmp_path, monkeypatch, link
):
    # A lane can write state/ (#220): a store or fan-out it swaps for a link just before the staging file is
    # made, after every check, must not take the write elsewhere.
    sha = hashlib.sha256(b"the plan").hexdigest()
    outside = tmp_path / "outside"
    (outside / sha[:2]).mkdir(parents=True)
    swapped, target = (
        (project / "state" / "blobs", outside)
        if link == "store"
        else (blobs.path(project, sha).parent, outside / sha[:2])
    )
    real_open = os.open

    def swap_then_open(path, flags, *args, **kwargs):
        if flags & os.O_EXCL and not swapped.is_symlink():
            shutil.rmtree(swapped)
            swapped.symlink_to(target)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(blobs.BlobError) as refused:
        blobs.put(project, b"the plan")
    assert str(refused.value) == (
        f"{blobs.path(project, sha).parent} was removed while a blob was written to it, so the blob is not"
        " stored: run the command again"
    )
    assert list(outside.rglob("*")) == [outside / sha[:2]]


@pytest.mark.parametrize(("removed", "before"), [("store", "open"), ("store", "mkdir"), ("fan-out", "open")])
def test_a_directory_removed_while_put_opens_it_refuses_in_one_line_naming_it(
    project, monkeypatch, removed, before
):
    # de334c1 let out a bare FileNotFoundError that named only the fan-out's two characters; 18428d2 still
    # let one out for the store removed between its own mkdir and open, and blamed the store for a fan-out
    # removed before its open.
    sha = hashlib.sha256(b"the plan").hexdigest()
    store = project / "state" / "blobs"
    gone = store if removed == "store" else store / sha[:2]
    at = sha[:2] if before == "mkdir" else gone.name  # the fan-out's mkdir, or the removed directory's open
    real = getattr(os, before)

    def remove_then_call(path, *args, **kwargs):
        if os.path.basename(path) == at:
            monkeypatch.undo()  # once, and not for rmtree's own opens
            shutil.rmtree(gone)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, before, remove_then_call)
    with pytest.raises(blobs.BlobError) as refused:
        blobs.put(project, b"the plan")
    assert str(refused.value) == (
        f"{gone} was removed while a blob was written to it, so the blob is not stored: run the command again"
    )


def test_a_staging_file_removed_before_its_rename_refuses_in_one_line(project, monkeypatch):
    # de334c1 said the fan-out directory was removed, which still held the blobs it had.
    sha = hashlib.sha256(b"the plan").hexdigest()
    fan_out, real_replace = blobs.path(project, sha).parent, os.replace

    def remove_then_replace(source, *args, **kwargs):
        (fan_out / source).unlink()
        return real_replace(source, *args, **kwargs)

    monkeypatch.setattr(os, "replace", remove_then_replace)
    with pytest.raises(blobs.BlobError) as refused:
        blobs.put(project, b"the plan")
    (staging,) = re.findall(r"\.[0-9a-f]{12}\.[0-9a-f]{16}\.tmp", str(refused.value))
    assert str(refused.value) == (
        f"{fan_out / staging} was removed before it was renamed to {sha}, so the blob is not stored: run the"
        " command again"
    )
    assert fan_out.is_dir() and stored(project) == {}


def test_a_staging_file_steward_cannot_write_out_refuses_in_one_line_and_is_removed(project, monkeypatch):
    # A full or failing disk often surfaces only at the fsync; no row covered its refusal before #301.
    sha = hashlib.sha256(b"the plan").hexdigest()
    fan_out = blobs.path(project, sha).parent

    def full(descriptor):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(blobs.BlobError) as refused:
        blobs.put(project, b"the plan")
    (staging,) = re.findall(r"\.[0-9a-f]{12}\.[0-9a-f]{16}\.tmp", str(refused.value))
    assert str(refused.value) == (
        f"steward cannot read or make {fan_out / staging} (No space left on device): clear that, and run the"
        " command again"
    )
    assert os.listdir(fan_out) == []


def test_a_directory_under_the_hash_is_refused_in_one_line_and_leaks_no_descriptor(project):
    # de334c1 handed the directory's descriptor to fdopen, which refused it unclosed: one leaked per get and
    # put, and get let out a bare IsADirectoryError.
    ref = "blob:" + hashlib.sha256(b"the brief").hexdigest()
    (blobs.path(project, ref.removeprefix(blobs.PREFIX)) / "inside").mkdir(parents=True)
    held = len(os.listdir("/dev/fd"))
    with pytest.raises(blobs.BlobError, match="is a symlink or not a regular file, so it is refused"):
        blobs.get(project, ref)
    with pytest.raises(OSError, match="another file steward did not make: remove it"):
        blobs.put(project, b"the brief")
    assert len(os.listdir("/dev/fd")) <= held  # fewer: the test process closed one of its own (#792)


@pytest.mark.parametrize(("entry", "mode"), [("socket", 0o755), ("socket", 0), ("FIFO", 0)])
def test_a_socket_or_fifo_under_a_blobs_hash_is_refused_as_not_a_regular_file(
    project, monkeypatch, entry, mode
):
    # be00096's open of a socket failed with ENXIO, let out bare and naming only the hash (#262); d5f3616's
    # open of either at mode 000 failed with EACCES, refused with the remedy of a store steward cannot read.
    sha = hashlib.sha256(b"the plan").hexdigest()
    blob = blobs.path(project, sha)
    blob.parent.mkdir()
    monkeypatch.chdir(blob.parent)  # a socket's address holds at most 107 bytes
    with contextlib.ExitStack() as stack:
        if entry == "socket":
            stack.enter_context(socket.socket(socket.AF_UNIX)).bind(sha)
        else:
            os.mkfifo(sha)
        os.chmod(sha, mode)
        with pytest.raises(blobs.BlobError) as refused:
            blobs.get(project, sha)
    assert str(refused.value) == (
        f"blob {sha} in {blob.parent.parent} is a symlink or not a regular file, so it is refused:"
        f" {blobs.FOREIGN}"
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads and writes a mode-000 file")
@pytest.mark.parametrize(
    ("action", "locked"),
    [("get", "blob"), ("get", "fan-out"), ("put", "root"), ("put", "store"), ("put", "fan-out")],
)
def test_a_store_entry_steward_cannot_read_or_make_is_refused_naming_it_and_its_remedy_clears_it(
    project, action, locked
):
    # be00096 let out a bare PermissionError naming only the hash, the fan-out's two characters or the staging
    # file, and no BlobError (#262); d5f3616's remedy left out search, so a directory followed it and still
    # refused. A store or fan-out steward may read but not write refuses `put` alone, and a project root it
    # may read but not write refuses `put` when `state/` is missing (#301).
    sha = hashlib.sha256(b"the plan").hexdigest()
    blob = blobs.path(project, sha)
    if action == "get":
        blobs.put(project, b"the plan")
    elif locked == "fan-out":
        blob.parent.mkdir()
    elif locked == "root":
        shutil.rmtree(project / "state")
    path = {"blob": blob, "fan-out": blob.parent, "store": blob.parent.parent, "root": project}[locked]
    path.chmod(0 if action == "get" else 0o555)
    named, access = {
        ("get", "blob"): (blob, "read"),
        ("get", "fan-out"): (blob.parent, "read, write and search"),
        ("put", "root"): (project / "state", "read, write and search"),  # which the root refuses to make
        ("put", "store"): (blob.parent, "read, write and search"),  # which the store refuses to make
        ("put", "fan-out"): (blob.parent / "<staging>", "read"),  # which the fan-out refuses to make
    }[action, locked]
    act = (lambda: blobs.get(project, sha)) if action == "get" else (lambda: blobs.put(project, b"the plan"))
    try:
        with pytest.raises(blobs.BlobError) as refused:
            act()
        said = re.sub(r"/\.[0-9a-f]{12}\.[0-9a-f]{16}\.tmp ", "/<staging> ", str(refused.value))
        assert said == (
            f"steward cannot read or make {named} (Permission denied): give steward's user {access} access to"
            " it, read, write and search access to the directory it is in, and search access to every"
            " directory above that"
        )
        if action == "get":  # the one named that exists
            named.chmod({"read": 0o400, "read, write and search": 0o700}[access])
        named.parent.chmod(0o700)
        assert act() == (b"the plan" if action == "get" else blobs.PREFIX + sha)
    finally:
        path.chmod(0o755)


def test_cat_of_an_unknown_or_malformed_ref_fails(project):
    # `../project.toml` would resolve to the project's own project.toml if refs were not checked.
    for ref in ["blob:" + "0" * 64, "blob:../project.toml"]:
        result = steward("blob", "cat", ref, "--project", str(project))
        assert (result.returncode, result.stdout) == (1, "")


@pytest.mark.parametrize("link", ["blob", "directory", "directory with a secret-shaped name"])
def test_cat_refuses_a_symlink_out_of_the_store(project, tmp_path, link):
    # A synced blob tree is foreign input: a hash-named symlink in it must not let `cat` read anything else.
    # The link's target is the lane's text, so a secret-shaped one withholds that alone, never the remedy, as
    # 4f1035d's whole line was.
    outside = tmp_path / ("ghp_" + "0" * 36 if link.endswith("name") else "outside")
    outside.mkdir()
    (outside / "secret").write_bytes(b"outside the store")
    sha = hashlib.sha256(b"outside the store").hexdigest()
    target = blobs.path(project, sha)
    target.parent.parent.mkdir(parents=True, exist_ok=True)
    if link == "blob":
        target.parent.mkdir()
        target.symlink_to(outside / "secret")
    else:
        (outside / sha).write_bytes(b"outside the store")
        target.parent.symlink_to(outside)
    result = steward("blob", "cat", sha, "--project", str(project))
    assert (result.returncode, result.stdout) == (1, "")
    shown = "withheld" if link.endswith("name") else outside
    said = (
        f"{target.parent} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: {shown}\n"
    )
    assert ("refused" if link == "blob" else said) in result.stderr


def test_a_blob_whose_content_is_not_its_hashs_is_refused(project):
    # A Codex lane may write the store: bytes swapped under a hash must never pass for the blob's.
    ref = blobs.put(project, b"the brief")
    blobs.path(project, ref.removeprefix(blobs.PREFIX)).write_bytes(b"another brief")
    with pytest.raises(blobs.BlobError, match="other content"):
        blobs.get(project, ref)
    assert blobs.put(project, b"the brief") == ref and blobs.get(project, ref) == b"the brief"


def test_a_blob_past_the_bound_is_refused_in_one_line(project):
    # A 1 GiB blob, sparse, under a 512 MiB address space: refused before more than the bound is read (#211).
    needs("a heap bound")
    sha = hashlib.sha256(b"the brief").hexdigest()
    target = blobs.path(project, sha)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"the brief")
    os.truncate(target, 2**30)
    result = subprocess.run(
        [CHECKOUT / "bin" / "steward", "blob", "cat", sha],
        capture_output=True,
        text=True,
        cwd=project,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (2**29, 2**29)),
        timeout=TIMEOUT,
    )
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr.endswith(f"holds over {blobs.MAX_BLOB} bytes, so it is refused: {blobs.FOREIGN}\n")
    assert result.stderr.count("\n") == 1


def test_a_blob_past_the_bound_is_refused_before_it_is_stored(project, monkeypatch):
    # `get` refuses such a blob, so a stored one would be a reference nothing reads back.
    monkeypatch.setattr(blobs, "MAX_BLOB", 64)
    with pytest.raises(blobs.BlobError, match="over the 64 a blob may hold"):
        blobs.put(project, b"y" * 65)
    assert stored(project) == {}
    assert blobs.get(project, blobs.put(project, b"y" * 64)) == b"y" * 64
