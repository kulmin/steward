import hashlib

import pytest
from helpers import steward

from steward import blobs


def stored(root):
    return {
        path.relative_to(root): path.read_bytes()
        for path in (root / "state" / "blobs").rglob("*")
        if path.is_file()
    }


def test_put_then_cat_returns_the_same_bytes(project):
    content = bytes(range(256)) * 4
    put = steward("blob", "put", "--project", str(project), stdin=content, text=False)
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
    assert "refused" in result.stderr
