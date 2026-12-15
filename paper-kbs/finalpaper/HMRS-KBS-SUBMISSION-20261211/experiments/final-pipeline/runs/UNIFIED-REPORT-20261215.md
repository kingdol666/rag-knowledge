# HMRS 实验统一结果报告（2026-12-15 重跑轮）

数据来源：`experiments/final-pipeline/runs/`（每个数字由 build_unified_report.py 从 report/summary.json、dimension/dimension.json 等原始工件读取，未手工填写）。

模型与 harness：所有模型决策 OMP `ustc/qwen-flash`；夹具与协议文件冻结（SHA-256 校验）。

## r2 — 冻结管线（S1–S5）

- 重启预检：pass=True；web [117580]→[106828]；backend [117688]→[77592]；mcp [110604]→[110640]；neo4j [85364]→[120504]；laya [120476]→[80044]
- 金丝雀：pass=True 步骤 23 用时 20.0s；目录 before==after True
- 模型探针：ustc/qwen-flash pass=True
- **RQ1 归档**：content 三遍 [24, 24, 24]；title-only 三遍 [11, 11, 11]；正文回读 24/24；索引回执 24/24；McNemar p=0.000244140625
- **RQ2 生命周期**：record 90/90，pagination 90/90，statistics 90/90，UUID 27/27，写回执 18/18，四路可见性 120/120；三试验 × 10 检查点，misses=0

### RQ3 匹配检索（13 策略 × 2 重复）

| 策略 | rep1 exact/18 · gold/30 · chars | rep2 exact/18 · gold/30 · chars |
|---|---|---|
| hierarchical | 15/18 · 27/30 · 1546 | 16/18 · 28/30 · 1912 |
| faceted | 18/18 · 30/30 · 1972 | 18/18 · 30/30 · 2183 |
| global | 18/18 · 30/30 · 1944 | 18/18 · 30/30 · 2103 |
| no_shelf | 15/18 · 27/30 · 2242 | 16/18 · 28/30 · 2392 |
| gate_rank | 12/18 · 20/30 · 1546 | 11/18 · 20/30 · 1912 |
| ungated_short | 14/18 · 27/30 · 1546 | 16/18 · 28/30 · 1912 |
| gate_short | 12/18 · 20/30 · 1546 | 11/18 · 20/30 · 1912 |
| fallback | 17/18 · 29/30 · 1813 | 17/18 · 29/30 · 2045 |
| parent_top1 | 8/18 · 20/30 · 1808 | 9/18 · 21/30 · 1650 |
| fallback_global | 17/18 · 29/30 · 1869 | 17/18 · 29/30 · 1860 |
| bm25_flat | 18/18 · 30/30 · 1834 | 17/18 · 30/30 · 1969 |
| rrf_flat | 15/18 · 25/30 · 1776 | 18/18 · 30/30 · 2129 |
| full_context | 18/18 · 30/30 · 15941 | 17/18 · 30/30 · 15941 |

- rep1 expectations: E3=成立, E4=成立, E5=证伪, E6=成立, E7=成立
- rep1 scope funnel: parent 15 → leaf 15 → facets 18
- rep2 expectations: E3=成立, E4=成立, E5=证伪, E6=成立, E7=成立
- rep2 scope funnel: parent 17 → leaf 16 → facets 18
- 脚本哈希：11 个脚本在各阶段一致 = True
- 模型审计：providers={'ustc/qwen-flash': 343}；检索调用 tokens={'input': 817719, 'output': 80642, 'cost': 3.672}


## r3 — 冻结管线（S1–S5）

- 重启预检：pass=True；web [119176]→[124704]；backend [111504]→[82300]；mcp [116272]→[110716]；neo4j [100516]→[91352]；laya [116304]→[111892]
- 金丝雀：pass=True 步骤 23 用时 21.7s；目录 before==after True
- 模型探针：ustc/qwen-flash pass=True
- **RQ1 归档**：content 三遍 [24, 24, 24]；title-only 三遍 [10, 11, 11]；正文回读 24/24；索引回执 24/24；McNemar p=0.0001220703125
- **RQ2 生命周期**：record 90/90，pagination 90/90，statistics 90/90，UUID 27/27，写回执 18/18，四路可见性 120/120；三试验 × 10 检查点，misses=0

### RQ3 匹配检索（13 策略 × 2 重复）

| 策略 | rep1 exact/18 · gold/30 · chars | rep2 exact/18 · gold/30 · chars |
|---|---|---|
| hierarchical | 13/18 · 25/30 · 1885 | 8/18 · 16/30 · 1605 |
| faceted | 18/18 · 30/30 · 1783 | 13/18 · 24/30 · 1648 |
| global | 18/18 · 30/30 · 2073 | 14/18 · 25/30 · 1835 |
| no_shelf | 13/18 · 25/30 · 2390 | 13/18 · 25/30 · 2396 |
| gate_rank | 10/18 · 17/30 · 1885 | 6/18 · 10/30 · 1605 |
| ungated_short | 13/18 · 25/30 · 1885 | 8/18 · 16/30 · 1605 |
| gate_short | 10/18 · 17/30 · 1885 | 6/18 · 10/30 · 1605 |
| fallback | 18/18 · 30/30 · 2049 | 17/18 · 27/30 · 2183 |
| parent_top1 | 9/18 · 21/30 · 2018 | 8/18 · 18/30 · 1330 |
| fallback_global | 17/18 · 30/30 · 1890 | 17/18 · 28/30 · 2107 |
| bm25_flat | 18/18 · 30/30 · 1624 | 18/18 · 30/30 · 2054 |
| rrf_flat | 18/18 · 30/30 · 1985 | 18/18 · 30/30 · 1943 |
| full_context | 18/18 · 30/30 · 15941 | 17/18 · 30/30 · 15941 |

- rep1 expectations: E3=成立, E4=成立, E5=成立, E6=成立, E7=成立
- rep1 scope funnel: parent 14 → leaf 13 → facets 18
- rep2 expectations: E3=成立, E4=成立, E5=成立, E6=成立, E7=成立
- rep2 scope funnel: parent 14 → leaf 13 → facets 17
- 脚本哈希：11 个脚本在各阶段一致 = True
- 模型审计：providers={'ustc/qwen-flash': 361}；检索调用 tokens={'input': 846723, 'output': 79037, 'cost': 3.7345}


## r4 — 冻结管线（S1–S5）

- 重启预检：pass=True；web [131024]→[130852]；backend [132304]→[146024]；mcp [151976]→[155928]；neo4j [150724]→[140080]；laya [145308]→[131748]
- 金丝雀：pass=True 步骤 23 用时 26.1s；目录 before==after True
- 模型探针：ustc/qwen-flash pass=True
- **RQ1 归档**：content 三遍 [24, 24, 24]；title-only 三遍 [11, 7, 11]；正文回读 24/24；索引回执 24/24；McNemar p=0.000244140625
- **RQ2 生命周期**：record 90/90，pagination 90/90，statistics 90/90，UUID 27/27，写回执 18/18，四路可见性 120/120；三试验 × 10 检查点，misses=0

### RQ3 匹配检索（13 策略 × 2 重复）

| 策略 | rep1 exact/18 · gold/30 · chars | rep2 exact/18 · gold/30 · chars |
|---|---|---|
| hierarchical | 11/18 · 21/30 · 1653 | 14/18 · 24/30 · 1806 |
| faceted | 18/18 · 30/30 · 1890 | 18/18 · 30/30 · 1837 |
| global | 18/18 · 30/30 · 1887 | 15/18 · 25/30 · 1438 |
| no_shelf | 14/18 · 26/30 · 2391 | 17/18 · 29/30 · 2396 |
| gate_rank | 9/18 · 14/30 · 1653 | 9/18 · 16/30 · 1806 |
| ungated_short | 11/18 · 21/30 · 1653 | 14/18 · 24/30 · 1806 |
| gate_short | 9/18 · 14/30 · 1653 | 10/18 · 16/30 · 1806 |
| fallback | 18/18 · 29/30 · 2029 | 17/18 · 29/30 · 1996 |
| parent_top1 | 10/18 · 22/30 · 1888 | 10/18 · 22/30 · 1889 |
| fallback_global | 17/18 · 29/30 · 1841 | 17/18 · 29/30 · 2152 |
| bm25_flat | 18/18 · 30/30 · 1856 | 18/18 · 30/30 · 1803 |
| rrf_flat | 14/18 · 25/30 · 1437 | 18/18 · 30/30 · 1965 |
| full_context | 17/18 · 30/30 · 15941 | 18/18 · 30/30 · 15941 |

- rep1 expectations: E3=成立, E4=成立, E5=成立, E6=成立, E7=成立
- rep1 scope funnel: parent 14 → leaf 14 → facets 18
- rep2 expectations: E3=成立, E4=成立, E5=成立, E6=成立, E7=成立
- rep2 scope funnel: parent 17 → leaf 17 → facets 18
- 脚本哈希：12 个脚本在各阶段一致 = True
- 模型审计：providers={'ustc/qwen-flash': 349}；检索调用 tokens={'input': 819262, 'output': 77696, 'cost': 3.6356}


## RQ4 问题维度 × 检索策略（run `r4dim`）

- 文档：GraphQL Specification, Section 3: Type System（84,105 字符，新文档，>60k 阈值，A2.5 切分后直接入库）
- 入库：split=True part_count=3 strategy=agent_semantic planner=agent kb=4d5537ec-06de-4645-8f30-e07ff35a2ced
- 问题：13 题（6 维度）；检索臂：['hybrid', 'vector', 'two_stage', 'librarian', 'catalog']；每格 = OMP `ustc/qwen-flash` 一次真实会话（kb-mcp 工具白名单）

| 检索臂 | 正确(全部) | 正确(文档内) | 拒答正确 | 平均质量 | 平均质量(文档内) |
|---|---:|---:|---:|---:|---:|
| hybrid | 9/13 | 8/11 | 1/2 | 3.46 | 3.64 |
| vector | 11/13 | 10/11 | 1/2 | 4.31 | 4.64 |
| two_stage | 13/13 | 11/11 | 2/2 | 4.85 | 4.82 |
| librarian | 11/13 | 10/11 | 1/2 | 4.31 | 4.64 |
| catalog | 10/13 | 8/11 | 2/2 | 3.92 | 3.73 |

### 维度 × 检索臂（correct/n (quality)）

| 维度 | hybrid | vector | two_stage | librarian | catalog |
|---|---|---|---|---|---|
| cross_section_synthesis | 2/2 (5.0) | 2/2 (4.5) | 2/2 (5.0) | 2/2 (5.0) | 1/2 (2.5) |
| deep_reasoning | 0/2 (0.5) | 2/2 (4.5) | 2/2 (4.5) | 2/2 (5.0) | 1/2 (3.0) |
| doc_only_detail | 2/3 (3.33) | 2/3 (4.33) | 3/3 (4.67) | 2/3 (3.67) | 2/3 (3.33) |
| numeric_table | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) |
| off_topic_abstention | 1/2 (2.5) | 1/2 (2.5) | 2/2 (5.0) | 1/2 (2.5) | 2/2 (5.0) |
| simple_lookup | 2/2 (4.5) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) | 2/2 (5.0) |

### 逐题明细（judge correct/quality，工具调用数）

| 题 | 维度 | hybrid | vector | two_stage | librarian | catalog |
|---|---|---|---|---|---|---|
| D01 | simple_lookup | 1/5 (t5) | 1/5 (t2) | 1/5 (t17) | 1/5 (t10) | 1/5 (t5) |
| D02 | simple_lookup | 1/4 (t5) | 1/5 (t4) | 1/5 (t3) | 1/5 (t4) | 1/5 (t4) |
| D03 | numeric_table | 1/5 (t7) | 1/5 (t13) | 1/5 (t1) | 1/5 (t10) | 1/5 (t11) |
| D04 | numeric_table | 1/5 (t9) | 1/5 (t4) | 1/5 (t1) | 1/5 (t10) | 1/5 (t9) |
| D05 | deep_reasoning | 0/1 (t4) | 1/4 (t25) | 1/4 (t9) | 1/5 (t27) | 0/2 (t21) |
| D06 | deep_reasoning | 0/0 (t1) | 1/5 (t5) | 1/5 (t12) | 1/5 (t4) | 1/4 (t3) |
| D07 | doc_only_detail | 1/5 (t9) | 1/5 (t33) | 1/5 (t2) | 1/5 (t11) | 1/5 (t19) |
| D08 | doc_only_detail | 0/1 (t16) | 0/3 (t6) | 1/5 (t1) | 0/2 (t16) | 0/0 (t1) |
| D09 | doc_only_detail | 1/4 (t11) | 1/5 (t9) | 1/4 (t3) | 1/4 (t12) | 1/5 (t7) |
| D10 | cross_section_synthesis | 1/5 (t2) | 1/5 (t8) | 1/5 (t6) | 1/5 (t3) | 1/5 (t3) |
| D11 | cross_section_synthesis | 1/5 (t7) | 1/4 (t13) | 1/5 (t5) | 1/5 (t4) | 0/0 (t8) |
| D12 | off_topic_abstention | 1/5 (t1) | 1/5 (t5) | 1/5 (t2) | 1/5 (t3) | 1/5 (t9) |
| D13 | off_topic_abstention | 0/0 (t1) | 0/0 (t8) | 1/5 (t6) | 0/0 (t1) | 1/5 (t1) |

### 异常与重试记录（原样保留，未删改）

- judge 有效判定：65 格中 correct 为 null 的 0 格
- 重试过的格（畸形/空回答重跑，attempts>1）：5 — D01/librarian x2, D02/hybrid x2, D11/two_stage x3, D12/vector x3, D13/librarian x2
- 重试后仍畸形：0（无）
- 退化短回答（<40 字符，原样计分）：4 — D06/hybrid: '74'; D08/catalog: '74'; D13/hybrid: '74'; D13/catalog: '74'
