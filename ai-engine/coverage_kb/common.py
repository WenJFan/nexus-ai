"""Shared helpers: paths, database setup, text cleaning, chunking."""
from __future__ import annotations

import csv
import hashlib
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
ROOT = PKG_DIR.parents[1]                      # .../Nexus-AI
# NEXUS_DATA_DIR lets Docker mount the data somewhere else (e.g. /data/cms).
CMS_DIR = Path(os.environ["NEXUS_DATA_DIR"]) if os.environ.get("NEXUS_DATA_DIR") else ROOT / "data" / "cms"
RAW_DIR = CMS_DIR / "raw"                      # downloaded CMS files (git-ignored)
REVIEW_DIR = CMS_DIR / "review"                # extracted code lists for human review
DB_PATH = CMS_DIR / "coverage.db"
CHROMA_DIR = CMS_DIR / "chroma"

# Large HTML fields in the MCD CSVs exceed the csv module default.
# sys.maxsize overflows a C long on Windows, so use 2**31 - 1.
csv.field_size_limit(2**31 - 1)

MCD_VIEW_URL = {
    "LCD": "https://www.cms.gov/medicare-coverage-database/view/lcd.aspx?lcdid={id}",
    "ARTICLE": "https://www.cms.gov/medicare-coverage-database/view/article.aspx?articleid={id}",
    "NCD": "https://www.cms.gov/medicare-coverage-database/view/ncd.aspx?ncdid={id}",
}

# Program facts stated on CMS pages. Code lists come from pa_codes.py, not here.
OPD_URL = ("https://www.cms.gov/data-research/monitoring-programs/medicare-fee-service-compliance-programs/"
           "prior-authorization-pre-claim-review-initiatives/prior-authorization-certain-hospital-outpatient-department-opd-services")
WISER_URL = "https://www.cms.gov/files/document/wiser-provider-supplier-guide.pdf"

PA_PROGRAMS = [
    {
        "program_id": "OPD",
        "name": "Prior Authorization for Certain Hospital Outpatient Department (OPD) Services",
        "scope": "national",
        "settings": "Hospital outpatient department",
        "start_date": "2020-07-01",
        "source_url": OPD_URL,
        "notes": "Nationwide. Only the listed codes require prior authorization.",
        "states": [],
        "categories": [],   # derived from the reviewed code list (pa_codes.py load)
    },
    {
        "program_id": "WISER",
        "name": "Wasteful and Inappropriate Service Reduction (WISeR) Model",
        "scope": "states",
        "settings": "Hospital outpatient department; ambulatory surgical center; physician office; beneficiary home",
        "start_date": "2026-01-15",
        "source_url": WISER_URL,
        "notes": ("Six-year CMS Innovation Center model that started in 2026. Primary codes (Appendix A of the operational guide) "
                  "need prior authorization or pre-payment review in the model states. Codes in the OPD program "
                  "are excluded from WISeR. Medicare Advantage claims are excluded."),
        "states": ["AZ", "NJ", "OH", "OK", "TX", "WA"],
        "categories": [],   # filled from the guide's Appendix A by pa_codes.py
    },
]


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def connect(db_path: Path | str = DB_PATH, readonly: bool = False) -> sqlite3.Connection:
    """Open coverage.db. Loaders create/upgrade the schema; the serving path opens it
    read-only (one connection per thread) so concurrent requests never write."""
    db_path = Path(db_path)
    if readonly:
        if not db_path.exists():
            raise FileNotFoundError(f"{db_path} not found: build it with coverage_kb/build_all.bat")
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript((PKG_DIR / "schema.sql").read_text(encoding="utf-8"))
    _migrate(conn)
    seed_programs(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pa_codes)")}
    if "policy_refs" not in cols:
        conn.execute("ALTER TABLE pa_codes ADD COLUMN policy_refs TEXT NOT NULL DEFAULT ''")


def seed_programs(conn: sqlite3.Connection) -> None:
    for p in PA_PROGRAMS:
        conn.execute(
            """INSERT INTO pa_programs(program_id, name, scope, settings, start_date, source_url, notes)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(program_id) DO UPDATE SET name=excluded.name, scope=excluded.scope,
                 settings=excluded.settings, start_date=excluded.start_date,
                 source_url=excluded.source_url, notes=excluded.notes""",
            (p["program_id"], p["name"], p["scope"], p["settings"], p["start_date"], p["source_url"], p["notes"]),
        )
        for st in p["states"]:
            conn.execute("INSERT OR IGNORE INTO pa_program_states VALUES (?,?)", (p["program_id"], st))
        for cat, start in p["categories"]:
            conn.execute(
                """INSERT INTO pa_service_categories(program_id, category, effective_start, source_url)
                   VALUES (?,?,?,?) ON CONFLICT(program_id, category) DO UPDATE SET
                   effective_start=excluded.effective_start, source_url=excluded.source_url""",
                (p["program_id"], cat, start, p["source_url"]),
            )
    conn.commit()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def register_source(conn: sqlite3.Connection, kind: str, path: Path) -> int:
    digest = sha256_file(path)
    row = conn.execute("SELECT source_id FROM source_files WHERE kind=? AND sha256=?", (kind, digest)).fetchone()
    if row:
        return row["source_id"]
    cur = conn.execute(
        "INSERT INTO source_files(kind, filename, sha256, loaded_at) VALUES (?,?,?,?)",
        (kind, path.name, digest, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    return cur.lastrowid


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------
_BLOCK_TAGS = ("p", "div", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "blockquote")


def html_to_text(value: str | None) -> str:
    """MCD text fields are stored as HTML fragments. Keep paragraph and list structure."""
    if not value:
        return ""
    value = value.replace("\r\n", "\n")
    if "<" in value or "&" in value:
        from bs4 import BeautifulSoup  # local import: only needed for MCD loads

        soup = BeautifulSoup(value, "html.parser")
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for li in soup.find_all("li"):
            li.insert_before("\n- ")
        for tag in soup.find_all(_BLOCK_TAGS):
            tag.insert_after("\n\n")
        for cell in soup.find_all(["td", "th"]):
            cell.insert_after(" | ")
        value = soup.get_text()
    value = value.replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in value.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M", "%m/%d/%Y",
)


def normalize_date(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if not value:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    m = re.match(r"(\d{4}-\d{2}-\d{2})", value)
    return m.group(1) if m else None


_SENT_SPLIT = re.compile(r"(?<=[.;:!?])\s+(?=[A-Z(\"'0-9-])")


def _split_long(unit: str, max_words: int) -> list[str]:
    words = unit.split()
    if len(words) <= max_words:
        return [unit]
    out: list[str] = []
    for sent in _SENT_SPLIT.split(unit):
        sw = sent.split()
        if len(sw) <= max_words:
            out.append(sent)
        else:  # one very long "sentence" (e.g. a code list): hard split
            out.extend(" ".join(sw[i:i + max_words]) for i in range(0, len(sw), max_words))
    return out


def chunk_text(text: str, max_words: int = 220, overlap: int = 40) -> list[str]:
    """Pack paragraphs into chunks of at most ~max_words, carrying `overlap`
    words from the end of the previous chunk so a sentence that straddles a
    boundary is still retrievable."""
    if not text.strip():
        return []
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    units: list[str] = []
    for p in paras:
        units.extend(_split_long(p, max_words))

    chunks: list[str] = []
    cur: list[str] = []
    cur_words = 0
    for u in units:
        n = len(u.split())
        if cur and cur_words + n > max_words:
            chunks.append("\n\n".join(cur))
            tail = " ".join(chunks[-1].split()[-overlap:]) if overlap else ""
            cur, cur_words = ([tail] if tail else []), len(tail.split())
            if cur_words + n > max_words:          # overlap would overflow: drop it
                cur, cur_words = [], 0
        cur.append(u)
        cur_words += n
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


def log(msg: str) -> None:
    # ASCII-only console output: Windows terminals may not be UTF-8.
    print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
