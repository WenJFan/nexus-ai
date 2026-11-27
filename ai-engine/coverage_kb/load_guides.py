"""Load program guide PDFs (OPD operational guide, WISeR guide) as searchable documents.

Each page becomes one section ("Page N"), so answers can cite the page.

Usage (from Nexus-AI/ai-engine):
    python -m coverage_kb.load_guides --pdf ../data/cms/raw/opd-operational-guide.pdf \
        --key OPD --title "OPD Prior Authorization Operational Guide" --effective 2026-03-02 \
        --url https://www.cms.gov/files/document/opd-operational-guide.pdf
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from .common import connect, html_to_text, log, normalize_date, register_source

# Pages that are mostly code tables add noise to semantic search; the codes
# themselves live in pa_codes. Skip a page if codes make up this share of tokens.
CODE_TOKEN = re.compile(r"^(\d{4}[0-9FTU]|[A-V]\d{4})$")


def code_share(text: str) -> float:
    toks = text.split()
    return sum(bool(CODE_TOKEN.match(t)) for t in toks) / max(len(toks), 1)


def load_guide(conn, pdf: Path, key: str, title: str, effective: str | None, url: str | None,
               national: bool, states: list[str], max_code_share: float = 0.15,
               skip_pages: set[int] | None = None) -> None:
    import pdfplumber

    source_id = register_source(conn, "GUIDE_PDF", pdf)
    doc_key = f"GUIDE:{key}"
    conn.execute("DELETE FROM chunks WHERE doc_key=?", (doc_key,))
    conn.execute("DELETE FROM documents WHERE doc_key=?", (doc_key,))
    conn.execute(
        """INSERT INTO documents(doc_key, doc_type, doc_id, version, display_id, title, status,
               effective_date, is_national, url, source_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (doc_key, "GUIDE", key, normalize_date(effective), key, title, "current", normalize_date(effective),
         int(national), url, source_id),
    )
    kept = skipped = 0
    with pdfplumber.open(pdf) as doc:
        for i, page in enumerate(doc.pages, start=1):
            if skip_pages and i in skip_pages:
                skipped += 1
                continue
            text = html_to_text(page.extract_text() or "")
            text = re.sub(r"(?m)^\s*\d+\s*$", "", text).strip()     # bare page numbers
            if len(text.split()) < 15:
                continue
            if len(re.findall(r"\.{5,}", text)) >= 5:    # table of contents: dot leaders, no content
                skipped += 1
                continue
            if code_share(text) > max_code_share:
                skipped += 1
                continue
            conn.execute("INSERT INTO doc_sections VALUES (?,?,?,?)", (doc_key, i, f"Page {i}", text))
            kept += 1
    for st in states:
        conn.execute("INSERT OR IGNORE INTO doc_states VALUES (?,?,?)", (doc_key, st.upper(), ""))
    conn.commit()
    log(f"{doc_key}: {kept} pages loaded, {skipped} code-table/appendix pages skipped")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pdf", required=True, type=Path)
    ap.add_argument("--key", required=True, help="short id, e.g. OPD or WISER")
    ap.add_argument("--title", required=True)
    ap.add_argument("--effective", help="guide date, e.g. 2026-03-02")
    ap.add_argument("--url")
    ap.add_argument("--states", default="", help="comma list if the guide is state-limited (WISeR)")
    ap.add_argument("--skip-pages", default="", help="code-list appendices, e.g. 35-50 (already in pa_codes)")
    ap.add_argument("--db", type=Path)
    args = ap.parse_args(argv)
    states = [s.strip() for s in args.states.split(",") if s.strip()]
    conn = connect(args.db) if args.db else connect()
    skip: set[int] = set()
    for part in filter(None, args.skip_pages.split(",")):
        a, _, b = part.partition("-")
        skip.update(range(int(a), int(b or a) + 1))
    load_guide(conn, args.pdf, args.key, args.title, args.effective, args.url, national=not states, states=states,
               skip_pages=skip)


if __name__ == "__main__":
    main()
