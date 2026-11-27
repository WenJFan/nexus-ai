-- Coverage knowledge base for the Medicare prior-authorization assistant.
-- One SQLite file (data/cms/coverage.db). Loaders are idempotent: they replace
-- the rows they own instead of appending.

PRAGMA foreign_keys = ON;

-- Key/value facts about the loaded data (e.g. MCD "data as of" date).
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Every raw file that was loaded, so each answer can say where it came from.
CREATE TABLE IF NOT EXISTS source_files (
    source_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,          -- MCD_LCD | MCD_ARTICLE | MCD_NCD | PA_LIST | GUIDE_PDF
    filename   TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    loaded_at  TEXT NOT NULL,
    UNIQUE (kind, sha256)
);

-- ---------------------------------------------------------------------------
-- Policy documents (NCDs, LCDs, billing & coding Articles, program guides)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS documents (
    doc_key        TEXT PRIMARY KEY,   -- LCD:L33456 | ART:A56789 | NCD:150.9 | GUIDE:OPD
    doc_type       TEXT NOT NULL,      -- LCD | ARTICLE | NCD | GUIDE
    doc_id         TEXT NOT NULL,      -- CMS system id (lcd_id, article_id, ncd_id) or guide name
    version        TEXT,
    display_id     TEXT,               -- L33456 / A56789 / 150.9
    title          TEXT NOT NULL,
    status         TEXT,
    effective_date TEXT,               -- ISO yyyy-mm-dd (revision effective date)
    end_date       TEXT,
    retired_date   TEXT,
    is_national    INTEGER NOT NULL DEFAULT 0,
    url            TEXT,
    source_id      INTEGER REFERENCES source_files(source_id)
);
CREATE INDEX IF NOT EXISTS idx_documents_type_id ON documents(doc_type, doc_id);

-- Text sections of a document, before chunking.
CREATE TABLE IF NOT EXISTS doc_sections (
    doc_key  TEXT NOT NULL REFERENCES documents(doc_key) ON DELETE CASCADE,
    ord      INTEGER NOT NULL,
    section  TEXT NOT NULL,
    text     TEXT NOT NULL,
    PRIMARY KEY (doc_key, ord)
);

-- Which states (and which MAC) a local document applies to.
CREATE TABLE IF NOT EXISTS doc_states (
    doc_key    TEXT NOT NULL REFERENCES documents(doc_key) ON DELETE CASCADE,
    state      TEXT NOT NULL,          -- two-letter abbreviation
    contractor TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (doc_key, state, contractor)
);
CREATE INDEX IF NOT EXISTS idx_doc_states_state ON doc_states(state);

-- Codes listed in a document. Code numbers only: CPT descriptors are AMA
-- copyrighted, so descriptions are not stored unless --keep-descriptions.
CREATE TABLE IF NOT EXISTS doc_codes (
    doc_key     TEXT NOT NULL REFERENCES documents(doc_key) ON DELETE CASCADE,
    code        TEXT NOT NULL,
    code_system TEXT NOT NULL,         -- HCPCS | ICD10_COVERED | ICD10_NONCOVERED
    code_group  TEXT NOT NULL DEFAULT '',
    description TEXT,
    PRIMARY KEY (doc_key, code, code_system, code_group)
);
CREATE INDEX IF NOT EXISTS idx_doc_codes_code ON doc_codes(code);

-- Links between documents (LCD <-> Article, Article -> NCD), stored with the
-- target's CMS system id; resolve through documents(doc_type, doc_id).
CREATE TABLE IF NOT EXISTS doc_links (
    doc_key     TEXT NOT NULL REFERENCES documents(doc_key) ON DELETE CASCADE,
    target_type TEXT NOT NULL,         -- LCD | ARTICLE | NCD
    target_id   TEXT NOT NULL,
    PRIMARY KEY (doc_key, target_type, target_id)
);

CREATE VIEW IF NOT EXISTS v_doc_links AS
SELECT l.doc_key, d.doc_key AS related_doc_key, d.display_id, d.title
FROM doc_links l
JOIN documents d ON d.doc_type = l.target_type AND d.doc_id = l.target_id;

-- ---------------------------------------------------------------------------
-- Prior-authorization programs and their code lists
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pa_programs (
    program_id  TEXT PRIMARY KEY,      -- OPD | WISER
    name        TEXT NOT NULL,
    scope       TEXT NOT NULL,         -- national | states
    settings    TEXT,                  -- where the requirement applies
    start_date  TEXT,
    source_url  TEXT,
    notes       TEXT
);

CREATE TABLE IF NOT EXISTS pa_program_states (
    program_id TEXT NOT NULL REFERENCES pa_programs(program_id),
    state      TEXT NOT NULL,
    PRIMARY KEY (program_id, state)
);

-- Service categories and the date prior authorization started for each.
CREATE TABLE IF NOT EXISTS pa_service_categories (
    program_id      TEXT NOT NULL REFERENCES pa_programs(program_id),
    category        TEXT NOT NULL,
    effective_start TEXT,
    source_url      TEXT,
    PRIMARY KEY (program_id, category)
);

-- One row per code per program. Loaded from the human-reviewed CSV produced
-- by pa_codes.py extract, never straight from the PDF.
CREATE TABLE IF NOT EXISTS pa_codes (
    program_id       TEXT NOT NULL REFERENCES pa_programs(program_id),
    code             TEXT NOT NULL,
    code_role        TEXT NOT NULL,    -- primary (needs PA) | associated
    service_category TEXT NOT NULL DEFAULT '',
    policy_refs      TEXT NOT NULL DEFAULT '',   -- governing NCD/LCD named in the list, e.g. "NCD 160.1"
    effective_start  TEXT NOT NULL DEFAULT '',
    effective_end    TEXT NOT NULL DEFAULT '',
    source_id        INTEGER REFERENCES source_files(source_id),
    source_page      INTEGER,
    PRIMARY KEY (program_id, code, code_role, effective_start)
);
CREATE INDEX IF NOT EXISTS idx_pa_codes_code ON pa_codes(code);

-- ---------------------------------------------------------------------------
-- Retrieval units
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id  TEXT PRIMARY KEY,        -- <doc_key>#<section ord>-<n>
    doc_key   TEXT NOT NULL REFERENCES documents(doc_key) ON DELETE CASCADE,
    section   TEXT NOT NULL,
    ord       INTEGER NOT NULL,
    text      TEXT NOT NULL,           -- includes a one-line header (doc id, title, section)
    n_words   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_key);

-- Keyword index for hybrid search (BM25 via FTS5). Rebuilt by build_index.py.
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    text,
    tokenize = 'porter unicode61'
);
