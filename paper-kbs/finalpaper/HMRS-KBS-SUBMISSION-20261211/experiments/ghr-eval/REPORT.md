# HMRS 系统优化与验证报告（2026-12-16）

> 本轮按 `../final-pipeline/runs/HIERARCHICAL-RETRIEVAL-OPTIMIZATION-20261215.md`
> 的设计方案执行：移除 Laya 门控机制，升级 GHR（Guarded Hierarchical
> Retrieval）为 v2，并完成系统测试与 GHR vs 传统向量检索对照测试。
> 所有原始工件在 `ghr-eval/` 下；临时知识库在测试结束后全部删除，目录计数保持 55。

## 1. 系统改动（已实施）

### 1.1 彻底移除 Laya 门控机制

- `kb-mcp/server.py`：删除 `kb_laya_judge` MCP 工具、`_worker_judge` /
  `_laya_judge_impl` / `_ensure_laya_worker` 及其启动调用；删除 `kb_hybrid_search`
  的 `enable_judge`/`judge_batch` 参数与 Laya 分支——混合检索现在是无门控的
  双车道合并 → 确定性候选排序 → top reads。
- 删除 `kb-mcp/laya_worker.py`；停止并移除常驻 Laya worker（端口 8791 不再使用）。
- `web/server/utils/kb-lane.ts`：工具白名单移除 `kb_laya_judge`，加入 `kb_hier_search`。
- `web/server/utils/kb-instruction.ts`、`web/server/api/claude/chat.post.ts`：
  固定库/全库两条问答提示改写成 GHR 流程（`kb_hier_search` / `kb_search_two_stage`
  → 返回 chunk 原文 → 逐字引用；无 Laya 判卷步骤）。
- `backend/app/api/routes/search.py`、`web/server/services/tree-file-system-service.ts`、
  `scripts/mcp_call.py`、`scripts/mcp_ensure.py`：清理 Laya 相关注释/提示/检查项。
- `knowledgebase-hybrid` / `knowledgebase-search` / `knowledgebase-librarian` /
  `knowledgebase-init` SKILL.md：重写为无 Laya 的 GHR / 目录优先流程，去掉
  GPU judge 安装与调用要求。
- 验证：当前 MCP 工具数 98；`kb_laya_judge` 不在工具列表；`rg -i laya kb-mcp/server.py
  web/server backend/app` 只剩“已移除”说明；`scripts/sync_skills.py --check` PASS。

### 1.2 GHR v2（`kb_hier_search`）

- **完整树感知**：`kb_scope` 解析为 KB 子树（含所有后代 KB，修复了父级 scope 只看
  到自身的问题）。
- **结构化 route card**：文档 name + description + tags + 其所属 KB / 父级 / 祖先
  KB 的名称与描述，与后端元数据关键词扫描（`kb_search`，按 scope 路径）融合评分；
  `route` 返回候选文档、匹配词、置信度、元数据命中数。route 只作 soft focus，不作为
  排他过滤。
- **三路 chunk 级检索 + RRF**：`two_stage_search`（BM25+图谱粗筛文档 → 向量精搜
  chunk）、scope 内 `vector_search`、route 文档限定的 `vector_search(doc_paths=...)`；
  融合时对高置信 catalogue-route 车道加权（high 2.0 / medium 1.4 / low 0.8），
  结果保留完整 chunk 文本、`doc_path`、`doc_name`、`chunk_index`、`score`、`rrf`、
  `sources`。
- **守卫升级**：scope 内空结果或最高分 < 0.45 时，按 parent → global 最多升级两轮，
  记录 `scope_fallback`、`fallback_steps`；升级失败也不静默。
- **内嵌引用契约**：响应返回 `citation_contract`，要求答案只来自返回 chunk，逐字
  引用并给出 `doc_path` (+ `chunk_index`)。
- 辅助修复（测试中发现并修复）：
  - `backend/app/services/vector_service.py`：`doc_paths` 过滤同时匹配正/反斜杠
    两种元数据形态；`index_document` 统一把 doc_path 归一化为 `/`。
  - `kb_search_vector` 暴露 `doc_paths` 并归一化；`kb_hybrid_search` 的 scope
    目录改为树感知（可包含子 KB）。
  - 发现 backend `reindex` 是按 KB 精确匹配、不递归子库——fixture 重新入库时需逐
    leaf reindex；已在基准脚本中处理。

## 2. 测试任务与结果

### 2.1 软件测试

| 检查 | 结果 |
|---|---|
| `kb-mcp/test_smoke.py` | PASS（98 tools，import/config/health 正常） |
| `pytest kb-mcp/tests/{test_search_budgets,test_protocol,test_experience_scope,test_auto_index_receipts}.py` | 43 passed |
| `scripts/sync_skills.py --check` | PASS |
| live MCP 工具面 | 98 个工具；`kb_hier_search=True`，`kb_laya_judge=False`；无 laya worker 进程 |
| live 检索探针 | `kb_hier_search` 在 DistilBERT 用户库返回 5 个 chunk（two_stage/vector/catalogue_route 三路均有命中）；legacy 无门控 `kb_hybrid_search` 返回 `cut.kept` + `reads`；临时父子库验证 `scope_fallback=parent` 正确工作；`kb_search_vector(doc_paths=...)` 在父级 scope 过滤成功 |

### 2.2 测试 A — 小规模层级 fixture（24 文档 / 2 父级 / 6 叶子，18 可答题）

用 `retrieval/fixture.json` 与 r4 记录的真实描述/tags 重建临时知识库；同一 18 题、
同一 top_k=12，确定性评分（gold quote 逐字覆盖、MRR、doc recall）：

| 臂 | quote 覆盖 | 全 gold 题 | MRR | 平均首中 rank | 平均返回字符 | 平均耗时 |
|---|---:|---:|---:|---:|---:|---:|
| vector (传统稠密) | 24/24 (1.000) | 18/18 | 0.917 | 1.17 | 4,873 | 0.33s |
| two_stage | 24/24 (1.000) | 18/18 | 0.917 | 1.17 | 4,905 | 0.26s |
| **GHR v2** | **24/24 (1.000)** | **18/18** | **0.917** | **1.17** | 4,959 | 4.03s |

- GHR route 在 18/18 题都把 gold 文档选入 route（selected 与 candidate 均 18/18）；
  三路车道均实际返回（如 q01：two_stage 40 / vector 24 / catalogue_route 10）。
- 小语料是天花板场景：三臂都满分，GHR 不降准但延迟更高（多车道融合）。

### 2.3 测试 B — 近重复干扰压力集（每篇 gold 文档加 5 篇突变草稿，共 144 文档）

在每篇 gold 文档旁加入 5 篇 near-duplicate 草稿（正文复制但把 gold quote 中间插入
“(draft variant)”使逐字 quote 不可命中；描述标为未批准草稿），同一 18 题：

| 臂 | quote 覆盖 | 全 gold 题 | MRR | 平均首中 rank | 平均返回字符 | 平均耗时 |
|---|---:|---:|---:|---:|---:|---:|
| vector (传统稠密) | 23/24 (0.972) | 17/18 | 0.664 | 2.22 | 5,668 | 0.35s |
| two_stage | 24/24 (1.000) | 18/18 | 0.917 | 1.17 | 4,921 | 0.27s |
| **GHR v2** | **24/24 (1.000)** | **18/18** | **0.880** | **1.28** | 5,282 | 3.78s |

- 传统向量在近重复干扰下丢失 1 条 gold quote、MRR 降至 0.664；GHR 通过
  catalogue route + 加权 RRF 恢复全部 24/24（MRR 0.880，比 vector +32%）。
- GHR route：gold 文档进入 selected/candidate 均 18/18；route 车道实际返回
  8–12 个 chunk；说明层级/目录元数据在近重复场景确实提供了额外消歧信号。
- 代价：GHR 平均延迟 3.78s vs 0.35s（多路检索 + RRF）；在交互式问答中应配合缓存
  / 并行/异步预算使用。

### 2.4 测试 C — 长文档回答质量（GraphQL §3 84k，13 题，OMP ustc/qwen-flash）

同一冻结文档/问题/入库（A2.5 3-part），同外部 judge；两臂仅工具面不同：
`ghr`（`kb_hier_search` + `kb_doc_read`）vs `vector`（`kb_search_vector` +
`kb_doc_read`）：

| 臂 | 正确/13 | 文档内 11 | 拒答 2 | 平均质量 | 平均工具数 | 平均耗时 |
|---|---:|---:|---:|---:|---:|---:|
| **GHR v2** | 12 | 10 | 2 | 4.77 | **2.77** | **29.2s** |
| vector | 13 | 11 | 2 | 4.77 | 7.69 | 50.6s |

- 质量均值相同（4.77），GHR 用 64% 更少的工具调用、42% 更短的平均耗时完成任务；
  配对 McNemar 不显著（1 个不一致，p=1.0）。
- GHR 唯一失分是 D05（OneOf 规则的原因）：GHR 返回了规则 chunk，但未在 top12 中
  命中原因段落，代理据实答“未找到原因”；vector 通过更多次读页命中了原因段。
  该结果诚实保留：**GHR 的优势主要是同质量下更省调用/更快、以及层级/近重复场景
  的检索覆盖与路由可靠性，而不是每个小样本都必然更高准确率。**

### 2.5 与 Laya A/B（r7，2026-12-15）的衔接

- r7 已证明：hybrid 去 Laya 11→13/13，librarian 去 Laya 同 exact 且更高质/更省；
  `two_stage` 13/13；RQ3 六个重复 gate 6/6 更差。
- 本轮把 Laya 从代码与提示中完全移除后，无 Laya 的 GHR v2 / two_stage / vector
  在新的压力集和长文档测试上均正常运行，无回归。

## 3. 结论与边界

1. **系统可投入使用**：Laya 工具/worker/提示/依赖已清空；`kb_hier_search` v2、
   无门控 `kb_hybrid_search`、`kb_search_vector(doc_paths)` 均通过 live 探测；
   工具数 98、单元测试 43 passed、技能同步 PASS。
2. **相对传统向量检索的优势**：
   - 层级/近重复压力集：quote 覆盖 24/24 vs 23/24，MRR 0.880 vs 0.664（+32%）；
     目录路由 gold 命中 18/18；
   - 长文档回答：质量持平（4.77 vs 4.77），工具调用 2.77 vs 7.69（-64%），
     耗时 29.2s vs 50.6s（-42%）；
   - 小 fixture 上三者同为 24/24（无退化）。
3. **边界**：n=18 检索题 / n=13 回答题样本较小；GHR 多路融合延迟约 4s（需缓存/
   预算治理）；长文档回答单题（D05）显示 top-K 截断仍可能漏掉原因段——下一轮
   可按设计文档 Phase B 扩展规模/语料、并考虑 chunk 邻域扩展（±1 chunk）与预算
   调优后再宣称全面准确率优势。当前可诚实主张“管理结构带来的检索覆盖/排序与
   效率优势 + 无 Laya 的可靠性”，不要宣称“任意样本、任意指标都必然胜出”。

## 4. 工件

- `ghr-eval/run_hier_benchmark.py` — 小 fixture 与近重复压力集基准（确定性）
- `ghr-eval/results-hier.json` — 测试 A 原始结果
- `ghr-eval/results-scale2.json` — 测试 B 原始结果
- `ghr-eval/run_ghr_answer_eval.py` — 长文档 GHR vs vector 回答评估
- `ghr-eval/answer/{summary.json,judge.json,results.json}` — 测试 C 原始结果
- `../final-pipeline/runs/HIERARCHICAL-RETRIEVAL-OPTIMIZATION-20261215.md` — 设计诊断与优化方案
- 系统改动提交：本轮后续 commit（见 git log）
