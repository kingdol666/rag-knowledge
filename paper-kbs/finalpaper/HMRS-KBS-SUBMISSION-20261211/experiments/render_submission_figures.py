"""Submission figures for the HMRS manuscript, drawn from the recorded artifacts.

Every number is read from the JSON and CSV files produced by the experiments;
nothing is typed in by hand. Run ``python -B render_submission_figures.py`` from
this directory. It writes four PDFs into ../figs.

Figure set
  fig_management_results   filing accuracy and the lifecycle check ladder
  fig_scope_attribution    scope funnel and per-question outcome attribution
  fig_frontier             accuracy against source cost, and paired discordance
  fig_gate_packing         passage admission and packing order across budgets
"""

from __future__ import annotations

import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Patch, Rectangle

HERE = Path(__file__).resolve().parent
FIGS = HERE.parent / "figs"
RETRIEVAL = HERE / "retrieval"
LIFECYCLE = HERE / "management" / "run-af3394152a"


def resolve_paths(argv=None):
    """``--retrieval DIR``, ``--lifecycle DIR`` and ``--figures DIR`` override the
    defaults; without ``--lifecycle`` the newest lifecycle run directory is used."""
    argv = sys.argv[1:] if argv is None else argv
    paths = {"retrieval": RETRIEVAL, "lifecycle": LIFECYCLE, "figures": FIGS}
    for flag, key in (("--retrieval", "retrieval"), ("--lifecycle", "lifecycle"), ("--figures", "figures")):
        if flag in argv:
            paths[key] = Path(argv[argv.index(flag) + 1])
    if "--lifecycle" not in argv:
        runs = sorted(path for path in (HERE / "management").glob("run-*")
                      if (path / "summary.csv").is_file() and (path / "raw.jsonl").is_file())
        if runs:
            paths["lifecycle"] = runs[-1]
    return paths

# Okabe-Ito, colour-blind safe.
BLUE = "#0072B2"
ORANGE = "#E69F00"
GREEN = "#009E73"
VERMILLION = "#D55E00"
PURPLE = "#CC79A7"
SKY = "#56B4E9"
GREY = "#8C8C8C"
DARK = "#333333"

ARM_LABEL = {
    "hierarchical": "Catalogue-first",
    "faceted": "Flat faceted",
    "global": "All eligible shelves",
    "no_shelf": "No shelf selection",
    "gate_rank": "Gate, read order",
    "ungated_short": "Shortest first",
    "gate_short": "Gate, shortest first",
    "fallback": "Catalogue-first + verification",
}
ARM_ORDER = ["hierarchical", "faceted", "global", "no_shelf",
             "ungated_short", "gate_rank", "gate_short", "fallback"]


def setup():
    plt.rcParams.update({
        "font.family": "DejaVu Sans",
        "font.size": 7.5,
        "axes.titlesize": 8,
        "axes.labelsize": 7.5,
        "xtick.labelsize": 7,
        "ytick.labelsize": 7,
        "legend.fontsize": 7,
        "axes.linewidth": 0.6,
        "axes.edgecolor": DARK,
        "xtick.major.width": 0.6,
        "ytick.major.width": 0.6,
        "xtick.major.size": 2.5,
        "ytick.major.size": 2.5,
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "figure.dpi": 200,
        "savefig.bbox": "tight",
        "savefig.pad_inches": 0.02,
    })


def clean(ax, *, grid_axis=None):
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    if grid_axis:
        ax.grid(axis=grid_axis, color="#DDDDDD", linewidth=0.5, zorder=0)
        ax.set_axisbelow(True)


def panel(ax, letter):
    ax.text(-0.02, 1.06, f"({letter})", transform=ax.transAxes,
            fontsize=8.5, fontweight="bold", va="bottom", ha="right")


def wilson(successes, total, z=1.959964):
    """Wilson score interval for a binomial proportion."""
    if not total:
        return (0.0, 0.0)
    p = successes / total
    denominator = 1 + z * z / total
    centre = p + z * z / (2 * total)
    margin = z * ((p * (1 - p) / total + z * z / (4 * total * total)) ** 0.5)
    return ((centre - margin) / denominator, (centre + margin) / denominator)


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Figure 1: filing and the lifecycle check ladder
# --------------------------------------------------------------------------

def lifecycle_families():
    rows = list(csv.DictReader((LIFECYCLE / "summary.csv").open(encoding="utf-8")))
    families = {
        "Managed record": ("record", ("disk_ok", "tree_ok", "yaml_ok")),
        "Pagination": ("pagination", ("pagination_source", "pagination_target", "pagination_root")),
        "Collection statistics": ("stats", ("stats_source_available", "stats_target_available",
                                           "stats_root_available")),
        "UUID read or 404": ("uuid", ("exact_uuid_read_or_404",)),
        "Scoped vector probe": ("scoped", ("vector_source_path_and_kb_uuid",
                                           "vector_target_path_and_kb_uuid",
                                           "vector_root_path_and_kb_uuid")),
        "Global vector probe": ("global", ("vector_global_path_and_kb_uuid",)),
    }
    out = {}
    for label, (key, measures) in families.items():
        passed = failed = 0
        for row in rows:
            if row["measure"] in measures:
                passed += int(row["passed"])
                failed += int(row["failed"])
        out[label] = (key, passed, passed + failed)
    return out, rows


def lifecycle_misses(rows):
    """Vector probes that missed, grouped by lifecycle stage and probe scope."""
    misses = defaultdict(lambda: {"scoped": 0, "global": 0})
    for row in rows:
        if not row["measure"].startswith("vector_") or int(row["failed"]) == 0:
            continue
        scope = "global" if "global" in row["measure"] else "scoped"
        misses[row["stage"]][scope] += int(row["failed"])
    return dict(misses)


def figure_management(filing):
    families, rows = lifecycle_families()
    misses = lifecycle_misses(rows)

    fig, (ax_a, ax_b) = plt.subplots(1, 2, figsize=(7.4, 2.45),
                                     gridspec_kw={"width_ratios": [1.0, 1.5], "wspace": 0.42})

    # (a) filing accuracy against the supplied reference shelves
    labels = ["Title only", "Recovered text\nand title"]
    counts = [filing["title_only"], filing["content"]]
    total = filing["total"]
    ypos = [0, 1]
    colours = [GREY, BLUE]
    for y, count, colour in zip(ypos, counts, colours):
        low, high = wilson(count, total)
        ax_a.barh(y, count, height=0.42, color=colour, zorder=3)
        ax_a.plot([low * total, high * total], [y, y], color=DARK, linewidth=0.9, zorder=4)
        for bound in (low * total, high * total):
            ax_a.plot([bound, bound], [y - 0.07, y + 0.07], color=DARK, linewidth=0.9, zorder=4)
        ax_a.text(count + 0.7, y, f"{count}/{total}", va="center", ha="left", fontsize=7.5)
    ax_a.set_yticks(ypos, labels)
    ax_a.set_ylim(-0.6, 1.6)
    ax_a.set_xlim(0, total * 1.25)
    ax_a.set_xlabel("Documents filed to the reference shelf")
    ax_a.set_title("Filing into a supplied hierarchy", loc="left")
    clean(ax_a, grid_axis="x")
    panel(ax_a, "a")

    # (b) lifecycle check ladder
    order = list(families)
    ypos = list(range(len(order)))
    for y, label in zip(ypos, order):
        key, passed, total = families[label]
        colour = BLUE if key in ("record", "pagination", "stats", "uuid") else VERMILLION
        ax_b.barh(y, passed, height=0.58, color=colour, zorder=3)
        if passed < total:
            ax_b.barh(y, total - passed, left=passed, height=0.58,
                      color="white", edgecolor=VERMILLION, hatch="///",
                      linewidth=0.6, zorder=3)
        ax_b.text(total + 1.4, y, f"{passed}/{total}", va="center", ha="left", fontsize=7)
    ax_b.set_yticks(ypos, order)
    ax_b.invert_yaxis()
    ax_b.set_ylim(len(order) - 0.4, -0.6)
    ceiling = max(total for _, _, total in families.values())
    ax_b.set_xlim(0, ceiling * 1.24)
    # Checkpoints and trials come from the raw trace: the UUID check, for one,
    # is planned only where a focal document exists.
    trials = set()
    checkpoints = 0
    with (LIFECYCLE / "raw.jsonl").open(encoding="utf-8") as stream:
        for event in map(json.loads, stream):
            if event.get("kind") == "checkpoint":
                checkpoints += 1
                trials.add(event.get("trial"))
    record_clean = all(passed == total for key, passed, total in families.values()
                       if key in ("record", "pagination", "stats", "uuid"))
    visibility_total = sum(total for key, _, total in families.values() if key in ("scoped", "global"))
    visibility_passed = sum(passed for key, passed, _ in families.values() if key in ("scoped", "global"))
    if record_clean and visibility_passed < visibility_total:
        title = "Records agree; search visibility does not"
    elif visibility_passed == visibility_total:
        title = "All checks passed"
    else:
        title = "Checks passed by family"
    ax_b.set_title(title, loc="left")
    ax_b.set_xlabel(f"Checks passed across {checkpoints} lifecycle checkpoints ({len(trials)} trials)")
    clean(ax_b, grid_axis="x")
    handles = [Patch(facecolor=BLUE, label="Record and access checks"),
               Patch(facecolor=VERMILLION, label="Search visibility")]
    if any(passed < total for _, passed, total in families.values()):
        handles.append(Patch(facecolor="white", edgecolor=VERMILLION, hatch="///", label="Missed probe"))
    ax_b.legend(handles=handles,
                loc="upper center", bbox_to_anchor=(0.5, -0.20), ncol=len(handles), frameon=False,
                handlelength=1.2, columnspacing=1.0, borderpad=0.2, labelspacing=0.25)
    panel(ax_b, "b")

    fig.savefig(FIGS / "fig_management_results.pdf")
    plt.close(fig)
    return families, misses


# --------------------------------------------------------------------------
# Figure 2: scope funnel and outcome attribution
# --------------------------------------------------------------------------

def outcome_category(trial):
    if trial["correct_response"]:
        return "Exact"
    if trial["system_status"] == "error":
        return "No usable selection"
    if not trial["all_expected_passages_read"]:
        return "Gold outside pack"
    return "Status miscalibrated"


CATEGORY_STYLE = {
    "Exact": (GREEN, ""),
    "Status miscalibrated": (ORANGE, ""),
    "Gold outside pack": (VERMILLION, ""),
    "No usable selection": (DARK, "//"),
}


def figure_scope(summary):
    funnel = summary["scope_funnel"]
    trials = summary["trials"]
    answerable = sorted({t["question_id"] for t in trials
                         if t["expected_status"] == "complete"
                         and t["question_class"] != "restricted"})
    lookup = {(t["arm"], t["question_id"]): t for t in trials}

    fig, (ax_a, ax_b) = plt.subplots(1, 2, figsize=(7.4, 3.1),
                                     gridspec_kw={"width_ratios": [1.0, 1.15], "wspace": 0.30})

    # (a) scope funnel over the 18 unrestricted answerable questions
    total = funnel["unrestricted_gold_bearing_questions"]
    # Coverage after verification is read from the verification rows: the
    # evaluator's trial records do not carry the selected collections.
    fixture = load_json(RETRIEVAL / "fixture.json")
    homes = {doc["id"]: doc["collection"] for doc in fixture["documents"]}
    verified = sum({homes[gold["doc"]] for gold in row["expected"]} <= set(row["selected_collections"])
                   for row in load_json(RETRIEVAL / "trials-fallback.json")["trials"]
                   if row["expected"] and row["question_class"] != "restricted")

    # Inside the bar: the identifiers fit for one or two losses; a longer list
    # is counted here and named in the caption.
    def lost(ids):
        if not ids:
            return "none lost"
        return f"lost {', '.join(ids)}" if len(ids) <= 2 else f"lost {len(ids)}"

    stages = [
        ("Parent stage", funnel["parent_stage_covers_gold"], BLUE, lost(funnel["lost_at_parent_stage"])),
        ("Catalogue-first\nleaf scope", funnel["hierarchical_covers_gold"], BLUE,
         lost(funnel["lost_at_leaf_stage"])),
        ("Flat faceted\nleaf scope", funnel["faceted_covers_gold"], GREY, "reference"),
        ("Catalogue-first\n+ verification", verified, GREEN, "after scope expansion"),
    ]
    ypos = list(range(len(stages)))
    for y, (label, count, colour, note) in zip(ypos, stages):
        ax_a.barh(y, count, height=0.55, color=colour, zorder=3)
        ax_a.text(count + 0.25, y, f"{count}/{total}", va="center", ha="left", fontsize=7.5)
        ax_a.text(0.3, y, note, va="center", ha="left", fontsize=6.5, color="white")
    ax_a.set_yticks(ypos, [stage[0] for stage in stages])
    ax_a.invert_yaxis()
    ax_a.set_ylim(len(stages) - 0.4, -0.6)
    ax_a.set_xlim(0, total * 1.25)
    ax_a.set_xlabel("Questions whose gold shelves are inside the search scope")
    ax_a.set_title("Coverage of the gold shelves by policy", loc="left")
    clean(ax_a, grid_axis="x")
    panel(ax_a, "a")

    # (b) per-question outcome attribution
    categories = list(CATEGORY_STYLE)
    cell_w, cell_h = 1.0, 1.0
    for row, qid in enumerate(answerable):
        for col, arm in enumerate(ARM_ORDER):
            category = outcome_category(lookup[(arm, qid)])
            colour, hatch = CATEGORY_STYLE[category]
            ax_b.add_patch(Rectangle((col, row), cell_w, cell_h, facecolor=colour,
                                     edgecolor="white", linewidth=0.6, hatch=hatch))
    ax_b.set_xlim(0, len(ARM_ORDER))
    ax_b.set_ylim(0, len(answerable))
    ax_b.set_xticks([i + 0.5 for i in range(len(ARM_ORDER))],
                    [ARM_LABEL[arm].replace(" + ", "\n+ ").replace(", ", ",\n")
                     for arm in ARM_ORDER], rotation=90, ha="center", va="top")
    ax_b.set_yticks([i + 0.5 for i in range(len(answerable))], answerable)
    ax_b.invert_yaxis()
    ax_b.tick_params(length=0)
    for side in ax_b.spines.values():
        side.set_visible(False)
    ax_b.set_title("Outcome per question and policy", loc="left")
    ax_b.legend(handles=[Patch(facecolor=CATEGORY_STYLE[c][0], hatch=CATEGORY_STYLE[c][1],
                               edgecolor="white", label=c) for c in categories],
                loc="upper center", bbox_to_anchor=(0.5, -0.37), ncol=2,
                frameon=False, handlelength=1.2, borderpad=0.2, labelspacing=0.25)
    panel(ax_b, "b")

    fig.savefig(FIGS / "fig_scope_attribution.pdf")
    plt.close(fig)


# --------------------------------------------------------------------------
# Figure 3: cost frontier and paired discordance
# --------------------------------------------------------------------------

def figure_frontier(summary):
    table = {row["arm"]: row for row in summary["arm_table"]}
    comparisons = {(c["left_arm"], c["right_arm"]): c for c in summary["paired_comparisons"]}

    fig, (ax_a, ax_b) = plt.subplots(1, 2, figsize=(7.4, 2.95),
                                     gridspec_kw={"width_ratios": [1.15, 1.0], "wspace": 0.45})

    # (a) exact answers against cumulative source characters
    points = defaultdict(list)
    for arm in ARM_ORDER:
        row = table[arm]
        points[(round(row["mean_cumulative_source_chars"], 1), row["exact_answerable"])].append(arm)
    handles = []
    # One colour per plotted point: several arms coincide, so the legend has to
    # separate them by colour as well as by label.
    point_colours = [GREEN, SKY, BLUE, DARK, PURPLE, VERMILLION, ORANGE]
    for index, ((x, exact), arms) in enumerate(
            sorted(points.items(), key=lambda kv: (-kv[0][1], kv[0][0]))):
        row = table[arms[0]]
        total = row["n_answerable"]
        low, high = wilson(exact, total)
        colour = point_colours[index % len(point_colours)]
        ax_a.errorbar(x, exact, yerr=[[exact - low * total], [high * total - exact]],
                      fmt="o", markersize=4.2, color=colour, elinewidth=0.8,
                      capsize=2, zorder=4)
        handles.append(plt.Line2D([], [], marker="o", linestyle="none", markersize=4.2,
                                  color=colour,
                                  label=" / ".join(ARM_LABEL[arm] for arm in arms)))
    origin = (table["hierarchical"]["mean_cumulative_source_chars"],
              table["hierarchical"]["exact_answerable"])
    target = (table["fallback"]["mean_cumulative_source_chars"],
              table["fallback"]["exact_answerable"])
    gained, spent = target[1] - origin[1], target[0] - origin[0]
    ax_a.annotate("", xy=target, xytext=origin,
                  arrowprops={"arrowstyle": "->", "color": GREEN, "linewidth": 1.0,
                              "shrinkA": 4, "shrinkB": 4}, zorder=5)
    ax_a.text(target[0] - 20, target[1] + 1.15,
              f"{gained:+d} exact\n{spent:+.0f} chars",
              fontsize=6.3, color=GREEN, ha="right", va="center", linespacing=1.25)
    ax_a.set_xlabel("Mean source characters read per question")
    ax_a.set_ylabel(f"Exact answers (of {total})")
    # Limits follow the data: the same figure must fit a run in which the
    # numbers land anywhere between the recorded values.
    xs = [table[arm]["mean_cumulative_source_chars"] for arm in ARM_ORDER]
    lows, highs = [], []
    for arm in ARM_ORDER:
        row = table[arm]
        low, high = wilson(row["exact_answerable"], total)
        lows.append(low * total)
        highs.append(high * total)
    ax_a.set_xlim((min(xs) - 80) // 50 * 50, (max(xs) + 300) // 50 * 50)
    # The whole Wilson interval stays inside the axes.
    ax_a.set_ylim(max(-0.5, min(lows) - 0.8), min(total + 2.0, max(highs) + 1.2))
    if gained > 0:
        title = "Verification adds coverage at a measured cost"
    elif spent > 0:
        title = "Verification costs source text without added coverage"
    else:
        title = "Verification does not change this comparison"
    ax_a.set_title(title, loc="left")
    ax_a.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, -0.19), ncol=2,
                frameon=False, handletextpad=0.3, columnspacing=1.0,
                borderpad=0.2, labelspacing=0.22)
    clean(ax_a, grid_axis="both")
    panel(ax_a, "a")

    # (b) discordance against the verified policy. The recorded tabulation
    # already emits the verification-vs-arm pairs; no derived pairs are added.
    reference = "fallback"
    rows = []
    for arm in ARM_ORDER:
        if arm == reference:
            continue
        pair = comparisons.get((reference, arm)) or comparisons.get((arm, reference))
        if pair is None:
            continue
        stats = pair["exact_complete_answer"]
        sign = 1 if pair["left_arm"] == reference else -1
        wins = stats["left_success_only"] if sign == 1 else stats["right_success_only"]
        losses = stats["right_success_only"] if sign == 1 else stats["left_success_only"]
        rows.append((ARM_LABEL[arm], wins - losses, wins, losses,
                     stats["mcnemar_exact_two_sided_p_unadjusted"]))
    rows.sort(key=lambda item: item[1])
    ypos = list(range(len(rows)))
    for y, (label, net, wins, losses, p) in zip(ypos, rows):
        colour = GREEN if net > 0 else (VERMILLION if net < 0 else GREY)
        ax_b.barh(y, net, height=0.55, color=colour, zorder=3)
        ax_b.text(net + (0.18 if net >= 0 else -0.18), y,
                  f"{net:+d}  ($p$={'—' if p is None else f'{p:.3f}'})", va="center",
                  ha="left" if net >= 0 else "right", fontsize=6.3)
    ax_b.axvline(0, color=DARK, linewidth=0.7, zorder=4)
    ax_b.set_yticks(ypos, [row[0] for row in rows])
    ax_b.set_ylim(len(rows) - 0.4, -0.6)
    reach = max([1] + [abs(row[1]) for row in rows])
    ax_b.set_xlim(min(-1.5, -reach - 4.0), max(1.5, reach + 4.0))
    ax_b.set_xlabel("Net exact answers, verified policy minus comparator")
    ax_b.set_title("Paired discordance on the same 18 questions", loc="left")
    clean(ax_b, grid_axis="x")
    panel(ax_b, "b")

    fig.savefig(FIGS / "fig_frontier.pdf")
    plt.close(fig)


# --------------------------------------------------------------------------
# Figure 4: passage admission and packing order
# --------------------------------------------------------------------------

def figure_gate_packing(summary):
    rows = summary["packing_sensitivity"]["rows"]
    budgets = sorted({row["budget"] for row in rows})
    series = {}
    for gated in (False, True):
        for shortest in (False, True):
            key = (gated, shortest)
            series[key] = [next(r["covered_named_gold"] for r in rows
                                if r["budget"] == budget and r["gate"] == gated
                                and r["shortest_first"] == shortest)
                           for budget in budgets]

    fig, ax = plt.subplots(figsize=(3.6, 2.5))
    style = {
        (False, False): (BLUE, "-", "o", "Read order, no gate"),
        (False, True): (SKY, "--", "s", "Shortest first, no gate"),
        (True, False): (VERMILLION, "-", "o", "Read order, Laya gate"),
        (True, True): (PURPLE, "--", "s", "Shortest first, Laya gate"),
    }
    labelled = set()
    for key, (colour, dash, marker, label) in style.items():
        ax.plot(budgets, series[key], color=colour, linestyle=dash, marker=marker,
                markersize=3.4, linewidth=1.1, label=label, zorder=3)
        value = series[key][-1]
        if value not in labelled:
            labelled.add(value)
            ax.annotate(f"{value}", (budgets[-1], value), textcoords="offset points",
                        xytext=(4, 0), fontsize=6.3, va="center", color=colour)
    total = rows[0]["named_gold_total"]
    ax.axhline(total, color=GREY, linewidth=0.7, linestyle=":", zorder=2)
    ax.text(budgets[0], total + 0.35, f"all {total} named gold passages",
            fontsize=6.3, color=GREY, va="bottom")
    ax.set_xlabel("Evidence budget (characters)")
    ax.set_ylabel("Named gold passages in the pack")
    ax.set_xlim(budgets[0] - 120, budgets[-1] + 320)
    ax.set_ylim(max(-0.5, min(v for values in series.values() for v in values) - 2), total + 2)
    ax.set_xticks(budgets)
    ax.set_title("Passage admission and packing order", loc="left")
    clean(ax, grid_axis="y")
    ax.legend(loc="lower right", frameon=False, handlelength=1.6,
              borderpad=0.2, labelspacing=0.25)
    fig.savefig(FIGS / "fig_gate_packing.pdf")
    plt.close(fig)
    return series


def main():
    global RETRIEVAL, LIFECYCLE, FIGS
    setup()
    RETRIEVAL, LIFECYCLE, FIGS = (resolve_paths()[key] for key in ("retrieval", "lifecycle", "figures"))
    FIGS.mkdir(exist_ok=True)
    print("retrieval records", RETRIEVAL)
    print("lifecycle records", LIFECYCLE)
    summary = load_json(RETRIEVAL / "summary-fallback.json")
    ingestion = load_json(RETRIEVAL / "ingestion.json")["assignment_comparison"]
    filing = {"content": ingestion["content"]["correct"],
              "title_only": ingestion["title_only"]["correct"],
              "total": ingestion["content"]["total"]}
    families, misses = figure_management(filing)
    figure_scope(summary)
    figure_frontier(summary)
    series = figure_gate_packing(summary)
    print("filing", filing)
    for label, (key, passed, total) in families.items():
        print(f"  {label:38s} {passed}/{total}")
    print("misses", misses)
    print("gate/packing", series)


if __name__ == "__main__":
    main()
