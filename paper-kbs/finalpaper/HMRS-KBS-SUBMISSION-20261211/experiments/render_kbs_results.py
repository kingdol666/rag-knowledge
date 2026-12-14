#!/usr/bin/env python3
"""Render KBS experimental figures and tables from verified run summaries."""
import csv
import json
from pathlib import Path

import matplotlib

matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.ticker import NullFormatter, ScalarFormatter

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / 'experiments' / 'final-pipeline' / 'runs'
FIGS = ROOT / 'figs'
BLUE, ORANGE, PURPLE, GRAY = '#20639B', '#B44C1F', '#72569A', '#505762'
POLICIES = {
    'hierarchical': 'Catalogue-first', 'faceted': 'Flat facets',
    'global': 'All eligible shelves', 'no_shelf': 'No shelf selection',
    'parent_top1': 'First parent only', 'ungated_short': 'Ungated, shortest first',
    'gate_rank': 'Gate, read order', 'gate_short': 'Gate, shortest first',
    'fallback': 'Scope verification', 'fallback_global': 'Widen to all shelves',
    'bm25_flat': 'Flat BM25', 'rrf_flat': 'Dense--BM25 RRF',
    'full_context': 'Unbudgeted reading',
}


def axes(n, height=1.42):
    fig, axs = plt.subplots(1, n, figsize=(7.25, height), layout='constrained')
    fig.get_layout_engine().set(w_pad=0.035, h_pad=0.015, wspace=0.06)
    for ax in axs:
        ax.spines[['top', 'right']].set_visible(False)
        ax.tick_params(direction='out', length=3, width=.65, pad=2)
        ax.yaxis.grid(True, color='#E3E6EA', linewidth=.45)
        ax.set_axisbelow(True)
    return fig, axs


def save(fig, name):
    fig.savefig(FIGS / f'{name}.pdf', metadata={'CreationDate': None})
    plt.close(fig)


def main():
    plt.rcParams.update({'font.family': 'DejaVu Sans', 'font.size': 8,
                         'axes.linewidth': .7, 'pdf.fonttype': 42})
    run_ids = ('r2', 'r3')
    runs = [json.loads((RUNS / r / 'report' / 'summary.json').read_bytes()) for r in run_ids]
    reps = [doc['replicates'][key] for doc in runs for key in ('rep1', 'rep2')]
    tables = [{t['arm']: t for t in rep['arm_table']} for rep in reps]
    for t in tables:
        if set(t) != set(POLICIES) or any(row['n'] != 30 or row['n_answerable'] != 18 for row in t.values()):
            raise ValueError('Unexpected policy roster or denominator')

    fig, (left, right) = axes(2)
    for i, (doc, color, mark) in enumerate(zip(runs, (BLUE, ORANGE), ('o', 'D'))):
        offset = (i - .5) * .18
        xf = [j + offset for j in (1, 2, 3)]
        stable = doc['filing']['stability']
        for key, fill in (('content_passes', color), ('title_only_passes', 'white')):
            left.plot(xf, stable[key], color=color, marker=mark, linestyle='none',
                      markerfacecolor=fill, markersize=4.6)
        life = doc['lifecycle']
        checks = [life['totals']['record']['passed'],
                  sum(life['visibility'][k]['passed'] for k in ('source', 'target', 'parent')),
                  life['visibility']['global']['passed']]
        right.bar([j + offset for j in (1, 2, 3)], checks, width=.16,
                  color=color, edgecolor=color, fill=i == 0, linewidth=.9)
    left.set(xticks=[1, 2, 3], yticks=[0, 6, 12, 18, 24], ylim=(0, 26), xlim=(.55, 3.45))
    right.set(xticks=[1, 2, 3], yticks=[0, 30, 60, 90], ylim=(0, 98), xlim=(.55, 3.45))
    save(fig, 'fig_management_results')

    fig, axs = axes(2)
    for i, ax in enumerate(axs):
        for shift, rep, color, mark in zip((-.09, .09), reps[2*i:2*i+2], (BLUE, ORANGE), ('o', 'D')):
            funnel = rep['scope_funnel']
            y = [funnel[k] for k in ('parent_stage_covers_gold', 'hierarchical_covers_gold', 'faceted_covers_gold')]
            ax.plot([j + shift for j in (1, 2, 3)], y, color=color, marker=mark,
                    linestyle='none', markersize=4.7)
        ax.set(xlim=(.55, 3.45), ylim=(0, 19.6), xticks=[1, 2, 3], yticks=[0, 6, 12, 18])
    save(fig, 'fig_scope_attribution')

    fig, grid = plt.subplots(2, 2, figsize=(7.25, 2.55), layout='constrained')
    fig.get_layout_engine().set(w_pad=.055, h_pad=.025, hspace=.08)
    symbols = [('hierarchical', GRAY, 'o', 'white'), ('faceted', GRAY, 'o', GRAY),
               ('fallback', ORANGE, 'D', ORANGE), ('bm25_flat', BLUE, 's', 'white'),
               ('rrf_flat', PURPLE, '^', 'white')]
    for ax, table in zip(grid.flat, tables):
        ax.spines[['top', 'right']].set_visible(False)
        ax.tick_params(direction='out', length=3, width=.65, pad=2)
        ax.yaxis.grid(True, color='#E3E6EA', linewidth=.45)
        ax.set_axisbelow(True)
        for arm, color, marker, face in symbols:
            row = table[arm]
            ax.plot(row['mean_cumulative_source_chars']/1000, row['exact_answerable'],
                    marker=marker, color=color, markerfacecolor=face, markersize=4.0,
                    linestyle='none')
        ax.set(xlim=(1.4, 2.65), ylim=(0, 19.6),
               yticks=[0, 6, 12, 18], xticks=[1.5, 1.75, 2, 2.25, 2.5])
    save(fig, 'fig_frontier')

    fig, axs = axes(2)
    for i, ax in enumerate(axs):
        for rep, color, marker, style in zip(reps[2*i:2*i+2], (BLUE, ORANGE), ('o', 'D'), ('-', '--')):
            sweep = rep['gate_threshold_sweep']['rows']
            ax.plot([row['threshold'] for row in sweep], [row['covered_named_gold'] for row in sweep],
                    color=color, marker=marker, markersize=3.3, linestyle=style, linewidth=.95,
                    markerfacecolor='none' if marker == 'D' else color)
        ax.set(ylim=(0, 31), xlim=(-.03, .73), yticks=[0, 10, 20, 30], xticks=[0, .2, .4, .6])
    save(fig, 'fig_gate_packing')

    labels = ['r2-rep1', 'r2-rep2', 'r3-rep1', 'r3-rep2']
    metrics = ('exact_answerable', 'exact_all', 'clear_absent', 'exact_restricted',
               'scope_routing_gold_all_questions', 'presented_pack_named_gold_passages',
               'mean_read_chars', 'mean_final_pack_chars', 'mean_cumulative_source_chars')
    with (ROOT / 'experiments' / 'kbs-figure-data.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(['replicate', 'policy', *metrics])
        for label, t in zip(labels, tables):
            writer.writerows([label, arm, *(t[arm][key] for key in metrics)] for arm in POLICIES)
    lb = r'\\'
    lines = [r'% Generated from the verified summaries by experiments/render_kbs_results.py.',
             r'\begin{HMRStable}', r'\centering\small', r'\setlength{\tabcolsep}{4.4pt}',
             r'\caption{Exact evidence recovery on the 18 unrestricted answerable questions. Primary and independent repeat are shown separately; RRF denotes reciprocal rank fusion.}',
             r'\label{tab:matched}', r'\begin{tabular}{@{}lrrrr@{}}', r'\toprule',
             r'& \multicolumn{2}{c}{Primary} & \multicolumn{2}{c}{Repeat} ' + lb,
             r'\cmidrule(lr){2-3}\cmidrule(l){4-5}',
             r'Policy & Rep.~1 & Rep.~2 & Rep.~1 & Rep.~2 ' + lb, r'\midrule']
    for key, title in POLICIES.items():
        lines.append(title + ' & ' + ' & '.join(str(t[key]['exact_answerable']) for t in tables) + ' ' + lb)
    lines.extend([r'\bottomrule', r'\end{tabular}', r'\end{HMRStable}'])
    (ROOT / 'recorded-results.tex').write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
