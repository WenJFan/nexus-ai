"""Prior-authorization code lists: PDF -> review CSV -> coverage.db.

CMS publishes these lists only as PDFs, and PDF tables do not extract
cleanly. So this is a two-step process with a human check in the middle:

  1. extract: pull every CPT/HCPCS code from the given pages into
     data/cms/review/pa_codes_<PROGRAM>.csv, with the service category and the
     PDF line it came from.
  2. Open the CSV, fix categories/dates, set keep=n on junk rows.
  3. load: load the reviewed CSV into the pa_codes table.

Usage (from Nexus-AI/ai-engine):
    python -m coverage_kb.pa_codes extract --program OPD --pdf ../data/cms/raw/opd-list.pdf --role primary
    python -m coverage_kb.pa_codes extract --program WISER --pdf ../data/cms/raw/wiser-guide.pdf \
        --pages 30-41 --role primary --append
    python -m coverage_kb.pa_codes load --program OPD
    python -m coverage_kb.pa_codes lookup 64493 --state OH
"""
from __future__ import annotations

import argparse
import csv
from datetime import date
import re
from pathlib import Path

from .common import REVIEW_DIR, connect, log, normalize_date, register_source

# CPT Category I (5 digits), Category II/III (4 digits + F/T/U), HCPCS Level II (letter + 4 digits).
CODE_RE = re.compile(r"(?<![\w/.-])(\d{4}[0-9FTU]|[A-V]\d{4})(?![\w/.-])")
# A code at the start of a table line, optionally followed by a footnote letter ("64561a").
LINE_CODE_RE = re.compile(r"^(\d{4}[0-9FTU]|[A-V]\d{4})[a-z]?(?=\s|$)")
# Category headings used by CMS:
#   OPD guide / list:  "Code (i) Blepharoplasty, Blepharoptosis Repair, and Brow Ptosis Repair1"
#   WISeR guide:       "Table A2. Induced Lesions of Nerve Tracts (NCD 160.1)"
OPD_HEADING_RE = re.compile(r"^Code\s+(?:\([ivx]+\)\s*)?(?!Code\b|[Dd]escription\b)([A-Z].+)$")
DATE_LINE_RE = re.compile(r"^(January|February|March|April|May|June|July|August|September|October|November|"
                          r"December)\s+\d{1,2},\s+\d{4}$")
WISER_HEADING_RE = re.compile(r"^Table\s+[A-Z]\d+\.\s*(.+)$")
# Column-header lines; the line right before one of these names the category (OPD Appendix B).
TABLE_HEADER_RE = re.compile(r"(?i)^(hcpcs\s+hcpcs description|code\s+code description|"
                             r"associated code\s+associated code description)")
REVIEW_COLS = ["keep", "program_id", "code", "code_role", "service_category", "policy_refs", "effective_start",
               "effective_end", "source_file", "source_page", "pdf_text"]


def _parse_pages(spec: str | None, n_pages: int) -> list[int]:
    if not spec:
        return list(range(1, n_pages + 1))
    pages: list[int] = []
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            pages.extend(range(int(a), int(b) + 1))
        else:
            pages.append(int(part))
    return [p for p in pages if 1 <= p <= n_pages]


def policy_refs(heading: str) -> str:
    """'Cervical Fusion (LCD L39741, L39758, and L39793)' -> 'LCD L39741; LCD L39758; LCD L39793'."""
    refs = [f"NCD {n}" for n in re.findall(r"\bNCD\s+(\d+(?:\.\d+)*)", heading)]
    refs += [f"LCD {n}" for n in re.findall(r"\b(L\d{5})\b", heading)]
    return "; ".join(dict.fromkeys(refs))


def _clean_heading(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"(?<=[A-Za-z)])\s?\d{1,2}$", "", text).strip()   # trailing footnote number


def extract(pdf_path: Path, program: str, role: str, pages_spec: str | None,
            default_category: str = "", effective_start: str = "") -> list[dict]:
    """Read the PDF line by line. A line that starts with a code is a code row;
    headings in CMS's two layouts set the current service category."""
    import pdfplumber

    rows: list[dict] = []
    seen: set[str] = set()
    category = default_category
    pending: str | None = None        # a heading wrapped onto the next line ("... (NCD" / "150.9)")
    with pdfplumber.open(pdf_path) as pdf:
        for pno in _parse_pages(pages_spec, len(pdf.pages)):
            lines = [ln.strip() for ln in (pdf.pages[pno - 1].extract_text() or "").splitlines() if ln.strip()]
            prev = ""
            for line in lines:
                if pending is not None:
                    pending = pending + " " + line
                    if pending.count("(") <= pending.count(")") or len(pending.split()) > 40:
                        category, pending = _clean_heading(pending), None
                    prev = ""
                    continue
                if DATE_LINE_RE.match(line) or line.isdigit():      # running header / page number
                    continue
                m = OPD_HEADING_RE.match(line) or WISER_HEADING_RE.match(line)
                if m:
                    heading = m.group(1)
                    # WISeR titles end with the governing policy "(NCD ...)"/"(LCD ...)", which may wrap.
                    wrapped = heading.count("(") > heading.count(")") or (
                        m.re is WISER_HEADING_RE and "(" not in heading)
                    if wrapped:
                        pending = heading
                    else:
                        category = _clean_heading(heading)
                    prev = ""          # a heading was just set; the table header that follows must not override it
                    continue
                if TABLE_HEADER_RE.match(line):
                    # OPD Appendix B: the line before the column header names the category.
                    if prev and not LINE_CODE_RE.match(prev) and not prev.endswith(".") \
                            and len(prev.split()) <= 15:
                        category = _clean_heading(prev)
                    prev = line
                    continue
                cm = LINE_CODE_RE.match(line)
                if cm and cm.group(1) not in seen:
                    code = cm.group(1)
                    seen.add(code)
                    rows.append({
                        "keep": "y", "program_id": program, "code": code, "code_role": role,
                        "service_category": category,
                        "policy_refs": policy_refs(category),
                        "effective_start": effective_start, "effective_end": "",
                        "source_file": pdf_path.name, "source_page": pno, "pdf_text": line[:200],
                    })
                prev = line
    return rows


def write_review(rows: list[dict], program: str, append: bool) -> Path:
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    out = REVIEW_DIR / f"pa_codes_{program}.csv"
    existing: list[dict] = []
    if append and out.exists():
        with open(out, newline="", encoding="utf-8-sig") as f:
            existing = list(csv.DictReader(f))
    keys = {(r["code"], r["code_role"]) for r in existing}
    merged = existing + [r for r in rows if (r["code"], r["code_role"]) not in keys]
    # utf-8-sig so Excel opens it correctly.
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=REVIEW_COLS)
        w.writeheader()
        w.writerows(merged)
    return out


def load(program: str, csv_path: Path | None, db: Path | None) -> None:
    csv_path = csv_path or REVIEW_DIR / f"pa_codes_{program}.csv"
    conn = connect(db) if db else connect()
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r.get("keep", "y").strip().lower() in ("y", "yes", "1")]
    bad = [r["code"] for r in rows if not CODE_RE.fullmatch(r["code"].strip().upper())]
    if bad:
        raise SystemExit(f"Not valid CPT/HCPCS codes (fix or set keep=n): {bad[:20]}")
    sources: dict[str, int] = {}
    conn.execute("DELETE FROM pa_codes WHERE program_id=?", (program,))
    for r in rows:
        src = r.get("source_file", "")
        if src and src not in sources:
            raw = csv_path.parents[1] / "raw" / src
            sources[src] = register_source(conn, "PA_LIST", raw) if raw.exists() else None
        conn.execute(
            """INSERT OR REPLACE INTO pa_codes(program_id, code, code_role, service_category, policy_refs,
                   effective_start, effective_end, source_id, source_page) VALUES (?,?,?,?,?,?,?,?,?)""",
            (program, r["code"].strip().upper(), r["code_role"].strip() or "primary",
             r.get("service_category", "").strip(), r.get("policy_refs", "").strip(), normalize_date(r.get("effective_start")) or "",
             normalize_date(r.get("effective_end")) or "", sources.get(src), int(r["source_page"] or 0) or None),
        )
    # Keep the category table in sync with what the reviewed list contains.
    conn.execute("DELETE FROM pa_service_categories WHERE program_id=?", (program,))
    conn.execute("""INSERT INTO pa_service_categories(program_id, category, effective_start, source_url)
                    SELECT c.program_id, c.service_category, MIN(NULLIF(c.effective_start, '')), p.source_url
                    FROM pa_codes c JOIN pa_programs p USING (program_id)
                    WHERE c.program_id=? AND c.code_role='primary' AND c.service_category<>''
                    GROUP BY c.service_category""", (program,))
    conn.commit()
    n = conn.execute("SELECT code_role, COUNT(*) FROM pa_codes WHERE program_id=? GROUP BY code_role",
                     (program,)).fetchall()
    log(f"{program}: loaded " + ", ".join(f"{c} {role}" for role, c in n))


def lookup(conn, code: str, state: str | None = None, on_date: str | None = None) -> list[dict]:
    """Which programs require prior authorization for `code` (optionally in a state, on a date)."""
    sql = """
        SELECT c.program_id, p.name, p.scope, c.code_role, c.service_category, c.policy_refs, c.effective_start,
               c.effective_end, p.source_url, c.source_page,
               (SELECT group_concat(state, ',') FROM pa_program_states s WHERE s.program_id = p.program_id) AS states
        FROM pa_codes c JOIN pa_programs p USING (program_id)
        WHERE c.code = ?"""
    out = []
    for r in conn.execute(sql, (code.upper(),)).fetchall():
        d = dict(r)
        states = d["states"].split(",") if d["states"] else []
        if d["scope"] == "national":
            d["applies_in_state"] = True
        else:  # state-limited program: unknown until the caller gives a state
            d["applies_in_state"] = None if state is None else state.upper() in states
        on = on_date or date.today().isoformat()
        start, end = d["effective_start"] or "", d["effective_end"] or ""
        d["checked_date"] = on
        d["in_effect"] = (not start or start <= on) and (not end or on < end)
        out.append(d)
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract")
    e.add_argument("--program", required=True, choices=["OPD", "WISER"])
    e.add_argument("--pdf", required=True, type=Path)
    e.add_argument("--pages", help="e.g. 30-41 or 5,7,9 (1-based; default all)")
    e.add_argument("--role", default="primary", choices=["primary", "associated"])
    e.add_argument("--category", default="", help="category to use until a heading is found")
    e.add_argument("--effective-start", default="")
    e.add_argument("--append", action="store_true", help="add to the existing review CSV")
    lo = sub.add_parser("load")
    lo.add_argument("--program", required=True, choices=["OPD", "WISER"])
    lo.add_argument("--csv", type=Path)
    lo.add_argument("--db", type=Path)
    lk = sub.add_parser("lookup")
    lk.add_argument("code")
    lk.add_argument("--state")
    lk.add_argument("--date")
    lk.add_argument("--db", type=Path)
    args = ap.parse_args(argv)

    if args.cmd == "extract":
        rows = extract(args.pdf, args.program, args.role, args.pages, args.category, args.effective_start)
        out = write_review(rows, args.program, args.append)
        cats = sorted({r["service_category"] for r in rows})
        log(f"{len(rows)} codes from {args.pdf.name} -> {out}")
        log(f"categories found ({len(cats)}): " + "; ".join(c or "(none)" for c in cats))
        log("Review the CSV (fix categories, set keep=n on junk), then run `load`.")
    elif args.cmd == "load":
        load(args.program, args.csv, args.db)
    else:
        conn = connect(args.db) if args.db else connect()
        hits = lookup(conn, args.code, args.state, args.date)
        if not hits:
            log(f"{args.code}: not on any loaded prior-authorization list")
        for h in hits:
            log(f"{args.code}: {h['program_id']} ({h['code_role']}) category='{h['service_category']}' "
                f"policy={h['policy_refs'] or '-'} scope={h['scope']} states={h['states'] or 'all'} applies_in_state={h['applies_in_state']} "
                f"in_effect={h['in_effect']} ({h['effective_start'] or '?'} to {h['effective_end'] or 'now'}) "
                f"source page {h['source_page']}")


if __name__ == "__main__":
    main()
