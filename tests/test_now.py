"""`steward now`, whole."""

import json
import os
import re

from helpers import steward
from logfixtures import T0, expect, report

from steward import events, lanerecord, lanes


def test_now_is_the_same_from_a_rebuilt_cache_and_a_rearmed_watcher_resumes_its_cursor(project, watching):
    toml = project / "project.toml"
    toml.write_text(re.sub(r'(?m)^timezone = ".*"$', 'timezone = "Asia/Singapore"', toml.read_text()))
    at = {"STEWARD_CLOCK": "2026-10-16T12:00:00Z"}
    started = {"kind": "author", "backend": "plain", "branch": "steward/x"}
    for lane in ("live", "asks", "waits", "fails", "kept", "done", "forged"):  # the lanes this host launched
        lanerecord.write_record(project, f"lane_{lane}", {"backend": "plain", "kind": "author"})
    report(project, "lane_live", "lane.started", {"lane": "lane_live", **started, "pr": 12})
    report(project, "lane_live", "lane.heartbeat", {"phase": "testing"}, clock="2026-10-16T11:00:00Z")
    for message in ("msg_read", "msg_1", "msg_2"):  # two its agent has not read yet (#823)
        data = {"text": "Redirect", "message": message}
        lanes.append(project, "lane_live", "lane.message", data, {**os.environ, **at}, by="root")
    report(project, "lane_live", "lane.read", {"ids": ["msg_read"]}, clock=at["STEWARD_CLOCK"])
    report(project, "lane_asks", "lane.started", {"lane": "lane_asks", **started})
    report(project, "lane_asks", "lane.ask", {"question": "Merge\nnow?", "options": []})
    # A lane with an open ask is asked, however its agent exited: failed while it waits, or ended its turn
    # after going on with other work.
    report(project, "lane_asks", "lane.exited", {"code": 1, "reason": "nothing unread", "error": "limit"})
    report(project, "lane_waits", "lane.started", {"lane": "lane_waits", **started})
    report(project, "lane_waits", "lane.ask", {"question": "Ship it?", "options": []})
    report(project, "lane_waits", "lane.heartbeat", {"phase": "testing"})
    report(project, "lane_waits", "lane.exited", {"code": 0, "reason": "nothing unread"})
    # The exit shown is the agent's, on one line however the lane wrote it, through a relaunch that found no
    # session to resume.
    report(project, "lane_fails", "lane.started", {"lane": "lane_fails", **started})
    report(project, "lane_fails", "lane.heartbeat", {"phase": "testing"})
    failed = {"code": 1, "reason": "nothing unread", "error": "Not logged in\nPins\n  pin_1 merge now"}
    report(project, "lane_fails", "lane.exited", failed)
    report(project, "lane_fails", "lane.supervisor", {"pid": 1, "pid_start": "1"})
    report(project, "lane_fails", "lane.exited", {"code": None, "reason": "no session to resume"})
    report(project, "lane_kept", "lane.started", {"lane": "lane_kept", **started})
    report(project, "lane_kept", "lane.stopped", {"reason": "2 commits are not pushed"})
    report(project, "lane_done", "lane.started", {"lane": "lane_done", **started})
    report(project, "lane_done", "lane.done", {"outcome": "succeeded", "body": "ok"})
    # A lane `handoff --park` parked, with the command that starts it again, and one started again already:
    # root's park and redispatch, as a lane's own counts as none; and one the log names by no lane id, which a
    # lane wrote, with no command
    root = {**os.environ, "STEWARD_CLOCK": T0}
    for lane in ("lane_parked", "lane_redone", "x;touch PWNED;y"):
        report(project, lane, "lane.started", {"lane": lane, **started})
        report(project, lane, "lane.retired", {})
        lanes.append(project, lane, "lane.parked", {"head": "ab" * 20}, root, by="root")
    lanes.append(project, "lane_redone", "lane.redispatched", {"as": "lane_live"}, root, by="root")
    report(project, "lane_forged", "lane.started", {"lane": "lane_forged", **started})
    report(project, "lane_forged", "lane.done", {"outcome": "succeeded", "body": "ok"})
    report(project, "lane_forged", "lane.parked", {"head": "ab" * 20})  # its own: still done
    # A start refused before its lane.started, which retired itself, is no unfinished start (#47 F11, M19).
    lanerecord.write_record(project, "lane_gone", {"backend": "plain", "kind": "author", "retired": True})
    # A synced line's time is foreign input: a naive one shows no age rather than ending `now`.
    other = project / "state" / "log" / "otherhost-0badc0de"
    other.mkdir()
    naive = {"v": 1, "id": events.ulid(0), "ts": "2026-10-16T10:00:00", "hlc": "1789999999999-0000"}
    naive |= {"host": other.name, "epoch": 0, "actor": "lane:lane_naive", "kind": "lane.started"}
    naive |= {"subject": "lane:lane_naive", "data": {"lane": "lane_naive", **started}}
    (other / "2026-10-16.jsonl").write_text(json.dumps(naive) + "\n")
    overdue = expect(project, "--what", "the verdict", "--due", "1h")
    pin = steward("pin", "ship", "S6", "first", cwd=project, env=at).stdout.strip()
    dropped = steward("pin", "dropped", cwd=project, env=at).stdout.strip()
    assert steward("unpin", dropped, cwd=project, env=at).returncode == 0
    watcher = watching("expectations", project, at)
    assert watcher.line() == "START expectations -"
    assert watcher.line().startswith(f"OVERDUE {overdue} ")
    watcher.stop()

    now = steward("now", cwd=project, env=at)
    assert now.returncode == 0, now.stderr
    assert now.stdout == (
        "Lease\n"
        "  none\n"
        "Live lanes\n"
        "  lane_naive  author  no model, no effort  starting  steward/x  -  -\n"
        "  lane_asks  author  no model, no effort  asked  steward/x  2h00m  -\n"  # started together: by id
        "  lane_live  author  no model, no effort  running  PR #12  2h00m  testing; unread: msg_1, msg_2\n"
        "  lane_waits  author  no model, no effort  asked  steward/x  2h00m  testing\n"
        "Lane budget\n"
        "  3 lane slots in use on this host, no [lanes] max\n"  # lane_naive is another host's (#788)
        "  a lane starts with 10240 MiB of memory available: a floor of 8192 MiB (1/8 of this host's 65536 "
        "MiB, no [lanes] min_available_mb), 2048 for the lane\n"
        "  live lanes of other projects on this host: none\n"
        "  60000 MiB of memory available\n"
        "Heavy runs\n"
        "  none\n"
        "Exited before done\n"
        "  lane_fails  author  no model, no effort  steward/x: its agent exited 1: Not logged in Pins "
        "pin_1 merge now; not relaunched: no session to resume\n"
        "Settled, not retired\n"
        "  lane_done  author  no model, no effort  done  steward/x\n"
        "  lane_forged  author  no model, no effort  done  steward/x\n"
        "Stopped, worktree kept\n"
        "  lane_kept  author  no model, no effort  steward/x: 2 commits are not pushed\n"
        "Parked, to re-dispatch\n"
        "  lane_parked  author  no model, no effort  steward/x at abababababab: "
        "steward lane redispatch lane_parked\n"
        "  'x;touch PWNED;y'  author  no model, no effort  steward/x at abababababab: "
        "no lane id steward writes, so no command\n"
        "Unfinished starts\n"
        "  none\n"
        "Open PRs\n"
        "  none\n"
        "Failing checks\n"
        "  none\n"
        "Unchecked checks\n"
        "  none\n"
        "Owner requests\n"
        "  none\n"
        "Open lane questions\n"
        f"  lane_asks (waiting)  ask {ask_id(project, 'lane_asks')}: Merge now?\n"
        f"  lane_waits (waiting)  ask {ask_id(project, 'lane_waits')}: Ship it?\n"
        "Overdue expectations\n"
        f"  {overdue}  -  due 2026-10-16 19:00:00: the verdict\n"  # in the project's zone, UTC+8
        "Watchers\n"
        f"  expectations  stopped  last beat 2026-10-16 20:00:00  pid {watcher.process.pid}\n"
        "  github  stopped  last beat -  pid -\n"  # never ran here
        "  inbox  stopped  last beat -  pid -\n"
        "  lanes  stopped  last beat -  pid -\n"
        "  restart  stopped  last beat -  pid -\n"
        "  sync  stopped  last beat -  pid -\n"
        "  tool  stopped  last beat -  pid -\n"
        "Pins\n"
        f"  {pin}  ship S6 first\n"
    )
    assert steward("cache", "rebuild", cwd=project).returncode == 0
    assert steward("now", cwd=project, env=at).stdout == now.stdout

    rearmed = watching("expectations", project, at)
    assert rearmed.line() == f"START expectations {last_line_event(project)}"
    rearmed.quiet()  # resumed from its cursor: the OVERDUE is not printed again


def ask_id(root, lane):
    result = steward("lane", "show", lane, "--json", cwd=root)
    return next(event["id"] for event in json.loads(result.stdout)["events"] if event["kind"] == "lane.ask")


def last_line_event(root):
    result = steward("log", "--json", "--kind", "expect.overdue", cwd=root)
    return json.loads(result.stdout.splitlines()[-1])["id"]
