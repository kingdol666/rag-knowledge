# HMRS 最终实验 PIPELINE 报告

运行 `r2` · 清单建立于 2026-12-12T18:29:54+00:00 · 报告生成于 2026-12-12T20:01:47+00:00

> 所有数字来自 `runs/r2/` 下的原始工件，由 `summarize.py` 离线计算；协议代码为论文记录版，原地加载，未复制、未改写。

## 0. 结论摘要

- **RQ1 归档**：正文归档 24/24，仅标题 11/24；三次独立通过的正确数 正文 [24, 24, 24]、仅标题 [11, 11, 11]。
- **RQ2 生命周期**：受管记录三方一致 90/90，向量可见性探针 120/120。
- **RQ3 检索（rep1）**：hierarchical 15/18，faceted 18/18，global 18/18，scope 验证后 17/18。
- **消融与基线（rep1）**：parent_top1 8/18，fallback_global 17/18；BM25 18/18，RRF 15/18；全文上界 18/18。
- **各次重复的精确答案（/18）**：hierarchical 15/16，faceted 18/18，global 18/18，fallback 17/17，bm25_flat 18/17，rrf_flat 15/18，full_context 18/17（顺序 rep1, rep2）。

## 1. 重启与预检存证

- 重启前快照 2026-12-12T18:29:54+00:00，重启后快照 2026-12-12T19:10:42+00:00（UTC）。

| 组件 | 重启前进程（创建时间） | 重启后进程（创建时间） | 已换新进程 |
|---|---|---|---|
| web (6789) | PID 117580（2026-12-12T17:47:42） | PID 106828（2026-12-12T19:10:04） | 成立 |
| backend (8770) | PID 117688（2026-12-12T17:47:40） | PID 77592（2026-12-12T19:10:03） | 成立 |
| kb-mcp (8000) | PID 110604（2026-12-12T17:48:21） | PID 110640（2026-12-12T19:10:32） | 成立 |
| Neo4j (7687) | PID 85364（2026-12-12T17:48:06） | PID 120504（2026-12-12T19:10:19） | 成立 |
| Laya (8791) | PID 120476（2026-12-12T17:48:30） | PID 80044（2026-12-12T19:10:37） | 成立 |

- 健康面：backend 成立，web 成立，MCP 就绪 成立，向量引擎 成立，预检总判定 成立。
- 模型探针：provider=ustc，model=qwen-flash，stop=stop，通过 成立，用时 3.2 秒。
- 就绪闸门（金丝雀开始于 2026-12-12T19:12:44+00:00）：等待启动期关键词索引构建结束 90.3 秒（当时状态 `{"ready":true,"building":false}`）；预热embedding模型的首次只读向量检索用时 17.0 秒。
- 金丝雀删库后的关键词索引状态：`{"ready":false,"building":false}`（删库会使该索引失效，首次关键词检索时惰性重建；实验阶段不使用它，故只记录、不作为放行条件）。
- 金丝雀（建库→建档→索引→回读→检索→改名→移动→重建索引→Laya→两阶段→删除）：通过 成立，用时 20.0 秒。
- 集合数：重启前 53，金丝雀清理后 53，集合相同 成立。

实验调用开始前的人工干预（账本有记录）：
- 2026-12-12T18:40:59+00:00：No experiment call had been made. The r2 preflight gate released while the start-up keyword build was still running: backend_status came back without the keyword_index object and the gate read that as not building. The embedding warm-up search then returned a wait-budget status. The backend log also showed that the warm-up search reopened the Chroma client after a stale segment reader and that a concurrent unscoped search then failed on every remaining collection ('RustBindingsAPI' object has no attribute 'bindings'): handles fetched before a reopen by another thread were never refreshed. Fixed: every query, delete and count path now refreshes a handle that does not belong to the open client; the gate treats a missing state as unknown and waits, and requires the warm-up search to complete; the canary gained three concurrent unscoped searches after a forced reindex. The stack is fully restarted again before the run. The fail-open snapshot is kept as preflight-after-restart3-gate-fail-open.json.（改动文件 `backend/app/services/vector_service.py; experiments/final-pipeline/pipeline.py`，改动后 git diff SHA-256 前 12 位 3e0aad4f9a4d）
- 2026-12-12T19:00:58+00:00：Still no experiment call. (1) Backend log of the fourth restart showed one Chroma client reopen on every unscoped search, always on kb_8284a8ca (not in the catalogue; residue of the acceptance-test knowledge base of 12 December). The vector service now remembers a collection that a reopened client still cannot read and skips it until it is written again; the orphan itself was left in place. (2) The canary's concurrent-search check was over-strict: three searches exceed the backend's admission bound of two vector jobs (third refused with capacity_exhausted by design) and the default 5 s wait is shorter than a search that reopens the client. It now runs two searches with a 25 s budget; the restart-4 snapshot is kept as preflight-after-restart4-over-strict-canary.json. (3) selftest.py was added and run: it drives every stage against a fake MCP session and a deterministic stand-in for the model. It found six stage defects, all fixed before any paid retrieval call: stage_retrieval (verification script re-read run.py in the redirected directory; would have stopped after the seven recorded arms), stage_ext_arms (top-1 scope builder and top-1 tool-call count), bm25_lane (doc_id field; scoped search for restricted questions), stage_verifier_order (gold list unpacking), stage_upper_bound (passage shape), summarize and render_report (missing report fields; script hashes compared across stages). Pipeline script hashes therefore differ from pipeline_sha256_at_init; each stage start records the hashes it ran with and the summary checks they are identical. The stack was fully restarted a fifth time before the run.（改动文件 `backend/app/services/vector_service.py; experiments/final-pipeline/*.py`，改动后 git diff SHA-256 前 12 位 43efce99ab26）
- 2026-12-12T19:04:20+00:00：Still no experiment call. On the fifth restart the canary passed every step (22 of 22) but the preflight failed on backend_healthy alone: the HTTP health probe was sent 19 s after the start-up keyword build began and timed out after 10 s, while the MCP health view in the same snapshot reported healthy. The health probes now follow the readiness gate, which exists for exactly this start-up window. The snapshot is kept as preflight-after-restart5-health-probe-in-startup.json. The stack was not restarted again; the preflight is repeated on the same processes.（改动文件 `experiments/final-pipeline/pipeline.py`，改动后 git diff SHA-256 前 12 位 43efce99ab26）
- 2026-12-12T19:10:21+00:00：Still no experiment call. The preflight repeated on the fifth restart failed one step: of two concurrent unscoped searches one was refused with vector_unavailable. Backend log: between 'ChromaDB client closed' and 'client reopened' (16 ms) the readiness flag was false, so the route refused a request that would have succeeded 20 ms later. The vector service now stays ready across a recovery reopen; a request that arrives during the reopen waits for the lock. Snapshot kept as preflight-after-restart5-reopen-race.json. The stack was fully restarted a sixth time. Also: the set of pipeline scripts whose SHA-256 each stage records is now an explicit list of the eleven scripts a run executes (selftest.py and install_primary.py are not part of a run); this was changed before the first experiment stage started.（改动文件 `backend/app/services/vector_service.py; experiments/final-pipeline/stage_common.py`，改动后 git diff SHA-256 前 12 位 22239fd3c964）

## 2. RQ1 内容归档（24 篇，六个参考书架）

| 通道 | 命中参考书架 | 准确率 | Wilson 95% | 错分数 |
|---|---|---|---|---|
| content | 24/24 | 1.000 | 0.86–1.00 | 0 |
| title_only | 11/24 | 0.458 | 0.28–0.65 | 13 |
| content_r2 | 24/24 | 1.000 | 0.86–1.00 | 0 |
| title_only_r2 | 11/24 | 0.458 | 0.28–0.65 | 13 |
| content_r3 | 24/24 | 1.000 | 0.86–1.00 | 0 |
| title_only_r3 | 11/24 | 0.458 | 0.28–0.65 | 13 |

- 有效通道（决定实际入库位置）：正文 24/24，仅标题 11/24；正文独对 13 篇，仅标题独对 0 篇，精确 McNemar p=0.000。
- 三次独立通过的正确数：正文 [24, 24, 24]，仅标题 [11, 11, 11]。
- 归档阶段模型调用 15 次（六个通道合计），输入 27379、输出 7207 token，费用约 $0.1903。
- 24 篇正文逐字节回读一致；向量回执确认 24 篇，共 48 个块；被拒模型回复 2 条；入库状态 ready。
- 各书架入库篇数：c20=4，c85=4，c37=4，c54=4，c91=4，c63=4。

正文通道 × 仅标题通道的全部配对：

| 正文通道 | 仅标题通道 | 正文独对 | 标题独对 | p |
|---|---|---|---|---|
| content | title_only | 13 | 0 | 0.000 |
| content | title_only_r2 | 13 | 0 | 0.000 |
| content | title_only_r3 | 13 | 0 | 0.000 |
| content_r2 | title_only | 13 | 0 | 0.000 |
| content_r2 | title_only_r2 | 13 | 0 | 0.000 |
| content_r2 | title_only_r3 | 13 | 0 | 0.000 |
| content_r3 | title_only | 13 | 0 | 0.000 |
| content_r3 | title_only_r2 | 13 | 0 | 0.000 |
| content_r3 | title_only_r3 | 13 | 0 | 0.000 |

- 预注册预期 1（正文归档优于仅标题）：成立。

## 3. RQ2 生命周期一致性（3 试验 × 10 检查点）

三次独立试验 × 十个检查点，共 145 项检查（目录 `run-f46e6781d7`）。

| 检查族 | 通过 / 计划 |
|---|---|
| 写入回执与文档身份 | 18/18 |
| 受管记录（磁盘 / tree / yml 三方一致） | 90/90 |
| 分页一致性 | 90/90 |
| 集合统计可用 | 90/90 |
| UUID 读取或 404 | 27/27 |
| 向量探针：来源书架 | 30/30 |
| 向量探针：目标书架 | 30/30 |
| 向量探针：父库 | 30/30 |
| 向量探针：全局 | 30/30 |

- 记录类检查全部通过：成立；可见性探针合计 120/120。
- 预注册预期 2（记录全对、可见性至少一次不符）：不成立。

## 4. RQ3 匹配检索与 scope（30 题）

### rep1

**基础七臂 + scope 验证**

| 臂 | 精确答案(18) | Wilson95 | 正确响应(30) | 缺失事实(6) | 受限(6) | 包内金标句(30) | 读取字符 | 包字符 | 工具调用 | scope 覆盖(24) |
|---|---|---|---|---|---|---|---|---|---|---|
| hierarchical | 15/18 | 0.61–0.94 | 25/30 | 5/6 | 5/6 | 27/30 | 1546 | 1546 | 6.4 | 21/24 |
| faceted | 18/18 | 0.82–1.00 | 30/30 | 6/6 | 6/6 | 30/30 | 1972 | 1972 | 6 | 24/24 |
| global | 18/18 | 0.82–1.00 | 29/30 | 6/6 | 5/6 | 30/30 | 1944 | 1944 | 12.4 | 24/24 |
| no_shelf | 15/18 | 0.61–0.94 | 25/30 | 5/6 | 5/6 | 27/30 | 2242 | 2242 | 6.0 | 21/24 |
| gate_rank | 12/18 | 0.44–0.84 | 19/30 | 5/6 | 2/6 | 20/30 | 1546 | 1014 | 7.4 | 21/24 |
| ungated_short | 14/18 | 0.55–0.91 | 25/30 | 5/6 | 6/6 | 27/30 | 1546 | 1546 | 6.4 | 21/24 |
| gate_short | 12/18 | 0.44–0.84 | 20/30 | 5/6 | 3/6 | 20/30 | 1546 | 1014 | 7.4 | 21/24 |
| fallback | 17/18 | 0.74–0.99 | 28/30 | 6/6 | 5/6 | 29/30 | 1813 | 1813 | 7.4 | 23/24 |

- Scope 漏斗（18 道无限制、带金标的题目）：父级阶段覆盖 15，层级叶级 scope 覆盖 15，平面分面覆盖 18；父级阶段丢失 ['q08', 'q11', 'q22']，叶级阶段丢失 []。
- `parent_top1`（叶级只看排名第一的父库）覆盖 8，丢失 ['q02', 'q06', 'q07', 'q08', 'q11', 'q12', 'q13', 'q17', 'q22', 'q27']。
- 验证代价：分面并集修复展开 8 题，平均来源字符 1865（缓存重读）/ 2102（重新读取）。
- 全局放开修复展开 8 题，平均来源字符 1921（缓存重读）/ 2158（重新读取）。

**自身消融**

| 臂 | 精确答案(18) | Wilson95 | 正确响应(30) | 缺失事实(6) | 受限(6) | 包内金标句(30) | 读取字符 | 包字符 | 工具调用 | scope 覆盖(24) |
|---|---|---|---|---|---|---|---|---|---|---|
| no_shelf | 15/18 | 0.61–0.94 | 25/30 | 5/6 | 5/6 | 27/30 | 2242 | 2242 | 6.0 | 21/24 |
| gate_rank | 12/18 | 0.44–0.84 | 19/30 | 5/6 | 2/6 | 20/30 | 1546 | 1014 | 7.4 | 21/24 |
| ungated_short | 14/18 | 0.55–0.91 | 25/30 | 5/6 | 6/6 | 27/30 | 1546 | 1546 | 6.4 | 21/24 |
| gate_short | 12/18 | 0.44–0.84 | 20/30 | 5/6 | 3/6 | 20/30 | 1546 | 1014 | 7.4 | 21/24 |
| parent_top1 | 8/18 | 0.25–0.66 | 19/30 | 6/6 | 5/6 | 20/30 | 1808 | 1808 | 6.1 | 14/24 |
| fallback_global | 17/18 | 0.74–0.99 | 28/30 | 6/6 | 5/6 | 29/30 | 1869 | 1869 | 9.6 | 23/24 |

- 门控阈值回放（仅证据、不重新作答，同一批 catalogue-first 读取池）：

| 阈值 | 包内金标句 | 金标句总数 | 存活段数 | 平均包字符 |
|---|---|---|---|---|
| 0.0 | 27 | 30 | 58 | 1546.3 |
| 0.3 | 23 | 30 | 44 | 1172.8 |
| 0.4 | 22 | 30 | 42 | 1120.4 |
| 0.5 | 20 | 30 | 38 | 1013.7 |
| 0.6 | 16 | 30 | 30 | 799.7 |
| 0.7 | 9 | 30 | 16 | 428.6 |

- 回放自检：0.5 阈值下回放的存活段与实录一致 成立（实录 38 段）。

- 候选顺序诊断（18 道可答题，同一 8 篇 RRF 候选池，只换排序依据，不重新作答）：

| 排序依据 | 金标进前3 | 金标进前5 | 金标句全进前3包 | 前3包金标句数 | 平均金标名次 | 前3包字符 |
|---|---|---|---|---|---|---|
| dense | 18/18 | 18/18 | 18/18 | 24 | 1.11 | 2388.3 |
| rrf | 18/18 | 18/18 | 18/18 | 24 | 1.17 | 2393.7 |
| verifier | 12/18 | 15/18 | 10/18 | 14 | 3.17 | 2371.7 |

| 配对 | p（前3） | p（前5） | p（金标句全进前3包） |
|---|---|---|---|
| rrf_vs_verifier | 0.031 | 0.250 | 0.008 |
| dense_vs_verifier | 0.031 | 0.250 | 0.008 |
| dense_vs_rrf | — | — | — |

- Laya 分数：池内 144 篇，打分 144 篇，最小 0.0613，中位 0.51965，最大 0.8901，≥0.5 的 75 篇；金标文档均分 0.5905，其余文档均分 0.4744。

**基线（同一下游协议）**

| 臂 | 精确答案(18) | Wilson95 | 正确响应(30) | 缺失事实(6) | 受限(6) | 包内金标句(30) | 读取字符 | 包字符 | 工具调用 | scope 覆盖(24) |
|---|---|---|---|---|---|---|---|---|---|---|
| faceted | 18/18 | 0.82–1.00 | 30/30 | 6/6 | 6/6 | 30/30 | 1972 | 1972 | 6 | 24/24 |
| global | 18/18 | 0.82–1.00 | 29/30 | 6/6 | 5/6 | 30/30 | 1944 | 1944 | 12.4 | 24/24 |
| bm25_flat | 18/18 | 0.82–1.00 | 29/30 | 6/6 | 5/6 | 30/30 | 1834 | 1834 | 8.3 | 24/24 |
| rrf_flat | 15/18 | 0.61–0.94 | 22/30 | 5/6 | 2/6 | 25/30 | 1776 | 1776 | 13.2 | 24/24 |

**上界对照（作答模型看到访问掩码允许的全部文档，不做检索；超出 2,600 字符上限，不是预算匹配的竞争臂）**

| 臂 | 精确答案(18) | Wilson95 | 正确响应(30) | 缺失事实(6) | 受限(6) | 包内金标句(30) | 读取字符 | 包字符 | 工具调用 | scope 覆盖(24) |
|---|---|---|---|---|---|---|---|---|---|---|
| full_context | 18/18 | 0.82–1.00 | 28/30 | 6/6 | 4/6 | 30/30 | 15941 | 15941 | 25 | 24/24 |

**预注册预期核对**

| 预期编号 | 观测结果 | 观测值 |
|---|---|---|
| 3 | 成立 | `{"parent_stage":15,"hierarchical_leaf_scope":15,"flat_facets":18,"questions":18,"lost_at_parent_stage":["q08","q11","q22"],"lost_at_leaf_stage":[]}` |
| 4 | 成立 | `{"hierarchical":15,"faceted":18,"global":18}` |
| 5 | 不成立 | `[{"question_id":"q08","status":"error","reads":0,"errors":["No usable routing or shelf selection"],"silently_complete":false},{"question_id":"q11","status":"complete","reads":3,"errors":[],"silently_complete":true},{"question_id":"q22","status":"partial","reads":1,"errors":[],"silently_complete":false}]` |
| 6 | 成立 | `{"hierarchical_exact":15,"fallback_exact":17,"absent_still_not_found":"6/6"}` |
| 7 | 成立 | `{"hierarchical":27,"ungated_short":27,"gate_rank":20,"gate_short":20}` |

**配对检验（精确 McNemar，双侧，未校正）**

| 配对（左 − 右） | 左独对(18) | 右独对(18) | p | 左独对(30) | 右独对(30) | p |
|---|---|---|---|---|---|---|
| hierarchical − parent_top1 | 7 | 0 | — | 8 | 2 | — |
| fallback − fallback_global | 0 | 0 | — | 0 | 0 | — |
| global − rrf_flat | 3 | 0 | — | 7 | 0 | — |
| faceted − rrf_flat | 3 | 0 | — | 8 | 0 | — |
| hierarchical − no_shelf | 0 | 0 | — | 1 | 1 | — |
| gate_rank − ungated_short | 0 | 2 | — | 0 | 6 | — |
| gate_short − ungated_short | 0 | 2 | — | 0 | 5 | — |


### rep2

**基础七臂 + scope 验证**

| 臂 | 精确答案(18) | Wilson95 | 正确响应(30) | 缺失事实(6) | 受限(6) | 包内金标句(30) | 读取字符 | 包字符 | 工具调用 | scope 覆盖(24) |
|---|---|---|---|---|---|---|---|---|---|---|
| hierarchical | 16/18 | 0.67–0.97 | 27/30 | 6/6 | 5/6 | 28/30 | 1912 | 1912 | 7.0 | 22/24 |
| faceted | 18/18 | 0.82–1.00 | 29/30 | 6/6 | 5/6 | 30/30 | 2183 | 2183 | 6.4 | 24/24 |
| global | 18/18 | 0.82–1.00 | 28/30 | 6/6 | 4/6 | 30/30 | 2103 | 2103 | 12.6 | 24/24 |
| no_shelf | 16/18 | 0.67–0.97 | 26/30 | 6/6 | 4/6 | 28/30 | 2392 | 2392 | 6.3 | 22/24 |
| gate_rank | 11/18 | 0.39–0.80 | 19/30 | 6/6 | 2/6 | 20/30 | 1912 | 1034 | 8.0 | 22/24 |
| ungated_short | 16/18 | 0.67–0.97 | 28/30 | 6/6 | 6/6 | 28/30 | 1912 | 1912 | 7.0 | 22/24 |
| gate_short | 11/18 | 0.39–0.80 | 20/30 | 6/6 | 3/6 | 20/30 | 1912 | 1034 | 8.0 | 22/24 |
| fallback | 17/18 | 0.74–0.99 | 28/30 | 6/6 | 5/6 | 29/30 | 2045 | 2045 | 7.6 | 23/24 |

- Scope 漏斗（18 道无限制、带金标的题目）：父级阶段覆盖 17，层级叶级 scope 覆盖 16，平面分面覆盖 18；父级阶段丢失 ['q06']，叶级阶段丢失 ['q07']。
- `parent_top1`（叶级只看排名第一的父库）覆盖 9，丢失 ['q02', 'q06', 'q07', 'q08', 'q11', 'q12', 'q17', 'q22', 'q27']。
- 验证代价：分面并集修复展开 7 题，平均来源字符 2098（缓存重读）/ 2470（重新读取）。
- 全局放开修复展开 7 题，平均来源字符 1990（缓存重读）/ 2285（重新读取）。

**自身消融**

| 臂 | 精确答案(18) | Wilson95 | 正确响应(30) | 缺失事实(6) | 受限(6) | 包内金标句(30) | 读取字符 | 包字符 | 工具调用 | scope 覆盖(24) |
|---|---|---|---|---|---|---|---|---|---|---|
| no_shelf | 16/18 | 0.67–0.97 | 26/30 | 6/6 | 4/6 | 28/30 | 2392 | 2392 | 6.3 | 22/24 |
| gate_rank | 11/18 | 0.39–0.80 | 19/30 | 6/6 | 2/6 | 20/30 | 1912 | 1034 | 8.0 | 22/24 |
| ungated_short | 16/18 | 0.67–0.97 | 28/30 | 6/6 | 6/6 | 28/30 | 1912 | 1912 | 7.0 | 22/24 |
| gate_short | 11/18 | 0.39–0.80 | 20/30 | 6/6 | 3/6 | 20/30 | 1912 | 1034 | 8.0 | 22/24 |
| parent_top1 | 9/18 | 0.29–0.71 | 19/30 | 5/6 | 5/6 | 21/30 | 1650 | 1650 | 6.1 | 15/24 |
| fallback_global | 17/18 | 0.74–0.99 | 28/30 | 6/6 | 5/6 | 29/30 | 1860 | 1860 | 9.3 | 23/24 |

- 门控阈值回放（仅证据、不重新作答，同一批 catalogue-first 读取池）：

| 阈值 | 包内金标句 | 金标句总数 | 存活段数 | 平均包字符 |
|---|---|---|---|---|
| 0.0 | 28 | 30 | 72 | 1911.6 |
| 0.3 | 23 | 30 | 50 | 1327.6 |
| 0.4 | 22 | 30 | 45 | 1194.4 |
| 0.5 | 20 | 30 | 39 | 1033.5 |
| 0.6 | 17 | 30 | 30 | 797.6 |
| 0.7 | 10 | 30 | 17 | 453.5 |

- 回放自检：0.5 阈值下回放的存活段与实录一致 成立（实录 39 段）。

- 候选顺序诊断（18 道可答题，同一 8 篇 RRF 候选池，只换排序依据，不重新作答）：

| 排序依据 | 金标进前3 | 金标进前5 | 金标句全进前3包 | 前3包金标句数 | 平均金标名次 | 前3包字符 |
|---|---|---|---|---|---|---|
| dense | 18/18 | 18/18 | 18/18 | 24 | 1.11 | 2388.3 |
| rrf | 18/18 | 18/18 | 18/18 | 24 | 1.17 | 2393.7 |
| verifier | 12/18 | 15/18 | 10/18 | 14 | 3.17 | 2371.7 |

| 配对 | p（前3） | p（前5） | p（金标句全进前3包） |
|---|---|---|---|
| rrf_vs_verifier | 0.031 | 0.250 | 0.008 |
| dense_vs_verifier | 0.031 | 0.250 | 0.008 |
| dense_vs_rrf | — | — | — |

- Laya 分数：池内 144 篇，打分 144 篇，最小 0.0613，中位 0.51965，最大 0.8901，≥0.5 的 75 篇；金标文档均分 0.5905，其余文档均分 0.4744。

**基线（同一下游协议）**

| 臂 | 精确答案(18) | Wilson95 | 正确响应(30) | 缺失事实(6) | 受限(6) | 包内金标句(30) | 读取字符 | 包字符 | 工具调用 | scope 覆盖(24) |
|---|---|---|---|---|---|---|---|---|---|---|
| faceted | 18/18 | 0.82–1.00 | 29/30 | 6/6 | 5/6 | 30/30 | 2183 | 2183 | 6.4 | 24/24 |
| global | 18/18 | 0.82–1.00 | 28/30 | 6/6 | 4/6 | 30/30 | 2103 | 2103 | 12.6 | 24/24 |
| bm25_flat | 17/18 | 0.74–0.99 | 28/30 | 6/6 | 5/6 | 30/30 | 1969 | 1969 | 8.5 | 24/24 |
| rrf_flat | 18/18 | 0.82–1.00 | 30/30 | 6/6 | 6/6 | 30/30 | 2129 | 2129 | 13.7 | 24/24 |

**上界对照（作答模型看到访问掩码允许的全部文档，不做检索；超出 2,600 字符上限，不是预算匹配的竞争臂）**

| 臂 | 精确答案(18) | Wilson95 | 正确响应(30) | 缺失事实(6) | 受限(6) | 包内金标句(30) | 读取字符 | 包字符 | 工具调用 | scope 覆盖(24) |
|---|---|---|---|---|---|---|---|---|---|---|
| full_context | 17/18 | 0.74–0.99 | 28/30 | 6/6 | 5/6 | 30/30 | 15941 | 15941 | 25 | 24/24 |

**预注册预期核对**

| 预期编号 | 观测结果 | 观测值 |
|---|---|---|
| 3 | 成立 | `{"parent_stage":17,"hierarchical_leaf_scope":16,"flat_facets":18,"questions":18,"lost_at_parent_stage":["q06"],"lost_at_leaf_stage":["q07"]}` |
| 4 | 成立 | `{"hierarchical":16,"faceted":18,"global":18}` |
| 5 | 不成立 | `[{"question_id":"q06","status":"complete","reads":3,"errors":[],"silently_complete":true},{"question_id":"q07","status":"partial","reads":3,"errors":[],"silently_complete":false}]` |
| 6 | 成立 | `{"hierarchical_exact":16,"fallback_exact":17,"absent_still_not_found":"6/6"}` |
| 7 | 成立 | `{"hierarchical":28,"ungated_short":28,"gate_rank":20,"gate_short":20}` |

**配对检验（精确 McNemar，双侧，未校正）**

| 配对（左 − 右） | 左独对(18) | 右独对(18) | p | 左独对(30) | 右独对(30) | p |
|---|---|---|---|---|---|---|
| hierarchical − parent_top1 | 7 | 0 | — | 9 | 1 | — |
| fallback − fallback_global | 0 | 0 | — | 0 | 0 | — |
| global − rrf_flat | 0 | 0 | — | 0 | 2 | — |
| faceted − rrf_flat | 0 | 0 | — | 0 | 1 | — |
| hierarchical − no_shelf | 0 | 0 | — | 1 | 0 | — |
| gate_rank − ungated_short | 0 | 5 | — | 0 | 9 | — |
| gate_short − ungated_short | 0 | 5 | — | 0 | 8 | — |


## 5. 与论文记录轮的对照

| 臂 | recorded_20261210 | rep1 | rep2 |
|---|---|---|---|
| hierarchical | 15 · 27 | 15 · 27 | 16 · 28 |
| faceted | 17 · 30 | 18 · 30 | 18 · 30 |
| global | 17 · 30 | 18 · 30 | 18 · 30 |
| no_shelf | 15 · 27 | 15 · 27 | 16 · 28 |
| gate_rank | 12 · 20 | 12 · 20 | 11 · 20 |
| ungated_short | 15 · 27 | 14 · 27 | 16 · 28 |
| gate_short | 11 · 20 | 12 · 20 | 11 · 20 |
| fallback | 18 · 30 | 17 · 29 | 17 · 29 |
| scope 覆盖：父级 / 层级叶 / 分面 | 16 / 15 / 18 | 15 / 15 / 18 | 17 / 16 / 18 |

口径：每格为「精确答案 /18 · 证据包金标句 /30」。记录轮 = 论文 12 月 10 日冻结轮；复现轮 = 12 月 12 日独立复现；其后各列为本轮的重复。各轮使用同一语料、题目、模型与预算；不同的是系统状态（本轮含第 1 节所列修复）与模型采样，因此差异不能只归因于采样。

## 6. 模型调用审计

| 检索阶段 | 调用数 | 失败数 | 累计秒 |
|---|---|---|---|
| answer_bm25_flat | 16 | 0 | 109 |
| answer_faceted | 16 | 0 | 229 |
| answer_fallback | 4 | 0 | 25 |
| answer_fallback_global | 4 | 0 | 23 |
| answer_full_context | 61 | 1 | 471 |
| answer_gate_rank | 15 | 0 | 210 |
| answer_gate_short | 15 | 0 | 203 |
| answer_global | 16 | 0 | 108 |
| answer_hierarchical | 15 | 0 | 128 |
| answer_no_shelf | 15 | 0 | 101 |
| answer_parent_top1 | 15 | 0 | 90 |
| answer_rrf_flat | 15 | 0 | 161 |
| answer_ungated_short | 15 | 0 | 144 |
| facet | 10 | 0 | 125 |
| leaf | 10 | 0 | 95 |
| leaf_parent_top1 | 10 | 0 | 268 |
| parent | 10 | 0 | 162 |
| shelf_bm25_flat | 12 | 0 | 84 |
| shelf_faceted | 12 | 0 | 153 |
| shelf_fallback | 4 | 0 | 26 |
| shelf_fallback_global | 4 | 0 | 45 |
| shelf_global | 13 | 1 | 231 |
| shelf_hierarchical | 12 | 0 | 132 |
| shelf_parent_top1 | 12 | 0 | 211 |
| shelf_rrf_flat | 12 | 0 | 138 |

- provider/model：`{"ustc/qwen-flash":343}`；检索阶段共输入 817719、输出 80642 token，费用约 $3.672。

## 7. 局限

- 18 道可答题、单一合成语料、单一路由与作答模型；重复刻画的是采样波动，不是跨语料泛化证据。
- p 值未做多重比较校正；小样本下不显著只说明本夹具无法区分两臂，不等于两臂等价。
- 受限题的访问控制是夹具层的模拟，不是生产权限系统。
- 外部系统（GraphRAG / LightRAG / RAPTOR）不在匹配表内：它们需要各自的建索引模型调用，协议不同。
- 工具调用数是按记录规则重建的逻辑操作数，不是实测网络流量或时延。

## 8. 复现

步骤见 `PIPELINE.md` 第 11 节。`report/SHA256SUMS` 覆盖本次运行的全部工件；`run.json` 记录夹具、协议与管线脚本的 SHA-256，以及 git 提交和未提交改动的摘要。

- 冻结输入完好：成立。
- 管线脚本：10 个阶段起点各记录一次 SHA-256（ext-arms-rep1，ext-arms-rep2，filing，lifecycle，retrieval-rep1，retrieval-rep2，upper-bound-rep1，upper-bound-rep2，verifier-order-rep1，verifier-order-rep2），各阶段完全一致 成立。
