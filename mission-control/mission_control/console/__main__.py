"""Run the console.

    # factory-1 (systemd unit factory-console): unix socket, Firestore, peer identity
    python -m mission_control.console --uds /run/factory-console/sock --project P

    # a laptop: loopback TCP, in-memory demo data, a dev operator name
    python -m mission_control.console --port 8080 --demo --dev-operator me
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
from datetime import datetime, timedelta, timezone

import uvicorn

from mission_control import registry
from mission_control.console.app import create_app
from mission_control.console.peercred import PeerCredH11


def _seed(store) -> None:
    """Example rows for a local run, clearly marked as demo data on the page."""
    now = datetime.now(timezone.utc)
    def t(s):
        return (now - timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    store.upsert("engines", "factory-1", {"engine": "factory-1", "last_heartbeat": t(20), "halted": False})
    store.upsert("agents", "compliance-1-local", {"agent_id": "compliance-1-local", "state": "idle", "kind": "compliance",
                 "model": "claude-haiku-5-5", "last_heartbeat": t(35), "products": ["file-to-markdown-convertor"]})
    store.upsert("deployments", "compliance@local", {"deployment": "compliance@local", "state": "running",
                 "digest": "sha256:d566817f18438c724c5f", "last_action": "deployment.apply", "last_ok": True})
    store.upsert("hosts", "local", {"host": "local", "kind": "local", "state": "healthy", "last_heartbeat": t(25),
                 "health": {"state": "healthy", "docker": "27.5.1", "cpus": 4, "load1": 0.31, "mem_total_mb": 16008,
                            "mem_used_pct": 41.2, "disk_total_gb": 48.4, "disk_used_pct": 62.0, "containers": 1}})
    store.update("deployments", "compliance@local", lambda d: {**d, "desired": {"component": "compliance", "host": "local",
                 "replicas": 1, "digest": "sha256:" + "d5" * 32, "products": ["file-to-markdown-convertor"]},
                 "digests": [{"digest": "sha256:" + "d5" * 32, "at": t(400)}, {"digest": "sha256:" + "a8" * 32, "at": t(90000)}],
                 "digest": "sha256:" + "d5" * 32})
    store.upsert("commands", "demo-1", {"command_id": "demo-1", "action": "deployment.restart",
                 "target": "compliance@local", "who": "demo", "reason": "example", "status": "succeeded",
                 "issued_at": t(300)})
    for i, (typ, subj) in enumerate([("agent.heartbeat", "agent/compliance-1-local"),
                                     ("compliance.reported", "change/codehost:github/demo#3"),
                                     ("engine.heartbeat", "engine/factory-1")]):
        store.upsert("events", f"demo:{i}", {"type": f"dev.factory.{typ}", "subject": subj,
                     "factoryengine": "factory-1", "received_at": t(60 * (i + 1)), "time": t(60 * (i + 1))})
    _seed_git(store, t)


def _seed_git(store, t) -> None:
    """Git data the way production makes it: the poller over a fake repository, its events
    projected straight into the store."""
    from mission_control.adapters.git.fake import FakeGitActivity
    from mission_control.deployspec import ROOT
    from mission_control.poller import Poller
    from mission_control.ports import GitCheck, GitIssue, GitPull
    from mission_control.projections import project

    class Projector:
        def publish(self, topic, event, *, ordering_key=""):
            project(event, store)
            return event["id"]

    repo, z = "shdmitry2000/file-to-markdown-convertor", lambda s: t(s)[:19] + "Z"
    git = FakeGitActivity()
    git.set_branch(repo, "main", "a1" * 20)
    git.set_branch(repo, "factory/issue-14", "b2" * 20)
    git.put_pull(repo, GitPull(3, "Add PDF table extraction", "open", "b2" * 20, "main", "factory-bot",
                               created_at=z(7200), updated_at=z(600)))
    git.put_pull(repo, GitPull(5, "Docs: usage examples", "open", "c3" * 20, "develop", "factory-bot",
                               created_at=z(3600), updated_at=z(1200)))
    git.set_checks(repo, "b2" * 20, [GitCheck("1", "test", "completed", "success", completed_at=z(500)),
                                     GitCheck("2", "lint", "completed", "failure", completed_at=z(480))])
    git.put_issue(repo, GitIssue(14, "Tables in PDFs lose their columns", "open", ("bug", "factory"), created_at=z(86400)))
    git.put_issue(repo, GitIssue(16, "PPTX speaker notes", "open", ("factory",), created_at=z(90)))
    git.put_issue(repo, GitIssue(17, "Plan without acceptance criteria?", "open", ("factory",), created_at=z(1500)))
    git.put_issue(repo, GitIssue(18, "Handle password-protected PDFs", "open", (), created_at=z(2400)))
    Poller(git, Projector(), store, products_dir=ROOT / "products", engine="factory-1").step()
    # runs as the engine's bridge reports them: #14 building, #17 waiting for an approval
    from mission_control.poller import work_item_id
    p = "file-to-markdown-convertor"
    store.upsert("runs", "demo-run-14", {"run": "demo-run-14", "workflow": "sf-build", "product": p, "status": "running",
                 "work_item": work_item_id("github", repo, 14), "started_at": t(780), "last_event_at": t(15)})
    store.upsert("nodes", "demo-run-14:build", {"run": "demo-run-14", "node": "build", "status": "running",
                 "agent": "builder", "started_at": t(520)})
    store.upsert("runs", "demo-run-17", {"run": "demo-run-17", "workflow": "sf-plan", "product": p, "status": "paused",
                 "waiting_for": "approval", "work_item": work_item_id("github", repo, 17), "started_at": t(1400),
                 "last_event_at": t(1100)})
    store.upsert("runs", "demo-run-12", {"run": "demo-run-12", "workflow": "sf-build", "product": p, "status": "completed",
                 "started_at": t(5400), "ended_at": t(2700), "duration_ms": 2700000})
    store.update("engines", "factory-1", lambda d: {**d, "slots": {"total": 2, "busy": 1}})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m mission_control.console")
    ap.add_argument("--uds", default="", help="unix socket path (production)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--store", choices=["memory", "firestore"], default="")
    ap.add_argument("--project", default=os.environ.get("GCP_PROJECT", ""))
    ap.add_argument("--engine", default=os.environ.get("MC_ENGINE") or socket.gethostname().split(".")[0].lower())
    ap.add_argument("--archon-url", default="http://localhost:3090/")
    ap.add_argument("--dev-operator", default="", help="local TCP runs only: let this name in")
    ap.add_argument("--demo", action="store_true", help="in-memory store with example rows")
    ap.add_argument("--read-only", action="store_true", help="no command bus: buttons are hidden")
    ap.add_argument("--commands-topic", default="factory-commands")
    o = ap.parse_args(argv)

    kind = o.store or ("memory" if o.demo else "firestore")
    if kind == "firestore" and not o.project:
        print("--project (or GCP_PROJECT) is required for the firestore store", file=sys.stderr)
        return 2
    store = registry.get("store", kind)(**({"project": o.project} if kind == "firestore" else {}))
    if o.demo:
        _seed(store)
    if o.uds and o.dev_operator:
        print("--dev-operator is for local TCP runs only; the socket uses peer identity", file=sys.stderr)
        return 2
    if not o.uds and o.host not in ("127.0.0.1", "localhost", "::1"):
        print("refusing to listen on a non-loopback address; production uses --uds", file=sys.stderr)
        return 2

    bus = None
    if kind == "firestore" and not o.read_only:
        bus = registry.get("bus", "pubsub")(project=o.project)
    from mission_control.deployspec import ROOT
    prompts = registry.get("prompts", "files")(root=str(ROOT / "prompts"))
    app = create_app(store, dev_operator=o.dev_operator, archon_url=o.archon_url, engine=o.engine, demo=o.demo,
                     bus=bus, commands_topic=o.commands_topic, prompts=prompts)
    config = uvicorn.Config(app, http=PeerCredH11, log_level="info", access_log=False,
                            proxy_headers=False, server_header=False)
    server = uvicorn.Server(config)
    if o.uds:
        try:
            os.unlink(o.uds)
        except FileNotFoundError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(o.uds)
        # Anyone local may connect; the app admits only root and factory-operators (SO_PEERCRED).
        os.chmod(o.uds, 0o666)
        server.run(sockets=[sock])
    else:
        config.host, config.port = o.host, o.port
        server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
