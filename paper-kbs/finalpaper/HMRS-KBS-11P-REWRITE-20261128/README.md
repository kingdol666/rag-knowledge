# HMRS — KBS manuscript in two layouts

This folder contains a new English manuscript based on the frozen HMRS evidence used in the separate 15-page reference package (`1418e70e`). It is an author-review draft, not a record of a submission.

- `manuscript.tex` builds the 11-page double-column version (`manuscript.pdf`; `HMRS-KBS-11P-LaTeX.zip`).
- `manuscript-review.tex` builds the 27-page single-column version (`manuscript-review.pdf`; `HMRS-KBS-Double-Spaced-LaTeX.zip`). It uses Elsevier `elsarticle` review mode with 12-point double-spaced text; tables and the pseudocode use conventional single spacing. Both versions use the same title, author list, abstract, `p*.tex` sections, declarations, figures and bibliography.
- `figs/` contains all eight original PDFs from the 15-page reference manuscript, unchanged. Figures 7 and 8 are full-width to preserve legibility. The old redraw code and inputs in `figures/` are retained as working history, are not in the author LaTeX ZIP, and must not be run in this manuscript folder: the script writes over files in `figs/`.
- `supplementary/` contains the protocol/results supplement, evidence inventory and 80-answer audit transcript. The experiment identifiers E1–E7 and supplementary table identifiers are the stable link to the frozen archive. No observations or scores were changed for the rewrite.
- `WRITING-OUTLINE.md` is the author-approved structure and evidence map; the manuscript takes precedence for final typesetting and figure captions.

## Build

From this folder, use TeX Live and run one of these commands:

```sh
latexmk -pdf -interaction=nonstopmode -halt-on-error manuscript.tex
latexmk -pdf -interaction=nonstopmode -halt-on-error manuscript-review.tex
```

Each ZIP contains the files for its named build. Neither build requires Python or figure regeneration. The supplement sources and PDFs are provided separately in `supplementary/` in the working folder. From there, build `supplementary.tex` and `external-baselines-qa.tex` the same way if needed.

## Before submission

Use **Haozheng Zhang, Jungen Chen, Bo Fu, Liangbin Li**, in that order, in Editorial Manager. Liangbin Li (`lbli@ustc.edu.cn`) is the sole corresponding author. The manuscript discloses use of OpenAI Codex and GPT-6. The corresponding author must confirm all-author approval, originality and no simultaneous submission; verify CRediT, funding, ethics, conflicts, the actual AI uses and human review, and rights/provenance for all artwork. If the editorial system asks why the original industrial corpus is not deposited, supply the author-confirmed reason; the public archive contains traces and derived tables, not that corpus.

Use the 11-page LaTeX ZIP as the editable main manuscript and upload the supplementary PDFs separately. Keep the 27-page review PDF as an alternate layout, not a second manuscript upload. `highlights.txt` contains optional editable highlights; `cover-letter.pdf` is an optional letter, with its source beside it. The submitting author must complete Elsevier's declarations tool, upload the resulting competing-interest Word document and approve the system-generated proof. The [KBS Guide for Authors](https://www.sciencedirect.com/journal/knowledge-based-systems/publish/guide-for-authors) recommends preferably no more than 20 double-line-spaced pages including tables and figures, and permits double-column formatting for LaTeX submissions. The 27-page review version exceeds that recommendation; the 11-page double-column count is not a substitute for it.
