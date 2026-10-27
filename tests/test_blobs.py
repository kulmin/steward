import hashlib
import os
import resource
import shutil
import subprocess

import pytest
from helpers import CHECKOUT, steward

from steward import blobs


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
def test_a_symlinked_store_is_refused_for_reads_and_writes(project, tmp_path, link):
    outside = tmp_path / "outside"
    blobs.put(outside, b"the brief")
    if link == "store":
        store = project / "state" / "blobs"
        store.rmdir()
        store.symlink_to(outside / "state" / "blobs")
    else:
        fan_out = blobs.path(project, hashlib.sha256(b"the plan").hexdigest()).parent
        fan_out.symlink_to(blobs.path(outside, hashlib.sha256(b"the brief").hexdigest()).parent)
    sha = hashlib.sha256(b"the brief").hexdigest()
    if link == "store":
        with pytest.raises(blobs.BlobError, match="remove it, and steward makes it anew"):
            blobs.get(project, sha)
    with pytest.raises(blobs.BlobError, match="remove it, and steward makes it anew"):
        blobs.put(project, b"the plan")
    assert len(stored(outside)) == 1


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
        f"{blobs.path(project, sha).parent} was removed while blob {sha} was written to it, so the blob is"
        " not stored: run the command again"
    )
    assert list(outside.rglob("*")) == [outside / sha[:2]]


def test_cat_of_an_unknown_or_malformed_ref_fails(project):
    # `../project.toml` would resolve to the project's own project.toml if refs were not checked.
    for ref in ["blob:" + "0" * 64, "blob:../project.toml"]:
        result = steward("blob", "cat", ref, "--project", str(project))
        assert (result.returncode, result.stdout) == (1, "")


@pytest.mark.parametrize("link", ["blob", "directory"])
def test_cat_refuses_a_symlink_out_of_the_store(project, tmp_path, link):
    # A synced blob tree is foreign input: a hash-named symlink in it must not let `cat` read anything else.
    outside = tmp_path / "outside"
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
    assert ("refused" if link == "blob" else "remove it, and steward makes it anew") in result.stderr


def test_a_blob_whose_content_is_not_its_hashs_is_refused(project):
    # A Codex lane may write the store: bytes swapped under a hash must never pass for the blob's.
    ref = blobs.put(project, b"the brief")
    blobs.path(project, ref.removeprefix(blobs.PREFIX)).write_bytes(b"another brief")
    with pytest.raises(blobs.BlobError, match="other content"):
        blobs.get(project, ref)
    assert blobs.put(project, b"the brief") == ref and blobs.get(project, ref) == b"the brief"


def test_a_blob_past_the_bound_is_refused_in_one_line(project):
    # A 1 GiB blob, sparse, under a 512 MiB address space: refused before more than the bound is read (#211).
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
    )
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr.endswith(f"holds over {blobs.MAX_BLOB} bytes, so it is refused\n")
    assert result.stderr.count("\n") == 1


def test_a_blob_past_the_bound_is_refused_before_it_is_stored(project, monkeypatch):
    # `get` refuses such a blob, so a stored one would be a reference nothing reads back.
    monkeypatch.setattr(blobs, "MAX_BLOB", 64)
    with pytest.raises(blobs.BlobError, match="over the 64 a blob may hold"):
        blobs.put(project, b"y" * 65)
    assert stored(project) == {}
    assert blobs.get(project, blobs.put(project, b"y" * 64)) == b"y" * 64
