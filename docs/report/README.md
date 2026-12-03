# SafeOps CS297 Report

LaTeX source for the CS297 project report.

## Build

```bash
latexmk -pdf main.tex
```

or, without latexmk:

```bash
pdflatex main && bibtex main && pdflatex main && pdflatex main
```

Needs a standard TeX Live install. No SJSU class file is used; the preamble in
`main.tex` reproduces the formatting of the sample ScholarWorks reports
directly: 12pt Times, 1.5in left margin and 1in elsewhere, double spacing
throughout, roman front matter and arabic body, IEEE numeric citations via
`ieeetr`.

## Layout

```
main.tex                 preamble, front matter wiring, chapter includes
safeops.bib              93 entries, all cited
chapters/
  00-titlepage.tex       title page
  00-abstract.tex        abstract and keywords
  00-acknowledgments.tex
  01-introduction.tex    7 pages
  02-background.tex      5 pages
  03-literature.tex      17 pages
  04-progress.tex       10 pages, removable before the CS298 final
figures/
  fig-pipeline.tex       Figure 1.1  one incident end to end
  fig-twolayer.tex       Figure 2.1  the two-layer safety model
  fig-identities.tex     Figure 4.1  the three-identity security model
  fig-topology.tex       Figure 4.2  testbed and the two graph closures
  fig-phases.tex         Figure 4.3  Phase A and Phase B
```

All figures are TikZ, so they are vector, match the body font, and have no
external image dependencies.

## Page budget

Chapters 1 to 3 come to 29 numbered pages, four over Chun's 20 to 25 range.
They were 25 before the full-text pass found four recent systems that already
gate cluster mutations per action; covering them properly, correcting the gap
claim, and then qualifying the corrected claim after review cost four pages. Chapter 4 adds 10 more (milestones 9 and 10 added on 2 December 2026), including the CS298 schedule in Section 4.11, and
comes out before the CS298 final. References run 9 pages. Front matter is 8 pages in roman numerals.

If 25 is a hard limit, cut in this order. Section 3.6 on chaos engineering and
Section 3.7 on testbeds are breadth rather than argument and Chapter 2 already
covers both at a lower level, which is about 1.75 pages. Table 3.1, the theme
distribution, is half a page of rigor signalling. Section 1.7's terminology
table is three quarters of a page and most of its entries are defined again
where they are used. Do not cut Section 3.4 or Section 3.11: they are the
competitor analysis and the corrected gap, and they are the reason the chapter
grew.

## Before the CS298 final

- **Venue fields.** The 77 arXiv entries in `safeops.bib` carry
  `howpublished = {arXiv:ID}`. Many of these papers were later published at a
  conference. Pull the real venue from each paper's own landing page and add a
  `note` or convert the entry to `@inproceedings`. The 14 Crossref entries
  already carry real venues and DOIs.
- **ITBench's venue is confirmed.** It appeared at ICML 2025
  (proceedings.mlr.press/v267/jha25a.html), so that entry can be converted to
  `@inproceedings` right away.
- **Three papers have no record.** The original OpenRCA (ICLR 2025), FLASH, and
  the chaos engineering systematic review are cited nowhere because no
  retrievable bibliographic record exists for them. OpenRCA 2.0 covers the same
  ground and is cited instead.
- **Committee.** Only Prof. Chun is named. Add the two committee members to the
  title page once they are confirmed.
- **Chapter 4.** Delete `\input{chapters/04-progress}` from `main.tex`, then
  remove three prose forward references that LaTeX will not fix for you: the
  last paragraph of the abstract, which says the report covers implementation
  progress; the final sentence of Section 1.8; and the end of Section 2.5,
  which says the information wall is something Chapter 4 describes. The TOC,
  list of figures and list of tables update themselves.
- **SJSU CS298 abstract format.** The department requires a single paragraph
  under 1,000 characters and no more than six keywords. This abstract is two
  paragraphs on one page, about 250 words, with six keywords. The keywords
  already comply; the text must still become one paragraph under 1,000
  characters for the final.
- **Keep the search records.** The absence claims rest on the review procedure
  in Section 3.1, and the counts in it (eight papers from the second search,
  24 read in full, 31 partially, 36 at abstract level) are records of your own
  process that nobody can verify from the PDF. Keep the reading list and the
  near-neighbour query terms somewhere Chun can see them if he asks.
