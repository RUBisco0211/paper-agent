# 主流 Agent Harness 长会话上下文压缩调研与本项目借鉴

> 调研日期：2026-12-11
> 定位：参考资料（非现行约束）。现行项目约束见 [0009](../../decisions/0009-no-entry-table.md)、[0010](../../decisions/0010-builtin-context-compression.md)、[0029](../../decisions/0029-citation-and-source-view.md)、[0089](../../decisions/0089-no-file-offloader.md)。

---

## 1. 横向对比总览

| 维度 | pi (`pi-coding-agent`) | Claude Code / Anthropic API | OpenAI Codex (`codex-rs`) | OpenCode | Factory Droid | 本项目现状（AgentScope 2.0.11 默认） |
|---|---|---|---|---|---|---|
| **压缩分层** | 单层摘要（序列化时预截断工具输出至 2000 字符 + 剥离 thinking） | 两层：轻度 **Microcompact / Context Editing**（清旧 tool result / thinking）→ 重度 **Auto-compact / `/compact`** | 两条路径：服务端 **`/responses/compact`**（加密不透明项）+ 本地 **`compact.rs`** 摘要回退 | 两层：**`SessionCompaction.prune()`**（清旧 tool output，保护特定工具）→ 摘要压缩 | **Anchored Iterative Summarization**（锚定区间增量摘要并入结构化持久状态） | 单层：仅单条 `tool_result_limit=50000` 写入时截断 + 超图限制清旧图 → 80% 触发结构化摘要 |
| **触发条件** | `contextTokens > contextWindow - reserveTokens`（默认保留 16384）；在工具批结束后、下一轮前检查，外加溢出重试恢复 | 自动阈值（约 80–83%，`CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` 可提前）；支持 `/compact [instructions]` 手动触发；API `compact_20260112` 最低 50k tokens | 服务端按 `compact_threshold`；客户端按上下文预算在 `PreTurn` / inline / `PostTurn` 触发，并支持后台预压缩候选（`BackgroundCompactionCandidate`） | 超模型上下文阈值自动触发 + `/compact` 手动触发；`prune` 按 `PRUNE_PROTECT` / `PRUNE_MINIMUM` 触发 | 达上限阈值 $T_{max}$ 时只压缩新落出区间 | 每次 Reasoning 前按 `estimated_tokens >= 0.8 * context_size` 触发（纯估算 `utf-8 bytes / 4`） |
| **保留策略** | 倒序保留 `keepRecentTokens`（默认 20k）；绝不在 tool_result 处切断；单轮超长（split turn）拆成两段摘要合并 | 保留近期轮次；压缩后靠 `CLAUDE.md` 与记忆文件维持长期规则 | 本地路径保留最近用户原始消息（上限 `COMPACT_USER_MESSAGE_MAX_TOKENS = 20_000`）+ 摘要 + 重注 canonical initial context；远程 v2 保留预算 `64_000` | 保留近期消息窗口（默认约 15k tokens）；prune 时跳过受保护工具（如 `skill`） | 保留结构化持久摘要 + 近期原始消息 | 倒序保留 `reserve_ratio * context_size`（默认 10%，含 system + summary + tools）；严格保护未完成/成对 tool call/result |
| **确定性状态追踪** | **Cumulative File Tracking**：从工具调用中确定性提取 `readFiles` / `modifiedFiles`，跨多次压缩累积 | 依赖 `CLAUDE.md` / memory 文件 + `PreCompact` hook 外部保存 | 记录 `input_goal_ids`、重注 `world_state`、保留 `pending_mail` 与 `retained_tool_outputs` | 依赖 `AGENTS.md` / `CLAUDE.md` 重注与保护工具 | 强制结构化模板（Intent / File Modifications / Decisions / Next Steps）作为 checklist | 无确定性实体追踪；摘要仅靠 LLM 按通用 coding 5 字段生成 |
| **持久化与 UI 历史** | 追加 `CompactionEntry`（含 `summary`、`firstKeptEntryId`、`tokensBefore`、`usage`、`details`），原始树条目不删 | 会话内压缩替换工作上下文；支持 `/context` 查看占用 | 写 `CompactedItem` 检查点并替换活跃历史；发射 `ContextCompaction` 事件与 `CompactionAnalyticsAttempt` 埋点 | 摘要写入会话并保留 UI 历史 | 持久结构化摘要随会话演进 | `messages` 表完全不动；仅更新 `agent.state.summary` 与 `agent.state.context`；**无 SSE 事件/UI 感知** |
| **扩展钩子** | `session_before_compact`（可取消、自定义摘要与 `details`） | `PreCompact` hook（拦截、审计、落盘状态） | `PreCompact` / `PostCompact` hooks | 配置化 prune/compact 策略 | 评测驱动调优摘要模板 | `MiddlewareBase.on_compress_context` + `ContextConfig` + `PaperAgent` 子类覆写 |

---

## 2. 主流 Harness 一手机制拆解

### 2.1 pi（`badlogic/pi-mono` / `earendil-works/pi`）

- **来源**：[`packages/coding-agent/docs/compaction.md`](https://github.com/badlogic/pi-mono/blob/main/packages/coding-agent/docs/compaction.md)、[`packages/coding-agent/src/core/compaction/compaction.ts`](https://github.com/badlogic/pi-mono/blob/main/packages/coding-agent/src/core/compaction/compaction.ts)、[`packages/coding-agent/src/core/compaction/utils.ts`](https://github.com/badlogic/pi-mono/blob/main/packages/coding-agent/src/core/compaction/utils.ts)
- **核心设计亮点**：
  1. **非破坏性追加日志（`CompactionEntry`）**：不覆写历史，仅追加一条包含 `summary`、`firstKeptEntryId`、`tokensBefore`、`usage`、`details` 的条目；下次推理时由 `summary + firstKeptEntryId 之后的消息` 重建工作上下文。
  2. **序列化隔离（`serializeConversation`）**：送给摘要模型前把消息序列化为纯文本（`[User]: ... / [Assistant tool calls]: ... / [Tool result]: ...`），防止模型把摘要任务误当成继续对话；**剥离 thinking blocks**；**把 tool results 预截断到 2000 字符**，避免摘要请求本身超限或成本爆炸。
  3. **禁用摘要请求的 Prompt Cache 写入**：明确说明一次性摘要提示词不太可能被复用，关闭 cache write 避免浪费缓存写入费。
  4. **Split-Turn 处理**：当单个用户消息引发的超长 tool loop 超过 `keepRecentTokens`（20k）时，允许在中间的 assistant 消息处切分，分别生成历史摘要与当前轮前缀摘要再合并；但绝不在 `tool_result` 处切分。
  5. **确定性累积追踪（Cumulative File Tracking）**：不完全指望 LLM 记住所有文件，代码层直接从被压缩工具调用里提取 `readFiles` / `modifiedFiles`，跨多次压缩累积并附在 `<read-files>` / `<modified-files>` 块中。
  6. **溢出兜底重试**：遇到 provider context-overflow 错误或过早 `stopReason: "length"` 时，自动执行一次 compact-and-retry 恢复。
  7. **结构化模板 + 扩展钩子**：固定 6 段 Markdown（Goal / Constraints & Preferences / Progress[Done/In Progress/Blocked] / Key Decisions / Next Steps / Critical Context）；`session_before_compact` 钩子允许扩展接管摘要并自定义 `details`。

### 2.2 Claude Code 与 Anthropic Context Management

- **来源**：Anthropic 官方工程博客 [*Effective context engineering for AI agents*](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)、Anthropic API 文档（`context-management-2025-06-27` / `clear_tool_uses_20250919` / `clear_thinking_20251015` / `compact_20260112`）、Claude Code 官方文档（`/compact`、`/context`、`PreCompact` hook、`CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`）。
- **核心设计亮点**：
  1. **两级管道（先轻剪，后重摘要）**：
     - **Microcompact / Context Editing**：在触发昂贵的全量摘要之前，先按时间顺序把老旧的大体积 tool result（以及早期 thinking blocks）替换为轻量占位符（如 `[Old tool result content cleared]`），零额外 LLM 调用即可释放大量 token，且不丢对话主线。
     - **Compaction**：达到阈值或用户执行 `/compact [focus instructions]` 时再生成高保真摘要，开启新窗口并保留近期轮次。
  2. **服务端原生压缩（`compact_20260112`）**：Anthropic API 已提供服务端自动触发压缩（最低 50k input tokens），返回带类型的 compaction block，后续请求中自动取代其之前的所有历史，替代旧版客户端 SDK 的 `compactionControl`。
  3. **可观测与可干预**：提供 `/context` 展示上下文占用构成；支持 `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` 提前触发压缩以对抗长上下文下的 *context rot*；提供 `PreCompact` hook 允许在压缩前做外部状态持久化。
  4. **召回优先的提示词调优方法论**：Anthropic 明确建议基于真实复杂 agent traces 迭代压缩提示词——**先最大化召回（recall）确保关键细节不丢，再逐步收紧精度（precision）去冗余**。

### 2.3 OpenAI Codex（`openai/codex`）与 Responses API Compaction

- **来源**：[`codex-rs/core/src/compact.rs`](https://github.com/openai/codex/blob/main/codex-rs/core/src/compact.rs)、[`codex-rs/core/src/compact_remote_v2.rs`](https://github.com/openai/codex/blob/main/codex-rs/core/src/compact_remote_v2.rs)、OpenAI Responses API 官方文档（`POST /responses/compact`、`context_management: [{ type: "compaction", compact_threshold }]`）。
- **核心设计亮点**：
  1. **服务端加密不透明压缩 + 客户端本地摘要双轨**：
     - 服务端路径（`POST /responses/compact` 或 `context_management`）：模型侧把历史与推理状态压缩为加密的 opaque compaction item（兼容 ZDR `store=false`），保留隐式状态且大幅降 token。
     - 本地路径（`compact.rs`）：对不支持远程压缩的 provider 走本地摘要，将旧历史替换。
  2. **原始用户消息优先保留（`COMPACT_USER_MESSAGE_MAX_TOKENS = 20_000`）**：`build_compacted_history` 显式从历史中筛出真实用户消息（排除旧摘要），在 20k token 预算内按原文保留，避免用户原始约束与语气在多轮摘要后失真。
  3. **Canonical Initial Context 重注（`insert_initial_context_before_last_real_user_or_summary`）**：压缩后主动把当前会话的规范初始上下文与 `world_state` 重新插回最后一条真实用户消息（或摘要）之前，保证环境与会话元信息不漂移。
  4. **溢出逐条前裁重试**：本地压缩若自身触发 `ContextWindowExceeded`，从历史头部逐条移除最旧项（`history.remove_first_item()`）并重试，避免压缩死循环。
  5. **后台预压缩与全链路可观测**：`compact_remote_v2.rs` 支持后台异步准备压缩候选（`BackgroundCompactionCandidate`），并配有 `PreCompact` / `PostCompact` hooks 及 `CompactionAnalyticsAttempt`（记录前后 token、耗时、缓存命中、摘要 token、保留图片数等）。

### 2.4 OpenCode 与 Factory Droid（补充对照）

- **OpenCode**（`anomalyco/opencode` / `sst/opencode`，`session/compaction.ts`）：
  - 与 Claude Code 类似，显式区分 **`prune()`**（清理旧工具输出，同时通过 `PRUNE_PROTECTED_TOOLS` 保护关键工具结果不被误删）与 **`compact`**（保留约 15k 近期 token，其余摘要）。
- **Factory Droid**（Factory.ai *Evaluating Context Compression*）：
  - 提出 **Anchored Iterative Summarization**：维护严格分区的持久结构化摘要（Session Intent / File Modifications / Decisions / Next Steps），每次触顶时只对**新滑出的片段**做增量摘要并合并，而非从头重总结，在实测中对事实保留、指令遵循和任务规划优于不透明压缩。

---

## 3. 本项目现状诊断（基于代码与 AgentScope 2.0.11 源码）

### 3.1 当前配置现状
- `backend/agent_service/main.py:55-62`、`backend/agent_service/paper_agent.py:66-143`、`frontend/src/lib/agentSessions.ts:71-73`：**完全未自定义 `ContextConfig`、`compression_prompt`、`summary_schema` 或任何 middleware**，全部沿用 AgentScope 2.0.11 默认值。
- `PaperAgent.__init__` 仅强制设置 `kwargs["offloader"] = None`（遵守 0089），追加 `READING_GUIDANCE`，固定 11 个只读/受控工具白名单。

### 3.2 AgentScope 2.0.11 内建机制核查（`agentscope/agent/_agent.py` & `_config.py`）
- **已有优势**（验证了 0010 不自造轮子的判断）：
  - `messages` 表（UI 历史）与 `agent.state.{summary, context}`（模型工作记忆）天然分离，压缩不破坏前端历史展示与 `UserMsg.metadata["paper_agent"]`。
  - `_split_context_for_compression`（`_agent.py:2890-3043`）已具备块级细切分、未完成工具调用保护与孤立 `ToolResultBlock` 配对迭代修正。
  - 已支持 `max_image_num=5` 自动清旧图、结构化 5 字段 `SummarySchema`、溢出删头重试与失败降级截断。
  - 已提供官方扩展点：`ContextConfig` 参数、洋葱模型 `MiddlewareBase.on_compress_context`（`_base.py:241-262`）与 `PaperAgent` 子类覆写。
- **当前短板（对照主流 harness 暴露的真实风险）**：
  1. **默认 `SummarySchema` 偏代码开发，丢失学术阅读核心锚点**：默认 5 字段写的是"File created, modified, or analyzed / failing tests"，未要求保留已读论文（`paper_id` / 标题 / 页码）和 **`cit_xxxxxxxxxxxx` 证据映射**。虽然前端历史芯片靠 `messages` 表和 `session_bound_citations` 不受影响，但压缩后早期 `search_papers` 结果离开 `agent.state.context`，模型在后续轮次极易忘记早期 `citation_id` 而漏引、重复检索或违背 0029 编造引用。
  2. **缺少"旧工具结果轻剪（Microcompact / Prune）"中间层**：`read_paper`（整页 Markdown）、`web_fetch`（默认 8000 / 上限 20000 字符）、`search_papers` 都是高体积输出；`tool_result_limit` 默认高达 `50000` tokens，且无旧结果清理，导致上下文迅速撞 80% 触发重摘要，白白消耗上下文与缓存。
  3. **Token 估算过于粗略且不校准**：`ChatModelBase.count_tokens()`（`agentscope/model/_base.py:379-465`）仅用 `len(utf8_bytes) / 4`，全仓库无子类覆盖，也不参考上一次 API 返回的真实 `usage.input_tokens`；中文 + LaTeX + JSON 场景下易误判触发时机。
  4. **无确定性状态累积**：没有类似 `pi` 的 `readFiles` / `modifiedFiles` 机制来程序化追踪本会话已检索/已精读的论文清单与 `citation_id` 索引。
  5. **压缩完全静默、不可观测、无手动触发**：`compress_context()` 不发 SSE 事件，前端看不到上下文占用与压缩发生，后端也缺乏压缩耗时/前后 token/是否降级截断的观测日志。
  6. **保留窗口默认偏小且含固定开销**：`reserve_ratio=0.1` 的预算把 `system_prompt + state.summary + tools schema` 算在内，若 `tools` + `summary` 较大，实际留给近期对话的净空间可能很窄，且可能丢掉用户最初的研究约束。

---

## 4. 对本项目的可借鉴建议（按投入产出比排序）

所有建议均在 **0010（沿用 AgentScope 内建压缩，不重写核心引擎）** 与 **0089（`offloader=None`、无文件系统）** 框架内落地，优先利用 `ContextConfig` 与 `MiddlewareBase.on_compress_context`。

### P0（低成本、高收益，立刻改善学术阅读长会话质量）

1. **定制学术领域 `SummarySchema` + `compression_prompt`（借鉴 Factory / pi 结构化模板）**
   - 在 `PaperAgent.__init__` 注入定制 `ContextConfig`，将默认 coding 模板替换为学术阅读结构化字段，例如：
     - `research_goal_and_constraints`（研究问题、范围、用户偏好/格式要求）
     - `papers_and_citations`（已涉及论文 `paper_id` + 标题 + 关键页码 + **已登记 `cit_xxxxxxxxxxxx` 与对应论断的紧凑索引**）
     - `key_findings_and_comparisons`（已提炼的方法/数据/对比结论）
     - `open_questions_and_next_steps`（未解答问题、待核对论文/页码）
   - 同步调优 `ContextConfig` 数值：将 `tool_result_limit` 从 `50000` 下调到更贴合 128k 模型的合理上限（如 `12000`–`16000`），适当提高 `reserve_ratio`（如 `0.15`–`0.2`，确保扣除 `system_prompt + tools + summary` 后仍有足够近期轮次）。

2. **确定性"已读文献 + Citation 清单"累积注入（借鉴 pi Cumulative File Tracking）**
   - 不完全依赖 LLM 在摘要时手工抄对 12 位 `cit_xxxxxxxxxxxx` ID。
   - 利用 `MiddlewareBase.on_compress_context` 在压缩前扫描 `agent.state.context` 中即将被压缩的 `search_papers` / `read_paper` / `list_papers` 工具调用与结果，程序化提取：
     - 已精读的 `(paper_id, title, page_numbers)`
     - 已登记的 `citation_id -> (paper_title, page)` 紧凑清单
   - 通过 `instructions: HintBlock` 传给压缩器，或在 `on_compress_context` 返回后以确定性 `<registered-citations>` / `<read-papers>` 块追加到 `agent.state.summary` 末尾，跨多次压缩去重累积。这样即使经历 3–5 次压缩，模型也绝不会丢或编造 `cit_xxxxxxxxxxxx`。

### P1（中成本、显著降本提质）

3. **在 `on_compress_context` / `on_reasoning` 前置轻度工具输出清理（借鉴 Claude Code Microcompact & OpenCode `prune`）**
   - 在触及 80% 重摘要之前（例如估算达到 55–65% 时），先对**非最近 N 轮**的只读大工具输出做零成本裁剪：
     - `read_paper`（原文整页）和 `web_fetch`（整页网页）一旦已被模型消化并生成后续回答，可替换为轻量占位符（保留 `paper_id`、页码 / URL 与简短提示："已阅读，需核对细节可再次调用 `read_paper(paper_id=..., page=...)`"）。
     - **受保护工具**（借鉴 OpenCode `PRUNE_PROTECTED_TOOLS`）：`search_papers` 返回的 `citation_id` 索引或仅保留精简后的 `{citation_id, paper_id, title, page}` 元数据，不把证据锚点清掉。
   - 注意 Prompt Cache 权衡：仅在越过缓冲区阈值时批量清理一次（而非每轮都改写前序消息），避免每轮破坏前缀缓存。

4. **用真实 API `usage.input_tokens` 校准触发阈值（借鉴 pi / Codex）**
   - 在 `on_model_call` 记录最近一次模型响应返回的真实 `usage.input_tokens`，当检测到估算值与真实值存在系统性偏差（中文/LaTeX 常见）时，用最近一次真实值 + 新增消息增量估算来决定是否触发压缩，避免过早压缩或撞窗报错。

5. **压缩前保留原始用户约束 & 压缩可观测日志（借鉴 Codex）**
   - 记录结构化压缩日志（`session_id`、压缩前后估算 token、摘要耗时、是否发生溢出重试或降级截断，严格遵守 AGENTS.md 第 5 节不记录文献原文与提示词内容）。
   - 在摘要输入中明确提醒保留用户首轮及后续修改的硬约束（如语言、对比维度、引用要求），必要时由 middleware 提取历史真实用户指令列表作为参考锚点。

### P2（体验增强，按产品需求排期）

6. **用户可见的上下文状态与手动 `/compact [focus]`（借鉴 Claude Code / pi）**
   - 若后续产品需要长会话透明化，可在前端输入框上方展示轻量上下文占用指示，并在需要时提供手动"压缩上下文"动作（复用 AgentScope 的 `compress_context(instructions=...)`）；压缩发生时向前端发一条轻量提示状态（不破坏 `messages` 历史）。
7. **独立轻量摘要模型（评估项）**
   - AgentScope 2.0.11 当前 `_compress_context_impl` 固定复用 `self.model`。若未来长会话压缩成本显著（如主模型用昂贵推理模型），可关注上游更新或在 `PaperAgent` 中评估是否允许按用户已配置模型选择更快的摘要模型（需注意 0015 凭据与费用归属）。
8. **暂不建议引入的能力**
   - **OpenAI `/responses/compact` / Anthropic `compact_20260112` 服务端不透明压缩**：本项目需支持多模型供应商（DeepSeek / DashScope / Moonshot / OpenAI / Anthropic / xAI），强绑定单一厂商私有压缩协议会割裂行为且难以保留 `citation_id` 确定性锚点。
   - **文件系统 Offloader / 分支摘要**：已由 0089 与 AGENTS.md 第 1 节明确排除（无文件系统、不做会话分支）。
