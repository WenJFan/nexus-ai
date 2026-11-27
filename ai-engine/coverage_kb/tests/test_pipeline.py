"""End-to-end test on synthetic data: load MCD ZIPs, PA list, guide PDF;
build indexes with the hash embedder; run lookups and searches.

Run from Nexus-AI/ai-engine:  python -m pytest coverage_kb/tests -q
"""
from __future__ import annotations

import csv

import pytest

from coverage_kb import build_index, common, load_guides, load_mcd, pa_codes
from coverage_kb.search import CoverageSearch, fts_query
from coverage_kb.tests import fixtures


@pytest.fixture()
def env(tmp_path, monkeypatch):
    raw = tmp_path / "cms" / "raw"
    raw.mkdir(parents=True)
    monkeypatch.setattr(pa_codes, "REVIEW_DIR", tmp_path / "cms" / "review")
    paths = {
        "db": tmp_path / "cms" / "coverage.db",
        "chroma": tmp_path / "cms" / "chroma",
        "lcd": fixtures.make_lcd_zip(raw / "current_lcd.zip"),
        "art": fixtures.make_article_zip(raw / "current_article.zip"),
        "ncd": fixtures.make_ncd_zip(raw / "ncd.zip"),
        "pa_pdf": fixtures.make_pa_pdf(raw / "opd_list.pdf"),
        "guide": fixtures.make_guide_pdf(raw / "opd_guide.pdf"),
    }
    return paths


def _load_all(env, extra=()):
    load_mcd.main(["load", "--zip", str(env["lcd"]), str(env["art"]), str(env["ncd"]), "--db", str(env["db"]), *extra])


def test_mcd_load(env):
    _load_all(env, ["--with-icd10"])
    conn = common.connect(env["db"])
    docs = {r["doc_key"]: dict(r) for r in conn.execute("SELECT * FROM documents")}
    assert set(docs) == {"LCD:L38765", "LCD:L39000", "ART:A58405", "NCD:160.99"}
    # latest version wins, dates normalized, URL built from the system id
    assert docs["LCD:L38765"]["version"] == "3"
    assert docs["LCD:L38765"]["effective_date"] == "2025-11-01"
    assert docs["LCD:L38765"]["url"].endswith("lcdid=38765")
    assert docs["NCD:160.99"]["is_national"] == 1
    # HTML -> text keeps list items
    ind = conn.execute("SELECT text FROM doc_sections WHERE doc_key='LCD:L38765' AND ord=0").fetchone()[0]
    assert "- A second confirmatory block" in ind and "<" not in ind
    # states via contractor jurisdiction
    states = {r[0] for r in conn.execute("SELECT state FROM doc_states WHERE doc_key='LCD:L38765'")}
    assert states == {"OH"}
    # codes stored without AMA descriptions by default
    codes = conn.execute("SELECT code, description FROM doc_codes WHERE code_system='HCPCS'").fetchall()
    assert {c[0] for c in codes} == {"64490", "64493", "64633"} and all(c[1] is None for c in codes)
    assert conn.execute("SELECT COUNT(*) FROM doc_codes WHERE code_system='ICD10_COVERED'").fetchone()[0] == 1
    # LCD <-> Article links resolve through the view
    linked = conn.execute("SELECT related_doc_key FROM v_doc_links WHERE doc_key='LCD:L38765'").fetchone()[0]
    assert linked == "ART:A58405"
    assert conn.execute("SELECT value FROM meta WHERE key='mcd_lcd_data_as_of'").fetchone()[0] == "2026-11-08"


def test_reload_is_idempotent(env):
    _load_all(env)
    _load_all(env)
    conn = common.connect(env["db"])
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 3


def test_pa_codes_extract_review_load_lookup(env, tmp_path):
    pa_codes.main(["extract", "--program", "OPD", "--pdf", str(env["pa_pdf"]), "--role", "primary"])
    review = pa_codes.REVIEW_DIR / "pa_codes_OPD.csv"
    rows = list(csv.DictReader(open(review, encoding="utf-8-sig")))
    got = {r["code"]: r["service_category"] for r in rows}
    assert got == {"64490": "Facet Joint Interventions", "64493": "Facet Joint Interventions",
                   "15820": "Blepharoplasty, Blepharoptosis Repair, and Brow Ptosis Repair",
                   "67904": "Blepharoplasty, Blepharoptosis Repair, and Brow Ptosis Repair",
                   "J0585": "Botulinum Toxin Injection"}      # footnote codes 64492/64495 are not picked up
    # simulate the human review: drop one row
    for r in rows:
        if r["code"] == "67904":
            r["keep"] = "n"
    with open(review, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=pa_codes.REVIEW_COLS)
        w.writeheader()
        w.writerows(rows)
    pa_codes.main(["load", "--program", "OPD", "--db", str(env["db"])])
    conn = common.connect(env["db"])
    assert conn.execute("SELECT COUNT(*) FROM pa_codes WHERE program_id='OPD'").fetchone()[0] == 4
    hit = pa_codes.lookup(conn, "64493", state="OH")
    assert hit[0]["program_id"] == "OPD" and hit[0]["applies_in_state"] is True and hit[0]["in_effect"]
    assert pa_codes.lookup(conn, "67904") == []
    # WISeR is state-limited: unknown without a state, false outside the model states
    conn.execute("INSERT INTO pa_codes(program_id, code, code_role) VALUES ('WISER','64561','primary')")
    assert pa_codes.lookup(conn, "64561")[0]["applies_in_state"] is None
    assert pa_codes.lookup(conn, "64561", state="NY")[0]["applies_in_state"] is False
    assert pa_codes.lookup(conn, "64561", state="oh")[0]["applies_in_state"] is True


def test_guide_and_index_and_search(env):
    _load_all(env)
    load_guides.main(["--pdf", str(env["guide"]), "--key", "OPD", "--title", "OPD Operational Guide",
                      "--effective", "2026-03-02", "--db", str(env["db"])])
    conn = common.connect(env["db"])
    pages = [r[0] for r in conn.execute("SELECT section FROM doc_sections WHERE doc_key='GUIDE:OPD'")]
    assert pages == ["Page 1"]        # the code-table page is skipped

    build_index.main(["--embedder", "hash", "--db", str(env["db"]), "--chroma-dir", str(env["chroma"]),
                      "--batch-size", "2"])
    n_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert n_chunks == conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] > 0

    s = CoverageSearch(env["db"], env["chroma"])
    assert s.collection.count() == n_chunks
    # exact code -> billing article via BM25
    top = s.search("64493", k=3)
    assert top[0]["doc_key"] == "ART:A58405" and top[0]["in_keyword"]
    # paraphrase -> documentation requirements of the facet LCD
    top = s.search("what records are needed before a medial branch block", k=3, state="OH")
    assert "LCD:L38765" in {h["doc_key"] for h in top}
    # state filter: the capsule LCD applies only in Pennsylvania (via its MAC); NCDs are national
    keys_pa = {h["doc_key"] for h in s.search("capsule endoscopy bleeding", k=5, state="OH")}
    assert "LCD:L39000" not in keys_pa
    keys_pa = {h["doc_key"] for h in s.search("capsule endoscopy bleeding", k=5, state="PA")}
    assert "LCD:L39000" in keys_pa
    keys_nat = {h["doc_key"] for h in s.search("implanted stimulator trial relief", k=5, state="TX")}
    assert "NCD:160.99" in keys_nat


def test_chunker_limits():
    text = "\n\n".join(" ".join(f"w{i}_{j}" for j in range(90)) for i in range(6))
    chunks = common.chunk_text(text, max_words=200, overlap=30)
    assert all(len(c.split()) <= 200 for c in chunks)
    assert len(chunks) >= 3
    long_sentence = " ".join(["code"] * 1000)
    assert all(len(c.split()) <= 200 for c in common.chunk_text(long_sentence, 200, 30))


def test_fts_query_is_safe():
    assert fts_query('does "64493" need PA? (OH)') == '"64493" OR "PA" OR "OH"'
    assert fts_query("the of and") == ""


def test_pa_codes_wiser_layout(tmp_path):
    rows = pa_codes.extract(fixtures.make_wiser_pdf(tmp_path / "w.pdf"), "WISER", "primary", None)
    got = {r["code"]: (r["service_category"], r["policy_refs"]) for r in rows}
    assert got == {
        "29877": ("Arthroscopic Lavage and Arthroscopic Debridement for the Osteoarthritic Knee (NCD 150.9)",
                  "NCD 150.9"),
        "64561": ("Sacral Nerve Stimulation for Urinary Incontinence (NCD 230.18)", "NCD 230.18"),
        "15271": ("Application of Bioengineered Skin Substitutes to Lower Extremity Chronic Non-Healing Wounds "
                  "(LCD L35041) and Wound Application of CTPs, Lower Extremities (LCD L36690)",
                  "LCD L35041; LCD L36690"),
    }


def test_pa_codes_opd_appendix_b(tmp_path):
    rows = pa_codes.extract(fixtures.make_opd_appendix_b_pdf(tmp_path / "b.pdf"), "OPD", "associated", None)
    bleph = "Blepharoplasty, Blepharoptosis Repair, and Brow Ptosis Repair"
    assert {r["code"]: r["service_category"] for r in rows} == {
        "00103": bleph, "15820": bleph, "67875": bleph, "77003": "Facet Joint Interventions"}


def test_lookup_respects_end_date(env):
    conn = common.connect(env["db"])
    conn.execute("INSERT INTO pa_codes(program_id, code, code_role, effective_start, effective_end) "
                 "VALUES ('OPD','64492','primary','2023-07-01','2024-08-16')")
    assert pa_codes.lookup(conn, "64492", on_date="2024-01-01")[0]["in_effect"] is True
    assert pa_codes.lookup(conn, "64492", on_date="2025-01-01")[0]["in_effect"] is False


def test_search_caps_chunks_per_document(env):
    _load_all(env)
    build_index.main(["--embedder", "hash", "--db", str(env["db"]), "--chroma-dir", str(env["chroma"]),
                      "--chunk-words", "12", "--overlap", "0"])
    s = CoverageSearch(env["db"], env["chroma"])
    hits = s.search("facet joint block pain record documentation", k=10, max_per_doc=1)
    keys = [h["doc_key"] for h in hits]
    assert len(keys) == len(set(keys))


def test_focus_rereads_the_top_document(env):
    _load_all(env)
    build_index.main(["--embedder", "hash", "--db", str(env["db"]), "--chroma-dir", str(env["chroma"]),
                      "--chunk-words", "12", "--overlap", "0"])
    s = CoverageSearch(env["db"], env["chroma"])
    q = "facet joint block pain record documentation"
    hits = s.search(q, k=4, max_per_doc=1)
    top_doc = hits[0]["doc_key"]
    focused = s.focus(q, hits, k=4, top_docs=1, per_doc=3)
    from_top = [h for h in focused if h["doc_key"] == top_doc]
    n_top_chunks = s.conn.execute("SELECT COUNT(*) FROM chunks WHERE doc_key=?", (top_doc,)).fetchone()[0]
    assert len(from_top) == min(3, n_top_chunks) > 1          # more than max_per_doc=1 from the top doc
    assert focused[:len(from_top)] == from_top                 # and they come first
    assert len({h["chunk_id"] for h in focused}) == len(focused) <= 4 + 3
    assert {h["doc_key"] for h in hits[1:]} - {top_doc} <= {h["doc_key"] for h in focused}
