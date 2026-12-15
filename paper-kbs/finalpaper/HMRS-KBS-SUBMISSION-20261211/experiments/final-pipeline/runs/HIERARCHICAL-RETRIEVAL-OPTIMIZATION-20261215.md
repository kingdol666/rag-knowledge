# 如何让层级 / catalogue-first / HMRS 混合检索真正可靠
## 基于 2026-12-15 r2–r7 实验的诊断与系统优化方案

> 数据来源：`runs/r2`、`runs/r3`、`runs/r4`（S1–S5，含 6 个独立重复的 RQ3）、
> `runs/r4dim`（RQ4，GraphQL §3 长文档 13 题 × 5 臂）、`runs/r7`（RQ5，Laya A/B；
> `r6` 为中止轮，保留审计记录）。
> 所有数字均由原始工件读取/复算，未手工填写。

---

## 0. 结论摘要

1. **当前实现的“层级检索 / catalogue-first / Laya 门控混合检索”并不比平面分面或传统向量更准。**
   现有数据中的方向相反：RQ3 六个重复的 `hierarchical` 平均 12.83/18，而
   `faceted` 17.17/18、`bm25_flat` 17.83/18、`global` 16.83/18；RQ4 中依赖 Laya 的
   `hybrid` 9/13、`librarian` 11/13，而不依赖 Laya 的 `two_stage`（粗筛文档 →
   向量精搜 chunk）是 13/13。RQ5 在线 A/B 中 `hybrid_laya` 11/13 vs
   `hybrid_nolaya` 13/13，`two_stage` 13/13。
2. **Laya 门控在检索热路径上是负资产，不只是“多余”。**
   RQ3 的精确控制对 `gate_short` vs `ungated_short`（只差 Laya 0.5 准入）在 6/6 个重复
   中都是门控更差（exact 9.67 vs 12.67/18；pack gold 16.2 vs 23.5/30）；阈值扫描显示
   即使 0.3 也损失约 20% gold 覆盖；把 Laya 分数当排序器时 gold 进 top3 为 12/18，
   dense/RRF 是 18/18（p=0.031）。RQ4 的 Laya 路径还有一个代码级限制：
   `kb_laya_judge` 的 reference 模式读取文档时只取前 200 行（`kb_doc_read` 默认
   `limit=200`，`max_chars=40000` 不解除行切片），长文档后半部分的证据根本没有被
   判分。RQ5 在线 A/B 中 hybrid 去掉门控后 11→13/13（质量 4.54→4.85），librarian
   去掉门控后 exact 12=12 但质量 4.38→4.62、工具 9.85→7.69、耗时 85.0→63.8s；
   无 Laya 的 `two_stage` 13/13 且最快最省（5.31 工具/53.3s）。
3. **要让“层级 / catalogue-first”真正发挥作用，必须改变架构，而不是换一个阈值：**
   - 层级只做**软先验 / 范围约束 / 溯源**，不做不可恢复的硬裁剪；
   - 证据检索下移到**chunk 级**并返回完整 chunk/邻接上下文，不做文档头截断；
   - 用**确定性引用校验 + 必要时升级（sibling → parent → global）**替代 Laya 二值门控；
   - 路由卡（catalogue 描述）要面向问题生成并进入语义索引，不能只靠小模型在提示里
     肉眼选 JSON；
   - 在**有规模、有干扰、有 ACL** 的语料上验证“更准”；当前 24 文档的小语料已到平面
     检索天花板（18/18），不可能诚实地证明层级“更准”，只能证明可靠/省调用/可溯源。
4. **论文中的可支撑表述**：
   - 现在可支撑：结构化管理能力（RQ1/RQ2）、哪些消融/基线不成立（例如 Laya 门控
     不可做准入/排序器）、层级路由召回是瓶颈、chunk 级粗到细检索更强。
   - 需要改造 + 新实验后才能支撑：“我们的层级/目录优先策略比平面分面/向量更准确，
     且更可靠”；否则应表述为“在保持可审计/范围约束/低方差的同时达到平面检索的
     准确率”。

---

## 1. 实验事实（原始数据）

### 1.1 RQ3（S3/S4，合成 24 文档 / 6 叶子库 / 2 父库，30 题，6 个重复）

exact 答案（/18 可答问题，6 个重复的均值 ± 标准差，范围）：

| 策略 | 6 重复 exact/18 | 均值±sd | 说明 |
|---|---|---:|---|
| `hierarchical` | 15,16,13,8,11,14 | **12.83 ± 2.67** | 父级→叶子硬裁剪 |
| `faceted` | 18,18,18,13,18,18 | **17.17 ± 1.86** | 平面分面选择 |
| `global` | 18,18,18,14,18,15 | **16.83 ± 1.67** | 全叶子 |
| `bm25_flat` | 18,17,18,18,18,18 | **17.83 ± 0.37** | 传统词法基线 |
| `rrf_flat` | 15,18,18,18,14,18 | 16.83 ± 1.67 | 向量+BM25 融合 |
| `fallback` | 17,17,18,17,18,17 | **17.33 ± 0.47** | hierarchical + 不完整时补齐 faceted |
| `fallback_global` | 17×6 | **17.00 ± 0.00** | hierarchical + 全局补齐 |
| `gate_short` | 12,11,10,6,9,10 | **9.67 ± 1.89** | hierarchical + Laya 0.5 |
| `ungated_short` | 14,16,13,8,11,14 | **12.67 ± 2.56** | 同 gate_short 但无 Laya |
| `gate_rank` | 12,11,10,6,9,9 | 9.50 ± 1.89 | hierarchical + Laya 0.5 |
| `parent_top1` | 8,9,9,8,10,10 | 9.00 ± 0.82 | 只看第 1 个父级 |

- **路由漏斗**（每个重复：父级覆盖 / 层级覆盖 / faceted 覆盖）：
  `(15,15,18) (17,16,18) (14,13,18) (14,13,17) (14,14,18) (17,17,18)`。
  父级覆盖在 **6/6 个重复都低于 faceted**；叶子阶段又在 3 个重复里继续掉点。
- **父级误路由实例**（r4 rep1）：q06/q08/q22 的 gold 都在 `Print Desk`（c20，父级
  `Show Setup` p17），但父级路由器因 “Mica title card / caption” 等词选了
  `Sample Studio`（p42），层级随后只在 p42 的叶子里选，gold 永久不可见；faceted
  能看到全部 6 张叶子卡，选对了 c20。q07 的 gold 在 c20 + c91（跨父级），
  父级只选 p17 → 丢 c91。
- **Laya 门控证据**：
  - `gate_short` vs `ungated_short`：exact 6/6 重复都更低；pack gold 16.17 vs 23.5 /30；
  - `gate_rank` vs `hierarchical`：exact 6/6 更低；
  - 阈值扫描（r4 rep1）：threshold=0.0 覆盖 21 个 gold passages，0.3→17，0.4→16，
    0.5→14，0.6→12，0.7 更低；即 0.3 也丢 ~19%，0.5 丢 33%；
  - 排序诊断（verifier-order pools，18 个可答题各 8 个 RRF 候选）：
    gold 文档进 top3：dense 18/18、RRF 18/18、Laya verifier **12/18**（RRF vs verifier
    exact McNemar p=0.03125）；全部 gold 在 top3：dense/RRF 18/18 vs verifier 10/18。
- **fallback 的价值**：`fallback` 以 +11%–23% 读字符、+1.1–1.7 次模拟工具调用，把
  exact 从 12.83 提到 17.33，方差从 sd 2.67 降到 0.47；`fallback_global` 6 重复全是
  17/18（sd 0）。说明“先层级快路径 + 证据不足时受控升级”是可靠的。

### 1.2 RQ4（S6，GraphQL §3 84,105 字符长文档，13 题 × 6 维度，OMP qwen-flash）

| 臂 | 正确/13 | 文档内 11 | 拒答 2 | 平均质量 | 平均工具数 | 平均耗时 |
|---|---:|---:|---:|---:|---:|---:|
| `two_stage` | **13** | 11 | 2 | 4.85 | 5.2 | 49s |
| `vector` | 11 | 10 | 1 | 4.31 | 10.4 | 81s |
| `librarian`（Laya） | 11 | 10 | 1 | 4.31 | 8.8 | 74s |
| `catalog`（仅元数据 kb_search） | 10 | 8 | 2 | 3.92 | 7.8 | 63s |
| `hybrid`（Laya 门控） | 9 | 8 | 1 | 3.46 | 6.0 | 52s |

- 逐题错误：`two_stage` 无；`vector` = D08,D13；`librarian` = D08,D13；
  `hybrid` = D05,D06,D08,D13；`catalog` = D05,D08,D11。
- **为什么 `two_stage` 赢**：D08（`isOneOf`）只调用一次 `kb_search_two_stage`
  （14.7s，1 个工具调用）就拿到了含答案的完整 chunk 并正确作答；同样 D08，
  `vector` 6 次调用 60.6s 仍错，`hybrid` 16 次 89.5s 仍错，`librarian` 16 次 132s
  仍错，`catalog` 1 次 17.7s 错。`two_stage` 的 stage2 返回的是 chunk 正文
  （非 240 字 snippet、非文档头 2000 字），且 stage1（BM25+图谱）先把候选文档缩到
  少数，再到其 chunk 里做向量精搜；这是“粗到细/块级证据”的直接证据。
- **Laya 在长文档上的盲区**：`kb_laya_judge` reference 模式取正文时调用
  `kb_doc_read(path=dp, max_chars=40000)`，`limit` 默认 200 行；本文档三个 part 分别
  1,116 / 974 / 316 行，D05 的 `OneOf` 约在源文档 1747–1857 行、D08 的 `isOneOf`
  在 1842 行，均落在 part 2 的第 200 行之后 — 判卷根本看不到这些内容。
  `kb_hybrid_search` 的 `reads` 也只取每篇前 2000 字符（`max_chars=2000`），同样
  截断在文档头部。
- 维度层面：简单 lookup/数值表类两题所有臂均 2/2；差异化出现在
  `deep_reasoning`（hybrid 0/2，catalog 1/2）、`doc_only_detail`（只有 two_stage 3/3）、
  `cross_section_synthesis`（catalog 1/2）、`off_topic_abstention`（two_stage/catalog 2/2，
  其余 1/2）。
- 统计口径：n=13 很小；所有两两 McNemar 均为不显著（two_stage vs hybrid p=0.125，
  two_stage vs vector p=0.5）；同时存在 4 个退化短回答 `'74'`（D06/hybrid、
  D08/catalog、D13/hybrid、D13/catalog，照抄 `kb_list` count）与 1 个 judge 不一致
  （同一 `'74'` 在 D13/catalog 判 correct=1/quality=5，在 D13/hybrid 判 0/0）。
  这些都要在下一轮实验设计中消除/隔离。
- **控制说明（r4dim 的 overlay 缺陷）**：r4dim 的 per-arm overlay 只拒绝了 8 个
  常用 kb 工具；事后统计轨迹，未被拒绝的辅助工具共被调用 8 次
  （`fs_get_tree`×4、`kb_project_status`×1、`kb_graph_document`×1、
  `kb_graph_search`×1、`fs_get_children`×1；均为只读的目录/图谱/状态辅助，
  不是内容检索通道）。r7 已改为拒绝全部 98 个 kb-mcp 工具中白名单外的工具、
  拒绝全部内置工具，并加 `--only-mcp=kb-mcp`；r6 因同样的 overlay 缺陷在收数
  初期中止并保留为 aborted 记录（见 PIPELINE.md §16.1）。

### 1.3 RQ5（S9，Laya A/B，run `r7`；`r6` 因控制检查中止）

最终数字（`runs/r7/laya-ab/REPORT.md`，65 格、65 个有效 judge 判定）：

| 臂 | Laya 闸门 | 正确/13 | 文档内 11 | 拒答 2 | 平均质量 | 平均工具数 | 平均耗时 |
|---|---|---:|---:|---:|---:|---:|---:|
| `hybrid_laya` | 开 | 11 | 9 | 2 | 4.54 | 9.23 | 70.5s |
| `hybrid_nolaya` | 关 | **13** | **11** | 2 | **4.85** | 12.54 | 93.7s |
| `librarian_laya` | 开（0.5） | 12 | 11 | 1 | 4.38 | 9.85 | 85.0s |
| `librarian_nolaya` | 关 | 12 | 10 | 2 | **4.62** | **7.69** | **63.8s** |
| `two_stage` | 无 | **13** | **11** | 2 | **5.00** | **5.31** | **53.3s** |

- **hybrid 对照**：去掉 Laya 闸门后 11→13（配对 2 题恢复：D07/D08，0 题丢失；
  McNemar p=0.5，n=13），质量 4.54→4.85；代价是代理需要自己读候选文档，工具数
  9.23→12.54、耗时 70.5→93.7s。Laya 闸门没有带来任何准确率收益。
- **librarian 对照**：exact 12=12（配对 1:1 平），但无 Laya 版质量更高
  （4.62 vs 4.38）、工具更少（7.69 vs 9.85）、更快（63.8 vs 85.0s）；两臂各自
  在不同题上失败（librarian_laya 在 D12 答成 GraphQL 内容，librarian_nolaya 在
  D11 漏关键事实）。
- **`two_stage` 无 Laya 锚点**：13/13、质量 5.00、平均 5.31 次工具/53.3s，是本次
  最准、最快、最省的臂（与 r4dim 的 13/13 一致）。
- **合并证据**：RQ3 6/6 重复 gate 更差 + RQ5 hybrid 对照去门更好 + librarian 对照
  去门同准确率但更高质量/更快；没有一组实验显示 Laya 准入/排序提高准确性。
  机制上：`kb_laya_judge` 的 reference fetch 只读每篇前 200 行（`kb_doc_read`
  默认 `limit=200`），`kb_hybrid_search` 的 reads 只取前 2000 字符，而 chunk 级
  `two_stage` 直接返回含答案的完整 chunk；对 84k 长文档，Laya 门控在头部打分，
  既看不到深层证据，又会按阈值裁掉候选。
- **统计口径**：r7 n=13（11 文档内），配对差异未达显著（p=0.5/1.0），所以 r7 单独
  不能宣称显著优越；它是方向一致的在线确认，结合 RQ3 的 6 个重复和机制分析才
  构成“Laya 门控应退出默认热路径”的证据。
- **数据完整性事件**（均保留在 ledger/REPORT §6.1）：r6 因 overlay 只拒绝 8 个工具
  （其余 kb-mcp/内置工具可被调用）在收数初期中止；r7 中途 MCP 服务不可用导致
  13 格没有暴露 kb-mcp 工具（D11 三格、D12/D13 各五格），这 13 格被移除并在重启
  stack 后于同一 run 重收（最终全部有真实 kb 工具调用与 exit 0）；D13/librarian_nolaya
  的 judge 反复返回非 JSON `OK`，用同一模型/题目/ground truth/答案 + 仅格式前缀
  重判得到合法 JSON（记录在 judge_prompt_note）。最终无畸形/空回答。

---

## 2. 根因诊断

R1 **父级硬裁剪 = 不可恢复的召回损失。** 路由是序列决策，父级一旦选错，后面的
   leaf 选择、文档选择再聪明也找不到 gold；faceted 看到全部 6 张叶子卡就能做到
   18/18。根因不是“层级结构不好”，而是**把层级当过滤器而不是先验**。
R2 **目录卡（描述）不是面向检索的表示。** 当前 KB/shelf 描述是一两句话的概括，
   没有别名、典型问题、实体/关键词、章节标题；也没有进入向量索引。让一个小模型
   （qwen-flash）在 prompt 里读 2 张父卡做 top-2 选择，必然对措辞敏感；没有置信度、
   没有 margin、没有“不确定就展开”的机制。`catalog` 臂（元数据词法 `kb_search`）
   同样无法命中深层语义细节（D05/D08/D11）。
R3 **证据粒度错位：文档级评分/读取 vs 答案在 chunk 里。**
   `kb_hybrid_search` 在文档级做 judge/cut，read 取每篇前 2000 字符；
   `kb_laya_judge` 取每篇前 200 行；长文档的答案在 200 行/2000 字符之后时，
   整个链路“看不见”gold（D05/D06/D08）。`two_stage` 的 stage2 直接返回含答案的
   chunk 正文，一次调用解决 D08。
R4 **Laya 小模型证据门控不适合做准入/排序。** 它是单语证据模型、阈值 0.5 二值化、
   文档级相对切割，且在本系统里还被 200 行截断限制；RQ3 的受控实验直接表明它
   降低覆盖/准确率（6/6 重复），排序也不如 dense/RRF。它还引入 GPU worker、
   9 分钟超时、fail-closed 不可用等运行风险。它可以保留为可选的诊断/预览信号，
   但不应在默认检索热路径里做门控或排序。
R5 **没有把“验证-修复”做成默认协议的闭环。** `fallback`/`fallback_global` 已证明
   修复有效（17.33±0.47 / 17.00±0），但它们是离线记录管线里的显式臂；在线 MCP
   路径里，`kb_search_two_stage` 只有“叶子 scope 返回空或最高分<0.45 时回退父级”
   的局部机制，`kb_hybrid_search` 没有升级机制；代理在读完头 200 行后容易直接
   宣布“知识库没有”。需要一个显式的“证据不足 → 扩大范围/改写查询 → 再检索”
   的有界循环，以及“仍然没有 → 诚实拒答”的终态。
R6 **评估设计本身限制结论。** 24 文档小语料上平面检索已接近天花板（BM25 17.83、
   faceted 17.17），层级没有“更准”的空间；RQ4 只有 13 题（11 文档内），两两检验
   不显著；judge 同模型且出现“74”判分不一致；只有单次运行（无重复方差）。
   若论文要主张“更准”，必须设计一个平面检索会退化的**规模/干扰/约束**基准，
   并先固定问题、预算与统计功效。

---

## 3. 目标架构：GHR（Guarded Hierarchical Retrieval）
### 目录引导的“软层级 + 块级证据 + 可验证升级”

**一句话**：层级决定“先看哪里、允许看哪里”，但永远不能单独决定“看不到哪里”；
召回由块级高召回通道保底，精度由带引用的证据校验保证，失败通过受控升级恢复。

### 3.1 设计原则
1. **召回保底**：任何查询都保留一个全局 chunk 通道（在 ACL/scope 允许集合内），
   层级命中只做加权/优先，不做唯一通道。路由低置信时直接展开全部同级候选。
2. **证据到 chunk**：检索、判分、引用都以 chunk（+段落/行号）为单位；返回完整
   chunk 或章节窗口，不做文档头截断，不要求代理翻页找答案。
3. **验证确定性优先**：引用必须是所读文本的逐字子串；数字/实体必须出现在被引
   证据中；LLM 只用于“是否回答完整/是否缺失某子问题”的升级触发器，不用于
   丢弃证据或排序。
4. **有界升级**：证据不足 → 兄弟/父级/全局范围升级 + 查询改写（最多 1–2 轮），
   记录每一步原因与新增证据；仍不足 → 明确拒答并报告扫描范围/最高分。
5. **可审计/可复现**：每次检索记录路由分数、scope 决策、通道、融合排名、升级路径、
   引用 span；相同查询与索引应产生确定性的检索结果（LLM 仅用于改写/判分时缓存）。
6. **默认不依赖 Laya**：移除 GPU 单点与 fail-closed 风险；Laya 仅作为可选诊断信号。

### 3.2 离线索引 / 路由卡（在 ingest/organize 阶段做）
对每个层级节点（KB → shelf → document → section）生成结构化 **route card**：

```json
{
  "id": "…", "level": "kb|shelf|doc|section", "parent_id": "…",
  "title": "…",
  "scope_summary": "1–2 句：收录什么、回答什么问题",
  "answerable_questions": ["3–5 条代表性问题"],
  "entities": ["…"], "aliases": ["…"], "tags": ["…"],
  "headings": ["…"], "key_phrases": ["…"],
  "not_for": ["不属于本范围的常见误判主题"]
}
```

- 卡片文本拼接后进 BGE-M3 向量索引（`title + scope_summary + answerable_questions +
  entities + aliases + headings`），同时保留 BM25；`route_card` 与文档/chunk 使用同一
  向量空间。
- chunk 切分：按章节/标题边界切（当前 `vector_chunk_size=500, overlap=50` 偏小，
  建议 600–1000 tokens 或约 1200–2000 字符 + 15% 重叠），保留
  `doc_path, section_path, line_start, line_end, chunk_index`，并建**chunk 级 BM25**
  （现 BM25 为文档级，数值/标识符精确查找弱）。
- A2.5/入库生成的描述扩展为上述卡片字段，并用源文校验（避免描述与实际内容漂移）。

### 3.3 查询时流程
```
Q
 ├─ 0 查询处理：实体/约束抽取 + 可选 1 次改写/同义扩展（保留原查询）
 ├─ 1 路由（软层级）：对每级节点按 r(s)=w_d·cos(q, card_s)+w_l·BM25(q, card_s)+w_t·tag
 │     取 top 候选；若 top1 与 top-k 差距 < margin 或分布平坦 → 不裁剪，展开全部子节点
 │     候选范围 S = 选中的 scopes ∪ 全局安全通道（受 ACL 限制）
 ├─ 2 块级召回：在 S 内 + 全局做 chunk 级稠密检索 + chunk BM25（+图谱近邻）
 │     融合：RRF(k=60) + 轻量 scope 先验加权（如 ×1.1，不饿死全局通道）
 │     返回完整 chunk + 相邻 chunk/章节窗口 + provenance（doc_path, chunk_index, lines）
 ├─ 3 证据校验（确定性 L0 + 可选 LLM 完整性检查）：
 │     - 引用 quote 必须是 chunk 文本的规范化子串
 │     - 答案中的数字/实体必须出现在被引证据中
 │     - 每个子问题需要至少一个支持 span；缺哪一部分记录为 gap
 ├─ 4 升级（若 gap/无证据/低置信/冲突，最多 2 轮）：
 │     scope: 叶子→兄弟叶子→父级→全局；查询: 原查询+同义/章节词重写
 │     合并已有候选池，重跑 2–3，记录 escalation 原因与新证据
 ├─ 5 输出：带引用的答案 + 检索 trace（路由分数/scope/通道/RRF/升级/拒答理由）
 └─ 6 拒答：升级耗尽仍无支持证据 → 如实 not-found + 扫描范围/最高分
```

### 3.4 建议默认参数（起点，随后在开发集上校准）
- 路由：`w_d=0.6, w_l=0.3, w_t=0.1`；父级 `k<=2`，叶子 `k<=4`；若 catalog 叶子数
  ≤8 直接全取（当前 6 叶子场景下无理由硬裁）；margin δ 可取 top1-topk 的相对差；
  平滑处理：父级得分 = max(自身分, α·max子级分)（α≈0.7）。
- 召回：chunk dense top_k=30（scope 内）+ global top_k=20；BM25 top_k=20；
  RRF k=60；窗口扩展 ±1 chunk 或同章节至 3–4k 字符；每轮证据预算 ≤4k–6k 字符。
- 校验：quote 规范化（空白/全半角/标点）后子串匹配；数字正则（含单位/负号/范围）；
  拒答阈值由 dev 集上的 off-topic 分布校准，不沿用 0.5 拍脑袋。
- 升级：最多 2 轮；每轮记录 scope 扩展集合与新增候选；预算/延迟硬上限。
- 评测：至少报告 route recall@k（gold 文档所属叶子是否进入候选范围）、chunk
  recall@k、gold passage coverage、exact/quality、citation validity、abstention
  precision/recall、scope violation、上下文/工具/延迟、run-to-run 方差。

### 3.5 何时能真正“比平面分面/向量更准”
- 当前 24 文档/6 叶子 fixture：平面 dense/BM25 已经 ≈17–18/18，GHR 最多追平；
  可诚实的优势是**更少候选/调用（层级快路径）**、**scope 溯源**、**ACL 约束**、
  **低方差/可审计**，但不可能用“准确率更高”作为卖点。
- 要撑起“更准”，需要一个**规模/干扰压力集**：例如 20–50 个叶子库、300–1000 篇
  文档，含近平行主题/干扰文档/歧义实体，在固定候选与读取预算下比较。此时平面
  检索 top-k 会被干扰 chunk 稀释，而软层级路由 + 块级精搜能同时提高候选精确率
  与证据覆盖率；同时必须给平面基线同等的 metadata/预算，避免人为削弱基线。
- 另一条可靠的优势路径是**范围/ACL 约束**：层级天然表达“允许检索的子树”，
  配合 scope violation=0 的确定性检查，比平面检索的“检索后再过滤”更可证明；
  但仍需在以 ACL 为核心的真实任务上评测，而不是把 ACL 当作事后检查。

---

## 4. 与现有代码的映射（按优先级）

| 优先级 | 位置 | 现状 | 建议改动 |
|---|---|---|---|
| **P0** | `kb-mcp/server.py::kb_laya_judge`（~3704–3721 reference fetch） | `kb_doc_read(path=dp, max_chars=40000)` 默认 `limit=200` 行，只判文档头 | 若保留 Laya：分页读全文档/直接以 chunk 为判分单元；**默认检索路径停用** |
| **P0** | `kb-mcp/server.py::kb_hybrid_search`（2869–3107） | 文档级 Laya 门控 + doc cut + 每篇 2000 字符 reads；`enable_judge=false` 时 `cut.kept/reads` 为空 | 新增 `judge_mode=off` 默认；无 judge 时按 RRF/向量/目录重叠加权做确定性的 **chunk 级** 候选/证据返回；`reads` 改为 chunk 窗口，不做文档头截断 |
| **P0** | `kb-mcp/server.py::kb_search_vector`（2542） | MCP 参数没有 `doc_paths`（backend 已支持，`kb_client.vector_search` 支持） | 暴露 `doc_paths`/scope 过滤，供软层级在候选文档集合内精确检索；记录 scope 来源 |
| **P0** | `kb-mcp/server.py::kb_search_two_stage`（2603） | stage2 返回完整 chunk（好）；仅按 `kb_id` scope | 增加 `doc_paths/scope set`；把 stage2 chunk 作为证据一等公民，返回相邻 chunk/章节窗口；父级 scope 递归子树（`resolve_kb_ids_with_children` 已有） |
| **P1** | `backend/app/services/two_stage_search_service.py` | stage1 BM25 文档级；叶子 scope 空/最高分<0.45 才回退父级；stage2 仅 dense | 增加 chunk 级 BM25；路由/低置信触发 scope 升级（不只空结果）；记录 `scope_fallback` 与升级链；支持显式 candidate scope/doc_paths |
| **P1** | `kb-mcp/server.py` 新工具（或扩展 `kb_hybrid_search`） | 无统一的层级编排入口；实际路径散落在 skill 提示词里 | 增加 `kb_hier_search`（或 `kb_route_search`）一次性服务端编排：route-card 检索 → scope 选择/安全全局通道 → chunk 召回/RRF → 返回带 span 的证据块；无 Laya |
| **P1** | 目录/路由卡与 ingest（`backend/app/services/document_splitter.py`、A2.5 splitter、`web` 的 KB/文档描述写回） | 只有短描述；`kb_search` 仅名称+描述词法扫描 | 生成/存储结构化 route card（scope_summary、answerable_questions、entities/aliases、headings、not_for）；卡片进向量索引；提供回填任务；在 `kb_list`/`kb_get_documents` 暴露摘要字段 |
| **P1** | `backend/app/services/vector_service.py` | `vector_chunk_size=500, overlap=50`；`search` 支持 `doc_paths`；chunk 元数据有索引但证据窗口无 API | 调整 chunk 策略（章节边界、更大窗口/重叠）；新增 chunk 邻域/章节窗口读取 API；保持来源行号 |
| **P2** | `.claude/skills/knowledgebase-{search,hybrid,librarian}/SKILL.md`（及同步的 `.agents`/`.omp` 镜像） | 把 Laya 门控写成必选 spine（`kb_laya_judge` 一步不能少） | 改写为 GHR 流程：块级证据 + 引用校验 + 升级/拒答；Laya 降级为可选诊断；同步 `scripts/sync_skills.py` |
| **P2** | 评测/可观测性 | 只有结果指标；缺少路由/引用/升级追踪 | 每次检索记录 route scores/scope/通道/升级路径；上线前跑 route recall、citation validity、scope violation、延迟/成本回归 |

### 4.1 需要避免的“假优化”
- 不要把 Laya 阈值从 0.5 调到 0.3/0.2 当作改进：阈值扫描已显示全阈值都损失覆盖，
  且作为排序器 top3 仅 12/18。
- 不要用更大的 top_k 或更长读取掩盖路由错误：那是成本换召回，不能证明层级价值。
- 不要在小 fixture 上追求“层级 18 vs faceted 18”的平局当作优势；必须补规模/干扰
  基准与可靠性指标。

### 4.2 本轮已实施的系统改动（2026-12-15，r7 实验结束后）

- **新增 `kb_hier_search`（GHR v1，`kb-mcp/server.py`）**：作用域（uuid/path/name，
  含子库）感知；目录路由按 query 与文档 name+description 的词面重叠选 soft focus
  docs（不排他）；三路 chunk 级检索（`two_stage_search` + `vector_search` +
  目录路由限制的 `vector_search`，均返回完整 chunk 内容），按 RRF 融合并保留
  `sources/doc_path/chunk_index/score/rrf`；结果为空或最高分 < 0.45 时自动升级到
  父级（否则全局）一次并记录 `scope_fallback`；**不调用 Laya**，返回
  `citation_contract` 要求逐字引用。
- **`kb_hybrid_search` 默认无门控**：默认 `enable_judge=false`；无 judge 时按
  双车道合并顺序确定性保留候选并读取 top reads（不再返回空 `cut.kept/reads`）；
  `enable_judge=true` 仍保留 legacy Laya 路径供对照。
- **`kb_search_vector` 暴露 `doc_paths`**：支持目录路由/层级 scope 的文档过滤
  （后端与 `KbClient` 已支持，现打通 MCP 参数并归一化反斜杠）。
- **`kb_laya_judge` reference fetch 截断修复**：`kb_doc_read` 调用传
  `limit=100000`，让 `max_chars=40000` 而不是默认 200 行限制实际读取长度；即使
  Laya 仅作可选诊断，也不再只看长文档前 200 行。
- **技能与入口文档更新**：`knowledgebase-hybrid` / `knowledgebase-search` /
  `knowledgebase-librarian` 顶部与关键段落改为默认无 Laya、优先 `kb_hier_search`
  或 chunk 级 `two_stage`，并要求逐字引用与诚实拒答；`scripts/sync_skills.py --check`
  PASS。
- **实测验证**：`kb-mcp/test_smoke.py` PASS（99 tools）；`kb-mcp/tests` 中
  `test_search_budgets/test_protocol/test_experience_scope/test_auto_index_receipts`
  43 passed；live 探针：DistilBERT 用户库 `kb_hier_search` 返回 5 个 chunk，
  `two_stage/vector/catalogue_route` 三路都有命中；临时父子库测试中，子库查询命中
  子库文档，父库独有词查询触发 `scope_fallback=parent` 并返回父库文档；默认
  `kb_hybrid_search`（无 Laya）返回 `cut.kept` + `reads`，legacy `enable_judge=true`
  仍正常；临时库已删除，目录恢复 55。

### 4.3 2026-12-16 完整重构与验证结果（已实施）

在 4.2 的 v1 基础上按用户要求“彻底去掉 Laya、完成最佳设计”完成：

- **Laya 彻底移除**：删除 `kb_laya_judge` MCP 工具、`_worker_judge` /
  `_laya_judge_impl` / `_ensure_laya_worker` 及启动调用、`kb_hybrid_search` 的
  `enable_judge`/Laya 分支、`kb-mcp/laya_worker.py` 文件；停止 Laya worker
  （8791 不再启动）；web 两套问答提示、web 工具白名单、backend/scripts 的 Laya
  注释/检查项、4 个知识库技能文档全部改为无 Laya 的 GHR/目录流程。当前 MCP 工具
  98 个，`kb_laya_judge` 不存在。
- **GHR v2**（`kb_hier_search`）：树感知 scope 解析（修复父级 scope 只看自身）、
  route card（doc name/description/tags + KB/父/祖先描述）+ 元数据关键词扫描
  `kb_search`、三路 chunk 级检索（two_stage / vector / catalogue_route(doc_paths)）+
  加权 RRF（高置信 route 2.0/中 1.4/低 0.8）、parent→global 两轮守卫升级、
  `scope_fallback`/`fallback_steps` 审计字段、完整 chunk 证据与逐字引用契约。
- **检索实现修复**：`vector_service` 的 `doc_paths` 过滤兼容正/反斜杠元数据形态，
  `index_document` 统一归一化 doc_path；发现 backend `reindex` 按 KB 精确匹配不递归
  子库（fixture 入库需逐 leaf reindex）。
- **验证结果**（详见 `../../ghr-eval/REPORT.md`）：
  - 小 fixture（24 文档，18 题）：vector/two_stage/GHR 均 24/24 quote 覆盖，MRR 0.917；
    GHR route gold selected 18/18（天花板场景无退化）。
  - 近重复压力集（144 文档，每 gold 5 篇突变草稿，18 题）：vector 23/24（0.972）、
    MRR 0.664；two_stage 24/24、MRR 0.917；GHR 24/24、MRR 0.880（+32% vs vector），
    route gold 18/18；GHR 延迟 3.78s（多路融合）。
  - 长文档回答（GraphQL 84k，13 题，OMP qwen-flash）：GHR 12/13（质量 4.77，2.77
    工具，29.2s）vs vector 13/13（质量 4.77，7.69 工具，50.6s）；质量持平，GHR
    工具 -64%、耗时 -42%；唯一失分 D05 为 top-K 截断漏原因段，诚实保留。
  - 软件测试：test_smoke PASS（98 tools）、43 unit tests passed、live 探针与
    parent 升级验证通过、skill sync PASS；临时 KB 全部删除，目录 55。

---

## 5. 下一轮实验验证协议（建议直接作为新论文的实验章骨架）

**Phase A — 现有 fixture 的修正验证（快速，1 天内）**
- 语料：现有 24 文档/6 叶子/2 父级 fixture；同一 30 题；OMP qwen-flash。
- 新增臂：
  1. `ghr`（软层级 + 全局通道 + chunk 检索 + 引用校验 + 升级）
  2. `ghr_no_route`（去掉层级先验，相同 chunk/校验流程 → 隔离“层级”贡献）
  3. `ghr_no_escalation`（不升级 → 隔离“验证-修复”贡献）
  4. 基线：`faceted`、`global`、`bm25_flat`、`rrf_flat`、`two_stage`、旧 `hierarchical`。
- 预注册预期：`ghr` 的父级/叶子路由不再造成不可恢复丢失；exact ≥ faceted 水平
  （当前 17–18/18），variance 降低，scope violation=0；比较 tool calls/chars。
- 注意：此语料上“更准”只能以“追平 + 更省/更稳”呈现。

**Phase B — 规模/干扰压力基准（支撑“更准”主张的必要条件，1–2 周）**
- 语料：由 fixture 扩展或新采真实长文档集：20–50 个叶子库、300–1000 篇文档，
  含近平行主题（near-duplicate）/跨域干扰/歧义实体/长文档；同时保留 ACL/受限题。
- 问题：≥40–60 题，分层覆盖 simple/numeric/deep/doc-only/cross/off-topic；冻结
  ground truth 与判卷 rubric（双判或确定性校验降低 judge 漂移）。
- 臂与预算：`bm25_flat`、dense flat、RRF flat、`faceted`、`global`、旧 `hierarchical`、
  `two_stage`、旧 `hybrid`（Laya）、`ghr`（±route ablation、±Laya gate 对照）；
  相同候选/读取/模型预算，给平面基线相同 metadata 信息。
- 指标：exact answer、quality、gold chunk recall/coverage、route recall@k、
  citation validity、abstention P/R、scope violation、context chars、tool calls、
  latency、跨重复方差；配对 McNemar/Wilson 区间与多重比较披露。
- 预先写好“如果 GHR 不比平面好”的结论模板，避免事后找理由。

**Phase C — 可靠性/鲁棒性（与 Phase B 并行）**
- 重复运行方差（3 次）；LLM judge 一致性与人工抽检；退化回答检测（空/计数回声/
  伪工具调用）与重试策略；索引冷启动/embedding 故障注入；ACL scope 越界检查；
  同一查询检索 trace 的确定性。

---

## 6. 论文叙事建议（基于当前证据）

- **不要**在现有数据上写 “hierarchical / catalogue-first is more accurate than flat
  faceted/vector”：RQ3 的 12.83 vs 17.17/17.83，RQ4 的 hybrid 9 vs two_stage 13 都会
  被审稿人直接击破。
- 可写的贡献链：
  1. 系统化管理与可审计性（RQ1/RQ2 的强证据）；
  2. 负结果/机制诊断：小型证据判卷模型不能做检索准入或排序（Laya gate/verifier
     的 6/6 重复损失、排序 p=0.031、长文档 200 行截断）；层级硬裁剪的父级路由召回
     瓶颈（funnel 6/6 低于 faceted）；
  3. 方法：GHR 软层级 + chunk 级证据 + 引用校验 + 受控升级；在现有 fixture 上
     达到/接近平面准确率并显著降低静默丢失与方差，在规模/干扰基准上验证精确率
     与可靠性的提升；
  4. 评测学：把 route recall、citation validity、scope compliance、abstention、
     cross-run variance 作为一等指标，而不只是 exact accuracy。
- “更可靠”的可操作定义：静默 scope 丢失=0；引用可逐字回放；拒答校准；ACL 越界=0；
  跨重复方差/Escalation 成本可报告。先定义再证明，不要把“可靠”当形容词。

---

## 7. 风险与开放问题
- route card 的生成/回填成本与描述漂移；需要源文校验和定期 refresh。
- 规模语料上层级路由本身可能更慢/更贵；需要预热卡片向量索引和缓存。
- 小模型 judge 仍会漂移；关键结论应使用确定性引用检查或更强 judge + 人工抽检。
- ACL/scope 约束必须在检索查询层强制（而非事后过滤），否则“范围正确”不成立。
- 当前 r6 A/B 的 n=13、单文档，只适合回答“Laya 门控是否值得保留”，不足以单独
  支撑跨语料泛化；需要 Phase B/C 扩展。
- 不删除任何原始运行工件；所有消融/负结果（含退化回答）保留在 runs/ 下。
