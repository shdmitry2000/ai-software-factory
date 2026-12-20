"""Archon EngineAdapter: Archon's SQLite rows → factory CloudEvents.

`to_events` is a pure function (rows in, events out) so the mapping is unit-tested on real
rows (tests/fixtures/archon-probe-run.json). `ArchonEngine` adds the read-only database
access and the cursor; it never writes to Archon's database.

Mapping rules:
- event id `archon:<Archon event id>`, deterministic, so a replay rewrites the same document;
- the run id (a UUID) is the trace id, each node invocation a span (W3C traceparent);
- times come from the millisecond timestamps inside `data` when present, else the row's
  second-resolution `created_at`;
- `run.started` is followed by `graph.declared` when the run's captured workflow source can be
  read (nodes and `depends_on` edges);
- Archon event types without a factory schema yet are counted in `skipped`, never guessed;
- the cursor is `o:<event_order>` across the events table and its archive (Archon 0.20 moves
  events older than 14 days there); a bare number is a rowid cursor from the old pin and
  restarts at the beginning of the new database;
- asks (0.20 `remote_agent_item_asks`) are not events in Archon: the engine reads the open and
  recently closed ones every `asks_every_s` and sends `ask.opened` / `ask.closed` once per
  change, with deterministic ids, so a restart resends them harmlessly.

Settings (mission-control.yaml):
    adapter: archon
    db: ~/.archon/archon.db
    engine: factory-1
    product: file-to-markdown-convertor
    app_dir: /root/file-to-markdown-convertor   # base branch from .archon/config.yaml
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from mission_control.ports import Event
from mission_control.registry import register

RUNS = "remote_agent_workflow_runs"
EVENTS = "remote_agent_workflow_events"
ARCHIVE = "remote_agent_workflow_event_archive"
ASKS, ITEMS = "remote_agent_item_asks", "remote_agent_items"
HOLDS, INSTALL_HOLD = "remote_agent_holds", "remote_agent_install_hold"
ASK_DAYS = 30

# Archon event_type → factory type (without the dev.factory. prefix)
TYPES = {
    "workflow_started": "run.started",
    "workflow_completed": "run.completed",
    "workflow_failed": "run.failed",
    "workflow_cancelled": "run.cancelled",
    "node_started": "node.started",
    "node_completed": "node.completed",
    "node_failed": "node.failed",
    "node_skipped": "node.skipped",
    "node_skipped_prior_success": "node.reused",
    "node_suspended": "node.suspended",
    # Archon 0.20
    "wait_started": "run.paused",
    "operator_paused": "run.paused",
    "workflow_unpaused": "run.resumed",
    "workflow_resumed": "run.resumed",
}
FAILURE_CLASSES = {"fatal", "transient", "unknown", "timeout", "exec_failed", "output_contract",
                   "max_iterations", "child_failed", "cancelled", "config", "infrastructure",
                   "schema_unmet", "outcome_unknown"}

GraphLoader = Callable[[dict], "dict | None"]


def _iso(created_at: str) -> str:
    """Archon's 'YYYY-MM-DD HH:MM:SS' or, from 0.20, 'YYYY-MM-DD HH:MM:SS.mmm' (UTC) → RFC 3339."""
    fmt = "%Y-%m-%d %H:%M:%S.%f" if "." in created_at else "%Y-%m-%d %H:%M:%S"
    t = datetime.strptime(created_at, fmt).replace(tzinfo=timezone.utc)
    return t.isoformat(timespec="milliseconds" if t.microsecond else "seconds").replace("+00:00", "Z")


def _plus_ms(iso: str, ms: int) -> str:
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")) + timedelta(milliseconds=ms)
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _hex(s: str, n: int) -> str:
    h = "".join(c for c in (s or "").lower() if c in "0123456789abcdef")
    return (h + "0" * n)[:n] if h.strip("0") else "0" * (n - 1) + "1"


def _traceparent(run_id: str, span_seed: str) -> str:
    return f"00-{_hex(run_id, 32)}-{_hex(span_seed, 16)}-01"


def _meta(run: dict) -> dict:
    try:
        meta = json.loads(run.get("metadata") or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def workflow_names(run: dict) -> list[str]:
    """Names a run's workflow may carry in its YAML: the run's own, the pack's authored name
    (0.20 `metadata.dispatch.pack_workflow`), and the part after `owner/plugin:`."""
    name = str(run.get("workflow_name") or "")
    pack = (_meta(run).get("dispatch") or {}).get("pack_workflow") or ""
    out = [n for n in (name, str(pack), name.rsplit(":", 1)[-1]) if n]
    return list(dict.fromkeys(out))


def graph_from_source(run: dict, extra_roots: Iterable[Path] = ()) -> dict | None:
    """Nodes and edges from the workflow YAML Archon captured for this run, if readable."""
    roots = []
    src = _meta(run).get("workflow_source")
    if isinstance(src, dict) and src.get("root"):
        roots.append(Path(src["root"]))
    roots += [Path(r) for r in extra_roots]
    names = workflow_names(run)
    if not roots or not names:
        return None
    name = names[0]
    paths = [p for r in roots if r.is_dir() for p in sorted(r.rglob("*.y*ml"))]
    for path in paths:
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(doc, dict) and doc.get("name") in names and isinstance(doc.get("nodes"), list):
            nodes, edges = [], []
            for n in doc["nodes"]:
                if not isinstance(n, dict) or "id" not in n:
                    continue
                kind = next((k for k in ("prompt", "bash", "script", "loop", "approval", "workflow", "command") if k in n), "")
                nodes.append({"id": str(n["id"]), **({"kind": kind} if kind else {})})
                for dep in n.get("depends_on") or []:
                    edges.append({"from": str(dep), "to": str(n["id"])})
            return {"workflow": name, "nodes": nodes, "edges": edges}
    return None


def _node_data(etype: str, data: dict, run: dict) -> dict:
    node = (data.get("node") or {}).get("id") or ""
    out: dict[str, Any] = {"workflow": run.get("workflow_name") or "", "node": node}
    attempt = data.get("attemptNumber") or (data.get("attempt") or {}).get("number")
    if isinstance(attempt, int) and attempt >= 1:
        out["attempt"] = attempt
    timing = data.get("timing") or {}
    spend = (data.get("spend") or {}).get("tokens") or {}
    if etype == "node_started":
        provider = (data.get("binding") or {}).get("provider") or data.get("provider")
        model = (data.get("binding") or {}).get("model") or data.get("model")
        if provider:
            out["agent"] = {"provider": str(provider), **({"model": str(model)} if model else {})}
        out["sandbox"] = "worktree:" + str(run.get("working_path") or "") if run.get("working_path") else "none:"
    elif etype == "node_completed":
        out["duration_ms"] = int(timing.get("durationMs") or 0)
        if isinstance(spend.get("value"), int):
            out["tokens"] = spend["value"]
    elif etype == "node_failed":
        # Archon stores it as failure_kind (both at the old pin and in 0.20)
        fc = str(data.get("failure_kind") or data.get("failureClass") or data.get("failure_class") or "unknown")
        out["failure_class"] = fc if fc in FAILURE_CLASSES else "unknown"
        if data.get("error"):
            out["summary"] = str(data["error"])[:2000]
        if timing.get("durationMs") is not None:
            out["duration_ms"] = int(timing["durationMs"])
    elif etype == "node_skipped_prior_success":
        out["from_attempt"] = int(data.get("priorAttempt") or 1)
    elif etype in ("node_skipped", "node_suspended") and data.get("reason"):
        out["reason"] = str(data["reason"])
    return out


def _run_data(etype: str, data: dict, run: dict) -> dict:
    out: dict[str, Any] = {"workflow": run.get("workflow_name") or data.get("workflowName") or "", "attempt": 1}
    if etype == "workflow_started":
        out["trigger"] = {"cli": "manual", "web": "manual", "trigger": "schedule"}.get(str(data.get("origin")), "manual")
    elif etype == "workflow_completed":
        out["duration_ms"] = int(data.get("duration_ms") or 0)
        outcome = (data.get("terminal_record") or {}).get("outcome")
        if outcome in ("succeeded", "failed"):
            out["outcome"] = outcome
    elif etype == "workflow_failed":
        rec = data.get("terminal_record") or {}
        first = next((n for n in rec.get("nodes") or [] if isinstance(n, dict)
                      and (n.get("id") or n.get("node_id")) == rec.get("first_failed_node")), {})
        fc = str(data.get("failure_class") or rec.get("failure_class") or first.get("failure_kind") or "unknown")
        out["failure_class"] = fc if fc in FAILURE_CLASSES else "unknown"
        if rec.get("first_failed_node"):
            out["failed_node"] = str(rec["first_failed_node"])
        if data.get("error") or rec.get("error"):
            out["summary"] = str(data.get("error") or rec.get("error"))[:2000]
        if data.get("duration_ms") is not None:
            out["duration_ms"] = int(data["duration_ms"])
    elif etype == "workflow_cancelled" and data.get("reason"):
        out["reason"] = str(data["reason"])[:2000]
    elif etype == "operator_paused":
        out["waiting_for"] = "other"
        who = (data.get("requested") or {}).get("by") or (data.get("requested") or {}).get("via")
        out["detail"] = "paused by an operator" + (f" ({who})" if isinstance(who, str) and who else "")
    elif etype == "wait_started":
        kind = str(data.get("kind") or data.get("event") or "")
        out["waiting_for"] = ("approval" if kind == "attention" else
                              "ci" if "check" in kind or kind.startswith("ci") else
                              "usage_limit" if "quota" in kind or "usage" in kind else "other")
        if kind:
            out["detail"] = f"wait: {kind}"[:2000]
    return out


def _time(etype: str, data: dict, created_at: str) -> str:
    timing = data.get("timing") or {}
    # Archon's durationMs counts from the invocation's start, not the attempt's (~25 ms later);
    # using the attempt start put a node's end after its successor's start.
    started = (data.get("invocation") or {}).get("startedAt") or timing.get("startedAt")
    if etype == "node_started" and started:
        return started
    if etype in ("node_completed", "node_failed") and started and timing.get("durationMs") is not None:
        return _plus_ms(started, int(timing["durationMs"]))
    return _iso(created_at)


def to_events(runs: dict[str, dict], rows: Iterable[dict], *, engine: str, product: str = "",
              graph_loader: GraphLoader = graph_from_source) -> tuple[list[Event], dict[str, int]]:
    """Map Archon event rows (oldest first) to factory events; returns (events, skipped counts)."""
    events: list[Event] = []
    skipped: dict[str, int] = {}
    for row in rows:
        etype = row["event_type"]
        ftype = TYPES.get(etype)
        run = runs.get(row["workflow_run_id"], {})
        if ftype is None:
            skipped[etype] = skipped.get(etype, 0) + 1
            continue
        try:
            data = json.loads(row.get("data") or "{}")
        except ValueError:
            data = {}
        run_id = row["workflow_run_id"]
        is_node = ftype.startswith("node.")
        payload = _node_data(etype, data, run) if is_node else _run_data(etype, data, run)
        subject = f"run/{run_id}/node/{payload['node']}" if is_node else f"run/{run_id}"
        span_seed = ((data.get("invocation") or {}).get("id") or row["id"]) if is_node else row["id"]
        ev: Event = {
            "specversion": "1.0",
            "id": f"archon:{row['id']}",
            "source": f"factory://{engine}/archon",
            "type": f"dev.factory.{ftype}",
            "subject": subject,
            "time": _time(etype, data, row["created_at"]),
            "datacontenttype": "application/json",
            "factoryengine": engine,
            "factoryrun": run_id,
            "traceparent": _traceparent(run_id, span_seed),
            "data": payload,
        }
        if product:
            ev["factoryproduct"] = product
        if run.get("parent_run_id"):
            ev["factoryparentrun"] = run["parent_run_id"]
        events.append(ev)
        if etype == "workflow_started":
            graph = graph_loader(run) if run else None
            if graph:
                events.append({**{k: v for k, v in ev.items() if k != "data"},
                               "id": f"archon:graph-{run_id}", "type": "dev.factory.graph.declared",
                               "traceparent": _traceparent(run_id, "graph" + run_id), "data": graph})
    return events, skipped


def _text(v: Any, n: int = 4000) -> str:
    return (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))[:n]


def ask_events(row: dict, *, engine: str, product: str = "") -> list[Event]:
    """`ask.opened` (and `ask.closed` once it closed) for one row of the asks table, joined
    with its item (`item_key`, `project_key`)."""
    try:
        ask = json.loads(row.get("ask") or "{}")
    except ValueError:
        ask = {}
    ask = ask if isinstance(ask, dict) else {}
    aid, run_id = str(row["id"]), str(row.get("run_id") or "")
    item = str(row.get("item_key") or row.get("item_id") or "")
    base: dict[str, Any] = {"ask_id": aid, "item": item}
    if row.get("project_key"):
        base["project"] = str(row["project_key"])[:300]
    if row.get("workflow_name"):
        base["workflow"] = str(row["workflow_name"])

    def env(kind: str, when: str, data: dict) -> Event:
        ev: Event = {
            "specversion": "1.0", "id": f"archon:ask-{kind}-{aid}", "source": f"factory://{engine}/archon",
            "type": f"dev.factory.ask.{kind}", "subject": f"item/{item}/ask/{aid}",
            "time": _iso(when) if when and "T" not in when else (when or _iso("1970-01-01 00:00:00")),
            "datacontenttype": "application/json", "factoryengine": engine, "data": data,
        }
        if run_id:
            ev["factoryrun"] = run_id
            ev["traceparent"] = _traceparent(run_id, "ask" + aid)
        if product:
            ev["factoryproduct"] = product
        return ev

    opened: dict[str, Any] = {**base, "question": _text(ask.get("question") or "(no question)"),
                              "options": []}
    if isinstance(row.get("position"), int):
        opened["position"] = row["position"]
    if ask.get("context"):
        opened["context"] = _text(ask["context"])
    for o in ask.get("options") or []:
        if isinstance(o, dict) and o.get("id"):
            opened["options"].append({"id": str(o["id"])[:200],
                                      **{k: _text(o[k]) for k in ("does", "cost") if o.get(k)}})
    rec = ask.get("recommendation")
    if isinstance(rec, dict):
        opened["recommendation"] = {"option": rec.get("option") if isinstance(rec.get("option"), str) else None,
                                    **({"why": _text(rec["why"])} if rec.get("why") else {})}
    arts = [a.get("path") for a in ask.get("artifacts") or [] if isinstance(a, dict) and a.get("path")]
    if arts:
        opened["artifacts"] = [str(a)[:500] for a in arts]
    out = [env("opened", str(row.get("created_at") or ""), opened)]
    if row.get("closed_as"):
        closed: dict[str, Any] = {**base, "closed_as": row["closed_as"] if row["closed_as"] in
                                  ("answered", "withdrawn", "replaced") else "other"}
        try:
            ans = json.loads(row.get("answer") or "null")
        except ValueError:
            ans = row.get("answer")
        if isinstance(ans, dict):
            if isinstance(ans.get("decision"), str):
                closed["option"] = ans["decision"][:200]
            if ans.get("text"):
                closed["answer"] = _text(ans["text"])
            elif ans.get("decisions"):
                closed["answer"] = _text(ans["decisions"])
        elif ans:
            closed["answer"] = _text(ans)
        if row.get("closed_via"):
            closed["via"] = str(row["closed_via"])[:100]
        if row.get("closed_by_declared"):
            closed["by"] = str(row["closed_by_declared"])[:200]
        out.append(env("closed", str(row.get("closed_at") or row.get("created_at") or ""), closed))
    return out


class ArchonEngine:
    """Reads Archon's database read-only. The cursor is `o:<event_order>` on Archon 0.20 (events
    and archive), else the events table's rowid (the old pin)."""

    def __init__(self, db: str, engine: str, product: str = "", slots: int = 1,
                 pin: str = "", graph_loader: GraphLoader | None = None, app_dir: str = "",
                 archon_home: str = "", archon_bin: str = "archon", asks_every_s: float = 30.0) -> None:
        self.db = Path(os.path.expanduser(db))
        self.engine, self.product, self.slots, self.pin = engine, product, slots, pin
        self.app_dir = Path(os.path.expanduser(app_dir)) if app_dir else None
        self.home = Path(os.path.expanduser(archon_home)) if archon_home else self.db.parent
        self.archon_bin, self.asks_every_s = archon_bin, asks_every_s
        roots = [self.app_dir / ".archon"] if self.app_dir else []    # never the whole checkout
        self.graph_loader = graph_loader or (lambda run: graph_from_source(run, roots))
        self._asks_seen: dict[str, str] = {}      # ask id -> closed_as ("" while open)
        self._asks_at = 0.0
        self._version: str | None = None

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        return con

    @staticmethod
    def _tables(con: sqlite3.Connection) -> set[str]:
        return {r[0] for r in con.execute("select name from sqlite_master where type='table'")}

    @staticmethod
    def _has_order(con: sqlite3.Connection) -> bool:
        return any(r[1] == "event_order" for r in con.execute(f"pragma table_info('{EVENTS}')"))

    def events_since(self, cursor: str, *, limit: int = 500) -> tuple[list[Event], str]:
        if not self.db.exists():
            return [], cursor
        with self._connect() as con:
            tables = self._tables(con)
            if self._has_order(con):
                after = int(cursor[2:]) if cursor.startswith("o:") and cursor[2:].isdigit() else 0
                cols = "id, workflow_run_id, event_order, event_type, data, created_at"
                src = f"select {cols} from {EVENTS} where event_order > ?"
                args: list[Any] = [after]
                if ARCHIVE in tables:
                    src += f" union all select {cols} from {ARCHIVE} where event_order > ?"
                    args.append(after)
                rows = [dict(r) for r in con.execute(
                    f"select * from ({src}) order by event_order limit ?", (*args, limit))]
                new_cursor = f"o:{rows[-1]['event_order']}" if rows else f"o:{after}"
            else:
                after = int(cursor) if cursor.isdigit() else 0
                rows = [dict(r) for r in con.execute(
                    f"select rowid as _rowid, * from {EVENTS} where rowid > ? order by rowid limit ?", (after, limit))]
                new_cursor = str(rows[-1]["_rowid"]) if rows else str(after)
            runs: dict[str, dict] = {}
            if rows:
                ids = sorted({r["workflow_run_id"] for r in rows})
                marks = ",".join("?" * len(ids))
                runs = {r["id"]: dict(r) for r in con.execute(f"select * from {RUNS} where id in ({marks})", ids)}
            asks = self._ask_changes(con, tables)
        events, _ = to_events(runs, rows, engine=self.engine, product=self.product, graph_loader=self.graph_loader)
        return events + asks, new_cursor

    def _ask_changes(self, con: sqlite3.Connection, tables: set[str], *, force: bool = False) -> list[Event]:
        """Asks opened or closed since the last look (at most every `asks_every_s`)."""
        now = time.monotonic()
        if ASKS not in tables or (not force and self._asks_at and now - self._asks_at < self.asks_every_s):
            return []
        self._asks_at = now
        join = f"left join {ITEMS} i on i.id = a.item_id" if ITEMS in tables else ""
        cols = "a.*, i.key as item_key, i.project_key as project_key" if join else "a.*"
        rows = [dict(r) for r in con.execute(
            f"select {cols} from {ASKS} a {join} where a.closed_at is null "
            f"or a.created_at >= datetime('now', '-{ASK_DAYS} days') order by a.created_at, a.position")]
        out: list[Event] = []
        for r in rows:
            state = r.get("closed_as") or ""
            if self._asks_seen.get(str(r["id"])) == state:
                continue
            evs = ask_events(r, engine=self.engine, product=self.product)
            # an ask first seen already closed sends both; one seen open earlier sends the close
            out += evs if str(r["id"]) not in self._asks_seen else evs[1:]
            self._asks_seen[str(r["id"])] = state
        return out

    def _archon_version(self) -> str:
        if self._version is None:
            try:
                out = subprocess.run([self.archon_bin, "--version"], capture_output=True, text=True,
                                     timeout=10).stdout
                m = re.search(r"\bv?(\d+\.\d+\.\d+[\w.-]*)", out)
                self._version = m.group(1) if m else ""
            except (OSError, subprocess.SubprocessError):
                self._version = ""
        return self._version

    def _pack(self) -> str:
        for receipt in sorted((self.home / "plugins" / "installed").glob("*/*/receipt.json")):
            try:
                r = json.loads(receipt.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if "software-factory" in str(r.get("id", "")):
                return f"{r['id']}@{r.get('tag') or str(r.get('commit', ''))[:8]}"[:200]
        return ""

    def _base_branch(self) -> str:
        if self.app_dir is None:
            return ""
        try:
            cfg = yaml.safe_load((self.app_dir / ".archon" / "config.yaml").read_text(encoding="utf-8")) or {}
            base = str(((cfg.get("worktree") or {}).get("baseBranch")) or "")
        except (OSError, yaml.YAMLError, AttributeError):
            base = ""
        if not base:                                    # before V4: the old template's file
            try:
                base = (self.app_dir / ".factory" / "base_branch").read_text(encoding="utf-8").strip()
            except OSError:
                base = ""
        return base[:200]

    def heartbeat(self) -> Event:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        busy = held_items = asks_open = 0
        halted = paused = False
        if self.db.exists():
            with self._connect() as con:
                tables = self._tables(con)
                busy = con.execute(f"select count(*) from {RUNS} where status in ('running','pending','paused')").fetchone()[0]
                if INSTALL_HOLD in tables:
                    halted = con.execute(f"select count(*) from {INSTALL_HOLD}").fetchone()[0] > 0
                if HOLDS in tables:
                    paused = con.execute(f"select count(*) from {HOLDS} where scope = 'project'").fetchone()[0] > 0
                    held_items = con.execute(f"select count(*) from {HOLDS} where scope = 'item'").fetchone()[0]
                if ASKS in tables:
                    asks_open = con.execute(f"select count(*) from {ASKS} where closed_at is null").fetchone()[0]
        if self.app_dir is not None:                    # the old template's STOP / PAUSE files
            halted = halted or (self.app_dir / ".factory" / "STOP").exists()
            paused = paused or (self.app_dir / ".factory" / "PAUSE").exists()
        data: dict[str, Any] = {"slots": {"total": self.slots, "busy": int(busy)}, "halted": halted, "paused": paused,
                                "held_items": int(held_items), "asks_open": int(asks_open)}
        if self.pin:
            data["archon_pin"] = self.pin
        version, pack = self._archon_version(), self._pack()
        if version:
            data["archon_version"] = version[:40]
        if pack:
            data["pack"] = pack
        if self.product:
            data["product"] = self.product
        base = self._base_branch()
        if base:
            data["base_branch"] = base
        return {
            "specversion": "1.0", "id": f"bridge:{self.engine}:{now}", "source": f"factory://{self.engine}/bridge",
            "type": "dev.factory.engine.heartbeat", "subject": f"engine/{self.engine}", "time": now,
            "datacontenttype": "application/json", "factoryengine": self.engine, "data": data,
        }


@register("engine", "archon")
def make(db: str = "~/.archon/archon.db", engine: str = "", product: str = "", slots: int = 1,
         pin: str = "", app_dir: str = "", archon_home: str = "", archon_bin: str = "archon",
         asks_every_s: float = 30.0, **_ignored) -> ArchonEngine:
    return ArchonEngine(db=db, engine=engine or os.uname().nodename.split(".")[0], product=product,
                        slots=int(slots), pin=pin, app_dir=app_dir, archon_home=archon_home,
                        archon_bin=archon_bin, asks_every_s=float(asks_every_s))
