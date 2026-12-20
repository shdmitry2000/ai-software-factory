"""UI-7 Flow: every open issue and PR in one column (arrived, waiting with a reason,
working, done today), each with its age, derived on read from the projections."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from mission_control import registry
from mission_control.console import views

AT = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def t(seconds_ago: float) -> str:
    return (AT - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def wi(n: int, product: str = "p", opened: float = 60, state: str = "open", **kw) -> tuple:
    return ("workitems", f"wi-{product}-{n}", {"product": product, "number": n, "work_item": f"wi:{product}#{n}",
                                               "title": f"issue {n}", "state": state, "opened_at": t(opened), **kw})


def pr(n: int, product: str = "p", head: str = "h1", head_age: float = 600, state: str = "open", checks=None, **kw):
    return ("pullrequests", f"{product}__{n}", {"product": product, "pr": n, "title": f"pr {n}", "head": head,
                                                "head_time": t(head_age), "opened_at": t(head_age), "state": state,
                                                "checks": {head: checks} if checks else {}, **kw})


@pytest.fixture
def store():
    s = registry.get("store", "memory")()
    rows = [
        ("engines", "factory-1", {"engine": "factory-1", "last_heartbeat": t(20), "slots": {"total": 2, "busy": 1}}),
        ("agents", "compliance-p", {"agent_id": "compliance-p", "kind": "compliance", "state": "idle",
                                    "products": ["p"], "model": "haiku", "last_heartbeat": t(30)}),
        ("agents", "compliance-q", {"agent_id": "compliance-q", "kind": "compliance", "state": "busy",
                                    "products": ["q"], "last_heartbeat": t(30)}),
        # issues
        wi(1, opened=120),                                             # new
        wi(2, opened=1800),                                            # nothing reacted: unclaimed
        wi(3, opened=4 * 86400),                                       # old, nobody took it: counted only
        wi(4, opened=7200), wi(5, opened=7200), wi(6, opened=7200),    # have runs, below
        wi(7, state="closed", closed_at=t(300)),
        # runs: #4 waits for approval, #5 is building, #6 failed
        ("runs", "r4", {"run": "r4", "work_item": "wi:p#4", "product": "p", "workflow": "sf", "status": "paused",
                        "waiting_for": "approval", "started_at": t(3000), "last_event_at": t(2400)}),
        ("runs", "r5", {"run": "r5", "work_item": "wi:p#5", "product": "p", "workflow": "sf", "status": "running",
                        "started_at": t(700), "last_event_at": t(10)}),
        ("nodes", "r5:build", {"run": "r5", "node": "build", "status": "running", "agent": "builder",
                               "started_at": t(400)}),
        ("nodes", "r5:plan", {"run": "r5", "node": "plan", "status": "completed", "started_at": t(690)}),
        ("runs", "r6", {"run": "r6", "work_item": "wi:p#6", "product": "p", "workflow": "sf", "status": "failed",
                        "started_at": t(5000), "ended_at": t(4000), "failure_class": "test", "failed_node": "validate"}),
        ("runs", "r9", {"run": "r9", "product": "p", "workflow": "sf", "status": "completed",
                        "started_at": t(9000), "ended_at": t(8000), "duration_ms": 1000}),
        # PRs on p (a compliance agent covers p)
        pr(10),                                                        # head not reviewed: waiting on the agent
        pr(11, checks={"ci": {"conclusion": "failure", "time": t(100)}}),
        pr(12, head_age=300),                                          # reviewed, no checks yet: on CI
        pr(13, checks={"ci": {"conclusion": "success", "time": t(100)}}),   # all done: on you to merge
        pr(14, state="merged", closed_at=t(600)),
        # q: its agent is busy, so its unreviewed PR is being worked on
        pr(20, product="q"),
        # r: no agent at all, no checks, an old head: waiting on you to merge
        pr(30, product="r", head_age=4000),
    ]
    for coll, key, doc in rows:
        s.upsert(coll, key, doc)
    for n in (11, 12, 13):
        s.upsert("compliance", f"p__{n}", {"product": "p", "pr": n, "head": "h1", "status": "clean",
                                           "reported_at": t(200)})
    return s


def cards(f: dict) -> dict:
    return {(c["kind"], str(c["number"])): c for col in f["columns"].values() for c in col}


def test_each_item_lands_in_one_column_with_its_reason(store):
    f = views.flow(store, AT)
    c = cards(f)
    want = {
        ("issue", "1"): ("arrived", ""), ("issue", "2"): ("arrived", "unclaimed"),
        ("issue", "4"): ("waiting", "approval"), ("issue", "5"): ("working", ""),
        ("issue", "6"): ("waiting", "failed"),
        ("pr", "10"): ("waiting", "agent"), ("pr", "11"): ("waiting", "checks_failing"),
        ("pr", "12"): ("waiting", "ci"), ("pr", "13"): ("waiting", "merge"),
        ("pr", "20"): ("working", ""), ("pr", "30"): ("waiting", "merge"),
    }
    for k, (col, reason) in want.items():
        assert (c[k]["column"], c[k]["reason"]) == (col, reason), k
    assert ("issue", "3") not in c and f["counts"]["older_untaken"] == 1


def test_working_cards_name_the_stage_and_the_agent(store):
    c = cards(views.flow(store, AT))
    assert (c[("issue", "5")]["stage"], c[("issue", "5")]["who"]) == ("build", "builder")
    assert (c[("pr", "20")]["stage"], c[("pr", "20")]["who"]) == ("compliance review", "compliance-q")


def test_on_you_sorts_first_and_ages_set_the_tone(store):
    f = views.flow(store, AT)
    waiting = f["columns"]["waiting"]
    first_not_you = next(i for i, c in enumerate(waiting) if not c["on_you"])
    assert all(c["on_you"] for c in waiting[:first_not_you]) and not any(c["on_you"] for c in waiting[first_not_you:])
    c = cards(f)
    assert c[("issue", "4")]["tone"] == "warn"            # 40 min waiting on you
    assert c[("pr", "30")]["tone"] == "bad"               # over an hour
    assert c[("issue", "1")]["tone"] == "good"
    assert f["counts"]["on_you"] == 4                      # approval, failed, two merges
    assert f["counts"]["unclaimed"] == 1


def test_done_today_has_merges_closes_runs_and_reports(store):
    done = views.flow(store, AT)["columns"]["done"]
    kinds = {(c["kind"], str(c["number"]), c["reason"]) for c in done}
    assert {("pr", "14", "merged"), ("issue", "7", "closed"), ("run", "r9", "completed"),
            ("run", "r6", "failed")} <= kinds
    assert {c["reason"] for c in done if c["kind"] == "report"} == {"reported"}
    assert [c["since"] for c in done] == sorted((c["since"] for c in done), reverse=True)


def test_a_halted_engine_holds_issues_nobody_started(store):
    store.update("engines", "factory-1", lambda d: {**d, "halted": True})
    c = cards(views.flow(store, AT))
    assert (c[("issue", "1")]["column"], c[("issue", "1")]["reason"]) == ("waiting", "held")
    assert c[("issue", "5")]["column"] == "working"       # a running run keeps running


def test_a_pr_with_no_running_reviewer_says_so(store):
    store.update("agents", "compliance-p", lambda d: {**d, "last_heartbeat": t(4000)})
    c = cards(views.flow(store, AT))
    assert c[("pr", "10")]["reason"] == "no_agent" and c[("pr", "10")]["tone"] == "bad"


def test_agents_rows_show_who_works_on_what(store):
    rows = {r["name"]: r for r in views.flow(store, AT)["agents"]}
    assert rows["compliance-q"]["state"] == "working" and "pr 20" in rows["compliance-q"]["now"]
    assert rows["compliance-p"]["state"] == "idle"
    assert rows["factory-1"]["state"] == "working"
    assert rows["factory-1"]["now"] == "1/2 slots busy; issue 5 build (builder)"


def test_the_page_shows_the_board(store, monkeypatch):
    pytest.importorskip("fastapi")
    monkeypatch.setattr(views, "now", lambda: AT)
    from fastapi.testclient import TestClient

    from mission_control.console.app import create_app
    from mission_control.console.peercred import Operator
    c = TestClient(base_url="http://localhost", app=create_app(store, resolve=lambda creds: Operator("alice", 1, True)))
    r = c.get("/")
    assert r.status_code == 200
    for text in ("Arrived", "Waiting", "Working", "Done today", "unclaimed", "on you", "issue 5", "builder"):
        assert text in r.text, text
    assert c.get("/fragments/flow").status_code == 200
