"""Archon rows → factory events, on a real probe run (1 run, 16 events, fan-out and join)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from mission_control.adapters.engine.archon import ArchonEngine, graph_from_source, to_events
from mission_control.events import validate
from mission_control.ports import EngineAdapter

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "archon-probe-run.json").read_text())
RUNS = {r["id"]: r for r in FIXTURE["runs"]}
ROWS = FIXTURE["events"]
GRAPH = {"workflow": "mc-probe",
         "nodes": [{"id": n} for n in ["pick", "build", "validate", "app-check", "holdout-verify", "review", "merge-gate"]],
         "edges": [{"from": "pick", "to": "build"}, {"from": "build", "to": "validate"},
                   {"from": "build", "to": "app-check"}, {"from": "build", "to": "holdout-verify"},
                   {"from": "validate", "to": "review"}, {"from": "app-check", "to": "review"},
                   {"from": "holdout-verify", "to": "review"}, {"from": "review", "to": "merge-gate"}]}


def mapped(graph=lambda run: GRAPH):
    return to_events(RUNS, ROWS, engine="factory-1", product="file-to-markdown-convertor", graph_loader=graph)


def test_every_event_is_valid():
    events, skipped = mapped()
    assert skipped == {}
    bad = {e["id"]: validate(e) for e in events if validate(e)}
    assert bad == {}


def test_one_event_per_row_plus_the_graph():
    events, _ = mapped()
    assert len(events) == len(ROWS) + 1
    assert [e["type"] for e in events[:2]] == ["dev.factory.run.started", "dev.factory.graph.declared"]
    assert events[-1]["type"] == "dev.factory.run.completed"


def test_no_graph_when_source_unreadable():
    events, _ = mapped(graph=lambda run: None)
    assert "dev.factory.graph.declared" not in {e["type"] for e in events}


def test_ids_are_deterministic():
    assert [e["id"] for e in mapped()[0]] == [e["id"] for e in mapped()[0]]
    assert all(e["id"].startswith("archon:") for e in mapped()[0])


def test_one_trace_per_run():
    traces = {e["traceparent"].split("-")[1] for e in mapped()[0]}
    assert traces == {"c9df015150ff45b98b7d88401e928fd5"}


def test_fan_out_runs_in_parallel():
    events, _ = mapped()
    starts = {e["data"]["node"]: e["time"] for e in events if e["type"] == "dev.factory.node.started"}
    ends = {e["data"]["node"]: e["time"] for e in events if e["type"] == "dev.factory.node.completed"}
    branch = ["validate", "app-check", "holdout-verify"]
    assert max(starts[n] for n in branch) < min(ends[n] for n in branch)  # all running at once
    assert all(starts["review"] >= ends[n] for n in branch)            # review waited for all three


def test_node_durations_and_run_duration():
    events, _ = mapped()
    durations = {e["data"]["node"]: e["data"]["duration_ms"] for e in events if e["type"] == "dev.factory.node.completed"}
    assert 1900 <= durations["build"] <= 2500 and 3900 <= durations["app-check"] <= 4500
    done = events[-1]["data"]
    assert done["workflow"] == "mc-probe" and done["duration_ms"] == 6164


def test_graph_from_captured_source(tmp_path):
    src = tmp_path / "source"
    (src / ".archon" / "workflows").mkdir(parents=True)
    (src / ".archon" / "workflows" / "mc-probe.yaml").write_text(
        "name: mc-probe\nnodes:\n  - id: a\n    bash: echo\n  - id: b\n    depends_on: [a]\n    prompt: hi\n")
    run = {"workflow_name": "mc-probe", "metadata": json.dumps({"workflow_source": {"root": str(src)}})}
    g = graph_from_source(run)
    assert g == {"workflow": "mc-probe", "nodes": [{"id": "a", "kind": "bash"}, {"id": "b", "kind": "prompt"}],
                 "edges": [{"from": "a", "to": "b"}]}


def _db(tmp_path) -> Path:
    db = tmp_path / "archon.db"
    con = sqlite3.connect(db)
    run_cols = [k for k in FIXTURE["runs"][0] if k != "_rowid"]
    ev_cols = [k for k in ROWS[0] if k != "_rowid"]
    con.execute(f"create table remote_agent_workflow_runs ({', '.join(run_cols)})")
    con.execute(f"create table remote_agent_workflow_events ({', '.join(ev_cols)})")
    for r in FIXTURE["runs"]:
        con.execute(f"insert into remote_agent_workflow_runs values ({','.join('?' * len(run_cols))})", [r[c] for c in run_cols])
    for r in ROWS:
        con.execute(f"insert into remote_agent_workflow_events values ({','.join('?' * len(ev_cols))})", [r[c] for c in ev_cols])
    con.commit()
    con.close()
    return db


def test_engine_reads_with_a_cursor(tmp_path):
    eng = ArchonEngine(str(_db(tmp_path)), engine="factory-1", graph_loader=lambda run: None)
    assert isinstance(eng, EngineAdapter)
    first, cur = eng.events_since("", limit=10)
    rest, cur2 = eng.events_since(cur, limit=100)
    none, cur3 = eng.events_since(cur2)
    assert len(first) == 10 and len(rest) == 6 and none == [] and cur3 == cur2 == "o:16"
    assert len({e["id"] for e in first + rest}) == 16


def test_heartbeat_is_valid(tmp_path):
    hb = ArchonEngine(str(_db(tmp_path)), engine="factory-1", pin="1cfb8fc5").heartbeat()
    assert validate(hb) == [] and hb["data"]["slots"] == {"total": 1, "busy": 0}


# ---------------------------------------------------------------------- Archon 0.20 (Stage V4)
def _rows_020(fail_node=True):
    """The probe run as Archon 0.20 writes it: times with milliseconds, failures as failure_kind."""
    rows = [dict(r) for r in ROWS]
    for r in rows:
        r["created_at"] = r["created_at"] + ".125"
    if fail_node:
        last = rows[-1]
        run = last["workflow_run_id"]
        rows[-1] = {**last, "event_type": "node_failed", "data": json.dumps(
            {"node": {"id": "merge-gate"}, "failure_kind": "schema_unmet", "error": "verdict missing"})}
        rows.append({**last, "id": last["id"] + "-f", "event_type": "workflow_failed", "data": json.dumps(
            {"terminal_record": {"outcome": "failed", "first_failed_node": "merge-gate",
                                 "nodes": [{"id": "merge-gate", "failure_kind": "schema_unmet"}]}}),
                     "workflow_run_id": run})
    return rows


def test_archon_020_times_and_failure_kinds():
    events, skipped = to_events(RUNS, _rows_020(), engine="factory-1", product="file-to-markdown-convertor",
                                graph_loader=lambda run: GRAPH)
    assert {e["id"]: validate(e) for e in events if validate(e)} == {}
    assert all(".125Z" in e["time"] or e["type"] == "dev.factory.graph.declared" or "." in e["time"]
               for e in events)
    failed = [e for e in events if e["type"] == "dev.factory.node.failed"][0]["data"]
    assert failed["failure_class"] == "schema_unmet" and failed["summary"] == "verdict missing"
    run_failed = [e for e in events if e["type"] == "dev.factory.run.failed"][0]["data"]
    assert run_failed["failure_class"] == "schema_unmet" and run_failed["failed_node"] == "merge-gate"


def _db_020(tmp_path, archived: int = 5) -> Path:
    """The probe run in Archon 0.20's layout: event_order, the first `archived` events moved to
    the archive table, plus asks, items and holds tables."""
    db = tmp_path / "archon020.db"
    con = sqlite3.connect(db)
    run_cols = [k for k in FIXTURE["runs"][0] if k != "_rowid"]
    cols = "id, workflow_run_id, event_order, event_type, step_index, step_name, data, created_at"
    con.execute(f"create table remote_agent_workflow_runs ({', '.join(run_cols)})")
    con.execute(f"create table remote_agent_workflow_events ({cols})")
    con.execute(f"create table remote_agent_workflow_event_archive ({cols})")
    con.execute("create table remote_agent_items (id, project_key, key, created_at, title)")
    con.execute("create table remote_agent_item_asks (id, item_id, run_id, workflow_name, position, ask, "
                "created_at, closed_as, answer, closed_at, closed_via, closed_by_declared)")
    con.execute("create table remote_agent_holds (id, scope, project_key, item_id, set_by, set_at, reason)")
    con.execute("create table remote_agent_install_hold (id, set_by, set_at, reason, set_id)")
    for r in FIXTURE["runs"]:
        con.execute(f"insert into remote_agent_workflow_runs values ({','.join('?' * len(run_cols))})",
                    [r[c] for c in run_cols])
    for n, r in enumerate(ROWS, start=1):
        table = "remote_agent_workflow_event_archive" if n <= archived else "remote_agent_workflow_events"
        con.execute(f"insert into {table} values (?,?,?,?,?,?,?,?)",
                    (r["id"], r["workflow_run_id"], n * 10, r["event_type"], None, None, r["data"],
                     r["created_at"] + ".125"))
    con.execute("insert into remote_agent_items values ('it-1','github.com/o/conv','issue-7','2026-12-20 10:00:00','t')")
    con.commit()
    con.close()
    return db


ASK = {"question": "Keep the 5 s stall limit for cold Docling loads?",
       "context": "Cold loads stall longer than 5 s on factory-1.",
       "options": [{"id": "raise-limit", "does": "Raise the limit to 30 s", "cost": "slower failure"},
                   {"id": "warm-cache", "does": "Warm the cache before tests"}],
       "recommendation": {"option": "warm-cache", "why": "keeps the guard strict"},
       "artifacts": [{"type": "archon_artifact", "run_id": "r", "path": "plan.md"}]}


def _ask(db: Path, aid: str, **close) -> None:
    con = sqlite3.connect(db)
    con.execute("insert into remote_agent_item_asks (id, item_id, run_id, workflow_name, position, ask, created_at) "
                "values (?, 'it-1', 'c9df0151-50ff-45b9-8b7d-88401e928fd5', 'plan', 0, ?, datetime('now'))",
                (aid, json.dumps(ASK)))
    con.commit()
    con.close()
    if close:
        _close(db, aid, **close)


def _close(db: Path, aid: str, closed_as: str = "answered", answer: dict | None = None) -> None:
    con = sqlite3.connect(db)
    con.execute("update remote_agent_item_asks set closed_as=?, answer=?, closed_at=datetime('now'), "
                "closed_via='cli', closed_by_declared='owner' where id=?",
                (closed_as, json.dumps(answer) if answer else None, aid))
    con.commit()
    con.close()


def test_020_cursor_spans_archive_and_resets_an_old_rowid(tmp_path):
    eng = ArchonEngine(str(_db_020(tmp_path)), engine="factory-1", graph_loader=lambda run: None)
    first, cur = eng.events_since("1234", limit=10)        # a rowid cursor from the old pin
    rest, cur2 = eng.events_since(cur, limit=100)
    none, cur3 = eng.events_since(cur2)
    assert (len(first), len(rest), none) == (10, 6, [])
    assert cur == "o:100" and cur3 == cur2 == "o:160"
    assert [e["id"] for e in first + rest] == [f"archon:{r['id']}" for r in ROWS]   # in event_order
    assert {e["id"]: validate(e) for e in first + rest if validate(e)} == {}


def test_020_asks_open_then_close_once_each(tmp_path):
    db = _db_020(tmp_path)
    _ask(db, "ask-open")
    _ask(db, "ask-done", answer={"decision": "warm-cache", "text": "warm it in CI"})
    eng = ArchonEngine(str(db), engine="factory-1", product="conv", graph_loader=lambda run: None,
                       asks_every_s=0)
    events, cur = eng.events_since("o:160")
    asks = [e for e in events if ".ask." in e["type"]]
    assert {e["id"]: validate(e) for e in asks if validate(e)} == {}
    assert sorted(e["id"] for e in asks) == ["archon:ask-closed-ask-done", "archon:ask-opened-ask-done",
                                             "archon:ask-opened-ask-open"]
    opened = next(e for e in asks if e["id"] == "archon:ask-opened-ask-open")
    assert opened["subject"] == "item/issue-7/ask/ask-open"
    assert opened["data"]["recommendation"] == {"option": "warm-cache", "why": "keeps the guard strict"}
    assert [o["id"] for o in opened["data"]["options"]] == ["raise-limit", "warm-cache"]
    assert opened["data"]["artifacts"] == ["plan.md"] and opened["data"]["project"] == "github.com/o/conv"
    closed = next(e for e in asks if e["id"] == "archon:ask-closed-ask-done")["data"]
    assert closed["option"] == "warm-cache" and closed["answer"] == "warm it in CI" and closed["by"] == "owner"

    assert eng.events_since(cur)[0] == []                  # nothing changed: nothing sent
    _close(db, "ask-open", closed_as="withdrawn")
    again = eng.events_since(cur)[0]
    assert [e["id"] for e in again] == ["archon:ask-closed-ask-open"]
    assert again[0]["data"]["closed_as"] == "withdrawn"


def test_020_asks_are_read_at_most_every_interval(tmp_path):
    db = _db_020(tmp_path)
    eng = ArchonEngine(str(db), engine="factory-1", graph_loader=lambda run: None, asks_every_s=3600)
    eng.events_since("o:160")
    _ask(db, "ask-late")
    assert eng.events_since("o:160")[0] == []


def test_020_heartbeat_holds_asks_versions_and_base(tmp_path):
    db = _db_020(tmp_path)
    _ask(db, "ask-open")
    con = sqlite3.connect(db)
    con.execute("insert into remote_agent_holds values ('h1','item','github.com/o/conv','it-1','me','now','x')")
    con.commit()
    con.close()
    home = tmp_path / "home"
    receipt = home / "plugins" / "installed" / "dynamous-community" / "archon-software-factory" / "receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"id": "dynamous-community/archon-software-factory", "tag": "v0.20.2"}))
    fake = tmp_path / "archon"
    fake.write_text("#!/bin/sh\necho 'Archon CLI v0.20.2'\necho '  Platform: linux-x64'\n")
    fake.chmod(0o755)
    app = tmp_path / "app"
    (app / ".archon").mkdir(parents=True)
    (app / ".archon" / "config.yaml").write_text("worktree:\n  baseBranch: develop\n")
    eng = ArchonEngine(str(db), engine="factory-1", product="conv", app_dir=str(app), archon_home=str(home),
                       archon_bin=str(fake))
    hb = eng.heartbeat()
    assert validate(hb) == []
    d = hb["data"]
    assert (d["halted"], d["paused"], d["held_items"], d["asks_open"]) == (False, False, 1, 1)
    assert d["archon_version"] == "0.20.2" and d["pack"] == "dynamous-community/archon-software-factory@v0.20.2"
    assert d["base_branch"] == "develop" and "archon_pin" not in d

    con = sqlite3.connect(db)
    con.execute("insert into remote_agent_install_hold values ('install','me','now','maintenance','s1')")
    con.execute("insert into remote_agent_holds values ('h2','project','github.com/o/conv',null,'me','now','x')")
    con.commit()
    con.close()
    d = eng.heartbeat()["data"]
    assert d["halted"] and d["paused"]


def test_020_pauses_and_resumes_map_to_run_events():
    run_id = ROWS[0]["workflow_run_id"]
    base = {"workflow_run_id": run_id, "created_at": "2026-12-20 12:00:00.500"}
    rows = [{**base, "id": "w1", "event_type": "wait_started", "data": json.dumps({"kind": "checks"})},
            {**base, "id": "w2", "event_type": "workflow_unpaused", "data": "{}"},
            {**base, "id": "w3", "event_type": "wait_started", "data": json.dumps({"kind": "attention"})},
            {**base, "id": "w4", "event_type": "operator_paused", "data": json.dumps({"requested": {"by": "me"}})},
            {**base, "id": "w5", "event_type": "node_retry_scheduled", "data": "{}"}]
    events, skipped = to_events(RUNS, rows, engine="factory-1", graph_loader=lambda run: None)
    assert {e["id"]: validate(e) for e in events if validate(e)} == {}
    assert [(e["type"].split(".", 2)[2], e["data"].get("waiting_for")) for e in events] == [
        ("run.paused", "ci"), ("run.resumed", None), ("run.paused", "approval"), ("run.paused", "other")]
    assert skipped == {"node_retry_scheduled": 1}


def test_graph_matches_the_pack_workflow_name(tmp_path):
    src = tmp_path / "source"
    (src / "workflows").mkdir(parents=True)
    (src / "workflows" / "plan.yaml").write_text("name: plan\nnodes:\n  - id: read\n    prompt: x\n")
    run = {"workflow_name": "dynamous-community/archon-software-factory:plan",
           "metadata": json.dumps({"dispatch": {"pack": "p", "pack_workflow": "plan"}})}
    assert graph_from_source(run) is None                     # no captured source, no extra roots
    g = graph_from_source(run, [src])
    assert g and g["workflow"] == "dynamous-community/archon-software-factory:plan" and g["nodes"] == [
        {"id": "read", "kind": "prompt"}]
