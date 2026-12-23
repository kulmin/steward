"""Whose message the inbox's pull of Orca's mailbox logs (`orcainbox`), a lane's held until its start
records its dispatch, and text no event can hold logged withheld or cut to fit, against the fake `orca-ide`
(`fakeorca.py`)."""

import json
import math
import os
import re
import subprocess

import orcafixtures
from faketools import FIXTURES, ORCA_FAKES
from helpers import steward
from orcafixtures import data_of, mailbox, orca_send, raw
from systemfixtures import write_script
from wording import GITHUB_TOKEN, STEP, WITHHELD

from steward import inboxwatch, lanelock, lanerecord, lanes, orcabackend, orcainbox, safefiles, watch
from steward.orcabackend import OrcaBackend

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def starting(lab, lane):
    """An Orca lane on Run run_test whose start has not recorded its dispatch yet, however long ago it began
    (Orca's rescan and the agent's readiness have no bound steward sets): its launch record and lane.started
    are written, its dispatch is not."""
    raw("orchestration", "run-create", "--objective", "steward")
    lanerecord.state_dir(lab.root).mkdir(parents=True)
    launch = {"backend": "orca", "run": "run_test"}  # as the start records it from `task-create`
    (lanerecord.state_dir(lab.root) / f"{lane}.launch.json").write_text(json.dumps(launch))
    started = {"lane": lane, "kind": "investigate", "backend": "orca"}
    lanes.append(lab.root, lane, "lane.started", started, os.environ, by="root")


def test_the_orca_inbox_holds_a_lanes_message_until_its_dispatch_is_recorded_and_logs_any_other(lab):
    # The start holds the lane's lock until it records the dispatch.
    lane = "lane_starting"
    starting(lab, lane)
    secret = "ghp_" + "A1b2" * 9  # a message holding a secret must not stall the inbox either
    elsewhere = ["--to", "run:run_test", "--type", "status", "--subject", "elsewhere", "--body", secret]
    raw("orchestration", "send", *elsewhere)
    # The dispatch id is the worker's own (`--dispatch-id`), here shaped as a step: it comes after the drain's
    # own step, behind its marker (#356).
    ids = ["--task-id", "task_x", "--dispatch-id", STEP, "--from", "term_x"]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "early", *ids)
    says = (
        "steward inbox drain: Orca's Run run_test: a later pull asks Orca for its batch again, as "
        f"a message waits for a lane's start to record its dispatch (drain again). The dispatch: {STEP}\n"
    )
    with lanelock.locked(lab.root, lane):
        drained = steward("inbox", "drain", cwd=lab.root)
        assert (drained.returncode, drained.stderr) == (0, says)  # a command says what it held
        held = drained.stdout.splitlines()
        assert re.fullmatch(r"DELIVERY d_\w+ 1 status", held[0])
        assert re.fullmatch(r"  - status msg_\w+: elsewhere", held[1]) and "secret-shaped" in held[2]
        assert all(entry["read"] for entry in mailbox(lab, "run:run_test"))  # each later drain asks again

        # A lane may write the log: a lane.dispatched found only there maps no message to a lane.
        dispatched = {"task": "task_x", "dispatch": STEP, "run": "run_test", "terminal": "term_x"}
        lanes.append(lab.root, lane, "lane.dispatched", dispatched, os.environ, by=lanes.actor(lane))
        assert steward("inbox", "drain", cwd=lab.root).stdout.splitlines() == held
        lanerecord.update_record(lab.root, lane, **dispatched)  # as `start` does, before its event
    drained = steward("inbox", "drain", cwd=lab.root).stdout.splitlines()
    assert drained[:3] == held  # the message the first drain logged is not logged again
    assert re.fullmatch(r"DELIVERY d_\w+ 1 escalation", drained[3]) and drained[4:] == [
        f"  {lane} escalation: early"
    ]
    assert secret not in "".join(path.read_text() for path in (lab.root / "state" / "log").rglob("*.jsonl"))
    assert all(entry["read"] for entry in mailbox(lab, "run:run_test"))


def test_a_watcher_tick_whose_pull_holds_its_batch_rests_its_interval_with_the_batchs_holder_left(lab):
    # The batch's holder holds the Run into the next tick, which starts at once once the pull logged the batch
    # (#634). A batch the pull holds, as here while a lane's start has not recorded its dispatch, rests the
    # interval instead: else each tick replays the batch at once, and reads the lease from origin, for as
    # long as that start takes.
    lane, ids = "lane_starting", {"task": "task_x", "dispatch": "dispatch_x", "terminal": "term_x"}
    starting(lab, lane)
    raw("orchestration", "send", "--to", "run:run_test", "--type", "status", "--subject", "s", "--body", "b")
    environ, hastens = dict(os.environ), watch.WATCHERS["inbox"].hastens
    with watch.WATCHERS["inbox"].owns() as spare:
        # a batch logged first, which the next holder forgets
        inboxwatch._tick(lab.root, environ, 0.05, spare)
        assert hastens(spare)
        sent = ["--task-id", ids["task"], "--dispatch-id", ids["dispatch"], "--from", ids["terminal"]]
        raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "early", *sent)
        with lanelock.locked(lab.root, lane):  # as its start holds it until it records the dispatch
            inboxwatch._tick(lab.root, environ, 0.05, spare)
        assert spare.at is not None and not hastens(spare)
        lanerecord.update_record(lab.root, lane, run="run_test", **ids)
        inboxwatch._tick(lab.root, environ, 0.05, spare)  # which replays the batch and logs it
        assert hastens(spare)
    assert lab.kinds(lane).count("lane.escalation") == 1


def test_text_from_orca_no_event_can_hold_is_logged_withheld_and_taken(lab):
    # Orca's JSON may hold a lone surrogate: one that stands for a byte is logged escaped, one that stands for
    # none withheld, so the pull takes the message rather than refuse it on every pull (#110).
    starting(lab, "lane_x")
    sent = ["--to", "run:run_test", "--type", "status", "--subject", "s"]
    for body in ("r\udce9sum", "unpaired"):
        raw("orchestration", "send", *sent, "--body", body)
    state = lab.orca / "state.json"
    state.write_text(state.read_text().replace("unpaired", "\\ud800"))
    drained = steward("inbox", "drain", cwd=lab.root)
    assert drained.returncode == 0, drained.stderr
    logged = [event["data"]["body"] for event in lab.events() if event["kind"] == "inbox.message"]
    assert logged[0] == "r\\xe9sum" and "withheld" in logged[1] and "surrogate" in logged[1], logged
    assert all(entry["read"] for entry in mailbox(lab, "run:run_test"))


def test_a_list_from_orca_keeps_each_item_its_one_bad_item_does_not_hold():
    # An ask's options: one escaped or withheld item leaves the others as they are, one option each.
    token = "ghp_" + "A1b2" * 9
    (yes, escaped, withheld) = orcainbox.scrubbed({"options": ["yes", "n\udce9", token]})["options"]
    assert (yes, escaped) == ("yes", "n\\xe9") and "withheld" in withheld and token not in withheld


def test_a_subject_cut_from_a_harmless_line_ends_before_a_token_the_line_lacks():
    # The line holds AKIA and 17 capitals, no AWS key: the cut to SUBJECT characters keeps 15, not 16 (#276).
    line = "x" * 59 + " AKIA" + "B" * 17
    assert orcabackend._subject("lane succeeded", line + "\nmore") == "lane succeeded: " + line[:79]


def test_a_start_refused_before_lane_started_never_holds_the_coordinators_mailbox(lab, fake_bin):
    # Its launch record names no dispatch, and never will: a message of a dispatch no lane owns is logged at
    # once, not held for a lane that may still be in `worker-start`. Nor is it held for a start still in
    # `prepare`, whose record names no Run yet and whose worker cannot have sent anything.
    refuses = f'case "$*" in *"repo add"*) cat "{FIXTURES / "orca" / "error.json"}"; exit 1;; esac'
    write_script(fake_bin / "orca-ide", f"{refuses}\n{ORCA_FAKES['stateful']}")
    assert lab.start("--kind", "investigate").returncode == 1
    assert "lane.started" not in [event["kind"] for event in lab.events()] and lanerecord.records(lab.root)
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    raw("orchestration", "run-create", "--objective", "steward")  # a refused start binds none (#580)
    (lanerecord.state_dir(lab.root) / "lane_in_prepare.launch.json").write_text(
        json.dumps({"backend": "orca"})
    )
    send = ["orchestration", "send", "--type", "status", "--subject", "aside", "--dispatch-id", "ctx_other"]
    subprocess.run(["orca-ide", *send, "--task-id", "task_other", "--json"], check=True, capture_output=True)
    with lanelock.locked(lab.root, "lane_in_prepare"):  # as its start holds it
        OrcaBackend(lab.root, os.environ).inbox("run_test", 0, lambda: False, lambda read: None)
    (logged,) = [event["data"] for event in lab.events() if event["kind"] == "inbox.message"]
    assert logged["subject"] == "aside"


def test_a_start_ending_as_the_inbox_probes_its_lock_has_its_message_logged_as_the_lanes(lab, monkeypatch):
    # The inbox found no lane for the message, then the start recorded its dispatch and released its lock
    # before the inbox probed it: the message is the lane's, not an `inbox.message`.
    lane, held, ended = "lane_starting", lanelock.held, []
    starting(lab, lane)

    def start_ended_first(root, lane):
        if not ended:
            dispatched = {"task": "task_x", "dispatch": "ctx_x", "run": "run_test", "terminal": "term_x"}
            lanerecord.update_record(root, lane, **dispatched)  # as `start` does, before its event
            lanes.append(root, lane, "lane.dispatched", dispatched, os.environ, by=lanes.actor(lane))
            ended.append(lane)
        return held(root, lane)

    monkeypatch.setattr(lanelock, "held", start_ended_first)
    ids = ["--task-id", "task_x", "--dispatch-id", "ctx_x", "--from", "term_x"]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "early", *ids)
    OrcaBackend(lab.root, os.environ).inbox("run_test", 0, lambda: False, lambda read: None)
    assert ended and "inbox.message" not in [event["kind"] for event in lab.events()]
    assert data_of(lab, lane, "lane.escalation")["body"] == "early"


def test_no_odd_or_oversized_field_from_any_source_stalls_the_inbox(lab):
    # Through each entry point: heartbeats whose phase is not text or is nested past Python's recursion limit,
    # questions whose options are not a list or are nested (Orca's raw --payload, which a lane may send
    # itself), asks whose options pass one event line (`steward lane ask` and `orca-ide`), a message of no
    # lane kind, and a synced log line whose event id is far longer than a ULID, which is no event's (#289).
    options = ",".join(f"option {n} {'x' * 200}" for n in range(25))
    ids, sent = lab.tmp / "ids", lab.tmp / "sent"
    lab.set_behaviour(
        f"""
        while [ ! -e {ids} ]; do sleep 0.05; done
        for payload in {lab.tmp}/payload-*.json; do
          orca-ide orchestration send --type heartbeat --subject alive --payload "$(cat $payload)" --json
        done
        orca-ide orchestration send --type status --subject "$(cat {lab.tmp}/long)" --body long \\
          --payload "$(cat {lab.tmp}/payload-0.json)" --json
        for question in {lab.tmp}/question-*.json; do
          orca-ide orchestration send --type question --subject odd --body "Odd options?" \\
            --payload "$(cat $question)" --json
        done
        steward lane ask --question "Which way?" --options "{options}" --wait 0
        orca-ide orchestration ask --question "Which other way?" --options "{options}" --timeout-ms 1 --json
        touch {sent}
        exec sleep 60
        """
    )
    lane = lab.started("--kind", "investigate")
    dispatched = data_of(lab, lane, "lane.dispatched")
    payload = {"taskId": dispatched["task"], "dispatchId": dispatched["dispatch"]}
    phases = [json.dumps(["x" * 200] * 25), json.dumps({"k": "ghp_" + "A1b2" * 9}), "[" * 1500 + "]" * 1500]
    for number, phase in enumerate(phases):  # as JSON text, which is how the nested one can be written at all
        (lab.tmp / f"payload-{number}.json").write_text(json.dumps(payload)[:-1] + f', "phase": {phase}}}')
    question = json.dumps({**payload, "question": ["not text"]})[:-1]
    for number, odd in enumerate(["5", "[" * 1500 + "]" * 1500]):
        (lab.tmp / f"question-{number}.json").write_text(question + f', "options": {odd}}}')
    (lab.tmp / "long").write_text("s" * 5000)
    ids.touch()
    lab.wait(sent.exists, what="the lane's messages", lane=lane)
    forged = {**lab.events(lane)[-1], "id": "X" * 4000, "host": "peer-0001", "kind": "lane.done"}
    forged |= {"subject": "lane:lane_forged", "data": {"outcome": "succeeded", "body": "forged"}}
    peer = lab.root / "state" / "log" / "peer-0001"
    peer.mkdir()
    (peer / f"{forged['ts'][:10]}.jsonl").write_text(json.dumps(forged) + "\n")

    drained = steward("inbox", "drain", cwd=lab.root)
    assert drained.returncode == 0, drained.stderr
    listed = f"[{options.replace(',', ', ')}]"
    assert drained.stdout.count(listed) == 2
    assert "lane_forged" not in drained.stdout and "steward: skipped an invalid line in " in drained.stderr
    assert "s" * 5000 in drained.stdout
    assert re.search(r"question msg_\d+: Odd options\?\n", drained.stdout)
    # Python 3.11's json cannot read the nested payload, so steward logs that one as a message of no lane.
    heartbeats = [e for e in lab.events() if "lane.heartbeat" in (e["kind"], f"lane.{e['data'].get('type')}")]
    asks = [e for e in lab.events() if e["kind"] == "lane.ask" or e["data"].get("type") == "question"]
    assert len(heartbeats) == 3 and len(asks) == 4
    assert all(entry["read"] for entry in mailbox(lab, "run:run_test"))


def test_a_report_the_log_refuses_whole_is_logged_cut_and_the_pull_goes_on(lab):
    # The lane planted the blob store, so a report past one line has no blob for its text, a status's subject
    # or an ask's options, and a payload's NaN no JSON holds: each is logged cut to fit a line, saying why and
    # which Orca message holds it whole, and the pull goes on to the report after it (#293).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    store = lab.root / "state" / "blobs"
    store.rename(lab.tmp / "blobs")
    store.symlink_to(lab.tmp / "blobs")
    long = "start " + "x" * 5000 + " end"
    payload = {"taskId": dispatched["task"], "dispatchId": dispatched["dispatch"]}
    nan = json.dumps({**payload, "outcome": math.nan})
    # A token after a newline, which the JSON text of the options writes as a letter right before it.
    options = json.dumps({**payload, "question": "q", "options": [long, "pick\n" + GITHUB_TOKEN]})
    for kind, subject, body, *more in [
        ("worker_done", "s", long, "--outcome", "succeeded"),
        ("status", long, long),
        ("worker_done", "s", "odd", "--outcome", "failed", "--payload", nan),
        ("question", "s", "q", "--payload", options),
        ("escalation", "s", "short"),
    ]:
        sent = ["--type", kind, "--subject", subject, "--body", body, *ids, "--from", dispatched["terminal"]]
        raw("orchestration", "send", *sent, *more)

    drained = steward("inbox", "drain", cwd=lab.root)
    assert drained.returncode == 0, drained.stderr
    delivery, *entries = re.split(r"\n  (?! )", drained.stdout)
    assert re.fullmatch(r"DELIVERY d_\w+ 5 worker_done,status,question,escalation", delivery)
    first, second, third, fourth, _ = [entry["id"] for entry in mailbox(lab, "run:run_test")][-5:]
    planted = (
        f"{store} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: {lab.tmp / 'blobs'}"
    )
    cut = "\n    (cut to fit a line, as the log refused it whole: "
    said = cut + "{}; the whole is Orca message {})"
    shown = [re.sub("x+…x+", "…", entry) for entry in entries]  # each kept its start and its end
    assert shown[:2] == [
        f"{lane} worker_done succeeded: start … end" + said.format(planted, first),
        f"{lane} status {second}: \n    start … end\n    subject: start … end" + said.format(planted, second),
    ]
    odd, why = shown[2].split(cut)
    assert odd == f"{lane} worker_done None: odd\n    outcome: NaN"
    assert why.startswith("the lane.done event cannot be written as JSON: ") and why.endswith(f" {third})")
    assert shown[3:] == [
        f'{lane} question {fourth}: q\n    options: ["start … end", "{WITHHELD}withheld"]'
        + said.format(planted, fourth),
        f"{lane} escalation: short\n",
    ]
    assert lab.status(lane) == "done" and all(entry["read"] for entry in mailbox(lab, "run:run_test"))


def test_orcas_notice_of_a_message_unread_in_the_lanes_turn_reaches_nobody_and_any_other_still_does(lab):
    # Half of one project's lane escalations were Orca's own notice, five minutes after a `lane send`, that a
    # lane at work had not read it yet, with the advice to stop the worker (#823). Its words and payload as
    # orca-ide 1.4.310 and 1.4.317 write them (`bounceUnreadWorkerMail`).
    lab.set_behaviour("steward lane heartbeat --phase working; exec sleep 60")
    lane = lab.started("--kind", "investigate")
    lab.wait_kind(lane, "lane.heartbeat")
    dispatch = data_of(lab, lane, "lane.dispatched")["dispatch"]
    by_hand = ["--to", f"dispatch:{dispatch}", "--type", "merge_ready", "--subject", "s", "--body", "by hand"]

    def send():
        return steward("lane", "send", lane, "--body", "Redirect", cwd=lab.root).stdout.strip()

    sent = send()
    unlogged = raw("orchestration", "send", *by_hand)["message"]["id"]
    later = send()
    send()  # after each notice was written, so none counts it
    turn = (
        f"Queued. dispatch:{dispatch}'s terminal is running a program Orca does not type into; delivery "
        "waits until the agent is back at its prompt."
    )
    draft = (
        f"Queued. dispatch:{dispatch}'s terminal has typed text that is not sent yet; delivery is held until "
        "it is sent or cleared."
    )

    def drained(*notices):
        """The escalations a drain prints once Orca sent `notices`: each its latest, count and reason."""
        for latest, count, reason in notices:
            payload = {"dispatchId": dispatch, "kind": "held", "reason": reason, "unreadCount": count}
            payload = json.dumps({**payload, "latestMessageId": latest})
            orca_send(lab, lane, "escalation", "--body", latest, "--subject", "s", "--payload", payload)
        result = steward("inbox", "drain", cwd=lab.root)
        assert result.returncode == 0, result.stderr
        return [line for line in result.stdout.splitlines() if "escalation: " in line]

    # In its turn; at its prompt; and in its turn, of a message steward's log does not hold, so cannot time:
    # the latest, and one before the latest
    said = drained((sent, 1, turn), (sent, 1, draft), (unlogged, 2, turn), (later, 3, turn))
    assert said == [f"  {lane} escalation: {latest}" for latest in (sent, unlogged, later)]
    escalations = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.escalation"]
    assert [data["latest"] for data in escalations] == [sent, unlogged, later]  # for `lanewatch`
    env = lab.lane_env(lane)
    assert steward("lane", "check", env=env).returncode == 0
    assert drained((later, 3, turn)) == said  # read meanwhile: the delivery not acknowledged, and no more
    # `lane ask` reads its reply alone, so one sent by hand before it is still in no log; a check logs it
    ask = steward("lane", "ask", "--question", "Which?", "--wait", "0", env=env).stdout.strip()
    raw("orchestration", "send", *by_hand)
    assert steward("lane", "reply", lane, "--body", "This", cwd=lab.root).returncode == 0
    assert steward("lane", "ask", "--resume", ask, "--wait", "0", env=env).stdout == "This\n"
    reply = data_of(lab, lane, "lane.reply")["message"]
    said.append(f"  {lane} escalation: {reply}")
    assert drained((reply, 1, turn), (reply, 2, turn)) == said
    assert steward("lane", "check", env=env).returncode == 0
    assert drained((reply, 2, turn)) == said
    assert all(entry["read"] for entry in mailbox(lab, "run:run_test"))
