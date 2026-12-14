# paper-kbs — HMRS 论文工作区

投 **Knowledge-Based Systems**（Elsevier）的《HMRS》论文工作区。
系统实现位于仓库根的 `backend/`、`kb-mcp/`、`web/`（HMRS 平台）。

## 当前结构

| 路径 | 内容 | 状态 |
|---|---|---|
| `finalpaper/HMRS-KBS-SUBMISSION-20261211/` | **当前投稿包**：正文、审稿版、补充材料、源码、投稿信、亮点、上传 ZIP、`experiments/` 完整实验管线与两次独立运行记录 | ✅ 投稿用 |
| `finalpaper/EXPERIMENT-REPORT-20261213.md` / `.html` | 最终实验验收报告（过程 + 结果可视化） | ✅ 报告 |
| `reference/kbs/` | 29 篇 KBS 已发表文章 PDF、BibTeX 与图库 | ✅ 保留 |
| `notes/`、`tex/` | 引用审计、溯源记录、早期论文源码（历史谱系） | 🗄 存档 |

## 2026-12-13 清理记录

删除全部旧实验残留：`benchmark-suite/paper-results-kbs-20261125/`（11 月冻结
归档）、`benchmark-suite/results/`、`paper-kbs/experiments/`（早期 E1–E7 数据）、
`finalpaper/HMRS-KBS-FINAL-20261124-EVIDENCE-LAYOUT/`、
`finalpaper/HMRS-KBS-FINAL-20261126-POLISHED/`、
`finalpaper/HMRS-KBS-SUBMISSION-REVIEW-20261210/`（含 2026-12-10 实验记录）、
`finalpaper/HMRS-KBS-11P-REWRITE-20261128/` 及包内旧图脚本与旧评估文档。
现行证据只来自 2026-12-13 的 `final-pipeline` 运行：r2（论文引用）、r3（复现）、
r4（验收）。git 历史可追溯删除内容。
