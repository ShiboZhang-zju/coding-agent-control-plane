# Project-Centric LD System — Roadmap

本文档取代 [V0.2_PLAN.md](V0.2_PLAN.md) 作为后续路线图。
V0.2_PLAN 描述的是 **v0.2 阶段**（本地单用户控制平面），其范围已实现，
保留作为历史记录，不再作为前进方向。

产品定位：

> 一个 Human Owner 管理一个全局 **LD Agent**，LD 协调多个拥有独立上下文的
> **Project**，每个 Project 通过 **Coding Agent** 执行任务。
> Control Plane 是底层的执行治理层。

```text
Human Owner → LD → Project(Context/WorkItems/Sessions) → Control Plane → Worker
```

---

## 阶段总览

| 阶段 | 目标 | 依赖 | 状态 |
|---|---|---|---|
| M1 | Project Context Foundation | v0.2 已完成 | **已完成** |
| M2 | Project Context Update Loop | M1 | **已完成** |
| **M3** | Session Registry / Handoff | M1（M2 有益但非必需） | **确定性（T33）与真实 Worker（T34）验证通过；git commit checkpoint 路径未覆盖** |
| **M4-A** | Minimal LD（受限工具、结构化决策、单轮协调） | M1 + M2 | **已完成**（T32/T36 确定性 + T38a 真实模型与真实 Worker 单轮集成验收） |
| **M4-B** | 有界连续推进（持久化 Goal + 依赖任务确定性交接 + 恢复） | M3 + M4-A | **已完成**（T39/T40 确定性含崩溃注入与租约 fencing；T38b 真实模型严格闭环 25/25 Pass；T38c 真实故障恢复与副作用拒绝验证） |
| **M4-C** | 自动唤醒与运行时可靠性收口 | M4-B | **已完成**（T41–T49，含 T48 真实常驻服务双任务零人工闭环） |
| **M4-D** | Conversational LD（自然语言查询 / 提交 Goal / 阻塞解释 / 显式确认恢复） | M4-C | **已完成**（T50/T51/T52 确定性 + T53 真实模型与真实 Worker 对话闭环） |
| **M4-E** | 关联召回（Chain of Recall + Inline & Spill + Fast/Slow Path） | M4-D | **确定性完成**（T54 31 项 + T55 19 项 Pass；未运行真实模型/Worker） |
| **M4-F** | Markdown Project Memory MVP（导出/预览/显式 CAS 单条应用） | M4-E | **确定性完成**（T56–T61；未运行真实模型/Worker） |
| **UI-0** | 只读项目管理驾驶舱（本地 Web Dashboard） | M1–M4 + G1 | **已完成**（32 项确定性测试 + 真实 HTTP/浏览器验证） |
| **UI-1 / 1b** | Web LD Interaction + 控制台发布目标 | UI-0 + M4-D | **已完成**（T65/T66 34/34 真实闭环通过） |
| **UI-2 / UI-3** | `needs_human` 处理入口 + 发布两步确认 + 中文化与可读性修复 | UI-1 | **已完成**（`test_ui2_*` / `test_ui3_*` + Playwright 验证） |
| **UI-4 / UI-5** | 全局会话项目路由、跨项目组合视图与本机项目登记 | UI-2/3 | **已完成**（`test_ui4_*` / `test_ui5_*` + Playwright 验证） |
| **中观架构加固（Phase 1–4B）** | 记忆候选治理、统一 SQLite UoW、`starting` 超时回收、防篡改行为 Verifier、细粒度写门控、上帝类/前端 ES Modules 拆分、厂商边界纯化、节流心跳 | UI-5 + P0 权限 | **确定性验证完成**（Phase 1–4B 专项 + 18 个离线回归 + 全量 pytest；T62 真机对照复测待跑） |
| M5 | Distributed Workspace | M1–M4 | 未实现（明确暂缓） |

**UI-0 不是 M5，也不是新阶段。** 它是当前单机 MVP 的**可视化扩展**：
读的是同一份 SQLite Ledger，用的是同一套 `ProjectService` / `LDGoalStore` 查询，
不新增 Agent、状态机、事件总线、调度器或缓存数据库，也不改变任何执行链路。
它只有一种能力——把已有事实投射成一个 Owner 能一眼看懂的页面。UI-1 在保持
UI-0 默认模式不变的前提下，只把现有 M4-D `LDChat` 接到本地网页；审批、任务取消、
Context 修改仍不开放。

依赖是**功能依赖**而非排期依赖。M4-B 的依赖任务交接走控制平面确定性
升级（`checkpoint_mode=reachable`），不把 Handoff 暴露为模型决策。
M5 之前不得宣称支持跨机器协同。

---

## M1 — Project Context Foundation ✅ 本轮完成

### 交付

| 交付物 | 实现位置 |
|---|---|
| Project Context Store（6 类知识、项目隔离、版本 CAS、revision 历史） | `controlplane/project_context.py` |
| 验证状态（`verified` / `candidate` / `unverified`）+ 证据要求 | 同上 `verify_entry()` |
| 安全域（`local` / `shareable`，无自动同步） | 同上 + `get_project_context(include_shareable=…)` |
| 来源与追溯（`source` / `evidence_refs` / 时间戳 / revision 快照） | 同上 |
| Workspace 表 + `projects.root` → 默认本地 Workspace 自动映射 | `controlplane/store.py` |
| SessionReference 表（project ↔ workspace ↔ session ↔ task ↔ attempt） | 同上 + 提交路径写入 |
| Context Builder（固定结构、字符预算、标签/关键词筛选） | `controlplane/context_builder.py` |
| 硬约束完整注入（`constraints` 不受预算截断） | 同上 |
| 前置条件缺失 → 阻塞缺口，不编造 | `ContextBuildBlocked` / `built.gaps` |
| Effective Prompt 冻结 + `original_task` / `context_version` / `context_entry_refs` 落库 | `ControlPlane.enqueue()` + `plane._new_record()` |
| 审批绑定执行内容（`digest_scope` 含 workspace + context_version） | `plane.task_digest(extra_scope=…)` + `_dispatch_record()` |
| 项目级查询 Facade | `controlplane/project_service.py` |
| CLI 项目上下文命令 | `scripts/controlplane_cli.py` |
| PID 三态判断 | `ControlPlane._process_alive()` |
| 降级标记 I/O 诚实化 | `TaskStore._write_degraded_marker()` / `recover_degraded()` |

### 可测试的退出条件（全部已实际执行）

| # | 退出条件 | 测试 | 结果 |
|---|---|---|---|
| 1 | A 项目知识不会注入 B 项目 | T27-A | Pass |
| 2 | 不同项目可同名条目；同项目同名冲突 | T27-A | Pass |
| 3 | 并发更新同版本仅一个成功，另一个得显式冲突 | T27-B | Pass |
| 4 | 版本重启后不丢失 | T27-B | Pass |
| 5 | 来源/证据/时间戳可追溯，无证据不得 verify | T27-C | Pass |
| 6 | 未验证知识不是硬约束；`local` 与 `shareable` 可区分 | T27-D | Pass |
| 7 | 新任务获得项目背景与硬约束 | T28-A | Pass |
| 8 | Effective Prompt 可从 Ledger 追溯 | T28-A | Pass |
| 9 | 入队后改上下文不改变原任务 Prompt | T28-B | Pass |
| 10 | 改已审批的实际派发内容不能复用旧审批 | T28-C | Pass |
| 11 | 缺前置条件 → 阻塞，不入队、不调 Worker | T28-D | Pass |
| 12 | 旧 enqueue/dispatch 行为与 digest 不变 | T28-E | Pass |
| 13 | `pid_alive()=None` 不判 lost、不释放容量 | T29-A | Pass |
| 14 | 降级标记写失败不宣称跨重启保护 | T29-B | Pass |
| 15 | 审计日志/标记删除失败不得解除执行禁令 | T29-C | Pass |
| 16 | 不可读标记仍降级 | T29-D | Pass |
| 17 | CLI 端到端（README 示例） | T30 | Pass |

### 明确不做（M1 范围外）

- 不接 LLM，不做任何自动规划。
- 不自动回写知识（显式调用才写）。
- 不做远程派工；非 `local` workspace 直接判为阻塞。
- 不引入向量库 / 知识图谱 / 第三方 Memory 框架。
- 不重建数据库、不删除 `projects.root`、不破坏现有 CLI。
- 不做 HTTP 接口。

### 已验证 vs 未验证

**已验证（真实执行）**：上表 17 项，证据 `evidence/project/T27|T28|T30*.json`、
`evidence/recovery/T29-reliability-edges.json`。

**未验证**：
- Project Context 与**真实 CodeBuddy Worker** 的端到端组合（T27–T30 全用 stub adapter，
  不启动 Worker）。真实派发路径本身由既有 T11/T12/T14 覆盖，但两者叠加未跑。
- 大量条目（超出预算）时的筛选质量——只验证了预算生效与硬约束不截断，
  没有评测"选中的条目是否真是最相关的"。
- 非 ASCII（中文）上下文的预算估算精度（按字符计，非 token）。

---

## M2 — Project Context Update Loop ✅ 本轮完成

### 目标

让项目知识在执行后**自动**长出来，同时不让 Agent 的猜测污染事实。

### 交付

| 交付物 | 实现位置 |
|---|---|
| 三类终态 verdict → 叙述性 `progress` 候选 | `controlplane/context_update.py` |
| 从 attempts / events / assertions / warnings 提取 `knowledge` 候选 | 同上 `_knowledge_body()` |
| 每个 task/attempt 的脱敏证据快照 | `evidence/project-updates/` + `sanitize_evidence.write_evidence()` |
| 数据库级幂等回执与跨进程 claim | `context_update_receipts` + `TaskStore.claim_context_update()` |
| CAS 冲突保留为独立 `needs_merge` 候选 | `ProjectContextUpdateLoop._preserve_conflict()` |
| Runtime 终态验收自动触发 + 显式安全重放 | `ControlPlane._sync_project_context()` / `update_project_context()` |
| verdict 已提交、回执未提交的崩溃窗口恢复 | `reconcile_project_context_updates()` |
| CLI 重放与回执查询 | `project context-sync-task` / `context-update-log` |

### 最小交付

1. **验收后生成进度更新**：`verified/rejected/inconclusive` 三类结果分别映射为
   `progress` 条目的候选草稿（`candidate`，非 `verified`）。
2. **从执行证据提取候选知识**：从 `attempts` / `events` / `assertion_results` /
   `warnings` 中提取"这次发现了什么"，写成 `knowledge` 候选条目，带
   `source=task:<id>` 与 `evidence_refs`。
3. **已验证事实与推测分离**：自动生成的一律 `candidate`；只有带证据且经人（或
   确定性规则）确认的才升 `verified`。硬约束**永不**由自动流程创建。
4. **版本冲突处理**：回写使用 CAS；冲突时保留双方，标记 `needs_merge`，不静默覆盖。
5. **同一事件幂等回写**：以 `(task_id, attempt_id, entry_kind, entry_title)` 为幂等键，
   重放同一次验收不会产生重复条目。

### 退出条件（全部已实际执行）

| # | 退出条件 | 测试 | 结果 |
|---|---|---|---|
| 1 | verified / rejected / inconclusive 均生成 progress + knowledge | T31-A | Pass |
| 2 | 自动条目全部为 candidate，且只有 progress / knowledge | T31-A、T31-D | Pass |
| 3 | evidence_refs 非空、位于 evidence/ 且文件真实存在 | T31-A | Pass |
| 4 | 同一验收重复重放不新增条目、不增加上下文版本 | T31-B | Pass |
| 5 | 两个独立 SQLite 连接并发提交同一 CAS 版本：一胜一 needs_merge | T31-C | Pass |
| 6 | 冲突双方 body 均保留，无静默覆盖 | T31-C | Pass |
| 7 | 自动 constraints、自动 verified、跨项目写入全部拒绝 | T31-D | Pass |
| 8 | verdict 已提交但无回执的任务可恢复，完成后不再重复扫描 | T31-E | Pass |

证据：`evidence/project/T31-context-update-loop.json`。

### 明确不做

- 不做 LLM 总结式回写（第一版用确定性规则）。
- 不允许自动修改 `constraints`。
- 不做跨项目知识提升（A 的结论不会自动变成 B 的结论）。

### 已验证 vs 未验证

**已验证（stub Worker）**：上表 7 项；真实运行了终态验收钩子、SQLite 幂等回执与
双连接并发冲突路径。

**未验证**：Project Context 自动回写与真实 CodeBuddy Worker 的组合尚未端到端执行；
当前知识提取只使用确定性结构化字段与警告代码，不评估自然语言总结质量。

---

## M3 — Session Registry / Handoff ✅ 确定性与真实 Worker 验证通过

### 目标

一个 Project 下可以登记多个 Session，且**新 Session 不需要旧 Session 的完整聊天记录**
就能继续工作。

### 最小交付

1. Project 下登记多个 Session（`session_references` 已有表，补齐写入点）。
2. 完整保存 `node / worker_instance / session / task / attempt` 关系链。
3. 创建新 Session 时，用 Project Context + 已派发任务的事实重建工作状态，
   而不是要求 `--resume` 旧会话。
4. 一个可执行的**交接验证**：Session A 做到一半 → 关闭 → Session B 用
   Project Context 继续 → 产出通过验收。

### 已实现的功能切片

| 交付物 | 实现位置 | 当前状态 |
|---|---|---|
| Snapshot 观测时登记 Session，不再写 enqueue 空占位 | `ControlPlane._save_snapshot()` | 已实现；T33 Pass |
| `node / worker_instance / session / task / attempt` 完整链 | `TaskStore.observe_session_reference()` | 已实现；T33 Pass |
| Attempt 级唯一绑定 + 异 Session 冲突显式转人工 | `session_references` 部分唯一索引 + Store/Plane | 已实现；T33 Pass |
| 只读 Handoff Prepare（来源/Session/Workspace/checkpoint/context） | `controlplane/handoff.py` | 已实现；T33 Pass |
| Handoff Submit 创建普通 WorkItem，来源与 checkpoint 原子落 metadata | `ProjectService.submit_handoff()` | 已实现；T33 Pass |
| 提交前重检、冻结 Prompt/context/workspace、内容签名幂等 | 同上 + `ControlPlane.enqueue()` | 已实现；T33 Pass |
| CLI `project handoff-prepare / handoff-submit / sessions` | `scripts/controlplane_cli.py` | 已实现；T33 Pass |

实现采用的最小模型是：

```text
session_references（增强现有表）
+ 来源/Session/checkpoint/context 随目标 WorkItem 原子落库
+ 复用 attempts / events / idempotency / approval / verdict
```

没有新建 `sessions + session_attempt_links + handoff_intents`，也没有新建
Handoff 状态机或第二份验收真相。

### 退出条件

- 关闭 Session A（进程退出）后，Session B 从 Project Context 能回答：
  项目目标、当前进度、上次结论、下一步。
- 交接验证任务在"无旧会话"条件下通过验收（`verified`）。
- SessionReference 中不存在指向已删除项目/工作区的悬挂记录（或悬挂被显式标记）。

**当前退出判定：核心条件已满足（T33 + T34）。** 交接验证在真实 Worker 上完成
（Session B 不读旧 transcript、不 resume，verdict=verified）；Session Registry
无悬挂歧义（T33 M3-12）。唯一未覆盖：git commit 形式的 checkpoint（worker job
不映射 `head_commit`，真实交接当前只能 `context_only`；补齐 commit 映射后需
重跑 T34 的 checkpoint 分支）。

完整待验证问题、影响与复现方法见 [KNOWN_ISSUES.md](KNOWN_ISSUES.md)。

### 明确不做

- 不承诺原生 Session 可跨机器直接迁移。
- 不在本阶段做自动上下文摘要压缩（超预算时先按 M1 的预算规则截断）。

---

## M4-A — Minimal LD ✅ 已完成（确定性 + 真实集成验收）

### 目标

唯一的全局 LD 接上 M1/M2 的确定性工具，完成一次可审计、可 dry-run、
默认转人工的最小协调，不扩展为自主循环。

### 已实现功能切片

| 交付物 | 实现位置 | 安全/语义边界 | 当前状态 |
|---|---|---|---|
| LD Tool Facade | `ld/tools.py` | M4-A 原始 7 个工具；M4-E 新增 2 个只读召回工具。不开放 context 写、approve/deny、Handoff、Policy、直接 Worker 派发；提交签名绑定 Workspace/Assertions/执行意图但不绑定 Context Version | T32 + T54/T55 Pass（确定性） |
| 任务状态确定性投影 | `ProjectService.get_task_status()` | Worker state 与 control-plane verdict 分离，不暴露/修改 Effective Prompt；投影 LD goal/signature 引用 | T32 Pass |
| 结构化决策 | `ld/decision.py` | `inspect / submit_task / wait / request_human / finish`；严格拒绝未知字段与命令参数 | T32 Pass |
| 单轮协调器 | `ld/coordinator.py::LDCoordinator.run_once()` | 可注入最小模型接口；无模型明确返回 `model_not_configured` | T32 Pass |
| 确定性人工门控 | `ld/coordinator.py` | 读取在授权项目范围内允许；新提交遇到 approval/dispatch unknown/lost/session conflict 时默认 `request_human` | T32 Pass |
| 可核验 `finish` | `ld/decision.py` + `ld/coordinator.py::_finish()` | 至少一个 `verified` WorkItem 必须带当前目标稳定指纹；项目计数只能作辅助条件 | T32 Pass |
| 最小 CLI | `scripts/ld_cli.py` | 同一 Ledger；`--decision-json` 仅读结构化数据；不调 Worker | T32 Pass |

### 决策 Schema（`m4-a.v1`）

所有决策都必须有且只有：

```json
{
  "action": "inspect | submit_task | wait | request_human | finish",
  "project_id": "prj-... or null",
  "reason": "non-empty string",
  "evidence_refs": ["ledger/context/task references"],
  "parameters": {}
}
```

- `inspect`：只能选 `list_projects / get_project_brief / get_project_progress /
  get_project_tasks / get_task_status / get_task_provenance`。
- `submit_task`：必须含 `task + idempotency_key`；可选产物断言、优先级、标签、
  前置条件、本地 Workspace 与 timeout；不允许 `allow_blocked / policy / metadata`。
- `wait`：必须含 `task_id`。
- `request_human`：必须含 `question`，可带 `blocking_reasons`。
- `finish`：必须有非空 `evidence_refs`，并明确引用至少一个 `verified_task_id`
  或 `task_verdict=verified` 条件；执行时重新查 Ledger，且至少一个任务必须携带
  当前 Human Owner 目标的稳定 SHA-256 引用。项目计数只能作为辅助条件。

`python / shell / command / code / approve / deny / handoff / effective_prompt`
等不在 Schema 内的控制字段一律拒绝。

### 安全域与模型输入

- 协调器默认不向模型开放任何 Project Context 安全域。
- 注入模型时必须显式设置 `model_authorized_security_domains`；只有获准的
  `shareable`/`local` 条目标题与进度才进入有限决策输入。
- Human Owner 目标默认标为 `local`；模型未获该域授权时不调用模型。
- 项目 root、Effective Prompt、未获准域的内容始终不进入决策输入。

### 退出条件（部分执行）

1. 7 个 LD 工具的白名单与禁止路径测试通过。
2. 五种动作、未知字段、命令注入、跨项目与 `finish` 证据校验通过。
3. `dry_run=True` 不新增 WorkItem；非 dry-run 最多提交一个普通任务。
4. 所有指定异常状态均转 `request_human`，且没有 approve/deny/Handoff 路径。
5. 未授权模型输入不含 `local` body/root/Effective Prompt。
6. 绝不仅凭 Worker state 返回 `finish`。

T32 已在不启动 Worker 的前提下覆盖七工具白名单、五种动作、四类异常门控、
未知命令字段、项目任务查询作用域、模型输入安全域、CLI、提交请求签名、
跨连接并发冲突、当前目标 finish、dry-run 与无模型路径，证据为
`evidence/project/T32-m4a-deterministic.json`。T36
（`evidence/project/T36-m4-model-boundary.json`）以本地假端点确定性覆盖真实
模型传输层：错误分类（HTTP/超时/非法响应）、fail-closed、未授权域不调用
模型、provenance 模型视图过滤（M4B-01 解决）。

**当前退出判定：M4-A 集成验收已满足。** 真实模型（OpenAI-compatible
端点，`ld/model.py::OpenAIChatModel`，无 SDK 依赖）+ 真实 CodeBuddy Worker
的单轮链路已完整执行：结构化 submit_task → context 注入 → Runtime 派发 →
Verifier 双断言 verified → M2 自动上下文更新，证据为
`evidence/project/T38a-m4a-real-single-turn.json`。M1/M2 回归（T26–T31）
复跑全部 Pass。

### 明确不做

- 不做多 LD 协同。
- 不做自动审批。
- 不做跨项目资源抢占策略（先 FCFS + 优先级）。
- 不做无限自主循环、复杂 Goal DAG 或引入 Agent Framework。
- M3 验收前不向 LD 开放 Handoff。

---

## M4-B — 最小连续推进（有界 Goal）✅ 真实闭环验证通过（T38b 25/25）

### 目标

Human Owner 只声明一次目标；LD 在有限预算内查询项目、提交任务、等待验收、
根据真实 verdict 继续派发，最终完成或显式转人工。不做无限自主循环。

### 交付

| 交付物 | 实现位置 | 语义边界 |
|---|---|---|
| 持久化 Goal 状态（`ld_goals` + `ld_goal_decisions`） | `ld/goal_store.py` | 确定性 goal_id（project+goal 派生）；状态与 Ledger 验收完全分离；追加式决策历史；跨进程时间盒租约；`resume` 仅限人工恢复 needs_human |
| 有界连续推进 `run_goal()` | `ld/coordinator.py` | 每轮恰好一个可审计转换；决策/任务预算、停滞检测、模型失败全部转显式 needs_human |
| 等待与恢复 | 同上 + CLI `run-goal` | 等待中任务让 Goal 停在 waiting，由 Runtime 或下次调用推进；进程重启后从 Ledger 恢复，不重复提交；`--resume` 人工处理阻塞后显式恢复 |
| 依赖任务确定性交接 | `LDTools.submit_goal_handoff` + `checkpoint_mode=reachable` | 同 Goal 存在 verified 前序时，新任务由控制平面（非模型）升级为 session handoff：merge 前序已验收代码到自己的工作分支，绝不触碰默认分支 |
| provenance 模型视图 | `LDTools.get_task_provenance(allowed_security_domains=…)` | Effective Prompt 与任务原文永不进入模型可见结果（M4B-01 解决） |

### 退出条件

- 一次目标声明驱动两个存在真实代码依赖的任务，由两个独立 Session 完成，
  前序验收代码被后继真实消费（merge），全部通过 Verifier 验收。
- A 完成、B 未派发时重启 LD：恢复同一 Goal，不重派 A，正确继续 B。
- 多项目隔离：A 的知识不注入 B，未授权模型读不到本地敏感内容。
- 连续推进全程不绕过审批、不改写验收、不自动合并默认分支。

### 验证状态

**当前退出判定：核心条件已满足（T37/T39/T40 确定性 + T38b 真实严格闭环 + T38c
真实故障恢复）。**

- T37/T39/T40 确定性验证（无 Worker；T39 含真实子进程 `os._exit` 崩溃注入，
  80 项全 Pass）：`evidence/project/T37-m4-goal-advancement.json`、
  `T39-m4-goal-reliability.json`、`T40-m4-checkpoint-safety.json` ——
  生命周期（submit A → wait → A verified → B 作为 handoff 提交且 prompt 含
  merge 指令 → B verified → finish completed）、needs_human → 人工"继续" →
  finish 的完整闭环（步号连续、报告恰含本 Goal 的 A/B、排除其他 Goal 任务）、
  四个持久化边界崩溃恢复（不重复派工、不调模型）、双进程租约竞争与失租
  fencing、心跳续租、7 种不可证明 checkpoint 状态零副作用阻塞。
- T38b 真实严格闭环（配置的本地 OpenAI 兼容决策端点 + 真实 CodeBuddy Worker，
  25/25 全 Pass）：`evidence/project/T38b-m4-real-e2e-strict.json` —— 一次
  目标声明：A 实现 `load_config`（agent 真实运行测试并 commit，verified）→
  重启的 LD（CLI 子进程）恢复同一 Goal 提交 B —— B 是 handoff WorkItem
  （source=A），agent 真实执行 `git merge`（A 的 checkpoint 是 B HEAD 的祖先、
  B worktree 内全部预置测试通过）、commit、verified → LD 依据两个 verified
  证据 finish，Goal `completed`；最终报告恰含本 Goal 的 A/B 两个任务、历史
  连续、无 pending 步、**Owner 介入次数 0**；main 分支 tip 全程未动；多项目
  隔离全部通过。
- T38c 真实故障恢复与副作用拒绝（13/13 Pass）：
  `evidence/project/T38c-m4-real-recovery.json` —— B 因 Bash 权限被拒卡死后
  人工取消 → LD fail-closed 转人工 → Owner "继续" ×2（含一次控制平面拒绝
  bypassPermissions 的真实拦截）→ 补交任务 B' 真实 merge + 全部测试通过 +
  commit，但因 agent 误在项目根执行 git 命令（真实越界副作用）被 Verifier
  **正确判 rejected**（断言全绿不覆盖副作用）→ 任务预算耗尽，Goal 正确
  fail-closed 到 needs_human。
- T38 首轮真实端到端（16 项 Pass，按其断言集）：
  `evidence/project/T38-m4-real-e2e.json` —— 执行与交接层的首次真实验证。
- 已知限制（`docs/KNOWN_ISSUES.md` T38-F01/F02/F05）：真实决策模型偶发保守
  转人工（`--resume` 解锁，T38b 本轮零介入）；agent job 的 worker 权限模式
  要求项目级 `permissions.allow`（T38 fixture 已内置）；首跑中模型选择
  `git_clean` 断言 + agent 未 commit 导致正确 rejected，已通过目标文本引导
  缓解。

---

## M4-C — 自动唤醒与运行时可靠性收口 ✅ 真实黑盒闭环通过（T43/T44）

### 目标

Human Owner 只提交一次 Goal，系统自动完成
`LD 决策 → 派发 → Worker → Verifier → Project Context → 唤醒 LD → 下一次决策`
直到 `completed`，**不需要人工反复执行 `ld run-goal`，也不需要测试脚本推动 LD**。

### 交付

| 能力 | 实现位置 |
|---|---|
| 确定性 Goal 调度器（不是第二个 Agent） | `ld/goal_runner.py` — `LDGoalRunner` |
| 调度簿记（last_signature / 退避 / 失败与停滞计数） | `ld/goal_runner.py` — `GoalRunnerStore` |
| Runtime 内嵌推进（独立线程，共享 Ledger） | `controlplane/runtime.py` — `goal_runner=…` + `--advance-goals` |
| 独立调度进程（Control Plane 不导入模型客户端时） | `scripts/run_ld_goal_runner.py` |
| Handoff Checkpoint 引用保护 | `controlplane/handoff.py`、`controlplane/plane.py` |
| 模型输出瑕疵 vs 策略违规分离 | `ld/decision.py` — `DecisionPolicyError`；`ld/coordinator.py` |

### 调度语义（本轮核心契约）

| Goal 状态 | Runner 行为 |
|---|---|
| `active` | 无其他执行者时推进 |
| `waiting` + WorkItem 在跑 | 不调用模型（`wait`），只记 skip |
| `waiting` + WorkItem 已验收 | 自动唤醒 LD，进入下一次决策 |
| `waiting` + 任务异常门控 | 交给既有异常门控（`needs_approval` / `suspected_lost` / …）转人工 |
| `needs_human` | 不自动恢复、不调用模型 |
| `completed` | 不再推进 |
| `failed` | 不自动重启 |

- **只在观测状态确实变化时调用模型。** `goal_wake_signature` 由 Goal 行、当前
  WorkItem 的 state/verdict/queue_status 与决策计数共同决定；签名相同即 skip。
  Pending Step 例外：它是未完成的工作，签名里不含它，崩溃不能被当成"没变化"。
  **未完成推进流例外（M4-C 收口）**：凡是留下 Goal 为 `active` 的推进（典型是
  `inspect` 查询决策、单次 Quantum 耗尽正常让出）都**不确认**签名，下一轮
  sweep 继续唤醒 LD，由无进展连击上限有界升级转人工；失租/陈旧失败路径同样
  不写签名（否则他方未处理的失败会被去重吞掉，退避策略失效）。
- **预算分两层。** 单次调度 Quantum（`--goal-max-decisions/--goal-max-tasks`，
  默认 1/1）耗尽即正常让出，绝不停 Goal；Goal 生命周期总预算
  （`ld_goals.max_decisions_total/max_tasks_total`，`--goal-lifetime-*` 指定，
  默认 24/4）首次推进一次性盖章，跨重启持久，`resume` 不重置不扩大，仅人工
  显式 `set_lifetime_budget` 可调；达到总预算进入明确 `needs_human`。
- **失败可查询、有限退避、最终转人工。** 模型传输失败/输出结构不完整按
  `base * 2^(n-1)` 退避（上限 `max_backoff_s`），达到
  `max_model_failures` 后经 `stop_goal_if` **条件升级**为
  `needs_human` 并停止调用：仅当 Goal 仍可推进、决策计数与观察一致且无其他
  存活租约时生效——陈旧 Runner 的失败升级无法覆盖他方已完成/推进中的 Goal。
- **不自动忽略 `request_human`。** 模型自己说转人工，Goal 就停在
  `needs_human`；重复无进展决策也会停滞转人工。
- **进度没有第二份真相。** Runner 只写调度簿记；任务成败一律读 Ledger，
  `ld_goals` 只记目标推进。

### Checkpoint 引用保护（任务 A）

`submit_handoff()` 现在先把 WorkItem 持久化为 `checkpoint_unprotected`（一个
`claim_next_ready` 永不领取的状态），再尝试 `update-ref`。因此
"行已提交、引用未写入"的崩溃窗口不再可派发；只有 CAS
（`promote_deferred_queue`）成功才翻到 `ready`。派发路径 `plane._dispatch_record`
在创建 attempt、抓 baseline、扣并发槽**之前**再复核一次引用，任何不一致
（引用被删、对象不可达、引用指向别的 commit）都退回
`checkpoint_unprotected` 并记录事件。重启后 `reconcile_handoff_checkpoints`
用 WorkItem 自带的 `(task_id, checkpoint_ref, cwd)` 幂等恢复。

### 验证状态

- T41 `evidence/project/T41-handoff-checkpoint-gate.json`：A1–A8 全 Pass ——
  `update-ref` 真实失败、对象不存在、保护前崩溃、重复恢复、引用被删、
  引用指向他处、两进程并发恢复、正常交接不受影响。所有失败场景断言
  `worker_not_started=true` / `no_dispatch_attempt=true` /
  `checkpoint_not_ready=true`。
- T42 `evidence/project/T42-ld-goal-auto-wakeup.json`：B1–B6 全 Pass ——
  零手工调用闭环、Runtime 集成、终态 Goal 不唤醒、失败退避与转人工、
  Pending Step 不调模型对账、模型输出瑕疵可重试但策略违规永久关闭。
- T43 `evidence/project/T43-m4c-autonomous-e2e.json`：**真实模型 + 真实
  CodeBuddy Worker** 黑盒验收。Goal 提交 1 次、手工 `run-goal` 0 次、
  手工提交任务 0 次；1 个 WorkItem verified，worktree 内 `pytest` 3 passed，
  LD 自动 `finish` → `completed`。注意：T43 由测试脚本以
  `run_due(force=True)` 驱动 Runtime 调度，属"脚本驱动"运行模式；
  "独立服务自行调度"模式由 T48 验证。
- T44 `evidence/project/T44-m4c-dual-project.json`：**双项目并行独立运行**。
  两个 Goal 同时在一个 Runtime 上推进，各自 1 个任务、全部 verified、
  worktree 在各自仓库、`pytest` 各自全绿、main 未动；任一项目的 local
  秘密条目既不出现在另一项目的 Effective Prompt，也不出现在其 model view /
  progress 投影里。
- T45 `evidence/project/T45-goal-budget-semantics.json`：预算语义 A1–A6 全
  Pass —— Quantum 耗尽不转人工、总决策/任务预算跨唤醒不可突破、重启不重置、
  `resume` 不隐式增预算（仅显式 `set_lifetime_budget` 可调）、旧版 Ledger
  迁移后行为正确。
- T46 `evidence/project/T46-inspect-continuation.json`：inspect 连续推进
  B1–B8 全 Pass —— inspect→submit、inspect→inspect→submit、inspect→
  request_human、无进展上限、重启续推、查询结果按安全域门控不泄露、
  Worker 运行期不重复调用、Pending Step 优先对账。
- T47 `evidence/project/T47-runner-concurrency-fencing.json`：多 Runner 并发
  C1–C6 全 Pass（每场景两个真实 OS 进程 + 独立 SQLite 连接）—— 并发恰一
  WorkItem、陈旧升级不覆盖 completed（含正向对照）、失租 fenced 写入被拒、
  跨进程重启续推、重复失败仅一次有效升级、单 Goal 失败不阻塞其他 Goal。
- T48 `evidence/project/T48-real-service-autonomous.json`：**真实常驻服务双任务
  自动接续**（`run_controlplane.py --advance-goals` 服务进程 + CodeBuddy HTTP
  服务 + 真实 LLM；测试脚本只创建项目/提交一次 Goal/读 Ledger，从不调用
  `run_due(force=True)` 等外部驱动）。**R1 + R2 全 Pass**：R1 零人工闭环
  （A verified → 自动唤醒 → B 以新 Session handoff 接续 A 的 checkpoint、
  A commit 为 B HEAD 祖先、B worktree 预置测试全绿 → 自动 finish 恰含 A/B →
  `completed`，人工恢复 0 次）；R2 在 A verified 后杀死 Runtime 进程，新服务
  进程自动发现 Waiting Goal 提交 B 并完成（服务重启 1 次、人工恢复 0 次）。
  真实模型为环境配置的 DeepSeek 端点；首轮暴露的模型侧缺陷（分支指令误读、
  断言缺 target）通过明确目标文本 + 校验错误反馈重试修复（见 KNOWN_ISSUES
  M4C-11）。
- T49 `evidence/project/T49-project-failure-isolation.json`：双项目失败隔离
  全 Pass（确定性、真实验证路径：A 的断言经 Verifier 真实判 rejected → LD
  request_human 停摆，B 同时自动完成；全局并发限制、退避隔离、知识隔离、
  报告隔离均成立）。真实 CodeBuddy 失败路径集成验证为已知缺口。

### 明确不做

- 不做无限自主循环（预算、停滞检测、失败转人工仍在）。
- 不做 M5 跨机器执行；`node_id != 'local'` 依旧阻塞。
- 不做第二套自动唤醒实现：Runtime 内嵌与独立进程共用同一个 `LDGoalRunner`。
- 不做 Goal DAG / 多 LD 协商 / Feature-Issue / Dashboard。

---

## M4-D — Conversational LD ✅ 确定性完成（T50）

### 目标

Human Owner 可以持续对话地管理项目，而不是反复手敲命令：查询进度、提交
Goal、解释阻塞、查询项目知识，并用显式确认解除 `needs_human`。

**这不是一个新的 LD Agent。** 它是交互与意图路由层：

```text
Human Owner ──自然语言──> LDChat（意图分类 + 确定性渲染）
                              ├─ 读 Ledger / Goal / Project Context
                              ├─ 复用 LDGoalStore（submit_goal / resume_goal）
                              └─ 复用既有 LDCoordinator + LDGoalRunner
```

### 交付

| 交付物 | 实现位置 | 边界 |
|---|---|---|
| 对话持久化（`ld_conversations` / `ld_messages`） | `ld/chat_store.py` | 只存文本、意图、所依据的事实快照；不存任务状态/verdict/知识 |
| 严格对话意图 schema（`m4-d.v1`，9 种意图） | `ld/chat_intent.py` | 未知意图/字段/参数 = 策略违规（永不重试）；缺字段 = 可重试形状缺陷 |
| 会话层与确定性渲染 | `ld/chat.py` | 无执行权限：不派工、不审批、不写知识、不改验收 |
| 意图分类模型（独立 system prompt，与决策模型分离） | `ld/model.py::OpenAIChatIntentModel` | 只能输出意图；不能输出命令或自由文本动作 |
| 无模型时的确定性关键词路由 | `ld/chat.py::HeuristicIntentRouter` | 没配端点也能用；回答标注 `intent_source` |
| CLI `chat` / `conversations` / `conversation` | `scripts/ld_cli.py` | 一次性与交互式共用同一实现；跨命令默认续最近会话 |

### 对话语义（本轮契约）

- **对话记忆 ≠ 项目记忆 ≠ Ledger。** 对话回答"刚才在聊什么"；项目知识回答
  "项目确认过什么"；Ledger 回答"实际跑到哪"。重开会话重新读 Ledger，绝不把
  上次聊天摘要当进度。
- **读意图不产生任何副作用。** 一次只读问答不新增 WorkItem、不新增 context
  条目、不增加 context_version/revision。
- **写意图只有两个，且都走既有机制。** `submit_goal` 复用确定性 `goal_id`，
  同一目标重复提出只复用不新建；`resume_goal` **必须先暂存**，只有下一条消息
  是精确确认词（`confirm` / `确认` 等）才经 `LDGoalStore.resume()` 生效。
  "yes, and also deploy" 不是确认；任何其他句子会作废暂存动作。
- **恢复不增预算。** 对话恢复等同人工 `resume`：决策/任务生命周期预算不变，
  仅人工 `set_lifetime_budget` 可调。
- **阻塞解释来自真实证据。** 回答包含 attention flags、失败的断言、
  `rejected/inconclusive` verdict 与 Goal 的 stop reason，而不是模型措辞。
- **`verified` 的语义照样收紧。** 对话明确说明 verdict 只是"声明的验收条件
  通过"，不是工程质量保证。

### 退出条件与实际结果

| # | 退出条件 | 结果（T50） |
|---|---|---|
| 1 | 项目列表/状态/阻塞/任务/知识查询均由 Ledger 渲染 | Pass（A 段 13 项） |
| 2 | 对话内提交 Goal，由既有 Runner 推进，回报真实 verdict | Pass（B 段，2 次 sweep 到 `completed`） |
| 3 | `resume` 必须显式确认；取消/跑题/无暂存确认均不生效 | Pass（C 段 12 项） |
| 4 | 对话不产生第二份真相，删除会话不影响进度 | Pass（D 段 8 项） |
| 5 | 意图 schema 是真实门控（策略 vs 形状分离） | Pass（E 段 12 项） |
| 6 | 疑问/引用/否定不误提交；未注册项目不建 Goal；重复 Goal 不改预算 | Pass（T51，6 段） |
| 7 | 未授权历史不外发；确认绑定版本；并发确认最多一次 | Pass（T52，5 段） |
| 8 | 当前消息也受授权门控；长目标身份一致；签名跨进程稳定 | Pass（T53 确定性，9 段） |
| 9 | 真实模型对话 → 真实 Worker 执行 → 从 Ledger 回报 | Pass（T53 真实） |

证据：`evidence/project/T50-conversational-ld.json`（确定性：脚本化意图分类器 +
脚本化决策模型 + stub adapter）。另外用真实 CLI 进程做过一次跨进程手工冒烟
（一次性多轮 → `submit_goal` → 暂存 `resume_goal` → 下一进程 `确认` 生效且预算
未变），该冒烟不产出证据文件。

### M4-D Safety Closure（2d478ae 审查后）

对 `2d478ae` 的代码审查发现三项 P0 与若干 P1，均为"正常路径测试看不出来"的边界问题。
修复与验证如下（T51/T52 为新增证据）：

| # | 问题（审查结论） | 修复 | 证据 |
|---|---|---|---|
| P0-1 | `_SUBMIT` 动词判定早于疑问判定，"这个项目的任务完成了吗？" 会被判为 `submit_goal` 并创建 Goal | 路由改为「疑问 → 引用 → 知识/阻塞 → 任务 ID → 祈使」；`is_imperative_submission()` 对模型 `submit_goal` 做确定性复核，不认可则暂存等确认 | T51 A/B/E |
| P0-2 | 分类器输入直传最近 6 条原文，含 LD 自身渲染的 `local` 知识正文，未授权端点可间接获取 | 新增 `_safe_history()` 安全投影：LD/系统回复只留意图标签+ID，未授权 `local` 时用户原句也只留引用 | T52 A/E |
| P0-3 | 聊天 `submit_goal` 可携带 `max_decisions/max_tasks`，等价于自动路径扩大预算 | schema 移除该参数（携带即 `ChatPolicyError`）；`_submit_goal` 不再调用 `set_lifetime_budget` | T51 D |
| P1 | 暂存确认只绑定 goal_id，旧确认可能清除后来不同原因的暂停 | 暂存记录 `decision_count` + 暂停签名，确认时校验；不符则拒绝并要求重新暂存 | T52 B |
| P1 | 写意图的项目只校验非空，未验证存在性 | `_require_project()` 解析注册表，失败即 `ChatPolicyError`，含跨项目 Goal 拒绝 | T51 C |
| P1 | CLI 默认接续"最近更新的会话"，多终端会串上下文 | 一次性命令必须显式 `--conversation` / `--new` / `--continue-latest` | 手工 CLI 冒烟 |
| P1 | 并发确认可能重复应用 | `LDChatStore.consume_pending_action()` 单事务原子消费（含 `expected` 比对） | T52 C（4 线程，恰好 1 次生效） |
| P2 | 文档称 `ChatValidationError` 可重试，实际直接 `clarify` | 文档改为"校验失败并请求澄清"，说明聊天无重采样预算 | `ld/chat_intent.py` |
| P2 | README 缺 M4-D Quick Start | 新增 §6.3b（启动/选会话/查询/提交/确认/恢复/安全语义） | README |

顺带修复的真实缺陷：

- **T50 A 段回归**：加上疑问守卫后「现在有哪些项目？」被误判为 `clarify`；
  新增 `_LIST_PROJECTS` 短语集，让"问注册表"与"问某个项目"分开。
- **`submit_goal` 暂存**需要新的确认分支，`_handle_confirmation` 拆成
  `_confirm_submit_goal` / `_confirm_resume_goal`，确认路径统一走原子消费。

### M4-D Safety Closure 第二轮（8a55672 复审后）

| # | 问题 | 修复 | 证据 |
|---|---|---|---|
| P0 | `_classify()` 直传 `"message": message`：历史投影只盖住了历史，**当前这句话**在未授权 `local` 时仍原样外发 | 新增 `_looks_like_local_content()` 保守检测 + 门控：未授权 `local` 且命中即整句不外发，回退本机路由，`intent_source='local_only'`，payload 标 `message_withheld` | T53 A/A2/A3 |
| P1 | 暂存 Goal 时用完整目标算 ID 却只存前 300 字符，确认时按截断文本重算 → 长目标确认出**另一个** ID | 暂存保存完整目标；超 `MAX_GOAL_CHARS` 直接拒绝（不静默截断）；确认时校验重算 ID 与暂存 ID 一致，不一致拒绝创建 | T53 B/B2 |
| P1 | `_stop_signature()` 用内建 `hash()`（每进程随机），且写入后从未被比较 | 改为 `sha256:`；并真正参与确认校验：`decision_count` 相同但暂停原因不同也拒绝 | T53 C/C2 |

第二轮真实 E2E（T53）暴露并修复的体验缺陷：

- **否定词判定过宽。** 原本"句子含 不要"即视为否定，导致 `…，不要用 git_clean`
  这类**正常的目标陈述**被判为非祈使，每次都多要求一次确认（首轮真实运行观察
  到此现象）。改为"否定词后 6 字符内出现提交动词"才算否定请求；5 个人工案例
  与 T51/T52/T53 全部回归通过，重跑真实 E2E 后 B1 直接提交
  （`B1_was_not_needlessly_staged` 已作为显式断言加入）。

**T53 真实验收结果**（`evidence/project/T53-real-chat-e2e.json`）：

- 部署：真实 CodeBuddy HTTP 服务 + `run_controlplane.py --advance-goals` 常驻
  进程 + 真实模型（`LD_MODEL_*` 指向本机 infer-proxy）。
- 对话 5 轮全部由真实分类器判定：`list_projects` / `project_status` /
  `submit_goal`（**直接提交，未暂存**）/ `goal_status` / `task_status`。
- 结果：Goal `completed`（decision_count 2，task_count 1），1 个 WorkItem
  `state=succeeded` / `verdict=verified`，项目内**仅 1 个 Goal**，只读轮次
  未新增 WorkItem，`finish` 前决策历史连续（step 1..2）。
- 21 项断言全过。

### M4-D Safety Closure 第三轮（5d528e7 复审后）

| # | 问题 | 修复 | 证据 |
|---|---|---|---|
| P0 | 当前消息门控是"关键词命中才拦截"，等于"看起来像密码的才拦"；`客户内部代号是蓝鲸七号` 不含敏感词，仍会外发 | 反转为**授权边界**：无 `local` 授权时当前消息一律不外发（模型调用 0 次），`intent_source='local_only'`，payload 标 `message_withheld_reason`。敏感词检测降级为**额外收紧**（授予 `local` 后仍拦明显凭证），永不作放行依据 | T53 A/A2/A3/A4 |
| P0 | `is_negated()` 的 6 字符窗口可被绕过：`先不要在未审批通过前继续推进` 中 `继续推进` 距 `不要` 超过 6 字符 → 被判为非否定 → 直接建 Goal | 不再调窗口（调到 10/20 只是换个反例）。改为：**指令部分**含任何否定/禁止词即不可直接提交；并增加结构性前缀判定（禁/勿/缓/停/搁置 紧邻提交动词），覆盖 `禁止推进`/`请勿继续推进`/`暂缓推进`/`搁置…推进`；引入 `is_conditional()`（如果/待/在未/审批通过前）。命中返回 `clarify`，不降级成状态查询 | T51 A（12 条否定/条件用例） |
| P2 | `B2_reported_the_real_verdict` 只检查响应里是否出现 `verified` 字样——`not verified` 也能通过 | 改为 **逐字段精确比对 Ledger**：`B2_goal_status_equals_the_ledger`、`C_task_verdict_equals_the_ledger` | T53 真实 |
| P2 | `task_truth(ledger, "")` 用空 goal_ref 过滤，`work_items_seen_before` 恒为 0，断言形同虚设 | 改为记录每轮对话前 Ledger 的 WorkItem 总数 | T53 真实 |

关于"指令"与"目标正文"的区分（否则严格否定会误伤真实场景）：

- `在 t53chat 完成这件事：实现 load_config，不要用 git_clean` 中 `不要` 位于冒号
  之后的**目标正文**里，是对"怎么做"的约束，不构成对"要做"的否定。`is_negated()` /
  `is_conditional()` 只看 `：`/`:` 之前的部分。这是 5d528e7 首次真实运行
  （`B1_was_not_needlessly_staged`）暴露的，不区分会让每个写清约束的请求都多问一次。

**仍然不宣称**：

- 真实模型在**疑问句**上的分类准确率：本轮的保证是"判错也不会误写"，加上
  一次真实路径的观察；不是"模型一定判对"，也没有做多模型/多样本统计。
- 多用户并发会话一致性（只保证单会话内确认的原子性）。
- T53 只跑了一个目标、一个任务、一个项目；多 Goal/多项目并发对话未在真实
  端点上验证。

### 明确不做

- 不做第二套 LD、第二套调度或第二套审批；对话层没有 Worker/SQLite 直接访问。
- 对话层不把聊天内容写成项目知识；M4-F 是独立的 Human Owner 本地 CLI，必须经
  严格预览摘要与显式确认，不由 LDChat 自动触发。
- 不做自动审批：`needs_approval` 仍必须在控制平面显式处理。
- 不做 Web UI；先保证 CLI/服务接口是唯一逻辑。
- 不宣称真实模型对话闭环已验收：T50–T52 的意图分类器都是脚本化/关键词的。

---

## M4-E — 最小关联召回 ✅ 确定性验收（T54 + T55）

### 目标

让 LD 不读全部历史对话，而是沿现有对象 ID 找回与问题有关的真实状态：

```text
Project → Goal → WorkItem → Attempt → SessionReference / Evidence
                            └→ Context Entry → source / evidence_refs
```

这是 Ledger / Goal Store / Project Context 的只读投影，不是新的 Agent Memory、
事实数据库或状态机。

### 交付

| 交付物 | 实现位置 | 边界 |
|---|---|---|
| 统一只读关系投影 | `ld/recall.py::ProjectRecall` | 复用现有 ID/表/索引，不新增 Schema |
| Level 1 摘要 | `ProjectRecall.summary()` | ID / 类型 / 状态 / 短摘要 / 可展开引用 / 真实分页 cursor |
| Level 2 详情 | `ProjectRecall.detail()` | 按 `(object_type, object_id)` 展开一个对象 |
| LD 只读工具 | `LDTools.get_recall_summary/detail` | 不增加 Shell/文件系统/SQLite 直连权限 |
| 结构化决策接入 | `ld/decision.py` + `LDCoordinator._inspect()` | 仅作为 `inspect`；安全域由协调器注入 |
| Conversational LD 接入 | `ld/chat.py::_task_status()` | 任务问答可报 Attempt / Session / Evidence ID，不注入长正文 |
| Query-only CLI | `scripts/ld_cli.py recall / recall-detail` | Goal 连接使用 SQLite `query_only`，查询不迁移表 |
| 全局资源封顶 | `_ContentBudget` + `_finalize_response()` | 字符 / 节点 / 深度 / 最终 JSON 字节均有硬上限 |
| 外部引用投影 | `_external_ref()` | Context evidence/checkpoint 默认只返回定长 SHA-256 指纹 |
| ID 精确读取 | `TaskStore.get_attempt/get_session_reference/get_evidence` | 只读，不重新解释状态 |

### 读取契约

- **Chain of Recall**：每次只展开一层持久关系，可用返回 ID 继续下钻。
- **Inline & Spill**：状态、短摘要和引用内联；长 body / Evidence payload / 决策原因
  按需读取，同时受 `limit` / `char_budget` / `max_total_nodes` /
  `max_depth` / `max_output_bytes` 约束。
- `continuation.has_more=true` 时必带 `next_cursor`；cursor 绑定对象、安全域
  与关系集指纹。关系变化后旧 cursor 拒绝，不在变动数据上静默遗漏。
- 若硬预算无法容纳当前关系页，查询直接失败并要求缩小 `limit` 或调整预算；
  不返回会跳过本页未交付 ID 的新 cursor（T56）。
- **Fast Path / Slow Path**：对象查找、归属、状态、预算和安全域过滤全为确定性
  Fast Path；只有选下一个动作时才调 LLM。
- 未知 ID 显式 `KeyError`；错误项目归属与未授权直接展开显式
  `RecallAccessError`，不返回伪装的空结果。
- 模型不能在决策中指定 `allowed_security_domains`；该授权只来自运行配置。
- Effective Prompt 始终不返回。无 `local` 授权时也不返回 Goal 正文、任务原文、
  Worker/Session 本地身份、本地 Context 正文或本地 Evidence payload。
- 未授权 `local` Evidence 不返回 ID/kind；外部 Evidence/checkpoint 引用只返回指纹。
  原值仅在本地 operator Level 2 详情中按预算读取。

### T54 确定性退出条件

`evidence/project/T54-relational-recall.json`：31 项检查全部 Pass，覆盖：

1. Project → Goal → Task → Attempt 及 Session / Evidence 关系。
2. Context Entry → source task / evidence refs 和 verification 溯源。
3. Level 1 / Level 2 对象身份一致。
4. 未知 ID 与跨项目访问显式拒绝。
5. `shareable` 视图不泄露 `local` Context / Evidence / 任务正文。
6. 查询前后 WorkItem / Goal `updated_at`、Context version/revision 与任务数不变。
7. 重启后仍能用原 ID 找回 Goal / Task / verdict。
8. 长历史下返回数量、内容字符预算和 continuation 生效。
9. LD 结构化 `inspect` 真正走召回工具，并由协调器强制安全域。
10. 嵌套 payload 的集合数量同样受限，且召回专用参数不能混入其他工具。

本轮**没有调用真实模型，也没有启动真实 Worker**。T54 证明确定性召回与
安全边界，不证明语义检索质量、真实模型会正确选择展开路径，也不证明远程执行。

### T55 资源与分页收口

`evidence/project/T55-recall-resource-closure.json`：19 项全部 Pass，覆盖：

- 多页关系 ID 全部可达、稳定排序、无重复；cursor 错误作用域/损坏/过期均拒绝。
- 深层数字 payload 仍受全局节点、深度与序列化字节硬上限。
- 外部引用指纹化，模型视图不含原始路径；本地 operator 详情仍可按预算审计。
- 未授权 local Evidence ID/kind 不出现，全部查询零状态副作用。
- 关系扫描超过硬上限时 fail-closed，不做无界全库读取。
- CLI 能使用 `next_cursor` 读到下一页，而非重复首页。

T55 首次运行在“operator 审计超长原引用”上失败，保留为
`T55a-recall-resource-closure-initial-fail.json`；去掉额外 500 字符单字段上限、
仅保留全局硬预算后，T55 通过。两次均未启动模型/Worker。

### 与后续阶段的关系

- **Event Routing** 可直接把 `(project_id, object_type, object_id)` 作为唤醒指针；
  被唤醒的 LD 仍从 Ledger 重读真实状态，事件不承载第二份事实。
- **M5 Remote Worker** 可复用同一 SessionReference / Attempt / Evidence 展开接口；
  远程只需补节点可达性与 `shareable` 同步规则，`local` 仍在源节点拒绝。

### 未实现

- 向量检索、知识图谱数据库、自由语义 rerank。
- Router Agent / Project Agent / 多 LD 协商。
- 召回结果自动写回 Context、自动提升 verification 或自动放宽权限。
- 真实模型是否能选择最有效的展开链仍未评测；M4-F 只增加人类维护入口，
  不把语义检索或自动 Memory Agent 混入召回层。

---

## M4-F — Markdown Project Memory MVP ✅ 确定性验收（T56–T61）

### 权威关系

```text
Human edits Markdown Entry
  → strict preview + digest
  → explicit memory-apply
  → ProjectContextStore.update_context_entry(expected_version)
  → SQLite revision + context_version
  → only newly submitted WorkItems build a new frozen Effective Prompt
```

SQLite `project_context_entries / project_context_revisions` 始终是唯一权威状态。
Markdown 默认位于 `<ledger-dir>/projects/<project-id>/memory/`，只是本地编辑文件与派生视图：

- `PROJECT.md`：项目/Context 的只读概览。
- `CURRENT.md`：由 Ledger/Goal/WorkItem 派生的只读当前状态。
- `entries/<entry-id>.md`：Front Matter + body 的单条可编辑 ContextEntry。

### MVP 边界

- 只允许修改 candidate/unverified Entry 的 `title / body / tags`。
- `id` / `project_id` / `kind` / `verification` / `security_domain` / `source` /
  `evidence_refs` / `version` 任一漂移均拒绝；verified Entry 内容修改也拒绝。
- `memory-apply` 重新解析文件、重算预览摘要并使用现有 CAS；SQLite 或文件变化后
  旧确认失效。一次只应用一条 Entry，不做多文件事务或后台同步。
- CAS 成功后只在当前 Entry 文件仍与确认内容字节一致时刷新其
  `version` 行；期间发生的新编辑保留并通过 `markdown_refresh_status` 报告，
  不自动 force 其他 Entry。
- Front Matter 使用严格、安全、确定性的 YAML 子集；不反序列化对象，不执行
  Markdown 代码、链接或命令，不新增 YAML 运行时依赖。
- 导出使用同目录临时文件 + 原子替换，拒绝路径穿越和符号链接逃逸；导出零 Ledger
  副作用。`CURRENT.md` 不能通过导入修改任务或 Goal。
- 导出在写任何文件前预检所有 Entry；存在未应用本地编辑时整次拒绝，
  只有显式 `--force` 才能用 SQLite 投影覆盖。默认目录与 Ledger 父目录绑定；
  `--memory-root` 是受信本地路径覆盖。
- Verified hard constraints 完整进入专用强制区；candidate/unverified constraints
  进入明确的非强制 notes 区，不能满足 verified prerequisite。
- Knowledge 统一标题为 `PROJECT KNOWLEDGE (verification-labelled)`，条目仍保留
  `[CANDIDATE]` / `[UNVERIFIED]` 标签，不将混合可信度内容误称为 verified。
- M2 自动 knowledge 明确标为 task-specific execution evidence、candidate 和
  `m2-auto/execution-evidence/task-specific`，不把断言成功称为通用工程规律。

### 验收证据

- T56：11/11 Pass，分页预算退化不跳 ID，inspect 跨轮结果保持有效有界结构。
- T57：11/11 Pass，verified/candidate/unverified 约束语义与完整注入。
- T58：26/26 Pass，稳定导出、严格解析、保护字段、显式摘要、CAS、冲突、原子失败、
  路径/符号链接和 CLI 闭环。
- T59：19/19 Pass，Markdown 更新进入新 WorkItem，旧 Effective Prompt 冻结，
  项目隔离与 stale import 拒绝；这是确定性 ContextBuilder 验收，不是真实 Worker。
- T60：16/16 Pass，未应用编辑拒绝与全文件零部分写入、显式 force、
  Ledger 默认路径隔离、CLI memory root 和 Knowledge 可信度标题。
- T61：10/10 Pass，apply 后单 Entry 版本刷新、普通重导出、其他 Entry 零写入，
  以及 apply 期间二次编辑的保留与显式回执。

### 尚未实现

- verified Entry 的 Markdown 修改、重新验证/晋升、失效和删除流程。
- 多文件/整项目原子导入、后台 watch、通用双向实时同步。
- 候选自动去重、知识评分、语义合并或 Memory Agent。
- 真实本地项目的“LD 对话 → Worker → 记忆更新 → 新 Session 复用”验收。

---

## UI-0 — 只读项目管理驾驶舱（单机 MVP 的可视化扩展）

**定位**：不是新里程碑，不是 M5。M1–M4 与 G1 已经让控制平面能跑，Owner 却没有
一个"一眼看清全局"的入口——只能逐个执行 `project brief / progress / tasks /
sessions`、`ld goal list`、`ld recall`。UI-0 补的是这个可视化缺口。

### 交付

| 交付物 | 实现位置 |
|---|---|
| 只读 Ledger 会话（`mode=ro` + `PRAGMA query_only=ON`，短连接，无 DDL/迁移/回填） | `controlplane/store.py::TaskStore(read_only=True)`、`dashboard/ledger.py` |
| 白名单投影（不复制状态机，不计算项目完成率，不推断 Worker 存活） | `dashboard/projections.py` |
| HTTP API（GET/HEAD only，Host 校验，无 CORS，CSP，loopback-only） | `dashboard/api.py` |
| 原生 HTML/CSS/JS 单页（无构建、无 CDN、`textContent`-only 渲染） | `dashboard/static/` |
| 启动与探测入口 | `scripts/dashboard_server.py`（`--probe` 只读自检） |
| 验收测试 | `tests/test_ui0_dashboard.py`（32 项，含真实 HTTP 与浏览器截图验证） |

### 硬约束

1. Ledger 是唯一权威；Dashboard 不存任何状态，不缓存，不写第二份真相。
2. 只允许 GET/HEAD；所有写方法 405。写入拦截在 SQLite 连接层，不在路由层。
3. 不得创建/迁移 Ledger；缺失即报 `ledger_missing`。
4. 只绑 loopback；`0.0.0.0` 直接拒绝启动。
5. 不返回项目根路径、Effective Prompt、Context 正文、Worker 日志、凭据。
6. 状态保留原始类型，不把 approval / lost / rejected 折叠成"失败"。
7. 不提供项目完成百分比。

### 退出条件（本轮已验证）

- 3 个项目（含 1 个无任务）、2 个 active Goal、1 个 needs_human Goal；
  verified / rejected / needs_approval / running / dispatch_unknown WorkItem
  与一条真实 SessionReference 全部正确投影。
- Dashboard 计数与 `ProjectService` / Ledger 逐项一致（测试用同一服务做独立 oracle）。
- 服务前后：逐表行数、行内容摘要、文件字节摘要、`context_version` 全部不变；
  Dashboard 自己的连接上 14 条写语句全部被 SQLite 拒绝。
- 真实 HTTP + 真实浏览器渲染通过；Runtime 写库后刷新即可看到新状态。

### 尚未实现（属于 UI-1 或后续）

- Approve/Deny、Task Cancel、Context 编辑等通用写操作。
- 账号体系与多用户（因此仍只能 loopback）。
- WebSocket / SSE 推送（当前为 10 秒轮询 + 手动刷新）。
- Goal 决策历史时间线、Evidence 详情查看。

---

## UI-1 — Web LD Interaction（单机显式交互扩展）

**定位**：复用 M4-D 的 `LDChat`，让 Owner 在 UI-0 页面里查询项目、提交幂等 Goal、
暂存并确认/取消 `resume_goal`。它不是第二套 Agent、Goal 状态机或调度器，也不是
M5。任务事实继续来自 Ledger；自动推进继续只由既有 `LDGoalRunner` 完成。

### 交付

| 交付物 | 实现位置 |
|---|---|
| 请求级现有服务构造（`ProjectService → LDTools → LDChat`，独立 SQLite 生命周期） | `dashboard/chat.py` |
| 会话列表、历史与消息 API；返回值白名单 | `dashboard/api.py` |
| `--enable-chat`、本地 Bearer Token、LD 模型环境配置 | `scripts/dashboard_server.py` |
| Project/Conversation 选择、历史恢复、确认/取消、Goal/Ledger 阶段反馈 | `dashboard/static/` |
| Web/并发/安全回归 | `tests/test_ui1_web_chat.py` |

### 硬约束

1. 默认启动仍是 UI-0，只接受 GET/HEAD；只有 `--enable-chat` 才开放唯一 POST
   `/api/chat/messages`。
2. POST 只接受 `conversation_id/project_id/message`，前端不能提交 intent、Goal ID、
   命令或任意底层对象。
3. 每条消息必须调用现有 `LDChat.handle()`；Conversation/Goal 幂等、暂存确认、过期
   检查、原子消费和预算不变规则不在 Web 层重写。
4. 只绑 loopback；Chat API 需要 Bearer Token 与精确同源 Origin；不启 CORS；请求体
   有硬上限；Token/模型凭据不入 URL、Ledger、审计日志或 Git。
5. 只读 Dashboard 投影继续用 `mode=ro + query_only`；Chat 写路径使用单独短连接。
6. Runner 无持久心跳，因此 liveness 恒为 `unknown`；Goal 创建不等于 Runner 启动，
   Goal 创建也不等于 Worker/Verifier/Goal completed。
7. 未授权 `local` 时当前消息不发往 Chat Intent Model；无模型端点时明确标为本地
   确定性路由。Chat Intent 与 Runtime Decision 的就绪状态不能互相替代。

### 验收边界

- 确定性 Web/API 测试覆盖会话创建/继续/持久化、Project 隔离、Goal 幂等、模型回退、
  无效模型 intent、恢复确认/取消/过期/并发、预算不变和安全门控。
- UI-0/T63 与 M4-D T50–T53 必须回归通过，旧证据不得被覆盖。
- 真实浏览器验收需覆盖输入保留、刷新恢复、Goal 出现在详情和确认按钮。
- 没有 `LD_MODEL_*` 时，真实 `LD → CodeBuddy` E2E 只能记为
  `BLOCKED_ENVIRONMENT`；确定性路由或 stub Worker 不能替代。

### 尚未实现

- Web 审批、Task cancel、Context/Memory 编辑、生命周期预算编辑。
- Runner/Worker 心跳与 SSE/WebSocket 推送。
- 多用户账号、远程访问、跨机器执行与 M5 Workspace 同步。

---

## UI-1b — 控制台发布任务并由 LD 转发

**定位**：UI-1 只让 Owner 用自然语言对话；Owner 还需要"填一个目标、按发布、然后看
LD 把它转成任务"。UI-1b 补的正是这条链，且**没有新增派工路径**：

```
console POST /api/chat/publish
  -> LDChat.publish_goal          与 submit_goal 同一写入，只是意图来自表单
  -> LDGoalRunner                 既有调度器，决定"何时"唤醒 LD
  -> LD (coordinator)             既有唯一决策者，决定"派什么"
  -> LDTools -> ProjectService -> ControlPlane
  -> Ledger verdict               唯一验收真相
```

### 硬约束

1. 发布只能写 Goal。`publish_goal` 不调用 `submit_project_task`，因此 WorkItem
   只可能由 LD 产生。控制台不是第二条派工路径。
2. 请求只有 `project_id` + `objective`。`intent` / `goal_id` / `max_decisions` /
   `assertions` 等字段出现即 `invalid_fields`（400）；`ChatPolicyError` 一律 fail-closed。
3. 不盖章、不扩容预算。`max_decisions_total` / `max_tasks_total` 仍由 Runner 首次
   推进盖章，或由人工 `set_lifetime_budget` 调整。
4. 同目标收敛。表单发布与聊天 `submit_goal` 走同一个 `goal_identity`，因此同一目标
   只有一个 Goal 行。
5. 终态不复活。`completed` / `failed` / `needs_human` 只被如实回报
   （`next_step=goal_is_terminal`），不会被重新发布改写状态。
6. 跟进只认 Ledger 的 `metadata.ld_goal_ref`。Goal 列表里的"转发任务"来自该
   字段，绝不按标题/提示词相似度推断；链接为空表示"LD 还没转发"。
7. Runner liveness 仍恒为 `unknown`。发布成功 ≠ Runner 在线 ≠ Worker 执行 ≠ 验收通过。

### 验收（T65）

确定性部分（真实 loopback HTTP + 真实 Ledger/Goal/Runner/ProjectService + 脚本化
决策模型 + stub Worker）：发布创建单一 Goal 且零 WorkItem、二次发布幂等、Runner 转发
出 WorkItem 且带 `submitted_by=ld` / `ld_goal_ref`、Goal 指向该任务、投影反查一致、
越权字段与缺 Token 被拒、预算由 Runner 而非控制台盖章 —— 全部 Pass。

真实 LLM 决策与真实 CodeBuddy Worker 执行未执行（无 `LD_MODEL_*` 端点），
证据内记为 `BLOCKED_ENVIRONMENT`，不得用脚本化模型替代。

---

## UI-1 最终验收（T66，2026-11-03）

T65 证明的是"控制台不能自己派工"；T66 证明的是"控制台发布的目标，真实的
LD 与真实的 Worker 能跑完"。部署与运维实际使用完全一致：

```
serve_ctl.py start                   真实 CodeBuddy HTTP 服务
dashboard_server.py --enable-chat    真实 UI-1 Dashboard（浏览器用的同一 HTTP API）
run_controlplane.py --advance-goals  真实常驻 Runner（自己调度）
LD_MODEL_*                           真实 LLM 决策端点（凭据只进子进程环境）
共享 SQLite Ledger
```

测试脚本只做两件事：通过控制台 HTTP 发布目标，然后**只读** Ledger。它从不调用
`run_due` / `advance_due` / `run_goal` / `run_once`，从不写 verdict，从不改 Goal 状态。

结果：**34/34 检查 Pass**，`resume_count = 0`（零人工介入）。

| 场景 | 结果 |
|---|---|
| S1 控制台发布 → 真实 LLM 决策 → 真实 CodeBuddy 会话 → 真实 Verifier | 单任务、`verified`、Goal `completed`；`main` 未被改动；`load_config` 在磁盘上真实存在 |
| S1b Dashboard 关联 | Goal → WorkItem → `verified` 全部对得上，链接来自 `metadata.ld_goal_ref`；无 `progress_percent` 之类的伪进度 |
| S2 重启 Dashboard + Runner | 历史、状态、关联全部存活；**未重复派工**（任务数仍是 1） |
| S3 不该成功的场景 | 只读目标未产生可验证产物 → `inconclusive` → `needs_human`；Dashboard 不显示完成 |

### T66 发现的真实产品缺陷（已修复）

`verdict_for()` 原先只检查"所有断言 passed"。LD 对只读目标选择了纯否定断言
（`path_absent`），而一个**什么都没做**的任务天然满足否定断言，于是被判定
`verified`，Goal 报 `completed`。最小复现（无 worker / 无模型 / 无 ledger）
确认这是共用的验收规则缺陷，不是测试脚本问题。

修复：`VERIFIED` 额外要求至少一条断言 `owned=True`。否定型断言通过时
`owned=False`，因此"纯否定断言集"与"没有断言"同等降级为 `inconclusive`。

**证明范围的更正（复审后）**：T66 的 S3 证据里 `assertion_results: []`，它走的是
**原有**的"无断言 → `inconclusive`"分支，并未经过新增的 `owned` 判断。所以
那次真实运行并没有回归新规则。真正证明新规则有效的是：

- `tests/test_verifier_negative_assertions.py`（13 项），其中
  `test_passed_but_unowned_results_are_inconclusive_not_verified` 专门喂
  `passed=true, owned=false` 的**非空**结果集；
- `scripts/t66b_supplementary_checks.py` 的**变异验证**：从一个临时的 `git worktree`
  副本里移除 `owned` 判断后，该测试文件 6 项失败，说明这条规则确实被测试守住。
  变异**不发生在当前工作树**：生产源码只读，脚本记录前后 SHA-256 并核验一致，
  临时 worktree 在 `finally` 中 `git worktree remove --force` + `prune`；
- 同时修正文档与实现不一致：`git_branch` / `git_clean` 属于**状态断言**，不设
  `owned`，单独依赖它们同样降级为 `inconclusive`（已由测试固定）。

### 验收范围仍取决于 LD 声明的断言（UI1-R09）

`owned=True` 只证明**被声明的**产物相对基线发生了可归因变化，不证明自然语言目标
整体完成。T66 的 S1 只声明了两条文件断言，"文件含 `def load_config`"并不等于
"`test_load.py` 通过"。

处理：T66 脚本现在**独立执行**预置 `test_load.py` 并记录退出码；
`scripts/t66b_supplementary_checks.py` 对真实运行留下的 worktree 补跑该测试，
3/3 均为 `2 passed`（`evidence/project/T66b-supplementary-checks.json`）。

这仍是"补断言"，不是架构保证。后续应在 LD 提交阶段评估断言是否覆盖目标，
而不是引入新的验收状态机或第二个 Verifier。

### 仍未覆盖

- 浏览器真实点击路径（T66 走的是浏览器使用的同一套 HTTP API，不是 DOM 事件；UI-2/3/4/5 已由 Playwright 浏览器套件覆盖）。
- 强语义任务验收与真机记忆收益复测：行为级 Verifier 与候选治理已在离线确定性套件验证，但真机对照（T62-F05）仍待实跑。

---

## UI-2 至 UI-5 与中观架构加固（Phase 1–4B，2026-11）

**定位**：在不破坏单向 DAG（`adapters ← controlplane ← ld ← dashboard`）、零重型外部依赖（后端纯 Python stdlib + SQLite，前端原生 HTML/CSS/ES Modules）和默认 fail-closed 原则的前提下，补齐 UI-2..UI-5 并系统性收口控制平面中观架构瓶颈。

### 交付与验证状态

| 阶段 | 核心交付 | 实现位置 | 验证状态 |
|---|---|---|---|
| **UI-2 / UI-3** | `needs_human` 只读处理弹窗与二次确认恢复、发布目标两步确认、全局按字段语境中文化与暗色/浅色可读性修复 | `dashboard/projections.py`、`dashboard/static/i18n.js`、`dashboard/static/handling_modal.js` | 已验证（`test_ui2_*`、`test_ui3_*`） |
| **UI-4 / UI-5** | 全局会话（免预选项目）、跨项目组合汇报（`ld/portfolio.py`）、认证后的本机 Git 仓库项目登记（`dashboard/project_admin.py`） | `ld/chat.py`、`ld/portfolio.py`、`dashboard/project_admin.py` | 已验证（`test_ui4_*`、`test_ui5_*`） |
| **Phase 1（P0-1）** | `ProjectContext` 候选生命周期（`active`/`superseded`/`stale`/`archived`）、内容指纹去重、跨分支安全防误杀 `reconcile_candidate_staleness()`、Tier-2 作用域相关性门控、`ProjectMemoryMarkdown` 双向兼容 | `controlplane/project_context.py`、`controlplane/context_builder.py`、`controlplane/project_memory_md.py` | 确定性完成（`test_phase1_candidate_governance.py` + `scripts/t77_memory_governance_ablation.py` 3 臂消融）；**真机 T62-F05 复测待跑** |
| **Phase 2（P0-2）** | 统一 SQLite `Database` / `UnitOfWork`（`isolation_level=None`、`BEGIN IMMEDIATE`、可重入 `SAVEPOINT`、线程安全、只读零 DDL）、4 套 Store 共享连接、依赖反转终态钩子、生产 Runtime `starting` 卡死超时原子回收（`UI1-R08`） | `controlplane/db.py`、`controlplane/plane.py`、`controlplane/runtime.py`、`ld/goal_store.py`、`ld/goal_runner.py`、`ld/chat_store.py` | 确定性完成（`test_phase2_uow_and_runtime.py`，含故障注入原子回滚与跨进程回归） |
| **Phase 3（P1-1）** | 单一 `verify.py` 内扩展防篡改行为级断言 `command_exit_zero`（静态可执行白名单、`shell=False`、预派发 `immutable_paths` 哈希锁定防测试篡改、反空手过关 `owned` 语义联动、跨平台进程树超强杀）与细粒度 `M4A-01` 作用域写门控（`scope_overlap` + `scope_unresolved` 显式放行与保守降级） | `controlplane/verify.py`、`controlplane/command_sandbox.py`、`adapters/base.py`、`ld/coordinator.py`、`ld/decision.py` | 确定性完成（`test_phase3_behavioral_verifier_and_gate.py`，含 canary 防篡改测试与行为级验收） |
| **Phase 4A** | 按聚合拆分 `TaskStore`（`controlplane/repos/*`，薄门面 577 行）、拆分 `LDChat`（`ld/chat_routing.py` / `chat_confirmation.py` / `portfolio.py` / `chat_render.py`，薄门面 798 行）、抽离 `controlplane/command_sandbox.py`（`verify.py` 605 行）、全仓清除内核 `.codebuddy/` 厂商硬编码、引入第二个纯 stdlib Adapter（`adapters/mock_cli/`）及自动化架构守门测试 | `controlplane/repos/`、`ld/chat_*.py`、`adapters/mock_cli/`、`tests/test_phase4a_decoupling_and_adapter_boundary.py` | 确定性完成（架构守门：零 `.codebuddy` 泄漏、唯一 `sqlite3.connect`、严格单向 DAG、MockCLIAdapter 全生命周期通过） |
| **Phase 4B** | 前端零构建原生 ES Modules 拆分（`dashboard/static/{state,api,dom,runtime_status,projects,handling_modal,chat,app}.js`，`app.js` 瘦身至 ~325 行）+ Windows `.js`/`.mjs` MIME 强制护栏；节流 `runtime_heartbeats` 表与只读旧库平滑降级（`UI1-R01/02`）；Dashboard 写路径共享 `Database`；一键离线确定性回归入口 `scripts/run_offline_regression.py` | `dashboard/static/`、`dashboard/api.py`、`dashboard/chat.py`、`dashboard/projections.py`、`controlplane/runtime.py`、`scripts/run_offline_regression.py` | 确定性完成（`test_phase4b_frontend_heartbeat_and_consolidation.py` + 全部 Playwright UI 套件 + 全量 `pytest`） |

### 诚实保留的未验证 / 暂缓边界

- **`T62-F05` 真机记忆收益对照**：Phase 1 的候选治理与 Tier-2 作用域门控仅在离线 3 臂消融（`T77`）中验证；真实模型 + 真实 CodeBuddy Worker 的受控对照复测尚未运行，不得宣称真机收益已证实。
- **`P0-REV-03` OS 级执行隔离**：`command_sandbox.py` 提供的是进程内白名单、参数校验与进程树超时清理，不是容器/操作系统级文件系统或网络沙箱。
- **`M5` 分布式多节点工作区**：继续明确暂缓（`node_id != 'local'` 维持阻塞）。

---

## M5 — Distributed Workspace

### 目标

Project 与物理 Workspace 完全解耦，支持多个 Execution Node。

### 最小交付

1. 多 Execution Node 注册（`workspaces.node_id` 已有字段，补齐注册与健康）。
2. 远程 Worker 查询与派工（`capabilities.remote_dispatch` 从 `false` 变为真实能力）。
3. 节点失联恢复（沿用既有 `lost` / `suspected_lost` 语义，不新造状态）。
4. 企业安全域下的独立上下文与受控同步：只有 `security_domain='shareable'`
   的条目允许离开本机；`local` 条目在跨节点派发时被明确排除并记录。

### 退出条件

- 任务可以被派发到非本机节点并在该节点产生被验收的产物。
- 断开节点后，任务不会在本机被"顺手"执行（不得静默降级到本地）。
- 跨节点派发时 `local` 条目数量为零（有断言检查注入内容）。
- 节点恢复后状态对账正确（不产生重复 attempt、不丢 attempt）。

### 明确不做

- 不做原生 Session 跨机器迁移。
- 不做多活控制平面（先单 Coordinator + 多 Node）。
- 不引入消息队列；继续用 SQLite + 显式轮询/租约。

---

## 后置（按真实需求再做）

以下内容**明确推迟**，不是"下个 sprint 就做"：

- 第二个 Worker Adapter（无第二家厂商需求前不写）。
- 完整 Dashboard / Web UI。
- 高级 DAG 依赖编排（当前只有优先级 + 串行/并发）。
- 复杂 Memory 检索（向量、图谱、rerank）——M1 的标签/关键词优先级足够。
- 消息队列 / 事件总线。
- OS 级执行隔离（容器/沙箱）。

---

## 跨阶段的固定约束

1. **不引入新基础设施**：继续用 SQLite；每个阶段的新增依赖必须写清理由。
2. **不改已验证行为**：T11、T17–T26 的行为不能在后续阶段被悄悄改变；
   改动必须补测试并保留旧证据。
3. **真实执行与模拟测试分开标注**：任何"通过"都要能指到实际运行的脚本。
4. **不做假的远程能力**：没有真实远程执行路径时，一律拒绝并说明。
5. **知识升级路径单向**：`unverified → candidate → verified`，降级需显式操作并留痕。
6. **审批绑定内容**：任何改变实际执行内容的变更都必须使旧审批失效。
