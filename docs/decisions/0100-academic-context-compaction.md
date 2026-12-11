# 0100 文献阅读定制上下文压缩与文献引用清单

- DATE: 2026-12-11
- TAGS: agent
- STATUS: 当前
- SUPERSEDES: 0010（局部取代默认通用 coding 五字段摘要与默认阈值）

## DECISION

- 继续沿用 AgentScope 原生 `ContextConfig` 压缩引擎与 `offloader=None`（保持 0010、0089），不在平时每轮修改历史消息，以保护 Prompt Cache 前缀命中。
- `PaperAgent` 通过 `build_paper_context_config` 注入文献阅读五字段结构化摘要（`research_goal` / `papers_covered` / `verified_findings` / `completed_actions` / `open_questions`）与定制压缩提示词，显式约束仅 `search_papers` 产出的 `cit_xxxxxxxxxxxx` 可引用。
- 阈值按 `model.context_size` 动态计算并设上下限：`trigger_ratio = max(0.05, min(0.75, 160_000 / context_size))`、`reserve_ratio = min(trigger_ratio * 0.5, max(0.01, min(0.20, 30_000 / context_size)))`、`context_buffer_ratio = min(0.15, trigger_ratio * 0.5)`、`tool_result_limit = 16_000`、`max_image_num = 20`；保留显式覆盖项并做比例合法性与 schema/template 成对校验。
- 通过 `PaperCompactionMiddleware`（`on_compress_context`）在**实际发生压缩后**，从成功终态的被压缩工具结果中由程序确定性提取已读文献页码（仅 `read_paper`）、已看图表（`read_paper_image`，不写入已读页）、标题映射与 `search_papers` 的 `cit_xxxx` 清单，以有界 `<paper-index>` 跨次累积附于 `state.summary`（引用授权仍由业务库 `session_bound_citations` 强校验）；观测日志仅记计数与耗时，不记原文或摘要。

## REJECTED

- 沿用框架默认通用 coding 摘要模板与 `max_image_num=5`：文献阅读中易丢失 `cit_xxxx` 映射且 5 张图过少。
- 每轮结束后立即删旧图/旧整页文本：会破坏前缀 Prompt Cache，反而推高延迟与成本。
- 给 `<paper-index>` 增加 HMAC 签名防伪：无行业惯例且属过度设计，引用真实性已由业务库 `session_bound_citations` 保证。
- 使用单一供应商服务端不透明压缩（如 `/responses/compact`）：与多供应商架构及确定性文献引用清单冲突。

## OUT OF SCOPE

65% 阈值批量轻度工具输出清理、手动 `/compact` UI 入口、独立摘要模型选型。
