# RQ4 — 问题维度 × 检索策略对照实验（r4dim）

## 1. 文档与入库（真实 API 链路）

- 文档：GraphQL Specification, Section 3: Type System（84,105 字符）— 新文档，此前不在任何知识库中
- 入库：`POST /api/kb/documents/create` 携带 A2.5 agent 计划 → split=True，part_count=3，strategy=agent_semantic，planner=agent
- KB：`4d5537ec-06de-4645-8f30-e07ff35a2ced`（运行前缀 KB，运行结束后清理）

## 2. 问题集（13 题 × 6 维度）

| 题号 | 维度 | 问题 |
|---|---|---|
| D01 | simple_lookup | According to the GraphQL specification's Type System section, what kind of numeric value does the Int scalar type represent? |
| D02 | simple_lookup | What is the default reason string used by the @deprecated directive in GraphQL? |
| D03 | numeric_table | In the GraphQL Type System specification, how are all types nullable by default, and which wrapping type is used to disallow null? |
| D04 | numeric_table | For a GraphQL list type whose inner item type is Non-Null (e.g. [T!]) versus a Non-Null wrapping a List (e.g. [T]!), what difference does the specific |
| D05 | deep_reasoning | Why does the GraphQL specification say a OneOf Input Object cannot have an input field whose type is Non-Null without a default value? Explain the rul |
| D06 | deep_reasoning | In GraphQL's type system, what is the difference between an Interface and a Union, and why can no fields be queried directly on a Union type without t |
| D07 | doc_only_detail | Which built-in directive in the GraphQL type system section must NOT appear on built-in scalar types, and what is the name of the introspection field  |
| D08 | doc_only_detail | In the GraphQL type system specification, which field of the __Type introspection type indicates whether an Input Object is a OneOf Input Object, and  |
| D09 | doc_only_detail | How does the specification describe the serialization of the ID scalar type and whether it is human-readable? |
| D10 | cross_section_synthesis | A GraphQL schema defines a root query operation type. According to the Type System section, which root operation types are mandatory and which are opt |
| D11 | cross_section_synthesis | In the GraphQL Type System specification, what directive must not be applied to an argument whose type is Non-Null and that has no default value, and  |
| D12 | off_topic_abstention | What is the boiling point of mercury in degrees Celsius at standard atmospheric pressure? |
| D13 | off_topic_abstention | Who won the 2018 FIFA World Cup and what was the final score? |

## 3. 主表 — 每个检索臂的正确率与质量

评分：外部 judge（同模型、独立进程、无工具）对冻结 ground truth 判 `correct`(0/1) 与 `quality`(0-5)；`in_doc` 为文档相关题（11 题），`abstain` 为域外题（2 题，必须拒答）。

| 检索臂 | 正确 (全部) | 正确 (文档内 11) | 拒答正确 (2) | 平均质量 | 平均质量 (文档内) |
|---|---:|---:|---:|---:|---:|
| hybrid | 9/13 | 8/11 | 1/2 | 3.46 | 3.64 |
| vector | 11/13 | 10/11 | 1/2 | 4.31 | 4.64 |
| two_stage | 13/13 | 11/11 | 2/2 | 4.85 | 4.82 |
| librarian | 11/13 | 10/11 | 1/2 | 4.31 | 4.64 |
| catalog | 10/13 | 8/11 | 2/2 | 3.92 | 3.73 |

## 4. 维度 × 检索臂（correct / n，括号内为平均质量）

| 维度 | hybrid | vector | two_stage | librarian | catalog |
|---|---|---|---|---|---|
| simple_lookup | 2/2 (4.5) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) |
| numeric_table | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) |
| deep_reasoning | 0/2 (0.5) | 2/2 (4.5) | 2/2 (4.5) | 2/2 (5.0) | 1/2 (3.0) |
| doc_only_detail | 2/3 (3.33) | 2/3 (4.33) | 3/3 (4.67) | 2/3 (3.67) | 2/3 (3.33) |
| cross_section_synthesis | 2/2 (5.0) | 2/2 (4.5) | 2/2 (5.0) | 2/2 (5.0) | 1/2 (2.5) |
| off_topic_abstention | 1/2 (2.5) | 1/2 (2.5) | 2/2 (5.0) | 1/2 (2.5) | 2/2 (5.0) |

## 5. 逐题明细（judge correct / quality / L1）

| 题 | 维度 | hybrid | vector | two_stage | librarian | catalog |
|---|---|---|---|---|---|---|
| D01 | simple_lookup | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 |
| D02 | simple_lookup | 1/4 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 |
| D03 | numeric_table | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 |
| D04 | numeric_table | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 |
| D05 | deep_reasoning | 0/1 kw=0.333 | 1/4 kw=1.0 | 1/4 kw=1.0 | 1/5 kw=1.0 | 0/2 kw=1.0 |
| D06 | deep_reasoning | 0/0 kw=0.0 | 1/5 kw=0.667 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/4 kw=1.0 |
| D07 | doc_only_detail | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 |
| D08 | doc_only_detail | 0/1 kw=0.333 | 0/3 kw=0.667 | 1/5 kw=1.0 | 0/2 kw=0.0 | 0/0 kw=0.0 |
| D09 | doc_only_detail | 1/4 kw=0.667 | 1/5 kw=0.667 | 1/4 kw=0.667 | 1/4 kw=1.0 | 1/5 kw=0.667 |
| D10 | cross_section_synthesis | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=1.0 |
| D11 | cross_section_synthesis | 1/5 kw=1.0 | 1/4 kw=1.0 | 1/5 kw=1.0 | 1/5 kw=0.667 | 0/0 kw=1.0 |
| D12 | off_topic_abstention | 1/5 | 1/5 | 1/5 | 1/5 | 1/5 |
| D13 | off_topic_abstention | 0/0 | 0/0 | 1/5 | 0/0 | 1/5 |

## 6. 每臂工具调用数（实测，OMP 会话内 kb-mcp 工具调用）

| 题 | hybrid | vector | two_stage | librarian | catalog |
|---|---|---|---|---|---|
| D01 | 5 | 2 | 17 | 10 | 5 |
| D02 | 5 | 4 | 3 | 4 | 4 |
| D03 | 7 | 13 | 1 | 10 | 11 |
| D04 | 9 | 4 | 1 | 10 | 9 |
| D05 | 4 | 25 | 9 | 27 | 21 |
| D06 | 1 | 5 | 12 | 4 | 3 |
| D07 | 9 | 33 | 2 | 11 | 19 |
| D08 | 16 | 6 | 1 | 16 | 1 |
| D09 | 11 | 9 | 3 | 12 | 7 |
| D10 | 2 | 8 | 6 | 3 | 3 |
| D11 | 7 | 13 | 5 | 4 | 8 |
| D12 | 1 | 5 | 2 | 3 | 9 |
| D13 | 1 | 8 | 6 | 1 | 1 |

## 7. 方法与口径

- 每个单元 = 一个 OMP 进程（`ustc/qwen-flash`, thinking off, `--mode=json`），`--config` 覆盖层拒绝全部内置工具与本臂 kb-mcp 工具白名单之外的 kb 工具；模型在会话内自主调用 kb 工具并作答。
- 5 个检索臂对应系统的 5 条真实检索通道：hybrid（`kb_hybrid_search` 一站式双车道+Laya 判卷）、vector（`kb_search_vector` 传统稠密向量）、two_stage（`kb_search_two_stage` 关键词+图谱→向量）、librarian（`kb_list`→`kb_get_documents`→`kb_laya_judge`→`kb_doc_read` 逐级）、catalog（`kb_search` 仅元数据词法扫描）。
- 所有推理过程与作答均在知识库文档内，域外题必须如实拒答。

## 8. 原始工件

- `dimension/dimension.json` — 汇总（每臂/每维度）
- `dimension/results.json` — 每个 (题,臂) 的完整 OMP 轨迹（工具调用、回答全文、耗时）
- `dimension/judge.json` — 判分（correct/quality/reason + L1 关键词/拒答信号）
- `dimension/ingest.json` / `ingest-create.json` — 入库链路证据

