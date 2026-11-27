"""Shared fixtures: a small knowledge base built from the coverage_kb test
fixtures (synthetic, CMS-shaped) and a Redis connection on a scratch DB."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ENGINE))

from coverage_kb import build_index, common, load_guides, load_mcd  # noqa: E402
from coverage_kb.tests import fixtures  # noqa: E402


@pytest.fixture(scope="session")
def kb(tmp_path_factory):
    root = tmp_path_factory.mktemp("cms")
    raw = root / "raw"
    raw.mkdir()
    db, chroma = root / "coverage.db", root / "chroma"
    zips = [fixtures.make_lcd_zip(raw / "lcd.zip"), fixtures.make_article_zip(raw / "art.zip"),
            fixtures.make_ncd_zip(raw / "ncd.zip")]
    load_mcd.main(["load", "--zip", *map(str, zips), "--db", str(db)])
    load_guides.main(["--pdf", str(fixtures.make_guide_pdf(raw / "opd_guide.pdf")), "--key", "OPD",
                      "--title", "OPD Operational Guide", "--effective", "2026-03-02", "--db", str(db)])
    conn = common.connect(db)
    rows = [  # program, code, role, category, policy_refs, start, end, page
        ("OPD", "64493", "primary", "Facet Joint Interventions", "", "2023-07-01", "", 37),
        ("OPD", "64490", "primary", "Facet Joint Interventions", "", "2023-07-01", "", 37),
        ("OPD", "64492", "primary", "Facet Joint Interventions", "", "2023-07-01", "2024-08-16", 38),
        ("OPD", "00103", "associated", "Blepharoplasty", "", "2020-07-01", "", 39),
        ("OPD", "15823", "primary", "Blepharoplasty", "", "2020-07-01", "", 35),
        ("WISER", "64999", "primary", "Test Nerve Stimulator (NCD 160.99)", "NCD 160.99", "2026-01-15", "", 43),
    ]
    conn.executemany("""INSERT INTO pa_codes(program_id, code, code_role, service_category, policy_refs,
                        effective_start, effective_end, source_page) VALUES (?,?,?,?,?,?,?,?)""", rows)
    conn.execute("""INSERT INTO pa_service_categories(program_id, category, effective_start)
                    SELECT program_id, service_category, MIN(effective_start) FROM pa_codes
                    WHERE code_role='primary' GROUP BY 1, 2""")
    conn.commit()
    build_index.main(["--embedder", "hash", "--db", str(db), "--chroma-dir", str(chroma)])
    return {"db": db, "chroma": chroma}


@pytest.fixture()
def redis_client():
    redis = pytest.importorskip("redis")
    client = redis.Redis.from_url(os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15"), decode_responses=True)
    try:
        client.ping()
    except redis.RedisError:
        pytest.skip("Redis not available (set TEST_REDIS_URL)")
    client.flushdb()
    yield client
    client.flushdb()
