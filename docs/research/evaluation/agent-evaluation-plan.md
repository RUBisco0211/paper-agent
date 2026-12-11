# Paper Agent 评测方案（规划）

- DATE: 2026-11-25
- STATUS: 规划（调研性质，未实施；批准落地后再立决策条目）
- 关联：`AGENTS.md` 第 1、8、9 节；`docs/decisions/0031-e2e-acceptance.md`；`docs/research/development/ai-development-workflows.md`「评测」段

## 1. 评测目标

评测的三个问题，对应这个产品的三条价值主张：

1. **检索是否命中** —— 问题对应的答案能否被 `search_papers` 召回（证据够不够用）。
2. **回答是否忠实且可回查** —— 回答引用的 citation 是否全部来自会话已登记的工具结果，且能回查原文片段与页码。
3. **关键用户旅程是否通** —— 上传 → 解析 → 建项目 → 提问 → 点引用打开原文是否正常。

不是 LLM 通用能力排行，是**产品能力回归**。模型输出可变，不用逐字匹配当质量标准。

## 2. 评测对象（Agent 能力地图）

工具白名单来自 `backend/agent_service/paper_agent.py`，四组：

| 工具组 | 工具 | 产品约束（来自决策） |
|---|---|---|
| 库内文献（只读） | `list_papers` / `search_papers` / `read_paper` / `read_paper_image` | 只有 `search_papers` 结果带 citation ID；`read_paper` 文本不可引用、不可编造 ID（0029） |
| 联网（只读） | `web_search` / `web_fetch` / `web_extract_excerpt` | 结果不带 citation；失败返回稳定错误码 |
| 库外发现 | `discover_papers` / `import_selected_papers` | 外部候选不登记引用；导入必须用户确认（0070） |
| 交互 / 系统 | `ask_user` / `create_scheduled_task` | 写工具默认 HITL |

## 3. 分层评测设计

| 层 | 评什么 | 怎么评 | 自动化度 |
|---|---|---|---|
| L1 工具契约与安全 | 越权、伪造范围、无证据 vs 故障区分 | 现有 `backend/tests/agent_service/`（23 个文件）已覆盖 | ✅ 已落地 |
| L2 检索质量 | 证据是否命中答案所在片段 / 页 | 黄金集「问题 → 支持语句 → 期望命中 chunk」，统计证据命中率 recall@k | ✅ 可全自动 |
| L3 引用可回查性 | 回答引用的 citation_id 是否都在会话已登记集合、页码/片段是否真实 | 断言式比对：回答引用集合 ⊆ 会话已保存工具结果集合；citation 片段可被检索服务复现 | ✅ 可全自动 |
| L4 回答-证据一致性 | 无证据时不编造、答案被证据支持 | 关键样例人工评审；必要时半自动 LLM-as-judge 交叉复核 | ⚠️ 半自动 |
| L5 端到端用户旅程 | 上传→解析→提问→引用回原文 | 沿 0031 口径固化回归用例包 | ⚠️ 人工为主 |

**主心骨是 L2 + L3**：确定性强、断言干净。L4 只做关键句样例。每层一次断言一个 reason to fail，遵循测试纪律。

### L3 的具体断言（本项目独有的强项）

引用不能脱离已登记证据（0029）。因此可做封闭世界断言：

```
回答引用集合 R ⊆ 会话 search_papers 已返回并经检索服务登记的 citation 集合 S
对 R 中每个 citation：能按现有 `retrieval` 服务恢复到原文片段与页码，且页码与黄金证据定位一致
```

这一条把「回答是否编造引用」变成了可判定的布尔值，是全评测方案里成本最低、防回归价值最高的部分。

## 4. 数据集选型

已逐一核对可获取性（Hugging Face）：

| 数据集 | 形态 | 结论 |
|---|---|---|
| **Qasper**（`allenai/qasper`，CC-BY-4.0） | 1585 篇计算语言学论文、5049 个信息寻求式问答；问题由真实读者提出，答案带标注者给出的**支持语句（evidence spans）及其在源 PDF 中的定位** | ⭐ 采用。同一份数据同时喂 L2（支持语句→应命中 chunk）和 L3（定位→页码真实性）。真论文，补上此前「合成 PDF」缺失的质量维度 |
| SciQAG（`emrekuruu/SciQAG`） | LLM 生成式论文问答集 | 可选补充库外发现 / 跨领域全文本，但标注质量弱于 Qasper，不作基线 |
| HotpotQA / NewsQA | 多跳 / 新闻阅读理解 | 非学术域，且标注设计对 RAG 不友好，不采用 |
| GAIA | 通用多步 Agent | 面向通用工具编排，与本产品证据回查价值错位，成本高，不采用 |

**数据集局限（诚实声明）**：Qasper 领域限于计算语言学。作为评测基座成立；若要测多领域，需后续扩充（SciQAG 或自建样例）。

**无 PDF 直接装**：Qasper 只给标注与元数据，PDF 需从 ACL Anthology 按论文 ID 下载 → 落地前必须经用户确认下载（见第 8 节成本）。

## 5. 数据准备（house fixture）

1. **选子集**：先 5 篇 + 10 问跑通冒烟，再扩到 20–40 篇，覆盖长/短论文、带图表、跨论文关联。
2. **入库**：走现有 pipeline（上传 PDF → parse → chunk → embed）。书目记录从 ACL Anthology 元数据补全，不用 Qasper 自带元数据当书目来源（遵循 0091「论文独占书目一份」）。
3. **建黄金集**：`question → 参考答案 → 支持语句段落 → 期望命中 chunk 与页码`。
4. **分配会话**：全局范围与项目范围各建会话，测两种 scope 的隔离语义。

## 6. 评测运行（L2 / L3 自动）

- 驱动方式：模拟用户经 `POST /chat/` 提问，不等浏览器（浏览器回归留给 L5）。
- 对每个黄金问题：
  - 断言 A（L2）：`search_papers` 工具结果中，黄金证据所在 chunk 是否被召回、top-k 排位如何。
  - 断言 B（L3）：回答包含的 citation_ids ⊆ 会话已登记集合；每个 citation 片段可复现，页码与黄金一致。
  - 断言 C（L4，抽样）：无证据问题必须明说证据不足，不编造页码。
- 输出：逐问题 pass/fail + 证据命中率、可回查率汇总。

## 7. 指标

| 指标 | 定义 | 层 |
|---|---|---|
| 证据命中率（recall@k） | 黄金证据所在 chunk 被召回的比率 | L2 |
| 可回查率 | 回答中引用可全部回查原文的比例 | L3 |
| 无证据诚实率 | 无证据问题中明说证据不足的比例 | L4 |
| 旅程通过率 | L5 回归用例通过比例 | L5 |

## 7b. 对比基准设计（简历口径）

单一绝对数字没有说服力，指标必须配对比。三类，按简历价值排序，全部用本系统自己的检索服务跑（复用现有代码，只切配置）：

1. **自身 ablation（必做）**：同一个 Qasper 黄金集下，FTS-only vs vector-only vs hybrid(RRF)。直接证明「混合检索 > 单通道」。
2. **改进前后 A/B（持续优化证据）**：reranker 前/后、query expansion 前/后、chunk 大小（512/1024/2048）与是否 overlap。分块离线可重跑，成本低。
3. **公开基准（可选锚点）**：BEIR 的 Qasper 检索变体、MTEB 检索任务同模型数字。诚实声明语料与实现差异，不作主指标。

## 7c. RAG 改进候选（基于现状代码，按杠杆排序）

现状链路：MinerU → merging 分块（512 tokens/4000 chars，保留 title_path）→ bge-m3 向量（1024 维，仅 content）→ 双通道（FTS `ts_rank` + pgvector 余弦）→ RRF(k=60) 等权融合 → 预算裁剪（12 条/每论文 4 条/2500 chars）→ 相邻块合并。

| 优先级 | 改进 | 现状代码依据 | 度量方式 |
|---|---|---|---|
| P1 高 | 加 cross-encoder reranker（候选融合后重排） | `evidence/ranking.py:59` 融合后直接裁剪；`llm-as-reranker.md` 后置项 | rerank 前后 nDCG@10 / recall |
| P1 高 | 查询改写 / 同义扩展（多轮指代消解） | `agent_service/tools/library.py:28` 用原始 query 直搜 | 改写前后 recall |
| P1 高 | title_path（章节路径）拼入 embedding 输入 | `ChunkDraft` 无 title 字段（chunks.py）；`repo.py:58` title 只进 FTS | 向量通道 recall |
| P2 中 | 加权 RRF / BM25 权重替换 ts_rank | `ranking.py` 等权 k=60 | ablation |
| P2 中 | chunk 大小与 overlap 对比 | `chunks.py` merging 无 overlap，512 tokens 偏小（bge-m3 支持 8192 上下文） | ablation |
| P3 低 | 检索置信度信号回传下游 | 无 | 定性 |

> 约束：reranker 属新增依赖与模块，实施需 design 门控 + 新决策条目（0011/0088 后置项）。P1 均以「在评测集上 A/B 提升」为验收。

## 8. 成本与风险

- **PDF 下载**：20–40 篇 ACL Anthology → 属批量下载，落地前须用户确认与代理判断（AGENTS.md 大文件纪律）。
- **入库平台付费**：MinerU 解析 + embedding 向量化走平台服务（0087、0088），有真实费用。
- **LLM 调用费**：DeepSeek 主路径，20–40 问 × 3–5 轮，成本低量级，可忽略到可接受。
- **输出可变性**：任何逐字匹配的断言都会 flaky，一律禁止；只用集合/包含/定位类断言。
- **环境隔离**：评测夹具走现有单用户隔离语义，不得污染真实用户数据。

## 9. 落地阶段

- P0 数据准备：Qasper 子集确认 → 下载 → 入库 → 黄金集。
- P1 L2 + L3 自动评测管线：独立脚本 + pytest 标记（`evaluation`），不混入常规测试节奏。
- P2 L4 抽样人工评审 + 报告模板。
- P3 L5 回归包，并回答 0031 的 OPEN（端到端用例是否进 CI）。

## 10. 不做（out of scope）

- 通用 Agent 评测排行、跨模型横评（若要横评另立项）。
- 对排序权重精细调参（保留 recall@k 即可，除非另有需要）。
- 把评测做成面向用户的在线评测。
- 不新增依赖：只用已接入的 httpx/pytest 与现有测试设施。

## 11. OPEN

- Qasper 子集是否立为**评测基线决策**（批准后按 `docs/decisions/NNNN-*.md` 落地）。
- L5 用例包是否进 CI（继承 0031 OPEN，倾向先手工执行、稳定后再说）。
- 是否需要跨领域扩充（Qasper 只有计算语言学）。

## 12. 运行方式

评测结果与数据集都不入库（`backend/.var/` 已忽略），每次改动后重跑，不保留历史数字。

- 下载子集：`cd backend && uv run python scripts/download_qasper.py`
- 评测：`cd backend && uv run python scripts/eval_qasper.py --query-field question --chunking merged`
- 库级诊断：`cd backend && uv run python scripts/diagnose_qasper_library.py`
- 评测库固定为 `paper_agent_eval`；脚本会建库、迁移、截断并重新写入，不触碰业务库。
