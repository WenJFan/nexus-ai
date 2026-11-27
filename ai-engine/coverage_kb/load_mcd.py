"""Load Medicare Coverage Database (MCD) downloads into coverage.db.

Download the ZIPs yourself from the MCD Downloads page (you must accept the
AMA/ADA/NUBC license there) and put them in data/cms/raw/:
    Current LCD Data, Current Article Data, Current NCD Data

Usage (from Nexus-AI/ai-engine):
    python -m coverage_kb.load_mcd inspect               # list tables + columns in every ZIP
    python -m coverage_kb.load_mcd load                  # load every MCD ZIP found in data/cms/raw
    python -m coverage_kb.load_mcd load --zip path.zip --with-icd10
"""
from __future__ import annotations

import argparse
import csv
import io
import re
import zipfile
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Callable, Iterable, Iterator

from .common import (MCD_VIEW_URL, RAW_DIR, connect, html_to_text, log, normalize_date,
                     register_source, set_meta)

# Sections that carry coverage rules. Order = display order. Evidence reviews
# and bibliographies are long and rarely answer a "does this need..." question;
# include them with --with-evidence.
LCD_SECTIONS = [
    ("indication", "Coverage Indications, Limitations, and/or Medical Necessity"),
    ("doc_reqs", "Documentation Requirements"),
    ("util_guide", "Utilization Guidelines"),
    ("coding_guidelines", "Coding Guidelines"),
    ("associated_info", "Associated Information"),
]
LCD_EVIDENCE_SECTIONS = [
    ("summary_of_evidence", "Summary of Evidence"),
    ("analysis_of_evidence", "Analysis of Evidence"),
]
ARTICLE_SECTIONS = [
    ("description", "Article Text"),
    ("other_comments", "Other Comments"),
]
# NCD column names (lower-cased); first match wins. Run `inspect` if a load fails.
NCD_COLS = {
    "id": ["ncd_id"],
    "version": ["ncd_vrsn_num", "ncd_version"],
    "section": ["ncd_mnl_sect", "ncd_manual_section"],
    "title": ["ncd_mnl_sect_title", "ncd_title", "title"],
    "effective": ["ncd_efctv_dt", "ncd_effective_date"],
    "end": ["ncd_trmntn_dt", "ncd_termination_date"],
}
NCD_SECTIONS = [
    ("itm_srvc_desc", "Item/Service Description"),
    ("indctn_lmtn", "Indications and Limitations of Coverage"),
    ("xref_txt", "Cross Reference"),
    ("othr_txt", "Other"),
]


# ---------------------------------------------------------------------------
# Reading the (nested) ZIP packages
# ---------------------------------------------------------------------------
def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


class McdPackage:
    """Gives table name -> rows for an MCD download ZIP. The outer ZIP holds an
    Access .mdb plus an inner ZIP of CSVs; CSVs may also sit at the top level."""

    def __init__(self, path: Path):
        self.path = path
        self._files: dict[str, tuple[zipfile.ZipFile, str]] = {}
        self._collect(zipfile.ZipFile(path))

    def _collect(self, zf: zipfile.ZipFile) -> None:
        for name in zf.namelist():
            lower = name.lower()
            if lower.endswith(".csv"):
                self._files[Path(lower).stem] = (zf, name)
            elif lower.endswith(".zip"):
                self._collect(zipfile.ZipFile(io.BytesIO(zf.read(name))))

    @property
    def tables(self) -> list[str]:
        return sorted(self._files)

    def has(self, table: str) -> bool:
        return table in self._files

    def _open(self, table: str) -> io.TextIOWrapper:
        """Stream a CSV (some tables are hundreds of MB). Sniff the encoding from the first 2 MB."""
        zf, name = self._files[table]
        with zf.open(name) as f:
            head = f.read(2 << 20)
        enc = "utf-8-sig"
        try:
            head.decode("utf-8-sig")
        except UnicodeDecodeError as e:
            if e.start < len(head) - 4:   # not just a multi-byte char cut at the 2 MB boundary
                enc = "cp1252"
        return io.TextIOWrapper(zf.open(name), encoding=enc, errors="replace", newline="")

    def rows(self, table: str) -> Iterator[dict[str, str]]:
        if table not in self._files:
            return
        with self._open(table) as f:
            reader = csv.DictReader(f)
            reader.fieldnames = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
            for r in reader:
                yield {k: (v or "").strip() for k, v in r.items() if k}

    def headers(self, table: str) -> list[str]:
        with self._open(table) as f:
            first = next(csv.reader(f), [])
        return [h.strip().lower() for h in first]

    def kind(self) -> str | None:
        if self.has("lcd"):
            return "LCD"
        if self.has("article"):
            return "ARTICLE"
        for t in self.tables:
            if "ncd" in t and "ncd_id" in self.headers(t):
                return "NCD"
        return None


def find_packages(paths: Iterable[Path] | None) -> list[McdPackage]:
    candidates = list(paths) if paths else sorted(RAW_DIR.glob("*.zip"))
    pkgs = []
    for p in candidates:
        try:
            pkg = McdPackage(Path(p))
        except zipfile.BadZipFile:
            log(f"skip (not a zip): {p}")
            continue
        if pkg.kind():
            pkgs.append(pkg)
        else:
            log(f"skip (no LCD/Article/NCD tables): {Path(p).name}")
    return pkgs


# ---------------------------------------------------------------------------
# Shared lookups: contractor -> states
# ---------------------------------------------------------------------------
# MAC jurisdictions use sub-state codes for New York and California.
STATE_ALIAS = {"DN": "NY", "QN": "NY", "UN": "NY", "NF": "CA", "SF": "CA"}


def contractor_states(pkg: McdPackage) -> dict[tuple, list[tuple[str, str]]]:
    """(contractor_id, contractor_type_id, contractor_version) -> [(state, contractor label)]."""
    states = {r["state_id"]: r.get("state_abbrev", "") for r in pkg.rows("state_lookup")}
    names = {}
    for r in pkg.rows("contractor"):
        key = (r["contractor_id"], r["contractor_type_id"], r["contractor_version"])
        label = r.get("contractor_bus_name", "")
        if r.get("contractor_number"):
            label = f"{label} ({r['contractor_number']})"
        names[key] = label
    today = date.today().isoformat()
    out: dict[tuple, list[tuple[str, str]]] = defaultdict(list)
    for r in pkg.rows("contractor_jurisdiction"):
        term = normalize_date(r.get("term_date"))
        if term and term < today:
            continue
        key = (r["contractor_id"], r["contractor_type_id"], r["contractor_version"])
        abbrev = STATE_ALIAS.get(states.get(r["state_id"], ""), states.get(r["state_id"], ""))
        if abbrev:
            out[key].append((abbrev, names.get(key, "")))
    return out


def latest_versions(rows: Iterable[dict], id_col: str, ver_col: str) -> dict[str, dict]:
    best: dict[str, dict] = {}
    for r in rows:
        rid = r.get(id_col, "")
        if not rid:
            continue
        try:
            ver = int(float(r.get(ver_col) or 0))
        except ValueError:
            ver = 0
        if rid not in best or ver > best[rid]["_ver"]:
            r["_ver"] = ver
            best[rid] = r
    return best


def _delete_docs(conn, doc_type: str) -> None:
    conn.execute("DELETE FROM chunks WHERE doc_key IN (SELECT doc_key FROM documents WHERE doc_type=?)", (doc_type,))
    conn.execute("DELETE FROM documents WHERE doc_type=?", (doc_type,))  # cascades to sections/states/codes/links


def _insert_doc(conn, *, doc_key, doc_type, doc_id, version, display_id, title, status,
                effective, end, retired, national, source_id, sections):
    conn.execute(
        """INSERT INTO documents(doc_key, doc_type, doc_id, version, display_id, title, status,
                                 effective_date, end_date, retired_date, is_national, url, source_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (doc_key, doc_type, doc_id, version, display_id, title, status, effective, end, retired,
         int(national), MCD_VIEW_URL[doc_type].format(id=doc_id), source_id),
    )
    ord_ = 0
    for name, text in sections:
        if text and len(text.split()) >= 2:      # skip empty fields and Y/N flags
            conn.execute("INSERT INTO doc_sections VALUES (?,?,?,?)", (doc_key, ord_, name, text))
            ord_ += 1
    return ord_


def _attach_states(conn, pkg, xref_table, id_col, ver_col, keys_by_id, cstates):
    n = 0
    for r in pkg.rows(xref_table):
        key = keys_by_id.get((r.get(id_col), r.get(ver_col)))
        if not key:
            continue
        ckey = (r["contractor_id"], r["contractor_type_id"], r["contractor_version"])
        for state, label in cstates.get(ckey, []):
            cur = conn.execute("INSERT OR IGNORE INTO doc_states VALUES (?,?,?)", (key, state, label))
            n += cur.rowcount
    return n


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------
def _active(rows, include_proposed: bool):
    """status A = in force, P = proposed/draft (not yet in force; its display_id is the draft number)."""
    return (r for r in rows if include_proposed or r.get("status", "A") != "P")


def load_lcds(conn, pkg: McdPackage, with_evidence: bool, include_proposed: bool = False) -> None:
    source_id = register_source(conn, "MCD_LCD", pkg.path)
    _delete_docs(conn, "LCD")
    sections_spec = LCD_SECTIONS + (LCD_EVIDENCE_SECTIONS if with_evidence else [])
    lcds = latest_versions(_active(pkg.rows("lcd"), include_proposed), "lcd_id", "lcd_version")
    keys: dict[tuple, str] = {}
    n_sec = 0
    for lcd_id, r in lcds.items():
        display = f"L{lcd_id}" if r.get("status") != "P" else f"DL{r.get('display_id') or lcd_id}"
        key = f"LCD:{display}"
        keys[(lcd_id, r["lcd_version"])] = key
        n_sec += _insert_doc(
            conn, doc_key=key, doc_type="LCD", doc_id=lcd_id, version=r["lcd_version"], display_id=display,
            title=r.get("title", ""), status=r.get("status"),
            effective=normalize_date(r.get("rev_eff_date")) or normalize_date(r.get("orig_det_eff_date")),
            end=normalize_date(r.get("rev_end_date")), retired=normalize_date(r.get("date_retired")),
            national=False, source_id=source_id,
            sections=[(label, html_to_text(r.get(col))) for col, label in sections_spec],
        )
    n_states = _attach_states(conn, pkg, "lcd_x_contractor", "lcd_id", "lcd_version", keys, contractor_states(pkg))
    n_links = 0
    for r in pkg.rows("lcd_related_documents"):
        key = keys.get((r.get("lcd_id"), r.get("lcd_version")))
        if key and r.get("r_article_id"):
            n_links += conn.execute("INSERT OR IGNORE INTO doc_links VALUES (?,?,?)",
                                    (key, "ARTICLE", r["r_article_id"])).rowcount
    log(f"LCD: {len(lcds)} documents, {n_sec} sections, {n_states} doc-state rows, {n_links} article links")


def load_articles(conn, pkg: McdPackage, with_icd10: bool, keep_descriptions: bool,
                  include_proposed: bool = False, with_comment_responses: bool = False) -> None:
    source_id = register_source(conn, "MCD_ARTICLE", pkg.path)
    _delete_docs(conn, "ARTICLE")
    # "Response to Comments" articles answer public comments on a draft LCD; they are long and
    # rarely state a rule, so they are skipped unless --with-comment-responses.
    skip_types = set() if with_comment_responses else {
        r["article_type_id"] for r in pkg.rows("article_type_lookup") if "response to comment" in r["description"].lower()}
    arts = latest_versions((r for r in _active(pkg.rows("article"), include_proposed)
                            if r.get("article_type") not in skip_types), "article_id", "article_version")
    keys: dict[tuple, str] = {}
    for art_id, r in arts.items():
        display = f"A{art_id}" if r.get("status") != "P" else f"DA{r.get('display_id') or art_id}"
        r["_display"] = display
        keys[(art_id, r["article_version"])] = f"ART:{display}"

    # Code groups: paragraph text + code numbers become a retrievable section.
    group_par: dict[tuple, str] = {}
    for r in pkg.rows("article_x_hcpc_code_group"):
        k = keys.get((r.get("article_id"), r.get("article_version")))
        if k:
            group_par[(k, r.get("hcpc_code_group", ""))] = html_to_text(r.get("paragraph"))
    group_codes: dict[tuple, list[str]] = defaultdict(list)
    code_rows = []
    for r in pkg.rows("article_x_hcpc_code"):
        k = keys.get((r.get("article_id"), r.get("article_version")))
        code = r.get("hcpc_code_id", "").upper()
        if not k or not code:
            continue
        grp = r.get("hcpc_code_group", "")
        group_codes[(k, grp)].append(code)
        desc = (r.get("long_description") or r.get("short_description")) if keep_descriptions else None
        code_rows.append((k, code, "HCPCS", grp, desc))

    groups_by_doc: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    for (k, grp), codes in group_codes.items():
        groups_by_doc[k].append((grp, codes))

    def _grp_sort(item):
        grp = item[0]
        return (0, int(grp)) if grp.isdigit() else (1, grp)

    n_sec = 0
    for art_id, r in arts.items():
        key = keys[(art_id, r["article_version"])]
        sections = [(label, html_to_text(r.get(col))) for col, label in ARTICLE_SECTIONS]
        for grp, codes in sorted(groups_by_doc.get(key, []), key=_grp_sort):
            par = group_par.get((key, grp), "")
            sections.append((f"CPT/HCPCS Codes Group {grp}",
                             (par + "\n\n" if par else "") + "Codes: " + ", ".join(sorted(set(codes)))))
        n_sec += _insert_doc(
            conn, doc_key=key, doc_type="ARTICLE", doc_id=art_id, version=r["article_version"],
            display_id=r["_display"], title=r.get("title", ""), status=r.get("status"),
            effective=normalize_date(r.get("article_eff_date")), end=normalize_date(r.get("article_end_date")),
            retired=normalize_date(r.get("date_retired")), national=False, source_id=source_id, sections=sections,
        )
    conn.executemany("INSERT OR IGNORE INTO doc_codes VALUES (?,?,?,?,?)", code_rows)

    n_icd = 0
    if with_icd10:
        for table, system, grp_col in (("article_x_icd10_covered", "ICD10_COVERED", "icd10_covered_group"),
                                       ("article_x_icd10_noncovered", "ICD10_NONCOVERED", "icd10_noncovered_group")):
            batch = []
            for r in pkg.rows(table):
                k = keys.get((r.get("article_id"), r.get("article_version")))
                if k and r.get("icd10_code_id"):
                    batch.append((k, r["icd10_code_id"].upper(), system, r.get(grp_col, ""),
                                  r.get("description") if keep_descriptions else None))
                if len(batch) >= 50_000:
                    n_icd += len(batch)
                    conn.executemany("INSERT OR IGNORE INTO doc_codes VALUES (?,?,?,?,?)", batch)
                    batch = []
            n_icd += len(batch)
            conn.executemany("INSERT OR IGNORE INTO doc_codes VALUES (?,?,?,?,?)", batch)

    n_states = _attach_states(conn, pkg, "article_x_contractor", "article_id", "article_version", keys,
                              contractor_states(pkg))
    n_links = 0
    for table, ttype, tcol in (("article_related_documents", "LCD", "r_lcd_id"),
                               ("article_related_ncd_documents", "NCD", "r_ncd_id")):
        for r in pkg.rows(table):
            k = keys.get((r.get("article_id"), r.get("article_version")))
            if k and r.get(tcol):
                n_links += conn.execute("INSERT OR IGNORE INTO doc_links VALUES (?,?,?)", (k, ttype, r[tcol])).rowcount
    log(f"ARTICLE: {len(arts)} documents, {n_sec} sections, {len(code_rows)} HCPCS rows, "
        f"{n_icd} ICD-10 rows, {n_states} doc-state rows, {n_links} links")


def _pick(headers: list[str], names: list[str]) -> str | None:
    return next((n for n in names if n in headers), None)


def load_ncds(conn, pkg: McdPackage) -> None:
    table = next(t for t in pkg.tables if "ncd" in t and "ncd_id" in pkg.headers(t))
    headers = pkg.headers(table)
    cols = {k: _pick(headers, v) for k, v in NCD_COLS.items()}
    text_cols = [(c, label) for c, label in NCD_SECTIONS if c in headers]
    if not cols["id"] or not cols["title"] or not text_cols:
        raise SystemExit(f"NCD table '{table}' has unexpected columns; run `inspect` and update NCD_COLS.\n{headers}")
    source_id = register_source(conn, "MCD_NCD", pkg.path)
    _delete_docs(conn, "NCD")
    rows = latest_versions(pkg.rows(table), cols["id"], cols["version"] or cols["id"])
    n_sec = 0
    for ncd_id, r in rows.items():
        sect = r.get(cols["section"] or "", "") if cols["section"] else ""
        display = sect or ncd_id
        n_sec += _insert_doc(
            conn, doc_key=f"NCD:{display}", doc_type="NCD", doc_id=ncd_id,
            version=r.get(cols["version"] or "", ""), display_id=display, title=r.get(cols["title"], ""),
            status=None, effective=normalize_date(r.get(cols["effective"] or "")),
            end=normalize_date(r.get(cols["end"] or "")), retired=None, national=True, source_id=source_id,
            sections=[(label, html_to_text(r.get(c))) for c, label in text_cols],
        )
    log(f"NCD: {len(rows)} documents from table '{table}', {n_sec} sections")


def _data_as_of(pkg: McdPackage) -> str | None:
    """Read the 'data as of' date from the package's readme, if present."""
    with zipfile.ZipFile(pkg.path) as zf:
        for name in zf.namelist():
            if name.lower().endswith(".txt"):
                text = _decode(zf.read(name))
                m = re.search(r"(?i)data\s+as\s+of[^0-9]*([0-9]{1,2}/[0-9]{1,2}/[0-9]{4})", text)
                if m:
                    return normalize_date(m.group(1))
        # The readme does not always say; fall back to the build date of the CSV/MDB inside.
        stamps = [i.date_time for i in zf.infolist() if i.filename.lower().endswith((".zip", ".mdb", ".csv"))]
        if stamps:
            y, mo, d = max(stamps)[:3]
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["inspect", "load"])
    ap.add_argument("--zip", nargs="*", type=Path, help="MCD ZIP files (default: every ZIP in data/cms/raw)")
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--with-icd10", action="store_true", help="also load covered/non-covered ICD-10 lists (large)")
    ap.add_argument("--with-evidence", action="store_true", help="also index LCD evidence summaries")
    ap.add_argument("--with-comment-responses", action="store_true", help="also load Response to Comments articles")
    ap.add_argument("--include-proposed", action="store_true", help="also load proposed (draft) LCDs/Articles")
    ap.add_argument("--keep-descriptions", action="store_true",
                    help="store CPT/ICD descriptions (AMA licensed: keep the DB private)")
    args = ap.parse_args(argv)

    pkgs = find_packages(args.zip)
    if not pkgs:
        raise SystemExit(f"No MCD ZIPs found. Put the downloads in {RAW_DIR}")

    if args.command == "inspect":
        for pkg in pkgs:
            log(f"\n== {pkg.path.name}  kind={pkg.kind()}  data_as_of={_data_as_of(pkg)}")
            for t in pkg.tables:
                log(f"  {t}: {', '.join(pkg.headers(t))}")
        return

    conn = connect(args.db) if args.db else connect()
    for pkg in pkgs:
        kind = pkg.kind()
        log(f"Loading {pkg.path.name} ({kind}) ...")
        if kind == "LCD":
            load_lcds(conn, pkg, args.with_evidence, args.include_proposed)
        elif kind == "ARTICLE":
            load_articles(conn, pkg, args.with_icd10, args.keep_descriptions, args.include_proposed,
                          args.with_comment_responses)
        elif kind == "NCD":
            load_ncds(conn, pkg)
        as_of = _data_as_of(pkg)
        if as_of:
            set_meta(conn, f"mcd_{kind.lower()}_data_as_of", as_of)
        conn.commit()
    log("Done.")


if __name__ == "__main__":
    main()
