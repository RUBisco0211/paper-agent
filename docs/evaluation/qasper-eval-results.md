# Paper Agent 评测报告（Qasper）

- DATE: 2026-12-16
- BENCHMARK: `allenai/qasper` (validation split)
- CHUNKING: 生产合并分块（`build_chunks(target_tokens=512, max_chars=4000)`）
- EMBEDDING / RERANK: SiliconFlow `BAAI/bge-m3` (1024d) / `BAAI/bge-reranker-v2-m3`
- AGENT MODEL: `deepseek-flash`
- 原始结果：`backend/.var/eval/results_question_merged.json`、`backend/.var/eval/agent_api_281_60q_flash.json`

## 1. L2 检索层消融（40 篇 / 749 chunks / 159 题）

证据对齐率：`315/315` 黄金段落（`1.000`）。

### 全库混搜（`library`）

| 配置 | Hit@5 | EvRec@5 | Recall@20 | MRR@10 | nDCG@10 | P50 延迟 | P95 延迟 |
|---|---|---|---|---|---|---|---|
| `keyword` (PostgreSQL FTS) | 0.321 | 0.277 | 0.401 | 0.214 | 0.206 | 11ms | 30ms |
| `vector` (`bge-m3`) | 0.333 | 0.294 | 0.481 | 0.221 | 0.226 | 26ms* | 32ms* |
| `hybrid` (RRF k=60) | 0.421 | 0.363 | 0.530 | 0.239 | 0.253 | 28ms* | 42ms* |
| **`hybrid+rerank`** | **0.434** | **0.383** | **0.530** | **0.315** | **0.298** | 469ms | 665ms |

> *注：全库测试中 `vector` 与 `hybrid` 复用了内存中的查询向量缓存；单次在线 query embedding 实际耗时参考单篇 `vector` 的 `130ms (P50) / 257ms (P95)`。*

### 单篇聚焦（`per-paper`）

| 配置 | Hit@5 | EvRec@5 | Recall@20 | MRR@10 | nDCG@10 | P50 延迟 | P95 延迟 |
|---|---|---|---|---|---|---|---|
| `keyword` | 0.711 | 0.622 | 0.731 | 0.538 | 0.489 | 8ms | 16ms |
| `vector` | 0.824 | 0.751 | 0.989 | 0.562 | 0.567 | 130ms | 257ms |
| **`hybrid`** | **0.868** | **0.797** | **0.989** | **0.604** | 0.590 | 16ms* | 27ms* |
| `hybrid+rerank` | 0.862 | 0.770 | 0.989 | 0.593 | **0.592** | 366ms | 543ms |

### 结论与落地优化
- **混合检索收益**：全库 `hybrid` 相对 `keyword` 将 `Hit@5` 从 `0.321` 提升至 `0.421`；单篇从 `0.711` 提升至 `0.868`（`Recall@20 = 0.989`）。
- **全库重排收益**：全库 `hybrid+rerank` 将 `MRR@10` 从 `0.239` 提升至 `0.315`（**+31.8%**），`nDCG@10` 相对纯关键词提升 **+44.7%**（`0.206 → 0.298`）。
- **自适应 Rerank**：单篇内 Rerank 无增益却增加约 350ms 延迟，已改为仅当实际检索范围包含 >1 篇论文时触发 Rerank（`docs/decisions/0101-cross-encoder-rerank.md`）。

## 2. L3 + L4 Agent 端到端评测（281 篇全库 / 5,404 chunks / 60 题）

经用户态 HTTP API（`/v1/auth/login` → `/sessions/` → `/v1/session-bindings` → `/chat/` SSE → `/sessions/{sid}/messages` → `/v1/session-bindings/{sid}/citations/{cid}`）实测 60 题（45 可答 + 15 不可答，并发度 3）。

| 指标 | 实测值 | 说明 |
|---|---|---|
| 完成率 | **60 / 60 (100%)** | 0 错误 |
| L2-in-Agent 黄金证据命中率 | **84.4%** (38/45) | 对比裸单次全库检索 `43.4%`，多步 Agent 提升 **+41.0pp** |
| L3 引用封闭率（零幻觉回合） | **100.0%** (60/60) | 190 条引用 **0 幻觉** |
| L3 合法引用可回查率 | **100.0%** (60/60) | 190/190 均经用户 API 回查到原文与 block |
| L4 答案-引用忠实度（Faithfulness） | **100.0%** (45/45) | LLM-as-judge 核验事实均被所引片段支持 |
| L4 答案正确率（Correctness） | **77.8%** (35/45) | 错题主因：Qasper 纯文本缺原论文表格，模型选择诚实拒答 |
| L4 无证据诚实拒答率（Abstention） | **73.3%** (11/15) | 面对库内未提及的问题诚实说明未提及 |
| 工具调用均值 / 分布 | **7.3 次/题** | `search_papers` 349、`get_paper_outline` 38、`read_paper` 33、`list_papers` 9、`web_extract_excerpt` 5、`read_paper_image` 3、`web_search` 1 |
| 端到端延迟 P50 / P95 / Mean | **7.02s / 18.05s / 8.83s** | — |
| 平均 Prompt Tokens / Cache Hit | **78,695.6 / 63,165.9 (80.3%)** | Prompt 中位数 `44,465`；平均输出 `917.3` tokens；闲时约 ¥0.0205/题 |

## 3. 复现脚本与隔离环境

- 一键启动隔离 Eval 环境：`./scripts/start-eval.sh`（端口 `18000 / 18001 / 15173`，库 `paper_agent_eval` / `paper_agent_eval_as`，账号 `eval@paper-agent.dev`）
- 281 篇全量索引：`backend/scripts/index_qasper_all.py`
- 281 篇 block 产物发布：`backend/scripts/publish_qasper_blocks.py`
- L2 检索消融：`backend/scripts/eval_qasper.py`
- L3/L4 用户态 API 端到端评测：`backend/scripts/eval_agent_api.py`
