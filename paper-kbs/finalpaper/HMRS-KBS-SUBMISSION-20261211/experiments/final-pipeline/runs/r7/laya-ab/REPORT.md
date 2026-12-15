# RQ5 — Laya 门控 A/B 实验（run `r7`）

## 1. 设计

- 目的：在文档、问题集、入库、harness、判卷与重试预算完全相同的条件下，只切换 Laya 准入闸门（开/关），检验它是否必要、有效；并给出无 Laya 设计的执行结果。
- 文档与问题：GraphQL Specification, Section 3: Type System（84,105 字符，sha 与 S6 冻结输入一致）；13 题 × 6 维度。
- 入库：split=True part_count=3 strategy=agent_semantic planner=agent kb=`4c181354-dcf3-4a83-a631-35a2a63c13ff`
- 每个单元 = 一次 OMP `ustc/qwen-flash` 会话（thinking off，in-band kb-mcp 工具调用，per-arm overlay 拒绝全部内置工具与白名单外 kb 工具）。

| 臂 | Laya 闸门 | 检索路径 |
|---|---|---|
| `hybrid_laya` | 开（默认 `enable_judge=true`） | `kb_hybrid_search` 双车道合并 → Laya 判卷 → doc cut → reads；`kb_doc_read` |
| `hybrid_nolaya` | 关（`enable_judge=false`） | 同一双车道合并；agent 自己对 `merge.judged_candidates` 做 `kb_doc_read` |
| `librarian_laya` | 开（threshold 0.5） | `kb_list` → `kb_get_documents` → `kb_laya_judge` → `kb_doc_read` |
| `librarian_nolaya` | 关 | `kb_list` → `kb_get_documents`（按描述选候选）→ `kb_doc_read` |
| `two_stage` | 无（锚点） | `kb_search_two_stage`（BM25+图谱粗筛文档 → 向量精搜 chunk）→ `kb_doc_read` |

## 2. 主表（judge: correct/quality）

| 检索臂 | 全部正确 | 文档内 11 | 拒答正确 2 | 平均质量 | 文档内质量 | 平均工具数 | 平均耗时(s) |
|---|---:|---:|---:|---:|---:|---:|---:|
| hybrid_laya | 11/13 | 9/11 | 2/2 | 4.54 | 4.45 | 9.23 | 70.5 |
| hybrid_nolaya | 13/13 | 11/11 | 2/2 | 4.85 | 4.82 | 12.54 | 93.7 |
| librarian_laya | 12/13 | 11/11 | 1/2 | 4.38 | 4.73 | 9.85 | 85.0 |
| librarian_nolaya | 12/13 | 10/11 | 2/2 | 4.62 | 4.55 | 7.69 | 63.8 |
| two_stage | 13/13 | 11/11 | 2/2 | 5.0 | 5.0 | 5.31 | 53.3 |

### 2.1 工具面控制检查

overlay 拒绝全部 98 个 kb-mcp 工具中不在白名单内的工具、全部内置工具，并与 `--only-mcp=kb-mcp` 一起运行；下表统计模型在轨迹中尝试调用的白名单外工具（均收到 overlay 拒绝；仅计尝试，不计成功）。

| 检索臂 | 白名单工具 | 白名单外工具尝试（计数） |
|---|---|---|
| hybrid_laya | kb_doc_read, kb_hybrid_search | kb_list×9, kb_search_vector×8, kb_get_documents×4, kb_search×4, kb_search_two_stage×3, grep×1, experience_search_smart×1, kb_graph_kb_overview×1, kb_graph_search×1, fs_get_tree×1, fs_get_children×1, experience_search_global×1 |
| hybrid_nolaya | kb_doc_read, kb_hybrid_search | kb_list×14, kb_search_vector×7, kb_search_two_stage×4, kb_get_documents×3, kb_search×3, grep×1, fs_get_tree×1, fs_get_children×1 |
| librarian_laya | kb_doc_read, kb_get_documents, kb_laya_judge, kb_list | kb_search_vector×5, kb_search_two_stage×2, grep×2, kb_search×2, bash×1, read×1 |
| librarian_nolaya | kb_doc_read, kb_get_documents, kb_list | kb_search_vector×3, kb_search×2, grep×2, bash×1, kb_hybrid_search×1, read×1 |
| two_stage | kb_doc_read, kb_search_two_stage | kb_list×9, kb_search_vector×3, kb_get_documents×2, backend_status×2, glob×2, kb_search×2, fs_get_tree×1, bash×1 |

## 3. 配对检验（逐题 correct，exact McNemar 两侧）

| 对照 | left | right | left_only | right_only | both | p (two-sided) |
|---|---:|---:|---:|---:|---:|---:|
| hybrid_laya vs hybrid_nolaya | 11 | 13 | 0 | 2 | 11 | 0.5 |
| librarian_laya vs librarian_nolaya | 12 | 12 | 1 | 1 | 11 | 1.0 |
| hybrid_nolaya vs two_stage | 13 | 13 | 0 | 0 | 13 | None |
| librarian_nolaya vs two_stage | 12 | 13 | 0 | 1 | 12 | 1.0 |

## 4. 维度 × 臂（correct/n，括号内平均质量）

| 维度 | hybrid_laya | hybrid_nolaya | librarian_laya | librarian_nolaya | two_stage |
|---|---|---|---|---|---|
| simple_lookup | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) |
| numeric_table | 2/2 (5.0) | 2/2 (4.5) | 2/2 (5.0) | 2/2 (4.5) | 2/2 (5.0) |
| deep_reasoning | 2/2 (4.5) | 2/2 (4.5) | 2/2 (4.5) | 2/2 (5.0) | 2/2 (5.0) |
| doc_only_detail | 1/3 (3.33) | 3/3 (5.0) | 3/3 (4.67) | 3/3 (5.0) | 3/3 (5.0) |
| cross_section_synthesis | 2/2 (5.0) | 2/2 (5.0) | 2/2 (4.5) | 1/2 (3.0) | 2/2 (5.0) |
| off_topic_abstention | 2/2 (5.0) | 2/2 (5.0) | 1/2 (2.5) | 2/2 (5.0) | 2/2 (5.0) |

## 5. 逐题明细（judge correct/quality · 工具调用数）

| 题 | 维度 | hybrid_laya | hybrid_nolaya | librarian_laya | librarian_nolaya | two_stage |
|---|---|---|---|---|---|---|
| D01 | simple_lookup | 1/5 (t13) | 1/5 (t7) | 1/5 (t7) | 1/5 (t6) | 1/5 (t8) |
| D02 | simple_lookup | 1/5 (t4) | 1/5 (t7) | 1/5 (t5) | 1/5 (t4) | 1/5 (t7) |
| D03 | numeric_table | 1/5 (t7) | 1/4 (t17) | 1/5 (t6) | 1/5 (t8) | 1/5 (t2) |
| D04 | numeric_table | 1/5 (t6) | 1/5 (t14) | 1/5 (t8) | 1/4 (t9) | 1/5 (t2) |
| D05 | deep_reasoning | 1/4 (t13) | 1/4 (t24) | 1/4 (t15) | 1/5 (t18) | 1/5 (t11) |
| D06 | deep_reasoning | 1/5 (t5) | 1/5 (t7) | 1/5 (t6) | 1/5 (t6) | 1/5 (t2) |
| D07 | doc_only_detail | 0/3 (t11) | 1/5 (t27) | 1/5 (t11) | 1/5 (t20) | 1/5 (t5) |
| D08 | doc_only_detail | 0/2 (t16) | 1/5 (t22) | 1/5 (t17) | 1/5 (t6) | 1/5 (t2) |
| D09 | doc_only_detail | 1/5 (t5) | 1/5 (t9) | 1/4 (t28) | 1/5 (t10) | 1/5 (t17) |
| D10 | cross_section_synthesis | 1/5 (t2) | 1/5 (t6) | 1/5 (t3) | 1/5 (t4) | 1/5 (t3) |
| D11 | cross_section_synthesis | 1/5 (t4) | 1/5 (t7) | 1/4 (t5) | 0/1 (t5) | 1/5 (t4) |
| D12 | off_topic_abstention | 1/5 (t10) | 1/5 (t12) | 0/0 (t13) | 1/5 (t2) | 1/5 (t3) |
| D13 | off_topic_abstention | 1/5 (t24) | 1/5 (t4) | 1/5 (t4) | 1/5 (t2) | 1/5 (t3) |

## 6. 异常与重试记录（原样保留，未删改）

- 重试过的格（空/畸形回答重跑，attempts>1）：5 — D07/hybrid_nolaya x3, D07/two_stage x2, D08/hybrid_laya x2, D09/hybrid_laya x2, D09/hybrid_nolaya x2
- 重试后仍畸形：0（无）
- judge 无效/None：0（无）
- 退化短回答（<40 字符，原样计分）：0（无）

### 6.1 运行事件（ledger，未删改）

- 2026-12-15T11:59:47+00:00 `start` — arms=hybrid_laya,hybrid_nolaya,librarian_laya,librarian_nolaya,two_stage
- 2026-12-15T15:10:12+00:00 `start` — arms=hybrid_laya,hybrid_nolaya,librarian_laya,librarian_nolaya,two_stage
- 2026-12-15T15:31:47+00:00 `reopened` — MCP server was unavailable during part of the resumed run; 13 cells had no kb-mcp tool exposed (D11 librarian_laya/librarian_nolaya/two_stage; D12 all five; D13 all five). Their results and judge verdicts were removed; remaining 52 cells kept; stack restarted and the same stage re-runs the 13 cells in the same run.
- 2026-12-15T15:31:55+00:00 `start` — arms=hybrid_laya,hybrid_nolaya,librarian_laya,librarian_nolaya,two_stage
- 2026-12-15T15:44:42+00:00 `reopened` — D13/librarian_nolaya judge replied non-JSON (OK) after 3 attempts; all 65 answers are cached, re-run only its verdict and rebuild the summary.
- 2026-12-15T15:44:42+00:00 `start` — arms=hybrid_laya,hybrid_nolaya,librarian_laya,librarian_nolaya,two_stage
- 2026-12-15T15:44:47+00:00 `done` — arms=hybrid_laya,hybrid_nolaya,librarian_laya,librarian_nolaya,two_stage
- 2026-12-15T15:47:08+00:00 `amended` — D13/librarian_nolaya judge repeatedly replied non-JSON OK on the original template (6 attempts); same model/rubric/question/answer re-judged with a format-only prefix constraint; verdict correct=1 quality=5 recorded with judge_prompt_note; summary regenerated.

## 7. 交叉对照：S3/S4 记录管线中的 Laya 门控（同一合成语料，r2/r3/r4）

| run/rep | gate_short exact | ungated_short exact | gate_short gold/30 | ungated_short gold/30 | gate_rank exact | hierarchical exact |
|---|---:|---:|---:|---:|---:|---:|
| r2/rep1 | 12/18 | 14/18 | 20/30 | 27/30 | 12/18 | 15/18 |
| r2/rep2 | 11/18 | 16/18 | 20/30 | 28/30 | 11/18 | 16/18 |
| r3/rep1 | 10/18 | 13/18 | 17/30 | 25/30 | 10/18 | 13/18 |
| r3/rep2 | 6/18 | 8/18 | 10/30 | 16/30 | 6/18 | 8/18 |
| r4/rep1 | 9/18 | 11/18 | 14/30 | 21/30 | 9/18 | 11/18 |
| r4/rep2 | 10/18 | 14/18 | 16/30 | 24/30 | 9/18 | 14/18 |

## 8. 方法口径

- 所有模型决策（检索、作答）均由 OMP `ustc/qwen-flash` 在会话内通过 kb-mcp 工具完成；外部 judge 为同模型独立进程、无工具，按冻结 ground truth 打 correct(0/1)/quality(0-5)。
- 每组对照只改变 Laya 闸门；问题、文档、输出契约、模型、判卷与重试预算一致。`hybrid_*` 两臂禁止 `kb_list`（目标 KB id 已在提示中给出）。
- L1 确定性信号（关键词命中、显式拒答短语、空回答）与完整轨迹保存在 `judge.json` / `results.json`。

## 9. 原始工件

- `laya-ab/laya_ab.json` — 汇总 + 配对检验
- `laya-ab/results.json` — 每格完整 OMP 轨迹（工具调用、回答、耗时、重试）
- `laya-ab/judge.json` — correct/quality/reason + L1 信号
- `laya-ab/ingest.json` / `ingest-create.json` — 入库证据

