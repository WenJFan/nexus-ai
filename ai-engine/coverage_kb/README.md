# coverage_kb — Medicare coverage & prior-authorization knowledge base

Data layer for the Nexus AI prior-authorization assistant. It turns public CMS
files into:

| Store | What | Used for |
|---|---|---|
| `pa_codes`, `pa_programs` (SQLite) | Codes that need prior authorization, by program, state and date | "Does 64493 need prior auth in Ohio?" — exact answer, no LLM guessing |
| `documents`, `doc_codes`, `doc_states` (SQLite) | NCDs, LCDs, billing & coding Articles, program guides, with codes, states and effective dates | Filtering and citations |
| `chunks_fts` (SQLite FTS5) | Keyword (BM25) index | Codes, drug names, NCD numbers |
| `cms_policy` (ChromaDB) | Vector index, batch-embedded | Paraphrased questions |

`search.py` fuses the keyword and vector results with Reciprocal Rank Fusion
and filters by state (national documents always apply; LCDs and Articles only
where their MAC has jurisdiction).

## 1. Download the data (once)

Put everything in `data/cms/raw/` (git-ignored).

1. **Medicare Coverage Database** — https://www.cms.gov/medicare-coverage-database/downloads/downloads.aspx
   Accept the AMA/ADA/NUBC license, then download **Current LCD Data**,
   **Current Article Data** and **Current NCD Data**. Keep the ZIPs zipped.
2. **OPD prior-authorization code list** — on the
   [OPD prior authorization page](https://www.cms.gov/data-research/monitoring-programs/medicare-fee-service-compliance-programs/prior-authorization-pre-claim-review-initiatives/prior-authorization-certain-hospital-outpatient-department-opd-services),
   "Download the full list of HCPCS codes requiring prior authorization (PDF)".
3. **OPD Operational Guide** — https://www.cms.gov/files/document/opd-operational-guide.pdf
4. **WISeR Provider and Supplier Operational Guide** — https://www.cms.gov/files/document/wiser-provider-supplier-guide.pdf

## 2. Build (Windows, from `D:\Work_Study\Nexus-AI\ai-engine`)

```bat
..\venv\Scripts\activate
pip install -r coverage_kb\requirements.txt
python -m pytest coverage_kb\tests -q
coverage_kb\build_all.bat
python -m coverage_kb.search "documentation for facet joint radiofrequency ablation" --state OH
python -m coverage_kb.pa_codes lookup 64493 --state OH
```

`build_all.bat` loads the MCD ZIPs, both guides (code appendices skipped:
those codes live in `pa_codes`), the reviewed code lists in
`data\cms\review\`, then chunks and embeds everything. Extra arguments go to
`build_index` (e.g. `--embedder st:BAAI/bge-small-en-v1.5`).

### Updating the code lists when CMS publishes a new guide

```bat
python -m coverage_kb.pa_codes extract --program OPD --pdf ..\data\cms\raw\<opd guide>.pdf --pages 35-38 --role primary
python -m coverage_kb.pa_codes extract --program OPD --pdf ..\data\cms\raw\<opd guide>.pdf --pages 39-50 --role associated --append
python -m coverage_kb.pa_codes extract --program WISER --pdf ..\data\cms\raw\<wiser guide>.pdf --pages 43-47 --role primary --effective-start 2026-01-15
python -m coverage_kb.pa_codes extract --program WISER --pdf ..\data\cms\raw\<wiser guide>.pdf --pages 52-73 --role associated --effective-start 2026-01-15 --append
```

Page numbers are for OPD guide v37 (2026-03-02: Appendix A pp. 35-38, B pp. 39-50)
and WISeR guide v7.0 (2026-07-24: Appendix A pp. 43-47, C pp. 52-73); check them
for new versions. Then review the CSVs (OPD start dates by category: 2020-07-01
for the first five, 2021-07-01 cervical fusion and neurostimulators, 2023-07-01
facet joints; codes removed in footnotes get an `effective_end`) and run `load`.

## Design notes

- **Codes come from SQL, not from the LLM.** Whether a code needs prior
  authorization is a lookup with a definite answer.
- **Human review of the PDF extraction.** CMS publishes the code lists only as
  PDFs; `pa_codes extract` writes a CSV with the source page and line for each
  code, and only reviewed rows are loaded.
- **Licensing.** CPT descriptors belong to the AMA. Only code numbers are
  stored unless `--keep-descriptions` is given; `data/` is git-ignored, and the
  review CSVs (which quote PDF lines) stay local.
- **Dates and versions.** Each document keeps its effective date and source
  file (SHA-256); the MCD "data as of" date is stored in `meta`.
- **Idempotent loads.** Re-running a loader replaces what it owns.

## Tests

```bat
python -m pytest coverage_kb\tests -q
```

The tests build small synthetic ZIPs and PDFs shaped like the CMS files and run
the whole pipeline with a hashing embedder (no model download).
