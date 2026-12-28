"""The `lanes` table, projected from the events (DESIGN §3)."""

from __future__ import annotations

import json
import sqlite3

from steward import cache, cacheingest, eventread
from steward.lanerecord import NAME
from steward.lanes import ROOT_KINDS, as_int, as_text, fold, next_status, subject


def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    lane = str(event.get("subject", "")).removeprefix("lane:")
    kind = event["kind"]
    if kind in ROOT_KINDS and event.get("actor") != "root":
        return
    row = connection.execute("SELECT status, outcome FROM lanes WHERE id = ?", (lane,)).fetchone()
    # Retired by its home, a lane stays so, however late its machine's clock puts its start or its exit
    if row and row["status"] == "retired" and kind in ("lane.started", "lane.exited"):
        return
    if kind == "lane.sent":  # to another machine, whose `lane.started` replaces it, whichever comes first
        columns = "id, host, kind, repo_id, started_at, model, effort, pr, issue, status"
        texts = [*map(data.get, ("machine", "kind", "repo")), event.get("ts")]
        texts += map(data.get, ("model", "effort"))
        found = (lane, *map(as_text, texts), as_int(data.get("pr")), as_int(data.get("issue")))
        connection.execute(f"INSERT OR IGNORE INTO lanes({columns}) VALUES (?,?,?,?,?,?,?,?,?,'sent')", found)
        return
    if kind == "lane.started":
        connection.execute(
            "INSERT OR REPLACE INTO lanes(id, host, kind, repo_id, pr, issue, spec_blob, rules, base_ref,"
            " branch, worktree_path, backend, agent, model, effort, session_id, status, started_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'starting',?)",
            (
                lane,
                as_text(event.get("host")),
                as_text(data.get("kind")),
                as_text(data.get("repo")),
                as_int(data.get("pr")),
                as_int(data.get("issue")),
                as_text(data.get("spec")),
                json.dumps(data.get("rules", [])),
                as_text(data.get("base")),
                as_text(data.get("branch")),
                as_text(data.get("worktree")),
                as_text(data.get("backend")),
                as_text(data.get("agent")),
                as_text(data.get("model")),
                as_text(data.get("effort")),
                as_text(data.get("session")),
                as_text(event.get("ts")),
            ),
        )
        return
    if row is None:
        return
    if kind == "lane.done" and row["outcome"] is not None:
        return  # a lane keeps its first outcome, as `fold` does, even one it reported once it settled
    if kind == "lane.exited":  # asked or exited by the lane's open ask: its events up to this one decide
        before = connection.execute(
            "SELECT * FROM events WHERE subject = ? AND (hlc, host, id) <= (?, ?, ?)"
            f" AND NOT {cache.FENCED} ORDER BY hlc, host, id",
            (subject(lane), event["hlc"], event["host"], event["id"]),
        ).fetchall()
        state = fold(before)
        status = state.status if state else row["status"]  # a synced subject may lack the `lane:` prefix
    else:
        status = next_status(row["status"], kind, data)
    connection.execute("UPDATE lanes SET status = ? WHERE id = ?", (status, lane))
    if kind == "lane.supervisor":
        connection.execute(
            "UPDATE lanes SET pid = ?, pid_start = ? WHERE id = ?",
            (as_int(data.get("pid")), as_text(data.get("pid_start")), lane),
        )
    elif kind == "lane.session":
        connection.execute(
            "UPDATE lanes SET session_id = ? WHERE id = ?", (as_text(data.get("session")), lane)
        )
    elif kind == "lane.dispatched":
        connection.execute(
            "UPDATE lanes SET task_id = ?, dispatch_id = ?, run_id = ?, terminal_handle = ? WHERE id = ?",
            (
                as_text(data.get("task")),
                as_text(data.get("dispatch")),
                as_text(data.get("run")),
                as_text(data.get("terminal")),
                lane,
            ),
        )
    elif kind == "lane.refused" and isinstance(data.get("dispatch"), str):
        connection.execute("UPDATE lanes SET dispatch_id = ? WHERE id = ?", (data["dispatch"], lane))
    # Each id as steward writes it, else none: a lane can write either in root's form, and `lane show` prints
    # each as the lane's report and the lane redispatched in its place
    elif kind == "lane.parked":
        report = as_text(data.get("report"))
        report = report if report and eventread.ID.fullmatch(report) else None
        connection.execute("UPDATE lanes SET report_id = ? WHERE id = ?", (report, lane))
    elif kind == "lane.redispatched":
        new = as_text(data.get("as"))
        connection.execute(
            "UPDATE lanes SET redispatched_as = ? WHERE id = ?",
            (new if new and NAME.fullmatch(new) else None, lane),
        )
    elif kind == "lane.done":
        connection.execute(
            "UPDATE lanes SET outcome = ?, summary = ?, done_at = ? WHERE id = ?",
            (as_text(data.get("outcome")), as_text(data.get("body")), as_text(event.get("ts")), lane),
        )
    elif kind in ("lane.stopped", "lane.retired"):
        connection.execute(
            "UPDATE lanes SET retire_receipt = ?, retired_at = ? WHERE id = ?",
            (
                json.dumps(data),
                as_text(event.get("ts")) if kind == "lane.retired" else None,
                lane,
            ),
        )


for _kind in (
    "lane.sent",
    "lane.started",
    "lane.supervisor",
    "lane.session",
    "lane.dispatched",
    "lane.heartbeat",
    "lane.ask",
    "lane.reply",
    "lane.resumed",
    "lane.done",
    "lane.exited",
    "lane.stopped",
    "lane.retired",
    "lane.refused",
    "lane.parked",
    "lane.redispatched",
):
    cacheingest.PROJECTIONS[_kind] = _project
