#!/usr/bin/env python3
"""Render the Markdown report of one pipeline run from report/summary.json.

Every number in the report is read from the summary; nothing is typed in by
hand, so a repeated run produces a report that matches its own artifacts.
Called by summarize.py.
"""
from __future__ import annotations

import json

CORE = ("hierarchical", "faceted", "global", "no_shelf", "gate_rank", "ungated_short",
        "gate_short", "fallback")
ABLATION = ("parent_top1", "fallback_global")
BASELINE = ("bm25_flat", "rrf_flat")
UPPER = ("full_context",)
COMPONENTS = {"web": "web (6789)", "backend": "backend (8770)", "mcp": "kb-mcp (8000)",
              "neo4j": "Neo4j (7687)", "laya": "Laya (8791)"}


def _p(value) -> str:
    return "—" if value is None else f"{value:.3f}"


def _table(headers, rows) -> str:
    lines = ["| " + " | ".join(str(cell) for cell in headers) + " |",
             "|" + "|".join("---" for _ in headers) + "|"]
    lines.extend("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows)
    return "\n".join(lines)


def _yes(value) -> str:
    return "成立" if value else "不成立"


def _compact(value) -> str:
    return "`" + json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "`"


def _interval(value) -> str:
    return "–".join(f"{x:.2f}" for x in (value or [])) or "—"


def _process(summary) -> str:
    process = summary.get("process") or {}
    if not process.get("available"):
        return "预检快照缺失。"
    rows = []
    for key, label in COMPONENTS.items():
        item = process["components"].get(key) or {}
        old = ", ".join(f"PID {p.get('pid')}（{str(p.get('created'))[:19]}）" for p in item.get("before") or [])
        new = ", ".join(f"PID {p.get('pid')}（{str(p.get('created'))[:19]}）" for p in item.get("after") or [])
        rows.append([label, old or "无", new or "无", _yes(item.get("restarted"))])
    checks = process.get("checks") or {}
    model = process.get("model") or {}
    warm = process.get("warmup")
    canary = process.get("canary") or {}
    failed = [step for step in process.get("canary_steps") or [] if step.get("ok") is False]
    lines = [
        f"- 重启前快照 {process.get('before_utc')}，重启后快照 {process.get('after_utc')}（UTC）。",
        "",
        _table(["组件", "重启前进程（创建时间）", "重启后进程（创建时间）", "已换新进程"], rows),
        "",
        f"- 健康面：backend {_yes(checks.get('backend_healthy'))}，web {_yes(checks.get('web_serving'))}，"
        f"MCP 就绪 {_yes(checks.get('mcp_ready'))}，向量引擎 {_yes(checks.get('vector_ready'))}，"
        f"预检总判定 {_yes(process.get('pass'))}。",
        f"- 模型探针：provider={model.get('provider')}，model={model.get('model')}，stop={model.get('stop')}，"
        f"通过 {_yes(model.get('pass'))}，用时 {model.get('seconds')} 秒。",
        f"- 就绪闸门（金丝雀开始于 {warm.get('observed_utc')}）：等待启动期关键词索引构建结束 "
        f"{warm.get('keyword_build_wait_seconds')} 秒（当时状态 {_compact(warm.get('keyword_index_state_at_gate'))}）；"
        f"预热embedding模型的首次只读向量检索用时 {warm.get('first_embedding_search_seconds')} 秒。"
        if warm else "- 就绪闸门：未记录。",
        f"- 金丝雀删库后的关键词索引状态：{_compact(process.get('keyword_index_after_canary'))}"
        f"（删库会使该索引失效，首次关键词检索时惰性重建；实验阶段不使用它，故只记录、不作为放行条件）。",
        f"- 金丝雀（建库→建档→索引→回读→检索→改名→移动→重建索引→Laya→两阶段→删除）："
        f"通过 {_yes(canary.get('pass'))}，用时 {canary.get('seconds')} 秒"
        + (f"，失败步骤 {canary.get('failed_steps')}" if canary.get("failed_steps") else "") + "。",
        f"- 集合数：重启前 {(process.get('catalog_before') or {}).get('collections')}，"
        f"金丝雀清理后 {(process.get('catalog_after_canary') or {}).get('collections')}，"
        f"集合相同 {_yes(process.get('same_collection_set'))}。",
    ]
    if failed:
        lines.append("- 金丝雀失败步骤：" + "；".join(
            f"{step.get('step')}（{step.get('tool')}）：{step.get('error') or step.get('detail')}" for step in failed))
    interventions = (summary.get("run") or {}).get("manual_interventions") or []
    if interventions:
        lines += ["", "实验调用开始前的人工干预（账本有记录）："]
        lines.extend(f"- {item.get('utc')}：{item.get('text')}（改动文件 `{item.get('file')}`，"
                     f"改动后 git diff SHA-256 前 12 位 {str(item.get('git_diff_sha256'))[:12]}）"
                     for item in interventions)
    return "\n".join(lines)


def _filing(summary) -> str:
    data = summary.get("filing") or {}
    lanes = data.get("lanes") or {}
    if not lanes:
        return "归档阶段无结果。"
    live, title = lanes.get("content", {}), lanes.get("title_only", {})
    tests = data.get("tests") or {}
    control = tests.get("content_vs_title_only_live_pass") or {}
    rows = [[lane, f"{value['correct']}/{value['total']}", f"{value['accuracy']:.3f}",
             _interval(value.get("wilson95")), len(value.get("misfiled") or {})]
            for lane, value in lanes.items()]
    pairs = [[pair.get("content"), pair.get("title_only"), pair.get("left_only"), pair.get("right_only"),
              _p(pair.get("p_exact_two_sided"))]
             for pair in tests.get("content_vs_title_only_all_pass_pairs") or []]
    stability = data.get("stability") or {}
    expectation = (data.get("expectations") or [{}])[0]
    calls = sum(int(value.get("calls") or 0) for value in (data.get("usage") or {}).values())
    tokens_in = sum(int(value.get("input") or 0) for value in (data.get("usage") or {}).values())
    tokens_out = sum(int(value.get("output") or 0) for value in (data.get("usage") or {}).values())
    cost = sum(float(value.get("cost") or 0.0) for value in (data.get("usage") or {}).values())
    return "\n".join([
        _table(["通道", "命中参考书架", "准确率", "Wilson 95%", "错分数"], rows),
        "",
        f"- 有效通道（决定实际入库位置）：正文 {live.get('correct')}/{live.get('total')}，仅标题 "
        f"{title.get('correct')}/{title.get('total')}；正文独对 {control.get('left_only')} 篇，仅标题独对 "
        f"{control.get('right_only')} 篇，精确 McNemar p={_p(control.get('p_exact_two_sided'))}。",
        f"- 三次独立通过的正确数：正文 {stability.get('content_passes')}，仅标题 {stability.get('title_only_passes')}。",
        f"- 归档阶段模型调用 {calls} 次（六个通道合计），输入 {tokens_in}、输出 {tokens_out} token，"
        f"费用约 ${cost:.4f}。",
        f"- {data.get('bodies_verified_byte_for_byte')} 篇正文逐字节回读一致；向量回执确认 "
        f"{data.get('vector_receipts_confirmed')} 篇，共 {data.get('total_indexed_chunks')} 个块；"
        f"被拒模型回复 {data.get('rejected_model_responses')} 条；入库状态 {data.get('status')}。",
        "- 各书架入库篇数：" + "，".join(f"{k}={v}" for k, v in (data.get("documents_per_shelf") or {}).items()) + "。",
        "",
        "正文通道 × 仅标题通道的全部配对：",
        "",
        _table(["正文通道", "仅标题通道", "正文独对", "标题独对", "p"], pairs),
        "",
        f"- 预注册预期 1（正文归档优于仅标题）：{_yes(expectation.get('holds'))}。",
    ])


def _lifecycle(summary) -> str:
    data = summary.get("lifecycle") or {}
    if not data.get("available"):
        return "生命周期阶段无结果。"
    totals = data.get("totals") or {}
    visibility = data.get("visibility") or {}

    def ratio(value):
        return f"{value.get('passed')}/{value.get('planned')}"

    rows = [["写入回执与文档身份", ratio(totals.get("write_receipt", {}))],
            ["受管记录（磁盘 / tree / yml 三方一致）", ratio(totals.get("record", {}))],
            ["分页一致性", ratio(totals.get("pagination", {}))],
            ["集合统计可用", ratio(totals.get("statistics", {}))],
            ["UUID 读取或 404", ratio(totals.get("uuid_read_or_404", {}))]]
    rows += [[f"向量探针：{label}", ratio(visibility.get(key, {}))]
             for key, label in (("source", "来源书架"), ("target", "目标书架"),
                                ("parent", "父库"), ("global", "全局"))]
    expectation = (data.get("expectations") or [{}])[0]
    lines = [
        f"三次独立试验 × 十个检查点，共 {data.get('rows')} 项检查（目录 `{data.get('run_dir')}`）。",
        "",
        _table(["检查族", "通过 / 计划"], rows),
        "",
        f"- 记录类检查全部通过：{_yes(data.get('record_all_passed'))}；可见性探针合计 "
        f"{data.get('visibility_passed')}/{data.get('visibility_planned')}。",
        f"- 预注册预期 2（记录全对、可见性至少一次不符）：{_yes(expectation.get('holds'))}。",
    ]
    misses = data.get("misses") or []
    if misses:
        lines += ["", "未通过的探针（同一检查点上受管记录是对的）：", "",
                  _table(["试验", "检查点", "范围", "检索可用", "应有命中", "观测命中数", "多余命中"],
                         [[m.get("trial"), m.get("stage"), m.get("scope"), _yes(m.get("usable")),
                           "是" if m.get("expected") else "否", len(m.get("observed") or []),
                           m.get("unexpected_hits")] for m in misses])]
    return "\n".join(lines)


HEADERS = ["臂", "精确答案(18)", "Wilson95", "正确响应(30)", "缺失事实(6)", "受限(6)",
           "包内金标句(30)", "读取字符", "包字符", "工具调用", "scope 覆盖(24)"]


def _arm_table(data, arms) -> str:
    rows = []
    for arm in arms:
        item = next((row for row in data.get("arm_table") or [] if row["arm"] == arm), None)
        if item:
            rows.append([arm, f"{item['exact_answerable']}/{item['n_answerable']}",
                         _interval(item.get("exact_answerable_wilson95")),
                         f"{item['exact_all']}/{item['n']}", f"{item['clear_absent']}/{item['n_absent']}",
                         f"{item['exact_restricted']}/{item['n_restricted_simulated_acl']}",
                         f"{item['presented_pack_named_gold_passages']}/{item['n_gold_passages']}",
                         round(item["mean_read_chars"]), round(item["mean_final_pack_chars"]),
                         round(item["mean_logical_tool_calls_modeled_operations"], 1),
                         f"{item['scope_routing_gold_all_questions']}/{item['n_gold_bearing_questions']}"])
    return _table(HEADERS, rows)


def _funnel(data) -> str:
    funnel = data.get("scope_funnel") or {}
    if not funnel:
        return ""
    lines = [f"- Scope 漏斗（{funnel.get('unrestricted_gold_bearing_questions')} 道无限制、带金标的题目）："
             f"父级阶段覆盖 {funnel.get('parent_stage_covers_gold')}，层级叶级 scope 覆盖 "
             f"{funnel.get('hierarchical_covers_gold')}，平面分面覆盖 {funnel.get('faceted_covers_gold')}；"
             f"父级阶段丢失 {funnel.get('lost_at_parent_stage')}，叶级阶段丢失 {funnel.get('lost_at_leaf_stage')}。"]
    if funnel.get("parent_top1_covers_gold") is not None:
        lines.append(f"- `parent_top1`（叶级只看排名第一的父库）覆盖 {funnel.get('parent_top1_covers_gold')}，"
                     f"丢失 {funnel.get('parent_top1_lost')}。")
    return "\n".join(lines)


def _cost(data) -> str:
    cost = data.get("verification_cost") or {}
    facet, glob = cost.get("facet_union") or {}, cost.get("global") or {}
    if not facet:
        return ""
    lines = [f"- 验证代价：分面并集修复展开 {facet.get('expanded_questions')} 题，平均来源字符 "
             f"{facet.get('cached_reread_mean_source_chars', 0):.0f}（缓存重读）/ "
             f"{facet.get('reissued_reread_mean_source_chars', 0):.0f}（重新读取）。"]
    if glob:
        lines.append(f"- 全局放开修复展开 {glob.get('expanded_questions')} 题，平均来源字符 "
                     f"{glob.get('cached_reread_mean_source_chars', 0):.0f}（缓存重读）/ "
                     f"{glob.get('reissued_reread_mean_source_chars', 0):.0f}（重新读取）。")
    return "\n".join(lines)


def _paired(data) -> str:
    rows = []
    for item in data.get("paired_comparisons") or []:
        correct, exact = item.get("correct_response") or {}, item.get("exact_complete_answer") or {}
        rows.append([f"{item['left_arm']} − {item['right_arm']}", exact.get("left_success_only"),
                     exact.get("right_success_only"), _p(exact.get("p_exact_two_sided")),
                     correct.get("left_success_only"), correct.get("right_success_only"),
                     _p(correct.get("p_exact_two_sided"))])
    return _table(["配对（左 − 右）", "左独对(18)", "右独对(18)", "p", "左独对(30)", "右独对(30)", "p"], rows)


def _verifier(data) -> str:
    order = data.get("verifier_order") or {}
    if not order:
        return "候选顺序诊断未完成。"
    total = order.get("questions")
    rows = [[name, f"{value.get('gold_in_top3')}/{total}", f"{value.get('gold_in_top5')}/{total}",
             f"{value.get('all_gold_covered_top3')}/{total}", value.get("gold_passages_covered_top3"),
             value.get("mean_gold_doc_rank"), value.get("mean_pack_chars_top3")]
            for name, value in (order.get("orders") or {}).items()]
    paired = [[key] + [_p((metrics.get(metric) or {}).get("p_exact_two_sided")) for metric in
                       ("gold_in_top3", "gold_in_top5", "all_gold_covered_top3")]
              for key, metrics in (order.get("paired") or {}).items()]
    laya = order.get("laya") or {}
    return "\n".join([
        f"- 候选顺序诊断（{total} 道可答题，同一 8 篇 RRF 候选池，只换排序依据，不重新作答）：",
        "",
        _table(["排序依据", "金标进前3", "金标进前5", "金标句全进前3包", "前3包金标句数", "平均金标名次", "前3包字符"], rows),
        "",
        _table(["配对", "p（前3）", "p（前5）", "p（金标句全进前3包）"], paired),
        "",
        f"- Laya 分数：池内 {laya.get('pool_documents')} 篇，打分 {laya.get('scored')} 篇，"
        f"最小 {laya.get('score_min')}，中位 {laya.get('score_median')}，最大 {laya.get('score_max')}，"
        f"≥0.5 的 {laya.get('at_or_above_0_5')} 篇；金标文档均分 {laya.get('mean_gold_documents')}，"
        f"其余文档均分 {laya.get('mean_other_documents')}。",
    ])


def _sweep(data) -> str:
    sweep = data.get("gate_threshold_sweep") or {}
    rows = sweep.get("rows") or []
    if not rows:
        return "门控阈值回放未完成。"
    return "\n".join([
        "- 门控阈值回放（仅证据、不重新作答，同一批 catalogue-first 读取池）：",
        "",
        _table(["阈值", "包内金标句", "金标句总数", "存活段数", "平均包字符"],
               [[row["threshold"], row["covered_named_gold"], row["named_gold_total"],
                 row["survivors"], row["mean_pack_chars"]] for row in rows]),
        "",
        f"- 回放自检：0.5 阈值下回放的存活段与实录一致 {_yes(sweep.get('replay_matches_recorded_survivors'))}"
        f"（实录 {sweep.get('recorded_survivors_at_0_5')} 段）。",
    ])


def _expectations(data) -> str:
    return _table(["预期编号", "观测结果", "观测值"],
                  [[item.get("id"), _yes(item.get("holds")), _compact(item.get("observed"))]
                   for item in data.get("expectations") or []])


def _replicate(label, data) -> str:
    if not data:
        return f"### {label}\n\n该重复未完成。\n"
    return "\n".join([
        f"### {label}", "",
        "**基础七臂 + scope 验证**", "",
        _arm_table(data, CORE), "",
        _funnel(data),
        _cost(data), "",
        "**自身消融**", "",
        _arm_table(data, ("no_shelf", "gate_rank", "ungated_short", "gate_short", *ABLATION)), "",
        _sweep(data), "",
        _verifier(data), "",
        "**基线（同一下游协议）**", "",
        _arm_table(data, ("faceted", "global", *BASELINE)), "",
        "**上界对照（作答模型看到访问掩码允许的全部文档，不做检索；超出 2,600 字符上限，不是预算匹配的竞争臂）**", "",
        _arm_table(data, UPPER), "",
        "**预注册预期核对**", "",
        _expectations(data), "",
        "**配对检验（精确 McNemar，双侧，未校正）**", "",
        _paired(data), "",
    ])


def _references(summary) -> str:
    refs = summary.get("references") or {}
    reps = summary.get("replicates") or {}
    if not refs:
        return "未找到历史轮次的汇总文件。"
    columns = list(refs)
    rows = []
    for arm in CORE:
        cells = [arm]
        for label in columns:
            item = refs[label].get(arm)
            cells.append("—" if not item else f"{item['exact_answerable']} · {item['pack_named_gold']}")
        for label, data in reps.items():
            item = next((row for row in (data or {}).get("arm_table") or [] if row["arm"] == arm), None)
            cells.append("—" if not item else f"{item['exact_answerable']} · {item['presented_pack_named_gold_passages']}")
        rows.append(cells)
    scope = ["scope 覆盖：父级 / 层级叶 / 分面"]
    for label in columns:
        values = refs[label].get("_scope") or {}
        scope.append(f"{values.get('parent_stage_covers_gold')} / {values.get('hierarchical_covers_gold')} / "
                     f"{values.get('faceted_covers_gold')}")
    for label, data in reps.items():
        funnel = (data or {}).get("scope_funnel") or {}
        scope.append(f"{funnel.get('parent_stage_covers_gold')} / {funnel.get('hierarchical_covers_gold')} / "
                     f"{funnel.get('faceted_covers_gold')}")
    rows.append(scope)
    return _table(["臂", *columns, *reps], rows)


def render(summary: dict) -> str:
    run = summary.get("run") or {}
    reps = summary.get("replicates") or {}
    labels = list(reps)
    tables = {label: {row["arm"]: row for row in (data or {}).get("arm_table") or []}
              for label, data in reps.items()}

    def count(label, arm, key="exact_answerable"):
        return str(tables[label][arm][key]) if arm in tables.get(label, {}) else "—"

    filing = summary.get("filing") or {}
    lanes = filing.get("lanes") or {}
    life = summary.get("lifecycle") or {}
    model = summary.get("model") or {}
    tokens = model.get("retrieval_tokens") or {}
    scripts = summary.get("pipeline_scripts") or {}
    lines = [
        "# HMRS 最终实验 PIPELINE 报告", "",
        f"运行 `{run.get('run')}` · 清单建立于 {run.get('created_utc')} · 报告生成于 {summary.get('generated_utc')}", "",
        f"> 所有数字来自 `runs/{run.get('run')}/` 下的原始工件，由 `summarize.py` 离线计算；"
        "协议代码为论文记录版，原地加载，未复制、未改写。", "",
        "## 0. 结论摘要", "",
    ]
    if lanes:
        stability = filing.get("stability") or {}
        lines.append(f"- **RQ1 归档**：正文归档 {count_lane(lanes, 'content')}，仅标题 "
                     f"{count_lane(lanes, 'title_only')}；三次独立通过的正确数 正文 "
                     f"{stability.get('content_passes')}、仅标题 {stability.get('title_only_passes')}。")
    if life.get("available"):
        record = (life.get("totals") or {}).get("record") or {}
        lines.append(f"- **RQ2 生命周期**：受管记录三方一致 {record.get('passed')}/{record.get('planned')}，"
                     f"向量可见性探针 {life.get('visibility_passed')}/{life.get('visibility_planned')}。")
    if labels:
        first = labels[0]
        lines += [
            f"- **RQ3 检索（{first}）**：hierarchical {count(first, 'hierarchical')}/18，faceted "
            f"{count(first, 'faceted')}/18，global {count(first, 'global')}/18，scope 验证后 "
            f"{count(first, 'fallback')}/18。",
            f"- **消融与基线（{first}）**：parent_top1 {count(first, 'parent_top1')}/18，fallback_global "
            f"{count(first, 'fallback_global')}/18；BM25 {count(first, 'bm25_flat')}/18，RRF "
            f"{count(first, 'rrf_flat')}/18；全文上界 {count(first, 'full_context')}/18。",
        ]
        if len(labels) > 1:
            arms = [arm for arm in ("hierarchical", "faceted", "global", "fallback", "bm25_flat", "rrf_flat",
                                    "full_context")
                    if all(arm in tables[label] for label in labels)]
            lines.append("- **各次重复的精确答案（/18）**：" + "，".join(
                f"{arm} " + "/".join(count(label, arm) for label in labels) for arm in arms)
                + f"（顺序 {', '.join(labels)}）。")
    lines += [
        "", "## 1. 重启与预检存证", "", _process(summary), "",
        "## 2. RQ1 内容归档（24 篇，六个参考书架）", "", _filing(summary), "",
        "## 3. RQ2 生命周期一致性（3 试验 × 10 检查点）", "", _lifecycle(summary), "",
        "## 4. RQ3 匹配检索与 scope（30 题）", "",
    ]
    for label in labels:
        lines += [_replicate(label, reps.get(label)), ""]
    if not labels:
        lines += ["检索阶段尚未完成。", ""]
    lines += [
        "## 5. 与论文记录轮的对照", "", _references(summary), "",
        "口径：每格为「精确答案 /18 · 证据包金标句 /30」。记录轮 = 论文 12 月 10 日冻结轮；"
        "复现轮 = 12 月 12 日独立复现；其后各列为本轮的重复。各轮使用同一语料、题目、模型与预算；"
        "不同的是系统状态（本轮含第 1 节所列修复）与模型采样，因此差异不能只归因于采样。", "",
        "## 6. 模型调用审计", "",
        _table(["检索阶段", "调用数", "失败数", "累计秒"],
               [[stage, value.get("calls"), value.get("failed"), round(value.get("seconds", 0))]
                for stage, value in (model.get("retrieval_stages") or {}).items()]), "",
        f"- provider/model：{_compact(model.get('providers'))}；检索阶段共输入 {tokens.get('input')}、"
        f"输出 {tokens.get('output')} token，费用约 ${tokens.get('cost')}。", "",
        "## 7. 局限", "",
        "- 18 道可答题、单一合成语料、单一路由与作答模型；重复刻画的是采样波动，不是跨语料泛化证据。",
        "- p 值未做多重比较校正；小样本下不显著只说明本夹具无法区分两臂，不等于两臂等价。",
        "- 受限题的访问控制是夹具层的模拟，不是生产权限系统。",
        "- 外部系统（GraphRAG / LightRAG / RAPTOR）不在匹配表内：它们需要各自的建索引模型调用，协议不同。",
        "- 工具调用数是按记录规则重建的逻辑操作数，不是实测网络流量或时延。", "",
        "## 8. 复现", "",
        "步骤见 `PIPELINE.md` 第 11 节。`report/SHA256SUMS` 覆盖本次运行的全部工件；`run.json` 记录"
        "夹具、协议与管线脚本的 SHA-256，以及 git 提交和未提交改动的摘要。", "",
        f"- 冻结输入完好：{_yes(summary.get('frozen_inputs_intact'))}"
        + (f"（{summary.get('frozen_inputs_error')}）" if summary.get("frozen_inputs_error") else "") + "。",
        f"- 管线脚本：{len(scripts.get('stages') or [])} 个阶段起点各记录一次 SHA-256（"
        + "，".join(scripts.get("stages") or []) + f"），各阶段完全一致 {_yes(scripts.get('identical_across_stages'))}。",
        "",
    ]
    return "\n".join(lines)


def count_lane(lanes, lane) -> str:
    value = lanes.get(lane) or {}
    return f"{value.get('correct')}/{value.get('total')}"
