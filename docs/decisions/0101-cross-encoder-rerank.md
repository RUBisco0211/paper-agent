# 0101 交叉编码器重排（可选，复用检索 Key）

- DATE: 2026-11-25
- TAGS: agent, retrieval, security
- STATUS: 当前
- SUPERSEDES: 0011 的「rerank 后置待评估」与 0088 的「rerank 不在范围」中关于引入方式的片段

## DECISION

- 检索在 RRF 融合后、预算裁剪与相邻块合并之前，可选调用一次 Cohere 兼容 `/rerank`；默认模型 `BAAI/bge-reranker-v2-m3`。
- 模型与 base_url 由部署固定；`rerank_api_url` 留空回落 `embedding_api_url`。用户只提供 API key，不选模型、不填地址。
- 复用 `service_credentials(kind="embedding")` 的 key，不新增凭据类型，设置页文案不改：同一供应商同一把 key 同时服务 embedding 与 rerank。
- 默认关闭（`rerank_enabled=false`）。未配 key、超时、限流或响应非法时保留 RRF 原序，`rerank` 通道标 `unavailable`、整体 `degraded`，不抛错。
- 重排只调整顺序并把相关性分数写回 `evidence.score`；不新增候选、不改内容、不改 citation 登记与回查。
- 送重排的候选数由 `rerank_top_n`（默认 20）限制，超出部分保持融合顺序。
- 仅在实际检索范围包含超过 1 篇论文（`len(shared_paper_ids) > 1`）时触发重排；单篇范围直接跳过重排，避免无增益延迟。

## REJECTED

- 本地部署 cross-encoder 或 TEI 容器：违背 0087「本机不跑模型容器」。
- LLM listwise 重排：本期先用 cross-encoder；LLM 形态仍待评估。
- 新增 `rerank` 凭据类型：同一供应商同一 key 已可调用 `/rerank`。
- embedding 与 rerank 跨供应商拆分、多模型共存。

## RATIONALE

RRF 只融合排序，不判断证据是否直接回答问题；cross-encoder 逐对打分补上 precision。复用现有 bge-m3 同源 SiliconFlow key，改动面最小且与 0088 的检索计费边界一致。

## OUT OF SCOPE

跨语言/多模态 rerank、用量计费、按用户额度上限。

## OPEN

线上收益需在 Qasper 子集上以 rerank 前后 recall@k / nDCG@10 验证后再决定默认开启。