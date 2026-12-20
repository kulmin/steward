"""`steward report write|append|attach|show|list`: a report banked as events and blobs, its rows projected
into the cache, every write scrubbed, and a lane writing only to its own reports."""

import mimetypes
import os
import re
from contextlib import closing

import pytest
from helpers import steward
from rootfixtures import old_host_id
from wording import GITHUB_TOKEN

from steward import blobs, cache, lanerecord, report

PNG = b"\x89PNG\r\n\x1a\n" + bytes(8)


def lane(root, ident):
    """The environment of `ident`, a live lane as this host's launch record holds it."""
    lanerecord.write_record(root, ident, {"backend": "plain", "kind": "author"})
    return {"STEWARD_LANE": ident}


def run(root, *args, env=None, stdin=None):
    return steward("report", *args, cwd=root, env=env, stdin=stdin)


def opened(root, env=None, title="Why CI is red"):
    result = run(
        root, "write", "--kind", "investigation", "--title", title, "--pr", "7", "--issue", "3", env=env
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def kinds(root):
    with closing(cache.refresh(root)) as connection:
        return [row["kind"] for row in cache.query(connection, kind="report")]


def test_a_lane_banks_a_report_that_show_and_list_read_back(project, tmp_path):
    env = lane(project, "lane_a")
    host_id = project / "local" / "host-id"  # which a lane's write never makes, as root's does (#400)
    host_id.unlink()
    old_host_id()
    ident = opened(project, env)
    assert run(project, "append", ident, stdin="First: the log.\n", env=env).returncode == 0
    (tmp_path / "second.md").write_text("Second: the fix.\n  indented\n")
    assert run(project, "append", ident, "--file", str(tmp_path / "second.md"), env=env).returncode == 0
    (tmp_path / "shot.png").write_bytes(PNG)
    attached = run(project, "attach", ident, str(tmp_path / "shot.png"), "--caption", "the red run", env=env)
    assert attached.returncode == 0, attached.stderr
    assert not host_id.exists()
    other = run(project, "write", "--kind", "record", "--title", "Root's own").stdout.strip()
    with closing(cache.refresh(project)) as connection:
        actors = [row["actor"] for row in cache.query(connection, kind="report")]
    assert actors == ["lane:lane_a"] * 4 + ["root"]

    shown = run(project, "show", ident)
    assert re.sub(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", "<time>", shown.stdout).splitlines() == [
        "investigation: Why CI is red",
        "lane_a, PR #7, Issue #3, opened <time>",
        "",
        "## Section 1",
        "First: the log.",
        "",
        "## Section 2",
        "Second: the fix.",
        "  indented",
        "",
        "## Attachments",
        f"shot.png  image/png  16 bytes  {blobs.ref(PNG)}  the red run",
    ], shown.stderr
    assert run(project, "show", other).stdout.splitlines()[-1] == "No attachments."

    def listed(*filters):
        return [line.split("  ")[:3] for line in run(project, "list", *filters).stdout.splitlines()]

    assert listed("--lane", "lane_a") == [[ident, "investigation", "lane_a"]]
    assert listed("--kind", "record") == [[other, "record", "root"]]
    assert sorted(listed()) == sorted([[ident, "investigation", "lane_a"], [other, "record", "root"]])

    # A compressed file is its compression's type, whatever it holds, for every encoding `mimetypes` names.
    compressed = {
        "run.tar.gz": "application/gzip",
        "log.txt.gz": "application/gzip",
        "log.txt.Z": "application/x-compress",
        "log.txt.bz2": "application/x-bzip2",
        "log.txt.xz": "application/x-xz",
        "log.txt.br": "application/x-brotli",
        "data:x,run.tar.gz": "application/gzip",  # a file name, never a URL
    }
    known = mimetypes.MimeTypes()
    assert set(known.encodings_map.values()) <= {known.guess_type(name)[1] for name in compressed}
    for name in compressed:
        (tmp_path / name).write_bytes(PNG)
        assert run(project, "attach", other, str(tmp_path / name)).returncode == 0
    lines = run(project, "show", other).stdout.splitlines()
    assert dict(line.split("  ")[:2] for line in lines[lines.index("## Attachments") + 1 :]) == compressed


def snapshot(root):
    with closing(cache.refresh(root)) as connection:
        return {
            table: sorted(tuple(row) for row in connection.execute(f"SELECT * FROM {table}"))
            for table in ("reports", "attachments", "search", "unindexed")
        }


def found(root, word):
    with closing(cache.refresh(root)) as connection:
        rows = connection.execute("SELECT ref FROM search WHERE text MATCH ? AND kind = 'report'", (word,))
        return [ref for (ref,) in rows]


def test_each_write_is_an_event_with_its_blob_and_a_cache_rebuild_gives_the_same_rows(project, tmp_path):
    ident = opened(project)
    assert run(project, "append", ident, stdin="The flaky row is test_wait.\n").returncode == 0
    (tmp_path / "shot.png").write_bytes(PNG)
    assert run(project, "attach", ident, str(tmp_path / "shot.png")).returncode == 0
    # As on a host where Syncthing delivered the log line before the blob: the section is found once it lands.
    late = b"Synced late: the timeout.\n"
    assert run(project, "append", ident, stdin=late.decode()).returncode == 0
    blobs.path(project, blobs.ref(late).removeprefix(blobs.PREFIX)).unlink()
    assert found(project, "timeout") == []  # its refresh projects the line without the blob
    blobs.put(project, late)
    assert found(project, "timeout") == [ident]
    assert kinds(project) == ["report.opened", "report.appended", "report.attached", "report.appended"]
    for content in (b"The flaky row is test_wait.\n", PNG, late):
        assert blobs.get(project, blobs.ref(content)) == content

    before = snapshot(project)
    assert steward("cache", "rebuild", cwd=project).returncode == 0
    assert snapshot(project) == before
    assert [len(before[table]) for table in ("reports", "attachments", "unindexed")] == [1, 1, 0]
    assert found(project, "flaky") == [ident]


@pytest.mark.parametrize("owner", ["lane_a", None])  # None: root opened it
@pytest.mark.parametrize("action", ["append", "attach"])
def test_a_lane_adds_only_to_its_own_lanes_report_and_the_coordinator_to_any(
    project, tmp_path, action, owner
):
    ident = opened(project, lane(project, owner) if owner else None)
    (tmp_path / "notes.txt").write_text("from another lane\n")
    args = ("--file", str(tmp_path / "notes.txt")) if action == "append" else (str(tmp_path / "notes.txt"),)
    refused = run(project, action, ident, *args, env=lane(project, "lane_b"))
    assert refused.returncode == 1
    assert f"lane_b adds only to a report its own lane opened, and {ident} is not one" in refused.stderr
    assert kinds(project) == ["report.opened"]
    assert run(project, action, ident, *args).returncode == 0  # the coordinator, at the root
    assert kinds(project) == ["report.opened", f"report.{action}ed"]


def test_a_caller_neither_a_lane_nor_the_coordinator_writes_no_report(project, tmp_path):
    ident = opened(project)
    (tmp_path / "notes.txt").write_text("from outside the root\n")
    outside = {"STEWARD_PROJECT": str(project)}  # no lane, and the cwd outside the root: the unknown role
    for args in (
        ("write", "--kind", "record", "--title", "Stray"),
        ("append", ident, "--file", str(tmp_path / "notes.txt")),
        ("attach", ident, str(tmp_path / "notes.txt")),
    ):
        refused = steward("report", *args, cwd=tmp_path, env=outside)
        assert refused.returncode == 1, args
        assert "only a lane or the coordinator writes a report, and the caller is unknown" in refused.stderr
    assert kinds(project) == ["report.opened"]


def secret_files(root):
    """Every file under `state/` that holds the token."""
    return [
        path
        for path in (root / "state").rglob("*")
        if path.is_file() and GITHUB_TOKEN.encode() in path.read_bytes()
    ]


# Where the secret is: the title, a section, an attachment's content, its caption.
SECRETS = {
    "title": lambda root, ident, file: ("write", "--kind", "record", "--title", f"see {GITHUB_TOKEN}"),
    "section": lambda root, ident, file: ("append", ident, "--file", file(f"token={GITHUB_TOKEN}\n")),
    "attachment": lambda root, ident, file: ("attach", ident, file(f"token={GITHUB_TOKEN}\n")),
    "caption": lambda root, ident, file: ("attach", ident, file("fine\n"), "--caption", GITHUB_TOKEN),
}


@pytest.mark.parametrize("where", SECRETS)
def test_a_secret_shaped_title_section_or_attachment_is_refused_and_nothing_of_it_is_logged(
    project, tmp_path, where
):
    ident = opened(project)

    def file(text):
        (tmp_path / "evidence.txt").write_text(text)
        return str(tmp_path / "evidence.txt")

    result = run(project, *SECRETS[where](project, ident, file))
    assert result.returncode == 1
    assert "secret-shaped string (GitHub token)" in result.stderr and GITHUB_TOKEN not in result.stderr
    assert kinds(project) == ["report.opened"]
    assert secret_files(project) == []


def special(tmp_path, kind):
    path = tmp_path / "evidence"
    if kind == "a FIFO":
        os.mkfifo(path)
    elif kind == "a link":
        (tmp_path / "target.txt").write_text("fine\n")
        path.symlink_to(tmp_path / "target.txt")
    elif kind == "a directory":
        path.mkdir()
    elif kind == "a device":
        return "/dev/null"
    else:
        with open(path, "wb") as file:
            file.truncate(report.MAX_ATTACHMENT + 1)
    return str(path)


@pytest.mark.parametrize("kind", ["a FIFO", "a link", "a directory", "a device", "a file over the bound"])
@pytest.mark.parametrize("action", ["attach", "append"])
def test_an_attachment_or_section_file_that_is_not_a_regular_file_or_is_too_big_is_refused(
    project, tmp_path, action, kind
):
    ident = opened(project)
    path = special(tmp_path, kind)
    result = run(project, action, ident, *([path] if action == "attach" else ["--file", path]))
    why = f"is over the {report.MAX_ATTACHMENT} bytes" if "bound" in kind else "is not a regular file"
    assert result.returncode == 1 and f"{path} {why}" in result.stderr, result.stderr
    assert kinds(project) == ["report.opened"]


def test_a_section_on_stdin_over_the_bound_is_refused(project):
    ident = opened(project)
    result = steward(
        "report", "append", ident, cwd=project, stdin=b"x" * (report.MAX_ATTACHMENT + 1), text=False
    )
    assert result.returncode == 1 and b"stdin holds over the" in result.stderr, result.stderr
    assert kinds(project) == ["report.opened"]
