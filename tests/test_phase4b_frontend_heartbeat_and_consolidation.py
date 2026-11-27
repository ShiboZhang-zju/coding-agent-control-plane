"""Phase 4B verification suite: ES Modules MIME guard, throttled heartbeats,
legacy read-only fallback, shared Dashboard write DB, and verdict isolation.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import urllib.request
from pathlib import Path

import pytest

from adapters.base import ArtifactAssertion, DispatchPolicy, TaskState, Verdict
from adapters.mock_cli import MockCLIAdapter, MockJobOutcome
from controlplane.plane import ControlPlane
from controlplane.project_service import ProjectService
from controlplane.runtime import ControlPlaneRuntime, RuntimeConfig
from controlplane.store import TaskStore
from dashboard.api import _CONTENT_TYPES, DashboardApp, make_server
from dashboard.chat import ChatBridge
from dashboard.ledger import ReadOnlyLedger
from dashboard.projections import overview, runtime_liveness
from ld.goal_store import LDGoalStore

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "dashboard" / "static"

pytestmark = pytest.mark.phase_hardening


class _Clock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.mono = 100.0
        self.wall = start

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds

    def monotonic(self) -> float:
        return self.mono

    def wall_clock(self) -> float:
        return self.wall


def _make_server_thread(ledger_path: Path, **kwargs):
    server = make_server(ledger_path, host="127.0.0.1", port=0, **kwargs)
    port = server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


# --------------------------------------------------------------------------- #
# 1. Windows ES Modules MIME guard & static asset structure
# --------------------------------------------------------------------------- #
def test_js_and_mjs_mime_types_are_explicitly_application_javascript(tmp_path: Path):
    assert _CONTENT_TYPES[".js"] == "application/javascript; charset=utf-8"
    assert _CONTENT_TYPES[".mjs"] == "application/javascript; charset=utf-8"

    ledger = tmp_path / "mime.db"
    store = TaskStore(ledger)
    store.close()

    server, thread, base = _make_server_thread(ledger)
    try:
        for asset in (
            "/app.js",
            "/state.js",
            "/api.js",
            "/dom.js",
            "/runtime_status.js",
            "/projects.js",
            "/handling_modal.js",
            "/chat.js",
            "/i18n.js",
        ):
            with urllib.request.urlopen(base + asset, timeout=10) as resp:
                assert resp.status == 200
                ctype = resp.headers.get("Content-Type", "")
                assert ctype == "application/javascript; charset=utf-8", (
                    f"{asset} served wrong Content-Type: {ctype!r}"
                )
        with urllib.request.urlopen(base + "/", timeout=10) as resp:
            html = resp.read().decode("utf-8")
        assert '<script type="module" src="/app.js"></script>' in html
        assert "onclick=" not in html
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_es_modules_have_no_inline_onclick_or_unsafe_innerhtml():
    expected_modules = {
        "app.js",
        "state.js",
        "api.js",
        "dom.js",
        "runtime_status.js",
        "projects.js",
        "handling_modal.js",
        "chat.js",
    }
    present = {p.name for p in STATIC_DIR.glob("*.js")}
    assert expected_modules.issubset(present), (
        f"missing ES modules: {expected_modules - present}"
    )

    inner_html_uses = []
    for js_path in sorted(STATIC_DIR.glob("*.js")):
        text = js_path.read_text(encoding="utf-8")
        assert "onclick=" not in text.lower(), f"inline onclick found in {js_path.name}"
        for raw in text.splitlines():
            stripped = raw.strip()
            if stripped.startswith(("//", "/*", "*")):
                continue
            if "innerHTML" in stripped:
                inner_html_uses.append((js_path.name, stripped))
    assert inner_html_uses == [("dom.js", 'node.innerHTML = "";')]


# --------------------------------------------------------------------------- #
# 2. Throttled runtime_heartbeats writing & alive/stale/unknown projection
# --------------------------------------------------------------------------- #
def test_runtime_heartbeat_throttling_and_projection_states(tmp_path: Path):
    ledger = tmp_path / "hb.db"
    store = TaskStore(ledger)
    clock = _Clock(start=1_750_000_000.0)
    try:
        adapter = MockCLIAdapter(auto_settle=True)
        plane = ControlPlane(adapter, store)

        class _FakeCoord:
            model = object()

        class _FakeGoalRunner:
            coordinator = _FakeCoord()

            def advance_due(self):
                return {"ok": True, "checked": 0, "advanced": [], "waiting": [],
                        "skipped": [], "failures": []}

            def status(self):
                return {}

        rt = ControlPlaneRuntime(
            plane,
            RuntimeConfig(
                dispatch_interval_s=0.1,
                known_refresh_interval_s=0.1,
                orphan_scan_interval_s=10.0,
                heartbeat_interval_s=5.0,
            ),
            owner="rt-p4b",
            goal_runner=_FakeGoalRunner(),
            monotonic=clock.monotonic,
            wall_clock=clock.wall_clock,
        )

        # Startup prepare() writes the initial heartbeat immediately.
        rt.prepare()
        assert rt._heartbeat_writes == 1
        rows = store.list_runtime_heartbeats()
        assert len(rows) == 1
        assert rows[0]["component_id"] == "runtime:rt-p4b"
        assert rows[0]["pid"] == os.getpid()
        assert rows[0]["mode"] == "runtime+goals"
        assert rows[0]["model_configured"] is True
        first_tick = rows[0]["last_tick_at"]

        # Rapid ticks within heartbeat_interval_s MUST be throttled (no WAL write).
        clock.advance(1.0)
        rt.run_due()
        clock.advance(1.5)
        rt.run_due()
        assert rt._heartbeat_writes == 1
        assert store.list_runtime_heartbeats()[0]["last_tick_at"] == first_tick

        # Once interval elapses, next run_due() writes a fresh heartbeat.
        clock.advance(3.0)  # total elapsed = 5.5s >= 5.0s
        rt.run_due()
        assert rt._heartbeat_writes == 2
        second_tick = store.list_runtime_heartbeats()[0]["last_tick_at"]
        assert second_tick > first_tick

        # Projection: alive when within stale threshold, stale when past threshold.
        ro = ReadOnlyLedger(ledger)
        with ro.session() as session:
            alive_view = runtime_liveness(
                session, now=second_tick + 4.0, stale_after_s=30.0
            )
            assert alive_view["status"] == "alive"
            assert alive_view["goal_runner_status"] == "alive"
            assert alive_view["decision_model_runtime_status"] == "configured"
            assert alive_view["age_s"] == 4.0
            assert alive_view["has_heartbeats_table"] is True

            stale_view = runtime_liveness(
                session, now=second_tick + 45.0, stale_after_s=30.0
            )
            assert stale_view["status"] == "stale"
            assert stale_view["goal_runner_status"] == "stale"
            assert stale_view["age_s"] == 45.0

        # /api/health and /api/overview expose the honest runtime projection.
        app = DashboardApp(ledger)
        status, health = app.handle("GET", "/api/health")
        assert status == 200
        assert health["runtime"]["has_heartbeats_table"] is True
        assert health["runtime"]["component_count"] == 1

        status, ov = app.handle("GET", "/api/overview")
        assert status == 200
        assert "runtime" in ov
        assert ov["runtime"]["component_count"] == 1
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# 3. Legacy DB without runtime_heartbeats opened read_only=True degrades safely
# --------------------------------------------------------------------------- #
def test_legacy_db_missing_heartbeats_table_degrades_to_unknown_in_readonly(tmp_path: Path):
    ledger = tmp_path / "legacy.db"
    store = TaskStore(ledger)
    store.register_project("legacy-proj", str(tmp_path / "repo"), default_adapter="mock-cli")
    # Simulate a pre-Phase-4B database by dropping runtime_heartbeats.
    with store.transaction() as conn:
        conn.execute("DROP TABLE IF EXISTS runtime_heartbeats")
    store.close()

    # ReadOnlyLedger MUST NOT create tables or raise `no such table`.
    ro = ReadOnlyLedger(ledger)
    with ro.session() as session:
        assert "runtime_heartbeats" not in session.store.schema_tables()
        assert session.store.list_runtime_heartbeats() == []
        rt = runtime_liveness(session)
        assert rt["status"] == "unknown"
        assert rt["goal_runner_status"] == "unknown"
        assert rt["has_heartbeats_table"] is False
        ov = overview(session)
        assert ov["runtime"]["status"] == "unknown"
        assert ov["runtime"]["has_heartbeats_table"] is False

    app = DashboardApp(ledger)
    status, health = app.handle("GET", "/api/health")
    assert status == 200
    assert health["status"] == "ok"
    assert health["runtime"]["status"] == "unknown"
    assert health["ledger"]["has_heartbeats_table"] is False

    # Re-verify the read-only path never created the table behind our back.
    check_store = TaskStore(ledger, read_only=True)
    try:
        assert "runtime_heartbeats" not in check_store.schema_tables()
    finally:
        check_store.close()


# --------------------------------------------------------------------------- #
# 4. Heartbeat NEVER alters WorkItem verdict or state truth
# --------------------------------------------------------------------------- #
def test_alive_heartbeat_never_alters_rejected_or_inconclusive_verdict(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "p4b@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Phase4B"], check=True)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "seed"], check=True)
    ledger = tmp_path / "truth.db"
    store = TaskStore(ledger)
    try:
        adapter = MockCLIAdapter(
            handler=lambda _req: MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={},
                summary="did nothing",
            ),
            auto_settle=True,
        )
        plane = ControlPlane(
            adapter, store,
            policy=DispatchPolicy(mode="agent", isolation="none"),
            require_registered_projects=True,
        )
        proj = plane.register_project("truth-proj", str(repo), default_adapter="mock-cli")
        svc = ProjectService(plane)

        # Submit a task with an unsatisfied file assertion -> REJECTED
        sub_rej = svc.submit_project_task(
            proj["id"],
            "must create missing.txt",
            assertions=[ArtifactAssertion(kind="file_exists", target="missing.txt")],
            idempotency_key="hb-truth-rejected",
        )
        # Submit a task with no assertions -> INCONCLUSIVE
        sub_inc = svc.submit_project_task(
            proj["id"],
            "no assertions task",
            assertions=[],
            idempotency_key="hb-truth-inconclusive",
        )

        rt = ControlPlaneRuntime(
            plane,
            RuntimeConfig(heartbeat_interval_s=0.1),
            owner="rt-truth",
        )
        rt.run_due(force=True)

        rec_rej = store.get(sub_rej["task_id"])
        rec_inc = store.get(sub_inc["task_id"])
        assert rec_rej["verdict"] == Verdict.REJECTED.value
        assert rec_inc["verdict"] == Verdict.INCONCLUSIVE.value

        # Even with a fresh alive runtime heartbeat, Dashboard projections MUST
        # report exact rejected / inconclusive verdicts untouched.
        app = DashboardApp(ledger)
        _, ov = app.handle("GET", "/api/overview")
        assert ov["runtime"]["status"] == "alive"
        assert ov["totals"]["rejected"] == 1
        assert ov["totals"]["inconclusive"] == 1

        _, detail = app.handle("GET", f"/api/projects/{proj['id']}")
        verdicts = {t["task_id"]: t["verdict"] for t in detail["tasks"]}
        assert verdicts[sub_rej["task_id"]] == Verdict.REJECTED.value
        assert verdicts[sub_inc["task_id"]] == Verdict.INCONCLUSIVE.value
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# 5. Dashboard write path shares ONE Database; ReadOnlyLedger stays isolated RO
# --------------------------------------------------------------------------- #
def test_dashboard_write_path_shares_single_database_and_readonly_stays_isolated(tmp_path: Path):
    ledger = tmp_path / "shared_dash.db"
    store = TaskStore(ledger)
    proj = store.register_project("dash-proj", str(tmp_path / "repo"), default_adapter="mock-cli")
    store.close()

    bridge = ChatBridge(ledger)
    bridge.prepare()

    with bridge._chat_session() as (chat, chats, rw_store):  # noqa: SLF001
        goals = chat._goals  # noqa: SLF001
        assert rw_store.db is goals.db, "TaskStore and LDGoalStore must share one Database"
        assert rw_store.db is chats.db, "TaskStore and LDChatStore must share one Database"
        assert rw_store.read_only is False
        assert goals.read_only is False

    # ReadOnlyLedger uses an independent read_only=True Database shared between
    # its TaskStore and LDGoalStore, and SQLite rejects any write attempt.
    ro = ReadOnlyLedger(ledger)
    with ro.session() as session:
        assert session.store.read_only is True
        assert session.store.db.read_only is True
        assert session.goals is not None
        assert session.goals.db is session.store.db
        assert session.goals.read_only is True
        with pytest.raises(sqlite3.OperationalError):
            session.store._conn.execute(  # noqa: SLF001
                "INSERT INTO runtime_heartbeats (component_id, last_tick_at, updated_at) "
                "VALUES ('evil', 1.0, 1.0)"
            )
