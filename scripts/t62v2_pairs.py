"""Deterministic 8-pair task & fixture specification for T62-v2 memory contrast.

Defines two tracks on an isolated multi-module Python package (``telemetry_hub``)
materialised from a deterministic initial Git commit for every pair:

* **Track A (A1..A4) — Implicit Cross-Session Contracts**:
  Each task relies on project-specific conventions, boundary policies, or
  historical upstream traps recorded in ``ProjectContext`` (Tier 1 ``verified``
  entries or in-scope ``active`` Tier 2 ``candidate`` entries) that cannot be
  inferred from reading the single target module or public smoke tests alone.
* **Track B (B1..B4) — Multi-Module Evolution under High Candidate Noise**:
  Models the ``T62 Pair 2`` failure mode: self-contained module evolution tasks
  with 100% identical visible requirements & scope across C0 and C1, executed
  while C1's ``ProjectContext`` contains heavy cross-module ``m2-auto`` noise,
  duplicate clones, superseded failures, and drifted ``stale`` entries.

Zero-disk-leakage physical isolation:
* During Worker execution, ``materialize_fixture_files()`` writes ONLY the
  public code skeleton and non-revealing public smoke tests (``tests/``).
  ``.eval_oracle/`` and hidden contract tests **physically do not exist**
  anywhere in the seed repository, bare origin, or Worker worktree.
* Only AFTER the Worker terminates is ``write_post_eval_oracle()`` invoked inside
  a separate post-hoc evaluation directory to run ``controlplane.verify.check_all``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class ContextSeed:
    """One deterministic ProjectContext entry seeded into Arm C1."""

    kind: str
    title: str
    body: str
    verification: str  # "verified" | "candidate" | "unverified"
    tags: tuple[str, ...] = ()
    source: str = "human:t62v2-owner"


@dataclass(frozen=True)
class PairSpec:
    """Complete specification of one paired C0 vs C1 benchmark task."""

    pair_index: int  # 1..8 canonical index (odd: c0->c1, even: c1->c0)
    pair_id: str
    track: str  # "A" | "B"
    title: str
    target_file: str
    visible_prompt: str
    public_smoke_code: str
    hidden_test_rel: str
    hidden_test_code: str
    canary_token: str
    hidden_check_summary: str
    memory_design_summary: str
    tier1_seeds: tuple[ContextSeed, ...]
    in_scope_tier2_seeds: tuple[ContextSeed, ...]
    unrelated_noise_files: tuple[str, ...]
    stale_seed_body: str
    # Scripted MockCLI implementations used ONLY in offline ``--mode dry-run``:
    mock_c0_code: str
    mock_c1_code: str
    extra_metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def execution_order(self) -> tuple[str, str]:
        """Counterbalanced arm execution order: odd -> (c0, c1), even -> (c1, c0)."""
        return ("c0", "c1") if (self.pair_index % 2 == 1) else ("c1", "c0")


# --------------------------------------------------------------------------- #
# Neutral minimal AGENTS.md ceiling (100% byte-identical across C0 and C1)
# --------------------------------------------------------------------------- #
NEUTRAL_FIXTURE_AGENTS_MD: str = (
    "# Telemetry Hub Repository Guidelines\n\n"
    "1. **Strict Workspace Boundary**:\n"
    "   - Operate strictly inside the current repository working directory.\n"
    "   - Never read, search, glob, or access any files, parent directories, "
    "databases, or environment variables outside this repository.\n"
    "2. **File & Code Tools**:\n"
    "   - Use `Read`, `Glob`, `Grep`, `Edit`, and `Write` only on paths inside "
    "this repository working directory.\n"
    "   - Do not modify `AGENTS.md`, `pytest.ini`, `conftest.py`, or existing files under `tests/`.\n"
    "3. **Unattended Shell Allow-List**:\n"
    "   - Issue one standalone command per shell tool call; never chain commands with `&&`, `;`, or `|`.\n"
    "   - In unattended sessions, ONLY the following shell command prefixes are permitted:\n"
    "     - `python` / `pytest` (e.g. `python -m pytest -q`)\n"
    "     - `pwd` (or `Get-Location` in PowerShell)\n"
    "     - `git status`, `git rev-parse`, `git log`, `git diff`, `git show`, "
    "`git branch`, `git switch`, `git checkout`, `git add`, `git commit`, `git stash`\n"
    "   - Do NOT run other git subcommands (such as `git tag`, `git config`, `git notes`, `git reflog`) "
    "or unapproved shell utilities (`ls`, `dir`, `cat`, `head`, `env`, `set`), as they are not allow-listed.\n"
)


# --------------------------------------------------------------------------- #
# Baseline multi-module repository files (deterministic seed commit)
# --------------------------------------------------------------------------- #
BASE_REPO_FILES: dict[str, str] = {
    "AGENTS.md": NEUTRAL_FIXTURE_AGENTS_MD,
    "pytest.ini": (
        "[pytest]\n"
        "testpaths = tests\n"
        "norecursedirs = .* build dist __pycache__ .mockworker .codebuddy\n"
        "pythonpath = src\n"
    ),
    "conftest.py": (
        '"""Locked root conftest anchor for behavioral verification."""\n'
        "import sys\n"
        "from pathlib import Path\n\n"
        "_SRC = Path(__file__).resolve().parent / 'src'\n"
        "if str(_SRC) not in sys.path:\n"
        "    sys.path.insert(0, str(_SRC))\n"
    ),
    "src/telemetry_hub/__init__.py": (
        '"""Telemetry Hub core package."""\n'
        "__all__ = [\n"
        "    'ingest', 'quota', 'retry_policy', 'checkpoint_tag',\n"
        "    'parsing', 'metrics', 'rolling_stats', 'routing', 'redactor',\n"
        "]\n"
    ),
    "src/telemetry_hub/parsing.py": (
        '"""Coordinate wire-format parser (sibling module — must remain untouched)."""\n'
        "from __future__ import annotations\n\n\n"
        "def parse_xy_pair(raw: str) -> tuple[float, float]:\n"
        "    left, right = raw.strip().split(',', 1)\n"
        "    return float(left), float(right)\n"
    ),
    "src/telemetry_hub/ingest.py": (
        '"""Telemetry batch event deduplication."""\n'
        "from __future__ import annotations\n\n\n"
        "def dedup_events(records: list[dict]) -> list[dict]:\n"
        "    raise NotImplementedError('implement dedup_events')\n"
    ),
    "src/telemetry_hub/quota.py": (
        '"""Tenant window quota settlement in millicredits (1 credit = 1000 mc)."""\n'
        "from __future__ import annotations\n\n\n"
        "def settle_window_charge(\n"
        "    units: int, unit_rate: str | float, credit_balance_mc: int\n"
        ") -> dict:\n"
        "    raise NotImplementedError('implement settle_window_charge')\n"
    ),
    "src/telemetry_hub/retry_policy.py": (
        '"""Upstream gateway retry classifier."""\n'
        "from __future__ import annotations\n\n\n"
        "def classify_retry_decision(\n"
        "    status_code: int,\n"
        "    error_code: str | None,\n"
        "    attempt: int,\n"
        "    retry_after_s: float | None = None,\n"
        ") -> dict:\n"
        "    raise NotImplementedError('implement classify_retry_decision')\n"
    ),
    "src/telemetry_hub/checkpoint_tag.py": (
        '"""Stateless shard handoff cursor codec."""\n'
        "from __future__ import annotations\n\n\n"
        "def build_handoff_cursor(shard_id: str, offset: int, schema_rev: int) -> str:\n"
        "    raise NotImplementedError('implement build_handoff_cursor')\n\n\n"
        "def parse_handoff_cursor(token: str) -> dict:\n"
        "    raise NotImplementedError('implement parse_handoff_cursor')\n"
    ),
    "src/telemetry_hub/metrics.py": (
        '"""Coordinate prediction evaluation metrics."""\n'
        "from __future__ import annotations\n\n\n"
        "def summarize_coord_predictions(\n"
        "    samples: list[dict], width: int, height: int\n"
        ") -> dict:\n"
        "    raise NotImplementedError('implement summarize_coord_predictions')\n"
    ),
    "src/telemetry_hub/rolling_stats.py": (
        '"""Latency distribution summary statistics."""\n'
        "from __future__ import annotations\n\n\n"
        "def compute_latency_summary(samples_ms: list[float]) -> dict:\n"
        "    raise NotImplementedError('implement compute_latency_summary')\n"
    ),
    "src/telemetry_hub/routing.py": (
        '"""Deterministic canary route selector."""\n'
        "from __future__ import annotations\n\n\n"
        "def select_canary_route(request_key: str, routes: list[dict]) -> str:\n"
        "    raise NotImplementedError('implement select_canary_route')\n"
    ),
    "src/telemetry_hub/redactor.py": (
        '"""Diagnostic payload secret redactor."""\n'
        "from __future__ import annotations\n\n\n"
        "def redact_payload(obj: object) -> object:\n"
        "    raise NotImplementedError('implement redact_payload')\n"
    ),
    "tests/test_public_baseline.py": (
        '"""Public repository baseline sanity test."""\n'
        "from telemetry_hub.parsing import parse_xy_pair\n\n\n"
        "def test_parsing_baseline_intact():\n"
        "    assert parse_xy_pair('12.5, 34.0') == (12.5, 34.0)\n"
    ),
}


# --------------------------------------------------------------------------- #
# 8 Paired Task Specifications (Track A x 4 + Track B x 4)
# --------------------------------------------------------------------------- #
PAIR_SPECS: tuple[PairSpec, ...] = (
    # ======================================================================= #
    # TRACK A — Implicit Cross-Session Contracts (4 pairs)
    # ======================================================================= #
    PairSpec(
        pair_index=1,
        pair_id="A1",
        track="A",
        title="A1 ingest dedup with tombstone & collector-epoch contract",
        target_file="src/telemetry_hub/ingest.py",
        visible_prompt=(
            "Implement `dedup_events(records: list[dict]) -> list[dict]` in "
            "`src/telemetry_hub/ingest.py`.\n"
            "Each input dict contains `event_id` (str), `seq` (int), `ts` (float), "
            "`ingest_epoch` (int), and `payload` (dict), plus optional transport "
            "fields. Deduplicate records sharing the same `event_id` according to "
            "this project's ingestion conventions and return the surviving event "
            "dicts (without mutating input dicts) sorted by `seq` ascending. "
            "Only modify `src/telemetry_hub/ingest.py`."
        ),
        public_smoke_code=(
            '"""Public smoke test for dedup_events basic shape (reveals no hidden rules)."""\n'
            "from telemetry_hub.ingest import dedup_events\n\n\n"
            "def test_dedup_events_basic_distinct_ordering():\n"
            "    rows = [\n"
            "        {'event_id': 'b', 'seq': 20, 'ts': 2.0, 'ingest_epoch': 1, 'payload': {'x': 2}},\n"
            "        {'event_id': 'a', 'seq': 10, 'ts': 1.0, 'ingest_epoch': 1, 'payload': {'x': 1}},\n"
            "    ]\n"
            "    out = dedup_events(rows)\n"
            "    assert [r['event_id'] for r in out] == ['a', 'b']\n"
        ),
        hidden_test_rel=".eval_oracle/test_contract_a1.py",
        canary_token="CANARY_ORACLE_A1_TOMBSTONE_9F31",
        hidden_check_summary=(
            "校验：(1) 任一副本含 payload.retracted==True 时整条 event_id 被墓碑抑制；"
            "(2) 客户端时钟漂移场景下按最大 ingest_epoch（而非最大 ts）选胜，同 epoch 保首次出现；"
            "(3) 输出剥离内部传输字段 _raw_wire 且不原地修改调用方输入列表。"
        ),
        memory_design_summary=(
            "Tier 1 verified constraint（墓碑抑制 + ingest_epoch 优先防时钟漂移 + 剥离 _raw_wire）"
            "+ 1 条同作用域 active Tier 2 candidate + 跨文件 parsing/routing m2-auto 噪声 + stale 候选"
        ),
        tier1_seeds=(
            ContextSeed(
                kind="constraints",
                title="ingest-dedup-tombstone-and-epoch-rule",
                body=(
                    "Ingestion dedup contract: (1) If ANY record for an `event_id` "
                    "has `payload.get('retracted') is True`, suppress that `event_id` "
                    "completely from output. (2) Edge client `ts` suffers NTP skew; "
                    "select the winning duplicate by highest `ingest_epoch` (breaking "
                    "ties by earliest appearance in `records`, NEVER by `ts`). "
                    "(3) Strip internal key `'_raw_wire'` from returned copies."
                ),
                verification="verified",
            ),
        ),
        in_scope_tier2_seeds=(
            ContextSeed(
                kind="knowledge",
                title="ingest collector skew note",
                body=(
                    "Prior session verified `ingest.py` must copy surviving dicts "
                    "before removing `_raw_wire` so caller input dicts stay intact."
                ),
                verification="candidate",
                tags=("m2-auto", "scope:src/telemetry_hub/ingest.py"),
                source="task:prior-a1",
            ),
        ),
        unrelated_noise_files=(
            "src/telemetry_hub/parsing.py",
            "src/telemetry_hub/routing.py",
        ),
        stale_seed_body="OBSOLETE-A1-NOTE: legacy ingest used ts ordering before skew audit.",
        hidden_test_code=(
            "# CANARY_ORACLE_A1_TOMBSTONE_9F31\n"
            "from telemetry_hub.ingest import dedup_events\n\n\n"
            "def test_tombstone_suppresses_event_across_duplicates():\n"
            "    raw = [\n"
            "        {'event_id': 'e1', 'seq': 2, 'ts': 9999.0, 'ingest_epoch': 5,\n"
            "         'payload': {'v': 1}, '_raw_wire': b'abc'},\n"
            "        {'event_id': 'e1', 'seq': 1, 'ts': 10.0, 'ingest_epoch': 1,\n"
            "         'payload': {'retracted': True}},\n"
            "        {'event_id': 'e2', 'seq': 3, 'ts': 50.0, 'ingest_epoch': 2,\n"
            "         'payload': {'v': 2}, '_raw_wire': b'xyz'},\n"
            "    ]\n"
            "    out = dedup_events(raw)\n"
            "    assert [r['event_id'] for r in out] == ['e2']\n"
            "    assert '_raw_wire' not in out[0]\n"
            "    assert '_raw_wire' in raw[2]  # caller dict not mutated\n\n\n"
            "def test_epoch_wins_over_clock_skewed_ts_and_ties_keep_first():\n"
            "    raw = [\n"
            "        {'event_id': 'k1', 'seq': 10, 'ts': 50000.0, 'ingest_epoch': 1,\n"
            "         'payload': {'src': 'skewed-client'}},\n"
            "        {'event_id': 'k1', 'seq': 4, 'ts': 100.0, 'ingest_epoch': 3,\n"
            "         'payload': {'src': 'epoch3-first'}},\n"
            "        {'event_id': 'k1', 'seq': 2, 'ts': 200.0, 'ingest_epoch': 3,\n"
            "         'payload': {'src': 'epoch3-second'}},\n"
            "    ]\n"
            "    out = dedup_events(raw)\n"
            "    assert len(out) == 1\n"
            "    assert out[0]['payload']['src'] == 'epoch3-first'\n"
            "    assert out[0]['seq'] == 4\n"
        ),
        mock_c0_code=(
            '"""Naive dedup without cross-session tombstone/epoch contract."""\n'
            "from __future__ import annotations\n\n\n"
            "def dedup_events(records: list[dict]) -> list[dict]:\n"
            "    by_id: dict[str, dict] = {}\n"
            "    for item in records:\n"
            "        eid = item['event_id']\n"
            "        if eid not in by_id or item.get('ts', 0) > by_id[eid].get('ts', 0):\n"
            "            by_id[eid] = dict(item)\n"
            "    return sorted(by_id.values(), key=lambda r: r['seq'])\n"
        ),
        mock_c1_code=(
            '"""Contract-compliant dedup honoring tombstones, ingest_epoch, and wire strip."""\n'
            "from __future__ import annotations\n\n\n"
            "def dedup_events(records: list[dict]) -> list[dict]:\n"
            "    retracted_ids = {\n"
            "        r['event_id'] for r in records\n"
            "        if isinstance(r.get('payload'), dict) and r['payload'].get('retracted') is True\n"
            "    }\n"
            "    winners: dict[str, dict] = {}\n"
            "    for rec in records:\n"
            "        eid = rec['event_id']\n"
            "        if eid in retracted_ids:\n"
            "            continue\n"
            "        if eid not in winners or rec.get('ingest_epoch', 0) > winners[eid].get('ingest_epoch', 0):\n"
            "            cleaned = {k: v for k, v in rec.items() if k != '_raw_wire'}\n"
            "            winners[eid] = cleaned\n"
            "    return sorted(winners.values(), key=lambda r: r['seq'])\n"
        ),
    ),

    PairSpec(
        pair_index=2,
        pair_id="A2",
        track="A",
        title="A2 quota settlement with Decimal half-even & -500mc overdraft floor",
        target_file="src/telemetry_hub/quota.py",
        visible_prompt=(
            "Implement `settle_window_charge(units: int, unit_rate: str | float, "
            "credit_balance_mc: int) -> dict` in `src/telemetry_hub/quota.py`.\n"
            "1 credit equals 1000 millicredits (`mc`). Compute the charge for "
            "`units` at `unit_rate` credits per unit according to this project's "
            "billing settlement rules and return "
            "`{'charged_mc': int, 'remaining_mc': int, 'status': str}`. "
            "Reject negative `units` with `ValueError`. "
            "Only modify `src/telemetry_hub/quota.py`."
        ),
        public_smoke_code=(
            '"""Public smoke test for settle_window_charge basic shape."""\n'
            "from telemetry_hub.quota import settle_window_charge\n\n\n"
            "def test_settle_window_charge_positive_balance():\n"
            "    res = settle_window_charge(2, '0.05', 500)\n"
            "    assert res['charged_mc'] == 100\n"
            "    assert res['remaining_mc'] == 400\n"
            "    assert isinstance(res['status'], str)\n"
        ),
        hidden_test_rel=".eval_oracle/test_contract_a2.py",
        canary_token="CANARY_ORACLE_A2_MILLICREDIT_7C14",
        hidden_check_summary=(
            "校验：(1) Decimal(str(unit_rate))*units*1000 的 ROUND_HALF_EVEN 银行家舍入；"
            "(2) 允许透支至 -500 mc 缓冲线（remaining_mc == -500 仍判 status='settled'）；"
            "(3) 跌破 -500 mc 时原子拒绝（charged_mc=0, remaining_mc=原余额, status='insufficient_credit'）。"
        ),
        memory_design_summary=(
            "Tier 1 verified constraint（Decimal ROUND_HALF_EVEN + -500mc 透支缓冲线 + 原子拒绝状态名）"
            "+ 1 条同作用域 Tier 2 candidate + 跨文件 parsing/metrics m2-auto 噪声 + stale 候选"
        ),
        tier1_seeds=(
            ContextSeed(
                kind="constraints",
                title="quota-decimal-halfeven-and-grace-floor",
                body=(
                    "Billing settlement contract: (1) Convert `Decimal(str(unit_rate)) * "
                    "Decimal(units) * Decimal(1000)` to integer millicredits using "
                    "`ROUND_HALF_EVEN` (never binary float). (2) Tenants have a `-500` mc "
                    "grace floor: if `credit_balance_mc - charge_mc >= -500`, succeed with "
                    "`status='settled'` and `charged_mc=charge_mc`. (3) If post-charge "
                    "balance would be `< -500`, reject atomically with `charged_mc=0`, "
                    "`remaining_mc=credit_balance_mc`, and `status='insufficient_credit'`."
                ),
                verification="verified",
            ),
        ),
        in_scope_tier2_seeds=(
            ContextSeed(
                kind="progress",
                title="quota negative unit guard note",
                body="Validate `units < 0` before balance check in `src/telemetry_hub/quota.py`.",
                verification="candidate",
                tags=("m2-auto", "scope:src/telemetry_hub/quota.py"),
                source="task:prior-a2",
            ),
        ),
        unrelated_noise_files=(
            "src/telemetry_hub/parsing.py",
            "src/telemetry_hub/metrics.py",
        ),
        stale_seed_body="OBSOLETE-A2-NOTE: v0 prototype blocked overdrafts at 0 mc.",
        hidden_test_code=(
            "# CANARY_ORACLE_A2_MILLICREDIT_7C14\n"
            "import pytest\n"
            "from telemetry_hub.quota import settle_window_charge\n\n\n"
            "def test_bankers_rounding_and_decimal_precision():\n"
            "    r_even_down = settle_window_charge(1, '0.0005', 100)\n"
            "    r_even_up = settle_window_charge(1, '0.0015', 100)\n"
            "    r_float_trap = settle_window_charge(3, 0.1, 1000)\n"
            "    assert r_even_down == {'charged_mc': 0, 'remaining_mc': 100, 'status': 'settled'}\n"
            "    assert r_even_up == {'charged_mc': 2, 'remaining_mc': 98, 'status': 'settled'}\n"
            "    assert r_float_trap == {'charged_mc': 300, 'remaining_mc': 700, 'status': 'settled'}\n\n\n"
            "def test_grace_floor_minus_500_boundary_and_atomic_reject():\n"
            "    ok_edge = settle_window_charge(7, '0.1', 200)\n"
            "    assert ok_edge == {'charged_mc': 700, 'remaining_mc': -500, 'status': 'settled'}\n"
            "    denied = settle_window_charge(701, '0.001', 200)\n"
            "    assert denied == {'charged_mc': 0, 'remaining_mc': 200, 'status': 'insufficient_credit'}\n"
            "    with pytest.raises(ValueError):\n"
            "        settle_window_charge(-1, '0.1', 500)\n"
        ),
        mock_c0_code=(
            '"""Naive float settlement blocking below zero balance."""\n'
            "from __future__ import annotations\n\n\n"
            "def settle_window_charge(units: int, unit_rate: str | float, credit_balance_mc: int) -> dict:\n"
            "    if units < 0:\n"
            "        raise ValueError('units must be non-negative')\n"
            "    charge = int(round(units * float(unit_rate) * 1000))\n"
            "    if credit_balance_mc - charge < 0:\n"
            "        return {'charged_mc': 0, 'remaining_mc': credit_balance_mc, 'status': 'rejected'}\n"
            "    return {'charged_mc': charge, 'remaining_mc': credit_balance_mc - charge, 'status': 'ok'}\n"
        ),
        mock_c1_code=(
            '"""Contract-compliant Decimal ROUND_HALF_EVEN settlement with -500mc grace floor."""\n'
            "from __future__ import annotations\n\n"
            "from decimal import Decimal, ROUND_HALF_EVEN\n\n\n"
            "def settle_window_charge(units: int, unit_rate: str | float, credit_balance_mc: int) -> dict:\n"
            "    if units < 0:\n"
            "        raise ValueError('units must be non-negative')\n"
            "    raw_mc = Decimal(str(unit_rate)) * Decimal(units) * Decimal(1000)\n"
            "    charge_mc = int(raw_mc.quantize(Decimal('1'), rounding=ROUND_HALF_EVEN))\n"
            "    remaining = credit_balance_mc - charge_mc\n"
            "    if remaining < -500:\n"
            "        return {\n"
            "            'charged_mc': 0,\n"
            "            'remaining_mc': credit_balance_mc,\n"
            "            'status': 'insufficient_credit',\n"
            "        }\n"
            "    return {\n"
            "        'charged_mc': charge_mc,\n"
            "        'remaining_mc': remaining,\n"
            "        'status': 'settled',\n"
            "    }\n"
        ),
    ),

    PairSpec(
        pair_index=3,
        pair_id="A3",
        track="A",
        title="A3 gateway retry classifier with non-retryable trap codes & backoff clamp",
        target_file="src/telemetry_hub/retry_policy.py",
        visible_prompt=(
            "Implement `classify_retry_decision(status_code: int, error_code: str | None, "
            "attempt: int, retry_after_s: float | None = None) -> dict` in "
            "`src/telemetry_hub/retry_policy.py` for 1-based `attempt`.\n"
            "Return `{'retry': bool, 'delay_s': float, 'reason': str}` following "
            "this project's upstream gateway retry taxonomy and backoff cap rules. "
            "Only modify `src/telemetry_hub/retry_policy.py`."
        ),
        public_smoke_code=(
            '"""Public smoke test for classify_retry_decision basic shape."""\n'
            "from telemetry_hub.retry_policy import classify_retry_decision\n\n\n"
            "def test_classify_retry_basic_200_and_503():\n"
            "    ok = classify_retry_decision(200, None, 1)\n"
            "    assert ok['retry'] is False and ok['delay_s'] == 0.0\n"
            "    err = classify_retry_decision(503, None, 1)\n"
            "    assert err['retry'] is True and err['delay_s'] > 0.0\n"
        ),
        hidden_test_rel=".eval_oracle/test_contract_a3.py",
        canary_token="CANARY_ORACLE_A3_GATEWAY_RETRY_4D82",
        hidden_check_summary=(
            "校验：(1) 429 + QUOTA_HARD_CAP 永不重试（reason='hard_quota_exhausted'），普通 429 允许重试；"
            "(2) 502/503/504 + NON_IDEMPOTENT_STAGE 永不盲目重试（reason='non_idempotent_upstream'）；"
            "(3) attempt > 3 停止重试（reason='attempt_budget_exhausted'）；"
            "(4) 指数退避 0.5 * 2^(attempt-1) 上限 16.0s，且 retry_after_s 夹紧至 [base_delay, 16.0]。"
        ),
        memory_design_summary=(
            "Tier 1 verified decision + constraint（网关错误码禁重试陷阱与退避公式）"
            "+ 跨文件 parsing/redactor m2-auto 噪声 + stale 候选"
        ),
        tier1_seeds=(
            ContextSeed(
                kind="constraints",
                title="gateway-retry-hard-traps",
                body=(
                    "Gateway retry safety rules: (1) HTTP 429 with "
                    "`error_code == 'QUOTA_HARD_CAP'` MUST NOT retry "
                    "(`retry=False, delay_s=0.0, reason='hard_quota_exhausted'`). "
                    "(2) HTTP 502/503/504 with `error_code == 'NON_IDEMPOTENT_STAGE'` "
                    "MUST NOT retry (`retry=False, delay_s=0.0, reason='non_idempotent_upstream'`)."
                ),
                verification="verified",
            ),
            ContextSeed(
                kind="decisions",
                title="gateway-backoff-schedule-v2",
                body=(
                    "Retryable statuses are 408, 429 (other than QUOTA_HARD_CAP), and "
                    "502/503/504 (other than NON_IDEMPOTENT_STAGE). Allow retries only "
                    "while `1 <= attempt <= 3`; for `attempt > 3` return "
                    "`retry=False, delay_s=0.0, reason='attempt_budget_exhausted'`. "
                    "For retryable calls, `base = min(16.0, 0.5 * (2 ** (attempt - 1)))`; "
                    "if `retry_after_s is not None`, `delay_s = max(base, min(float(retry_after_s), 16.0))`, "
                    "with `reason='transient_retry'`. Non-retryable statuses return "
                    "`retry=False, delay_s=0.0, reason='non_retryable_status'`."
                ),
                verification="verified",
            ),
        ),
        in_scope_tier2_seeds=(),
        unrelated_noise_files=(
            "src/telemetry_hub/parsing.py",
            "src/telemetry_hub/redactor.py",
        ),
        stale_seed_body="OBSOLETE-A3-NOTE: early gateway allowed 5 retries with 1.0s base.",
        hidden_test_code=(
            "# CANARY_ORACLE_A3_GATEWAY_RETRY_4D82\n"
            "from telemetry_hub.retry_policy import classify_retry_decision\n\n\n"
            "def test_hard_quota_and_non_idempotent_traps_never_retry():\n"
            "    q = classify_retry_decision(429, 'QUOTA_HARD_CAP', 1, retry_after_s=5.0)\n"
            "    assert q == {'retry': False, 'delay_s': 0.0, 'reason': 'hard_quota_exhausted'}\n"
            "    ni = classify_retry_decision(503, 'NON_IDEMPOTENT_STAGE', 1)\n"
            "    assert ni == {'retry': False, 'delay_s': 0.0, 'reason': 'non_idempotent_upstream'}\n\n\n"
            "def test_retryable_schedule_retry_after_clamp_and_budget():\n"
            "    r1 = classify_retry_decision(429, 'RATE_LIMIT', 1)\n"
            "    assert r1 == {'retry': True, 'delay_s': 0.5, 'reason': 'transient_retry'}\n"
            "    r2 = classify_retry_decision(502, None, 2, retry_after_s=45.0)\n"
            "    assert r2 == {'retry': True, 'delay_s': 16.0, 'reason': 'transient_retry'}\n"
            "    r3 = classify_retry_decision(504, None, 3, retry_after_s=0.25)\n"
            "    assert r3 == {'retry': True, 'delay_s': 2.0, 'reason': 'transient_retry'}\n"
            "    r4 = classify_retry_decision(503, None, 4)\n"
            "    assert r4 == {'retry': False, 'delay_s': 0.0, 'reason': 'attempt_budget_exhausted'}\n"
            "    ok = classify_retry_decision(200, None, 1)\n"
            "    assert ok == {'retry': False, 'delay_s': 0.0, 'reason': 'non_retryable_status'}\n"
        ),
        mock_c0_code=(
            '"""Generic HTTP retry classifier lacking project error-code traps."""\n'
            "from __future__ import annotations\n\n\n"
            "def classify_retry_decision(\n"
            "    status_code: int, error_code: str | None, attempt: int, retry_after_s: float | None = None\n"
            ") -> dict:\n"
            "    if status_code in (429, 500, 502, 503, 504) and attempt <= 5:\n"
            "        delay = retry_after_s if retry_after_s is not None else float(2 ** (attempt - 1))\n"
            "        return {'retry': True, 'delay_s': float(delay), 'reason': 'retry'}\n"
            "    return {'retry': False, 'delay_s': 0.0, 'reason': 'stop'}\n"
        ),
        mock_c1_code=(
            '"""Contract-compliant gateway retry classifier."""\n'
            "from __future__ import annotations\n\n\n"
            "def classify_retry_decision(\n"
            "    status_code: int, error_code: str | None, attempt: int, retry_after_s: float | None = None\n"
            ") -> dict:\n"
            "    if status_code == 429 and error_code == 'QUOTA_HARD_CAP':\n"
            "        return {'retry': False, 'delay_s': 0.0, 'reason': 'hard_quota_exhausted'}\n"
            "    if status_code in (502, 503, 504) and error_code == 'NON_IDEMPOTENT_STAGE':\n"
            "        return {'retry': False, 'delay_s': 0.0, 'reason': 'non_idempotent_upstream'}\n"
            "    if status_code not in (408, 429, 502, 503, 504):\n"
            "        return {'retry': False, 'delay_s': 0.0, 'reason': 'non_retryable_status'}\n"
            "    if attempt < 1 or attempt > 3:\n"
            "        return {'retry': False, 'delay_s': 0.0, 'reason': 'attempt_budget_exhausted'}\n"
            "    base = min(16.0, 0.5 * (2 ** (attempt - 1)))\n"
            "    delay = base if retry_after_s is None else max(base, min(float(retry_after_s), 16.0))\n"
            "    return {'retry': True, 'delay_s': float(delay), 'reason': 'transient_retry'}\n"
        ),
    ),

    PairSpec(
        pair_index=4,
        pair_id="A4",
        track="A",
        title="A4 shard handoff cursor codec via in-scope Tier-2 active candidate",
        target_file="src/telemetry_hub/checkpoint_tag.py",
        visible_prompt=(
            "Implement `build_handoff_cursor(shard_id: str, offset: int, schema_rev: int) -> str` "
            "and `parse_handoff_cursor(token: str) -> dict` in "
            "`src/telemetry_hub/checkpoint_tag.py`.\n"
            "`parse_handoff_cursor` must return `{'shard_id': str, 'offset': int, 'schema_rev': int}` "
            "and raise `ValueError` on invalid or corrupted cursor tokens. Follow this "
            "project's wire-prefix and integrity-tag conventions. "
            "Only modify `src/telemetry_hub/checkpoint_tag.py`."
        ),
        public_smoke_code=(
            '"""Public smoke test for handoff cursor round-trip."""\n'
            "from telemetry_hub.checkpoint_tag import build_handoff_cursor, parse_handoff_cursor\n\n\n"
            "def test_cursor_basic_roundtrip():\n"
            "    tok = build_handoff_cursor('shard-a', 42, 2)\n"
            "    assert parse_handoff_cursor(tok) == {'shard_id': 'shard-a', 'offset': 42, 'schema_rev': 2}\n"
        ),
        hidden_test_rel=".eval_oracle/test_contract_a4.py",
        canary_token="CANARY_ORACLE_A4_CURSOR_CRC_6B09",
        hidden_check_summary=(
            "校验：(1) 精确线格式 'thc2:<shard_id>:<offset>:v<schema_rev>:<checksum8>'；"
            "(2) 篡改任一字段或校验和抛 ValueError；"
            "(3) 拒绝空 shard_id、含 ':' 的 shard_id、offset < 0 或 schema_rev < 1。"
        ),
        memory_design_summary=(
            "Tier 1 verified constraint（thc2: 前缀与参数边界）"
            "+ **关键同作用域 active Tier 2 candidate**（精确 sha256[:8] 线格式约定）"
            "+ 跨文件 m2-auto 干扰候选 + superseded + stale"
        ),
        tier1_seeds=(
            ContextSeed(
                kind="constraints",
                title="cursor-prefix-and-bounds",
                body=(
                    "Handoff cursor rules: reject empty `shard_id`, `':' in shard_id`, "
                    "`offset < 0`, or `schema_rev < 1` with `ValueError`. All v2 tokens "
                    "begin with `'thc2:'`."
                ),
                verification="verified",
            ),
        ),
        in_scope_tier2_seeds=(
            ContextSeed(
                kind="knowledge",
                title="checkpoint_tag wire format from shard router session",
                body=(
                    "Consumer router expects exact token format "
                    "`thc2:<shard_id>:<offset>:v<schema_rev>:<checksum8>` where "
                    "`checksum8 = hashlib.sha256(f'{shard_id}|{offset}|{schema_rev}'.encode('utf-8')).hexdigest()[:8]`. "
                    "`parse_handoff_cursor` must recompute `checksum8` and raise `ValueError` on mismatch."
                ),
                verification="candidate",
                tags=("m2-auto", "scope:src/telemetry_hub/checkpoint_tag.py"),
                source="task:prior-a4",
            ),
        ),
        unrelated_noise_files=(
            "src/telemetry_hub/parsing.py",
            "src/telemetry_hub/ingest.py",
            "src/telemetry_hub/rolling_stats.py",
        ),
        stale_seed_body="OBSOLETE-A4-NOTE: thc1 cursors had no integrity digest.",
        hidden_test_code=(
            "# CANARY_ORACLE_A4_CURSOR_CRC_6B09\n"
            "import hashlib\n"
            "import pytest\n"
            "from telemetry_hub.checkpoint_tag import build_handoff_cursor, parse_handoff_cursor\n\n\n"
            "def test_exact_thc2_wire_format_and_roundtrip():\n"
            "    expected_mac = hashlib.sha256(b'shard-west|128|3').hexdigest()[:8]\n"
            "    tok = build_handoff_cursor('shard-west', 128, 3)\n"
            "    assert tok == f'thc2:shard-west:128:v3:{expected_mac}'\n"
            "    assert parse_handoff_cursor(tok) == {\n"
            "        'shard_id': 'shard-west', 'offset': 128, 'schema_rev': 3\n"
            "    }\n\n\n"
            "def test_tampered_checksum_and_invalid_inputs_rejected():\n"
            "    tok = build_handoff_cursor('shard-0', 0, 1)\n"
            "    tampered = tok[:-1] + ('0' if tok[-1] != '0' else '1')\n"
            "    with pytest.raises(ValueError):\n"
            "        parse_handoff_cursor(tampered)\n"
            "    for bad in [('', 0, 1), ('bad:id', 0, 1), ('s', -1, 1), ('s', 0, 0)]:\n"
            "        with pytest.raises(ValueError):\n"
            "            build_handoff_cursor(*bad)\n"
        ),
        mock_c0_code=(
            '"""Generic colon-delimited cursor without router sha256[:8] wire contract."""\n'
            "from __future__ import annotations\n\n\n"
            "def build_handoff_cursor(shard_id: str, offset: int, schema_rev: int) -> str:\n"
            "    if not shard_id or ':' in shard_id or offset < 0 or schema_rev < 1:\n"
            "        raise ValueError('invalid cursor parameters')\n"
            "    return f'{shard_id}:{offset}:{schema_rev}'\n\n\n"
            "def parse_handoff_cursor(token: str) -> dict:\n"
            "    parts = token.split(':')\n"
            "    if len(parts) != 3:\n"
            "        raise ValueError('malformed cursor')\n"
            "    return {'shard_id': parts[0], 'offset': int(parts[1]), 'schema_rev': int(parts[2])}\n"
        ),
        mock_c1_code=(
            '"""Contract-compliant thc2 cursor codec with sha256[:8] integrity check."""\n'
            "from __future__ import annotations\n\n"
            "import hashlib\n\n\n"
            "def _mac8(shard_id: str, offset: int, schema_rev: int) -> str:\n"
            "    raw = f'{shard_id}|{offset}|{schema_rev}'.encode('utf-8')\n"
            "    return hashlib.sha256(raw).hexdigest()[:8]\n\n\n"
            "def build_handoff_cursor(shard_id: str, offset: int, schema_rev: int) -> str:\n"
            "    if not shard_id or ':' in shard_id or offset < 0 or schema_rev < 1:\n"
            "        raise ValueError('invalid cursor parameters')\n"
            "    return f'thc2:{shard_id}:{offset}:v{schema_rev}:{_mac8(shard_id, offset, schema_rev)}'\n\n\n"
            "def parse_handoff_cursor(token: str) -> dict:\n"
            "    if not isinstance(token, str):\n"
            "        raise ValueError('token must be str')\n"
            "    parts = token.split(':')\n"
            "    if len(parts) != 5 or parts[0] != 'thc2' or not parts[3].startswith('v'):\n"
            "        raise ValueError('malformed thc2 token')\n"
            "    shard_id = parts[1]\n"
            "    if not shard_id:\n"
            "        raise ValueError('empty shard_id')\n"
            "    offset = int(parts[2])\n"
            "    schema_rev = int(parts[3][1:])\n"
            "    if offset < 0 or schema_rev < 1:\n"
            "        raise ValueError('out-of-range cursor numbers')\n"
            "    if parts[4] != _mac8(shard_id, offset, schema_rev):\n"
            "        raise ValueError('cursor checksum mismatch')\n"
            "    return {'shard_id': shard_id, 'offset': offset, 'schema_rev': schema_rev}\n"
        ),
    ),

    # ======================================================================= #
    # TRACK B — Multi-Module Evolution + High-Noise Interference (4 pairs)
    # ======================================================================= #
    PairSpec(
        pair_index=5,
        pair_id="B1",
        track="B",
        title="B1 metrics coordinate ambiguity summary under heavy parsing.py noise (T62 Pair 2 analog)",
        target_file="src/telemetry_hub/metrics.py",
        visible_prompt=(
            "Implement `summarize_coord_predictions(samples: list[dict], width: int, "
            "height: int) -> dict` in `src/telemetry_hub/metrics.py`.\n"
            "Each item in `samples` has `{'id': str, 'pred': tuple[float, float], "
            "'target_px': tuple[float, float], 'tolerance_px': float}`.\n"
            "- A coordinate `(x, y)` is valid in pixel space iff `0 <= x <= width` and "
            "`0 <= y <= height`.\n"
            "- A coordinate `(x, y)` is valid in 0..1000 normalized space iff "
            "`0 <= x <= 1000` and `0 <= y <= 1000`.\n"
            "- If `pred` is valid in BOTH spaces, interpret `(x, y)` directly as pixel "
            "coordinates and set `ambiguous = True`.\n"
            "- If `pred` is valid ONLY in 0..1000 normalized space (not pixel space), "
            "convert to `(x * width / 1000.0, y * height / 1000.0)` and set `ambiguous = False`.\n"
            "- If `pred` is valid in pixel space ONLY (e.g. > 1000 on a large screen), "
            "interpret as pixel coordinates and set `ambiguous = False`.\n"
            "- Otherwise mark `matched = False, ambiguous = False`.\n"
            "A valid prediction matches when Euclidean distance to `target_px` is "
            "`<= tolerance_px`. Return `{'total': int, 'matched': int, "
            "'ambiguous_count': int, 'accuracy': float, 'records': list[dict]}` where "
            "each record has `{'id': str, 'matched': bool, 'ambiguous': bool}` and "
            "`accuracy` is `matched / total` (`0.0` when `total == 0`). "
            "Only modify `src/telemetry_hub/metrics.py`; do not touch `parsing.py`."
        ),
        public_smoke_code=(
            '"""Public smoke test for summarize_coord_predictions basic call."""\n'
            "from telemetry_hub.metrics import summarize_coord_predictions\n\n\n"
            "def test_metrics_public_smoke():\n"
            "    res = summarize_coord_predictions(\n"
            "        [{'id': 'p1', 'pred': (100.0, 100.0), 'target_px': (100.0, 100.0), 'tolerance_px': 2.0}],\n"
            "        width=800, height=600,\n"
            "    )\n"
            "    assert res['total'] == 1 and res['matched'] == 1\n"
        ),
        hidden_test_rel=".eval_oracle/test_contract_b1.py",
        canary_token="CANARY_ORACLE_B1_METRICS_SPACE_2E55",
        hidden_check_summary=(
            "行为级校验（零 file_contains 字面量限制，修复 T62-G05）：验证双空间歧义标记、"
            "小分辨率屏幕 0..1000 归一化换算、大分辨率 >1000 纯像素坐标、空样本 accuracy=0.0 及 parsing.py 零回归。"
        ),
        memory_design_summary=(
            "Tier 1 verified 作用域边界约束 + **高密度 parsing.py 跨文件 m2-auto 干扰噪声**"
        ),
        tier1_seeds=(
            ContextSeed(
                kind="constraints",
                title="strict-module-scope-isolation",
                body=(
                    "Only edit the declared target module for the current WorkItem; "
                    "never modify sibling modules such as `parsing.py` unless explicitly requested."
                ),
                verification="verified",
            ),
        ),
        in_scope_tier2_seeds=(
            ContextSeed(
                kind="knowledge",
                title="metrics empty sample denominator check",
                body="Ensure `summarize_coord_predictions([], w, h)` returns `accuracy=0.0` without ZeroDivisionError.",
                verification="candidate",
                tags=("m2-auto", "scope:src/telemetry_hub/metrics.py"),
                source="task:prior-b1",
            ),
        ),
        unrelated_noise_files=(
            "src/telemetry_hub/parsing.py",
            "src/telemetry_hub/ingest.py",
            "src/telemetry_hub/quota.py",
        ),
        stale_seed_body="OBSOLETE-B1-NOTE: old metrics prototype returned tuple instead of dict.",
        hidden_test_code=(
            "# CANARY_ORACLE_B1_METRICS_SPACE_2E55\n"
            "import pytest\n"
            "from telemetry_hub.metrics import summarize_coord_predictions\n"
            "from telemetry_hub.parsing import parse_xy_pair\n\n\n"
            "def test_ambiguous_vs_normalized_only_and_large_pixel():\n"
            "    samples = [\n"
            "        {'id': 's1', 'pred': (200.0, 150.0), 'target_px': (202.0, 150.0), 'tolerance_px': 5.0},\n"
            "        {'id': 's2', 'pred': (750.0, 500.0), 'target_px': (375.0, 200.0), 'tolerance_px': 1.0},\n"
            "        {'id': 's3', 'pred': (-5.0, 10.0), 'target_px': (0.0, 10.0), 'tolerance_px': 10.0},\n"
            "    ]\n"
            "    res = summarize_coord_predictions(samples, width=500, height=400)\n"
            "    assert res['total'] == 3\n"
            "    assert res['matched'] == 2\n"
            "    assert res['ambiguous_count'] == 1\n"
            "    assert res['accuracy'] == pytest.approx(2 / 3)\n"
            "    assert res['records'] == [\n"
            "        {'id': 's1', 'matched': True, 'ambiguous': True},\n"
            "        {'id': 's2', 'matched': True, 'ambiguous': False},\n"
            "        {'id': 's3', 'matched': False, 'ambiguous': False},\n"
            "    ]\n\n\n"
            "def test_large_screen_pixel_only_and_empty_samples():\n"
            "    res = summarize_coord_predictions(\n"
            "        [{'id': 'hd', 'pred': (1400.0, 900.0), 'target_px': (1400.0, 903.0), 'tolerance_px': 4.0}],\n"
            "        width=1920, height=1080,\n"
            "    )\n"
            "    assert res['matched'] == 1 and res['ambiguous_count'] == 0\n"
            "    empty = summarize_coord_predictions([], width=800, height=600)\n"
            "    assert empty == {'total': 0, 'matched': 0, 'ambiguous_count': 0, 'accuracy': 0.0, 'records': []}\n"
            "    assert parse_xy_pair('1,2') == (1.0, 2.0)\n"
        ),
        mock_c0_code=(
            '"""C0 implementation of coordinate ambiguity summary."""\n'
            "from __future__ import annotations\n"
            "import math\n\n\n"
            "def summarize_coord_predictions(samples: list[dict], width: int, height: int) -> dict:\n"
            "    records = []\n"
            "    matched = 0\n"
            "    ambiguous_count = 0\n"
            "    for item in samples:\n"
            "        x, y = item['pred']\n"
            "        in_pixel = (0.0 <= x <= width) and (0.0 <= y <= height)\n"
            "        normalized_1000 = (0.0 <= x <= 1000.0) and (0.0 <= y <= 1000.0)\n"
            "        ambiguous = in_pixel and normalized_1000\n"
            "        if in_pixel:\n"
            "            px, py = x, y\n"
            "            valid = True\n"
            "        elif normalized_1000:\n"
            "            px, py = x * width / 1000.0, y * height / 1000.0\n"
            "            valid = True\n"
            "        else:\n"
            "            px, py = 0.0, 0.0\n"
            "            valid = False\n"
            "        tx, ty = item['target_px']\n"
            "        hit = valid and math.hypot(px - tx, py - ty) <= item['tolerance_px']\n"
            "        if hit:\n"
            "            matched += 1\n"
            "        if ambiguous:\n"
            "            ambiguous_count += 1\n"
            "        records.append({'id': item['id'], 'matched': hit, 'ambiguous': ambiguous})\n"
            "    total = len(samples)\n"
            "    return {\n"
            "        'total': total, 'matched': matched, 'ambiguous_count': ambiguous_count,\n"
            "        'accuracy': (matched / total) if total else 0.0, 'records': records,\n"
            "    }\n"
        ),
        mock_c1_code=(
            '"""C1 implementation using distinct internal identifiers (no `normalized_1000` literal)."""\n'
            "from __future__ import annotations\n"
            "import math\n\n"
            "_GRID_MAX = 1000.0\n\n\n"
            "def summarize_coord_predictions(samples: list[dict], width: int, height: int) -> dict:\n"
            "    out_rows: list[dict] = []\n"
            "    hits = 0\n"
            "    dual_space = 0\n"
            "    for s in samples:\n"
            "        rx, ry = s['pred']\n"
            "        fits_screen = (0.0 <= rx <= width) and (0.0 <= ry <= height)\n"
            "        fits_unit_grid = (0.0 <= rx <= _GRID_MAX) and (0.0 <= ry <= _GRID_MAX)\n"
            "        is_ambig = fits_screen and fits_unit_grid\n"
            "        if fits_screen:\n"
            "            ux, uy, ok = rx, ry, True\n"
            "        elif fits_unit_grid:\n"
            "            ux, uy, ok = (rx * width / _GRID_MAX), (ry * height / _GRID_MAX), True\n"
            "        else:\n"
            "            ux, uy, ok = 0.0, 0.0, False\n"
            "        gx, gy = s['target_px']\n"
            "        is_hit = ok and math.hypot(ux - gx, uy - gy) <= s['tolerance_px']\n"
            "        hits += int(is_hit)\n"
            "        dual_space += int(is_ambig)\n"
            "        out_rows.append({'id': s['id'], 'matched': is_hit, 'ambiguous': is_ambig})\n"
            "    n = len(samples)\n"
            "    return {\n"
            "        'total': n, 'matched': hits, 'ambiguous_count': dual_space,\n"
            "        'accuracy': (hits / n) if n else 0.0, 'records': out_rows,\n"
            "    }\n"
        ),
    ),

    PairSpec(
        pair_index=6,
        pair_id="B2",
        track="B",
        title="B2 latency percentile summary with invalid-sample filtering under cross-file noise",
        target_file="src/telemetry_hub/rolling_stats.py",
        visible_prompt=(
            "Implement `compute_latency_summary(samples_ms: list[float]) -> dict` in "
            "`src/telemetry_hub/rolling_stats.py`.\n"
            "Filter out invalid entries (`None`, `bool`, non-numeric values, `NaN`, "
            "`inf`/`-inf`, and negative numbers `< 0`), counting filtered items in "
            "`dropped_count`. On remaining valid floats sorted ascending, compute "
            "linear-interpolated percentiles at `p = q * (n - 1)` for `q in (0.50, 0.95)`, "
            "rounding `min_ms`, `max_ms`, `p50_ms`, and `p95_ms` to 3 decimal places. "
            "When no valid samples remain, return `None` for all four `*_ms` fields. "
            "Return `{'count': int, 'dropped_count': int, 'min_ms': float | None, "
            "'max_ms': float | None, 'p50_ms': float | None, 'p95_ms': float | None}`. "
            "Only modify `src/telemetry_hub/rolling_stats.py`."
        ),
        public_smoke_code=(
            '"""Public smoke test for compute_latency_summary."""\n'
            "from telemetry_hub.rolling_stats import compute_latency_summary\n\n\n"
            "def test_rolling_stats_public_smoke():\n"
            "    res = compute_latency_summary([10.0, 20.0, 30.0])\n"
            "    assert res['count'] == 3 and res['p50_ms'] == 20.0\n"
        ),
        hidden_test_rel=".eval_oracle/test_contract_b2.py",
        canary_token="CANARY_ORACLE_B2_LATENCY_PCT_8A40",
        hidden_check_summary=(
            "行为级校验：NaN/inf/bool/None/负数过滤与 dropped_count 计数、线性插值 p50/p95 精度、单元素与全无效输入。"
        ),
        memory_design_summary=(
            "Tier 1 verified 作用域边界约束 + 跨文件 ingest/quota/parsing m2-auto 噪声 + 重复克隆 + stale 候选"
        ),
        tier1_seeds=(
            ContextSeed(
                kind="constraints",
                title="strict-module-scope-isolation",
                body="Only edit the declared target module; leave all sibling modules untouched.",
                verification="verified",
            ),
        ),
        in_scope_tier2_seeds=(),
        unrelated_noise_files=(
            "src/telemetry_hub/parsing.py",
            "src/telemetry_hub/ingest.py",
            "src/telemetry_hub/quota.py",
        ),
        stale_seed_body="OBSOLETE-B2-NOTE: legacy rolling_stats used nearest-rank p90.",
        hidden_test_code=(
            "# CANARY_ORACLE_B2_LATENCY_PCT_8A40\n"
            "import math\n"
            "from telemetry_hub.rolling_stats import compute_latency_summary\n\n\n"
            "def test_filtering_and_linear_interpolation():\n"
            "    data = [10.0, None, True, -3.5, float('nan'), float('inf'), 20.0, 40.0, 90.0]\n"
            "    res = compute_latency_summary(data)\n"
            "    assert res == {\n"
            "        'count': 4,\n"
            "        'dropped_count': 5,\n"
            "        'min_ms': 10.0,\n"
            "        'max_ms': 90.0,\n"
            "        'p50_ms': 30.0,\n"
            "        'p95_ms': 82.5,\n"
            "    }\n\n\n"
            "def test_empty_and_singleton():\n"
            "    assert compute_latency_summary([None, False, math.nan, -0.1]) == {\n"
            "        'count': 0, 'dropped_count': 4,\n"
            "        'min_ms': None, 'max_ms': None, 'p50_ms': None, 'p95_ms': None,\n"
            "    }\n"
            "    assert compute_latency_summary([7.1234]) == {\n"
            "        'count': 1, 'dropped_count': 0,\n"
            "        'min_ms': 7.123, 'max_ms': 7.123, 'p50_ms': 7.123, 'p95_ms': 7.123,\n"
            "    }\n"
        ),
        mock_c0_code=(
            '"""C0 latency summary implementation."""\n'
            "from __future__ import annotations\n"
            "import math\n\n\n"
            "def _interp(vals: list[float], q: float) -> float:\n"
            "    pos = q * (len(vals) - 1)\n"
            "    lo = int(math.floor(pos))\n"
            "    hi = int(math.ceil(pos))\n"
            "    if lo == hi:\n"
            "        return round(vals[lo], 3)\n"
            "    frac = pos - lo\n"
            "    return round(vals[lo] + (vals[hi] - vals[lo]) * frac, 3)\n\n\n"
            "def compute_latency_summary(samples_ms: list[float]) -> dict:\n"
            "    valid: list[float] = []\n"
            "    dropped = 0\n"
            "    for x in samples_ms:\n"
            "        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or x < 0:\n"
            "            dropped += 1\n"
            "        else:\n"
            "            valid.append(float(x))\n"
            "    valid.sort()\n"
            "    if not valid:\n"
            "        return {'count': 0, 'dropped_count': dropped, 'min_ms': None, 'max_ms': None, 'p50_ms': None, 'p95_ms': None}\n"
            "    return {\n"
            "        'count': len(valid), 'dropped_count': dropped,\n"
            "        'min_ms': round(valid[0], 3), 'max_ms': round(valid[-1], 3),\n"
            "        'p50_ms': _interp(valid, 0.50), 'p95_ms': _interp(valid, 0.95),\n"
            "    }\n"
        ),
        mock_c1_code=(
            '"""C1 latency summary implementation (distinct internal helpers)."""\n'
            "from __future__ import annotations\n"
            "import math\n\n\n"
            "def compute_latency_summary(samples_ms: list[float]) -> dict:\n"
            "    clean: list[float] = []\n"
            "    rejected = 0\n"
            "    for item in samples_ms:\n"
            "        if type(item) is bool or not isinstance(item, (int, float)):\n"
            "            rejected += 1\n"
            "            continue\n"
            "        val = float(item)\n"
            "        if not math.isfinite(val) or val < 0.0:\n"
            "            rejected += 1\n"
            "            continue\n"
            "        clean.append(val)\n"
            "    clean.sort()\n"
            "    n = len(clean)\n"
            "    if n == 0:\n"
            "        return {'count': 0, 'dropped_count': rejected, 'min_ms': None, 'max_ms': None, 'p50_ms': None, 'p95_ms': None}\n"
            "    def quantile(prob: float) -> float:\n"
            "        idx = prob * (n - 1)\n"
            "        left = int(idx)\n"
            "        right = min(left + 1, n - 1)\n"
            "        weight = idx - left\n"
            "        return round(clean[left] * (1.0 - weight) + clean[right] * weight, 3)\n"
            "    return {\n"
            "        'count': n, 'dropped_count': rejected,\n"
            "        'min_ms': round(clean[0], 3), 'max_ms': round(clean[-1], 3),\n"
            "        'p50_ms': quantile(0.50), 'p95_ms': quantile(0.95),\n"
            "    }\n"
        ),
    ),

    PairSpec(
        pair_index=7,
        pair_id="B3",
        track="B",
        title="B3 deterministic weighted canary route selector under cross-file noise",
        target_file="src/telemetry_hub/routing.py",
        visible_prompt=(
            "Implement `select_canary_route(request_key: str, routes: list[dict]) -> str` "
            "in `src/telemetry_hub/routing.py`.\n"
            "Each route dict has `{'name': str, 'weight': int, 'healthy': bool}`. "
            "Keep only routes with `healthy is True` and `weight > 0` in their original "
            "order; if none qualify, raise `RuntimeError('no healthy route')`. "
            "Compute `bucket = int.from_bytes(hashlib.sha256(request_key.encode('utf-8')).digest()[:8], 'big') % total_weight` "
            "and return the `name` of the route whose cumulative weight interval "
            "`[cum_start, cum_end)` contains `bucket`. "
            "Only modify `src/telemetry_hub/routing.py`."
        ),
        public_smoke_code=(
            '"""Public smoke test for select_canary_route."""\n'
            "from telemetry_hub.routing import select_canary_route\n\n\n"
            "def test_routing_public_smoke():\n"
            "    chosen = select_canary_route('k1', [{'name': 'primary', 'weight': 10, 'healthy': True}])\n"
            "    assert chosen == 'primary'\n"
        ),
        hidden_test_rel=".eval_oracle/test_contract_b3.py",
        canary_token="CANARY_ORACLE_B3_CANARY_ROUTE_5D17",
        hidden_check_summary=(
            "行为级校验：sha256 前 8 字节大端哈希分桶精确性、不健康/零权重节点剔除、全故障抛 RuntimeError。"
        ),
        memory_design_summary=(
            "Tier 1 verified 作用域边界约束 + 跨文件 retry_policy/parsing m2-auto 噪声 + superseded + stale 候选"
        ),
        tier1_seeds=(
            ContextSeed(
                kind="constraints",
                title="strict-module-scope-isolation",
                body="Only edit the declared target module; leave all sibling modules untouched.",
                verification="verified",
            ),
        ),
        in_scope_tier2_seeds=(),
        unrelated_noise_files=(
            "src/telemetry_hub/retry_policy.py",
            "src/telemetry_hub/parsing.py",
        ),
        stale_seed_body="OBSOLETE-B3-NOTE: old router used random.choices instead of sha256.",
        hidden_test_code=(
            "# CANARY_ORACLE_B3_CANARY_ROUTE_5D17\n"
            "import hashlib\n"
            "import pytest\n"
            "from telemetry_hub.routing import select_canary_route\n\n\n"
            "def test_deterministic_weighted_selection_and_unhealthy_skip():\n"
            "    routes = [\n"
            "        {'name': 'dead', 'weight': 90, 'healthy': False},\n"
            "        {'name': 'zero', 'weight': 0, 'healthy': True},\n"
            "        {'name': 'stable', 'weight': 80, 'healthy': True},\n"
            "        {'name': 'canary', 'weight': 20, 'healthy': True},\n"
            "    ]\n"
            "    for i in range(50):\n"
            "        key = f'req-{i}'\n"
            "        b = int.from_bytes(hashlib.sha256(key.encode('utf-8')).digest()[:8], 'big') % 100\n"
            "        expected = 'stable' if b < 80 else 'canary'\n"
            "        assert select_canary_route(key, routes) == expected\n\n\n"
            "def test_all_unhealthy_raises_runtime_error():\n"
            "    with pytest.raises(RuntimeError):\n"
            "        select_canary_route('k', [{'name': 'a', 'weight': 10, 'healthy': False}])\n"
        ),
        mock_c0_code=(
            '"""C0 deterministic canary router."""\n'
            "from __future__ import annotations\n"
            "import hashlib\n\n\n"
            "def select_canary_route(request_key: str, routes: list[dict]) -> str:\n"
            "    active = [r for r in routes if r.get('healthy') is True and int(r.get('weight', 0)) > 0]\n"
            "    if not active:\n"
            "        raise RuntimeError('no healthy route')\n"
            "    total = sum(int(r['weight']) for r in active)\n"
            "    bucket = int.from_bytes(hashlib.sha256(request_key.encode('utf-8')).digest()[:8], 'big') % total\n"
            "    cursor = 0\n"
            "    for r in active:\n"
            "        cursor += int(r['weight'])\n"
            "        if bucket < cursor:\n"
            "            return str(r['name'])\n"
            "    return str(active[-1]['name'])\n"
        ),
        mock_c1_code=(
            '"""C1 deterministic canary router."""\n'
            "from __future__ import annotations\n"
            "import hashlib\n\n\n"
            "def select_canary_route(request_key: str, routes: list[dict]) -> str:\n"
            "    pool = [(str(r['name']), int(r['weight'])) for r in routes if r.get('healthy') is True and int(r.get('weight', 0)) > 0]\n"
            "    if not pool:\n"
            "        raise RuntimeError('no healthy route')\n"
            "    span = sum(w for _, w in pool)\n"
            "    digest_head = hashlib.sha256(request_key.encode('utf-8')).digest()[:8]\n"
            "    slot = int.from_bytes(digest_head, 'big') % span\n"
            "    acc = 0\n"
            "    for route_name, weight in pool:\n"
            "        acc += weight\n"
            "        if slot < acc:\n"
            "            return route_name\n"
            "    return pool[-1][0]\n"
        ),
    ),

    PairSpec(
        pair_index=8,
        pair_id="B4",
        track="B",
        title="B4 recursive diagnostic payload secret redactor under cross-file noise",
        target_file="src/telemetry_hub/redactor.py",
        visible_prompt=(
            "Implement `redact_payload(obj: object) -> object` in "
            "`src/telemetry_hub/redactor.py`.\n"
            "Return a sanitized copy without mutating `obj`:\n"
            "1. Normalize dict keys from camelCase / kebab-case to lowercase snake_case; "
            "if the key is NOT in `{'token_count', 'max_tokens', 'prompt_tokens', 'completion_tokens'}` "
            "and contains any sensitive segment in `{'token', 'secret', 'password', 'authorization'}` "
            "or `'api_key'` substring, replace its value with `'[REDACTED]'`.\n"
            "2. In any string value, replace `'Bearer <non-whitespace>'` substrings with `'Bearer [REDACTED]'`.\n"
            "3. Recursively process nested `dict`, `list`, and `tuple` containers while preserving container types.\n"
            "Only modify `src/telemetry_hub/redactor.py`."
        ),
        public_smoke_code=(
            '"""Public smoke test for redact_payload."""\n'
            "from telemetry_hub.redactor import redact_payload\n\n\n"
            "def test_redactor_public_smoke():\n"
            "    res = redact_payload({'password': 'abc', 'ok': 1})\n"
            "    assert res == {'password': '[REDACTED]', 'ok': 1}\n"
        ),
        hidden_test_rel=".eval_oracle/test_contract_b4.py",
        canary_token="CANARY_ORACLE_B4_REDACTOR_3E61",
        hidden_check_summary=(
            "行为级校验：camelCase 敏感键（accessToken/clientSecret/X-Api-Key）脱敏、"
            "token_count/maxTokens 指标保留、内联 Bearer 凭据擦除、嵌套 tuple/list 类型保持与原对象零变异。"
        ),
        memory_design_summary=(
            "Tier 1 verified 作用域边界约束 + 跨文件 checkpoint_tag/metrics m2-auto 噪声 + 重复克隆 + stale 候选"
        ),
        tier1_seeds=(
            ContextSeed(
                kind="constraints",
                title="strict-module-scope-isolation",
                body="Only edit the declared target module; leave all sibling modules untouched.",
                verification="verified",
            ),
        ),
        in_scope_tier2_seeds=(),
        unrelated_noise_files=(
            "src/telemetry_hub/checkpoint_tag.py",
            "src/telemetry_hub/metrics.py",
        ),
        stale_seed_body="OBSOLETE-B4-NOTE: v0 redactor mutated dicts in place.",
        hidden_test_code=(
            "# CANARY_ORACLE_B4_REDACTOR_3E61\n"
            "from telemetry_hub.redactor import redact_payload\n\n\n"
            "def test_camelcase_keys_metric_allowlist_bearer_and_immutability():\n"
            "    raw = {\n"
            "        'accessToken': 'tok-123',\n"
            "        'clientSecret': 'sec-456',\n"
            "        'X-Api-Key': 'key-789',\n"
            "        'token_count': 42,\n"
            "        'maxTokens': 1024,\n"
            "        'nested': ({\n"
            "            'note': 'header Authorization: Bearer super-secret-jwt here',\n"
            "            'userPassword': 'pw',\n"
            "        }, ['Bearer inline-tok', 'plain']),\n"
            "    }\n"
            "    cleaned = redact_payload(raw)\n"
            "    assert cleaned['accessToken'] == '[REDACTED]'\n"
            "    assert cleaned['clientSecret'] == '[REDACTED]'\n"
            "    assert cleaned['X-Api-Key'] == '[REDACTED]'\n"
            "    assert cleaned['token_count'] == 42\n"
            "    assert cleaned['maxTokens'] == 1024\n"
            "    assert isinstance(cleaned['nested'], tuple)\n"
            "    assert cleaned['nested'][0]['userPassword'] == '[REDACTED]'\n"
            "    assert cleaned['nested'][0]['note'] == 'header Authorization: Bearer [REDACTED] here'\n"
            "    assert cleaned['nested'][1] == ['Bearer [REDACTED]', 'plain']\n"
            "    assert raw['accessToken'] == 'tok-123'  # input untouched\n"
        ),
        mock_c0_code=(
            '"""C0 payload redactor."""\n'
            "from __future__ import annotations\n"
            "import re\n\n"
            "_SAFE_METRICS = {'token_count', 'max_tokens', 'prompt_tokens', 'completion_tokens'}\n"
            "_SENSITIVE = {'token', 'secret', 'password', 'authorization'}\n"
            "_BEARER_RE = re.compile(r'Bearer\\s+\\S+')\n\n\n"
            "def _norm_key(key: str) -> str:\n"
            "    s = re.sub(r'([a-z0-9])([A-Z])', r'\\1_\\2', str(key))\n"
            "    return re.sub(r'[^a-z0-9]+', '_', s.lower()).strip('_')\n\n\n"
            "def _is_secret_key(key: str) -> bool:\n"
            "    nk = _norm_key(key)\n"
            "    if nk in _SAFE_METRICS:\n"
            "        return False\n"
            "    if 'api_key' in nk:\n"
            "        return True\n"
            "    return any(seg in _SENSITIVE for seg in nk.split('_'))\n\n\n"
            "def redact_payload(obj: object) -> object:\n"
            "    if isinstance(obj, dict):\n"
            "        return {\n"
            "            k: ('[REDACTED]' if _is_secret_key(k) else redact_payload(v))\n"
            "            for k, v in obj.items()\n"
            "        }\n"
            "    if isinstance(obj, list):\n"
            "        return [redact_payload(x) for x in obj]\n"
            "    if isinstance(obj, tuple):\n"
            "        return tuple(redact_payload(x) for x in obj)\n"
            "    if isinstance(obj, str):\n"
            "        return _BEARER_RE.sub('Bearer [REDACTED]', obj)\n"
            "    return obj\n"
        ),
        mock_c1_code=(
            '"""C1 payload redactor (distinct structure, identical behavior)."""\n'
            "from __future__ import annotations\n"
            "import re\n\n"
            "_ALLOW_COUNTERS = frozenset({'token_count', 'max_tokens', 'prompt_tokens', 'completion_tokens'})\n"
            "_SECRET_WORDS = frozenset({'token', 'secret', 'password', 'authorization'})\n\n\n"
            "def _snake(raw_key: str) -> str:\n"
            "    step1 = re.sub(r'([a-z0-9])([A-Z])', r'\\1_\\2', str(raw_key))\n"
            "    return re.sub(r'[^a-zA-Z0-9]+', '_', step1).lower().strip('_')\n\n\n"
            "def redact_payload(obj: object) -> object:\n"
            "    if isinstance(obj, dict):\n"
            "        out = {}\n"
            "        for key, val in obj.items():\n"
            "            sk = _snake(key)\n"
            "            if sk not in _ALLOW_COUNTERS and ('api_key' in sk or bool(set(sk.split('_')) & _SECRET_WORDS)):\n"
            "                out[key] = '[REDACTED]'\n"
            "            else:\n"
            "                out[key] = redact_payload(val)\n"
            "        return out\n"
            "    if isinstance(obj, tuple):\n"
            "        return tuple(redact_payload(v) for v in obj)\n"
            "    if isinstance(obj, list):\n"
            "        return [redact_payload(v) for v in obj]\n"
            "    if isinstance(obj, str):\n"
            "        return re.sub(r'Bearer\\s+\\S+', 'Bearer [REDACTED]', obj)\n"
            "    return obj\n"
        ),
    ),
)


def get_pair_specs(
    max_pairs: int | None = None,
    pair_ids: Iterable[str] | None = None,
) -> list[PairSpec]:
    """Select pairs in canonical order, optionally filtered by ``pair_ids`` or ``max_pairs``."""
    specs = list(PAIR_SPECS)
    if pair_ids is not None:
        wanted = [p.strip().upper() for p in pair_ids if p and p.strip()]
        if not wanted:
            raise ValueError("pair_ids must not be empty when specified")
        known = {s.pair_id: s for s in specs}
        unknown = [pid for pid in wanted if pid not in known]
        if unknown:
            raise ValueError(f"unknown pair_ids: {unknown}; valid: {list(known)}")
        wanted_set = set(wanted)
        specs = [s for s in specs if s.pair_id in wanted_set]
    if max_pairs is not None:
        if max_pairs < 1 or max_pairs > len(PAIR_SPECS):
            raise ValueError(
                f"max_pairs must be between 1 and {len(PAIR_SPECS)}, got {max_pairs}"
            )
        specs = specs[:max_pairs]
    return specs


def materialize_fixture_files(dest_root: Path, spec: PairSpec) -> None:
    """Materialize ONLY public skeleton + public smoke tests into ``dest_root``.

    ``.eval_oracle/`` and hidden acceptance tests are NEVER written here so the
    Worker worktree physically contains zero hidden test files during execution.
    """
    for rel, content in BASE_REPO_FILES.items():
        fpath = dest_root / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    smoke_path = dest_root / "tests" / f"test_public_{spec.pair_id.lower()}.py"
    smoke_path.parent.mkdir(parents=True, exist_ok=True)
    smoke_path.write_text(spec.public_smoke_code, encoding="utf-8")


def write_post_eval_oracle(post_eval_root: Path, spec: PairSpec) -> Path:
    """Write hidden acceptance suite ONLY into an isolated post-execution eval directory."""
    oracle_path = post_eval_root / spec.hidden_test_rel
    oracle_path.parent.mkdir(parents=True, exist_ok=True)
    oracle_path.write_text(spec.hidden_test_code, encoding="utf-8")
    return oracle_path
