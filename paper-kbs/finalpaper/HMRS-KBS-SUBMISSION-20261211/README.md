# HMRS — revised KBS author-review package

This draft reports two separately restarted runs of a prespecified protocol: a full restart of the running system, a readiness
gate and canary, three-pass filing, three live lifecycle trials, and thirteen
retrieval policies in two independent replicates, all using OMP
`ustc/qwen-flash`. Seven expectations were fixed before the retrieval results
existed; two did not hold and the paper reports both contradictions, because
each is load-bearing for the design argument.

The positioning is deliberately narrow. The matched retrieval comparison does
**not** show that hierarchical routing beats flat faceted retrieval: flat facets
reach the same coverage directly. What it shows is that a catalogue-first
commitment can remove the answering collection before ranking begins, that a
recorded scope makes annotated scope losses attributable — including the one whose answer
status hides it — and that an answer-conditioned verification pass repairs the
visible losses at a measured cost. The abstract, contributions, discussion,
cover letter and highlights all state this.

## Manuscript files

- `manuscript.pdf` — two-column paper, at most 11 pages including references.
- `manuscript-review.pdf` — single-column paper with 11-point double-spaced body text and single-spaced tables and pseudocode.
- `HMRS-KBS-LaTeX.zip` — shared source and figures for both layouts.
- `supplementary/supplementary.pdf` — protocols, the per-stage lifecycle record, the thirteen policy designs, the verification trace, the gate replay, the filing passes, the specified expectations with their outcomes, the evidence crosswalk, and the superseded-records note.
- `HMRS-KBS-Supplement-Source.zip` — editable supplement source.
- `HMRS-KBS-Live-Experiments.zip` — the complete pipeline: design, scripts, run records, fixtures, recomputed tables and the figure renderer.
- `cover-letter.pdf`, `cover-letter.tex`, and `highlights.txt` — optional draft submission materials.
- `experiments/` — the live experiment directory itself (see `experiments/README.md`).

## Build

Run in the corresponding source directory with TeX Live and an installed Elsevier `elsarticle` class.

```sh
latexmk -pdf -interaction=nonstopmode -halt-on-error manuscript.tex
latexmk -pdf -interaction=nonstopmode -halt-on-error manuscript-review.tex
latexmk -pdf -interaction=nonstopmode -halt-on-error cover-letter.tex
cd supplementary
latexmk -pdf -interaction=nonstopmode -halt-on-error supplementary.tex
```

The main text uses eight figures: four design figures (`fig_library_analogy_vector`, `fig_service_architecture_vector`, `fig_workflow_vector`, `fig_tiered_workflow_vector`) and four result figures (`fig_management_results`, `fig_scope_attribution`, `fig_frontier`, `fig_gate_packing`). The four result figures are regenerated from the recorded artifacts by `python -B experiments/render_kbs_results.py`; every value in them is read from JSON or CSV, none is typed in. Both layouts embed the restored Figure 2 directly from `figs/fig_service_architecture_vector.pdf`; the accompanying `.tex` is an editable TikZ alternative, not an input to either build.

## Author checks

Use **Haozheng Zhang, Jungen Chen, Bo Fu, Liangbin Li** in the existing order. Liangbin Li (`lbli@ustc.edu.cn`) is the sole corresponding author in these drafts. The author team should confirm authorship, funding and declarations, and supply the public data-deposit link at submission. The local experiment companion is not a deposited dataset. The [KBS Guide for Authors](https://www.sciencedirect.com/journal/knowledge-based-systems/publish/guide-for-authors) permits double-column LaTeX, recommends up to 20 double-spaced pages for original research, and asks for editable source and separate artwork. The abstract and highlights have been checked against the 250-word and 85-character limits respectively.
