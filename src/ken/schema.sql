-- Single-file SQLite schema for ken. Applied on first `ken install`; later
-- migrations append numbered statements (we intentionally keep it
-- single-file v1 — when the schema stabilises we can switch to a real
-- migration framework). WAL is enabled in db.connect so readers (the CLI
-- hooks) don't block the writer (the daemon).

PRAGMA foreign_keys = ON;

-- ----------------------------------------------------------------------------
-- Project metadata. Single-row-keyed table; the daemon stamps version + auth
-- token here on init.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Durable KQL2 source modules. These are authored knowledge, not structural
-- cache artifacts: rebuilding or reclaiming the source index never deletes them.
CREATE TABLE IF NOT EXISTS kql_modules (
    module       TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    revision     TEXT NOT NULL,
    exports      TEXT NOT NULL,
    imports      TEXT NOT NULL,
    updated_ns   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kql_registry_state (
    singleton  INTEGER PRIMARY KEY CHECK(singleton = 1),
    generation INTEGER NOT NULL
);
INSERT OR IGNORE INTO kql_registry_state(singleton, generation) VALUES(1, 0);
CREATE TRIGGER IF NOT EXISTS kql_modules_insert AFTER INSERT ON kql_modules
BEGIN UPDATE kql_registry_state SET generation=generation+1 WHERE singleton=1; END;
CREATE TRIGGER IF NOT EXISTS kql_modules_update AFTER UPDATE ON kql_modules
BEGIN UPDATE kql_registry_state SET generation=generation+1 WHERE singleton=1; END;
CREATE TRIGGER IF NOT EXISTS kql_modules_delete AFTER DELETE ON kql_modules
BEGIN UPDATE kql_registry_state SET generation=generation+1 WHERE singleton=1; END;

-- ----------------------------------------------------------------------------
-- Code intelligence: files, symbols, imports, references.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ci_files (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    path            TEXT NOT NULL UNIQUE,        -- relative to project root, forward slashes
    language        TEXT,                         -- 'python' | 'rust' | …
    content_hash    BLOB NOT NULL,                -- blake2b-256 of bytes
    parser_version  INTEGER NOT NULL DEFAULT 0,
    symbol_count    INTEGER NOT NULL DEFAULT 0,
    embedding       BLOB,                         -- legacy inline vector; NULL once migrated
    vec_slot        INTEGER,                      -- row in .ken/vectors/ci_files.*.vec
    mtime           INTEGER NOT NULL,             -- ns since epoch
    indexed_at      INTEGER NOT NULL              -- ms since epoch
);
CREATE INDEX IF NOT EXISTS idx_ci_files_lang ON ci_files(language);

CREATE TABLE IF NOT EXISTS ci_symbols (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id     INTEGER NOT NULL REFERENCES ci_files(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,                   -- function | class | method | const | …
    name        TEXT NOT NULL,
    qualname    TEXT,                             -- ClassName.method or module.fn
    line_start  INTEGER NOT NULL,
    line_end    INTEGER NOT NULL,
    docstring   TEXT,                             -- first line if present
    embedding   BLOB,                             -- legacy inline vector; NULL once migrated
    vec_slot    INTEGER                           -- row in .ken/vectors/ci_symbols.*.vec
);
CREATE INDEX IF NOT EXISTS idx_ci_symbols_file ON ci_symbols(file_id);
CREATE INDEX IF NOT EXISTS idx_ci_symbols_file_order ON ci_symbols(file_id, line_start, id);
CREATE INDEX IF NOT EXISTS idx_ci_symbols_name ON ci_symbols(name);
CREATE INDEX IF NOT EXISTS idx_ci_symbols_kind ON ci_symbols(kind);

CREATE TABLE IF NOT EXISTS ci_imports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    from_file_id    INTEGER NOT NULL REFERENCES ci_files(id) ON DELETE CASCADE,
    to_module       TEXT NOT NULL,                -- raw import target ("os.path", "./utils")
    to_file_id      INTEGER REFERENCES ci_files(id) ON DELETE SET NULL,  -- resolved if internal
    -- 'internal'  = resolved to an indexed file (to_file_id set)
    -- 'external'  = a third-party / stdlib package (npm, crate, std, java.*)
    -- 'unresolved'= looks internal (relative / crate:: / alias / own module)
    --               but ken could not map it — a real resolution gap, not a dep
    resolution      TEXT,
    line            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ci_imports_from ON ci_imports(from_file_id);
-- NB: the index on ci_imports(resolution) is created in db._migrate, after the
-- column is guaranteed to exist (ALTER for pre-existing DBs runs there).
CREATE INDEX IF NOT EXISTS idx_ci_imports_to_file ON ci_imports(to_file_id) WHERE to_file_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS ci_references (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    from_file_id    INTEGER NOT NULL REFERENCES ci_files(id) ON DELETE CASCADE,
    to_symbol_id    INTEGER NOT NULL REFERENCES ci_symbols(id) ON DELETE CASCADE,
    line            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ci_references_to ON ci_references(to_symbol_id);

CREATE TABLE IF NOT EXISTS ci_intent_sources (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id         INTEGER REFERENCES ci_files(id) ON DELETE CASCADE,
    symbol_id       INTEGER REFERENCES ci_symbols(id) ON DELETE CASCADE,
    source_kind     TEXT NOT NULL,                -- module_docstring | symbol_docstring | …
    text            TEXT NOT NULL,
    embedding       BLOB,                         -- legacy inline vector; NULL once migrated
    vec_slot        INTEGER,                      -- row in .ken/vectors/ci_intent_sources.*.vec
    weight          REAL NOT NULL DEFAULT 1.0,
    updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ci_intent_file ON ci_intent_sources(file_id);
CREATE INDEX IF NOT EXISTS idx_ci_intent_symbol ON ci_intent_sources(symbol_id);
CREATE INDEX IF NOT EXISTS idx_ci_intent_embedding
    ON ci_intent_sources(source_kind)
    WHERE embedding IS NOT NULL;

-- Retrieval projections share the file transaction and canonical symbol identity.
CREATE TABLE IF NOT EXISTS ci_retrieval_files (
    file_id INTEGER PRIMARY KEY REFERENCES ci_files(id) ON DELETE CASCADE,
    source_hash TEXT NOT NULL,
    extractor_version INTEGER NOT NULL,
    tokenizer_version TEXT NOT NULL,
    max_tokens INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ci_passages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES ci_files(id) ON DELETE CASCADE,
    symbol_id INTEGER REFERENCES ci_symbols(id) ON DELETE SET NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    fields_json TEXT NOT NULL,
    role TEXT NOT NULL,
    split_reason TEXT,
    implementation_start_line INTEGER,
    CHECK (line_start > 0 AND line_end >= line_start)
);
CREATE INDEX IF NOT EXISTS idx_ci_passages_file ON ci_passages(file_id);
CREATE INDEX IF NOT EXISTS idx_ci_passages_file_order ON ci_passages(file_id, line_start, id);
CREATE INDEX IF NOT EXISTS idx_ci_passages_symbol ON ci_passages(symbol_id);
CREATE TABLE IF NOT EXISTS ci_passage_terms (
    passage_id INTEGER NOT NULL REFERENCES ci_passages(id) ON DELETE CASCADE,
    field TEXT NOT NULL,
    term TEXT NOT NULL,
    tf INTEGER NOT NULL CHECK (tf > 0),
    PRIMARY KEY(passage_id,field,term)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_ci_passage_terms_term ON ci_passage_terms(term,passage_id);
CREATE TABLE IF NOT EXISTS ci_term_postings (
    term TEXT NOT NULL,
    segment_id INTEGER NOT NULL,
    postings BLOB NOT NULL,
    PRIMARY KEY(term,segment_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ci_file_posting_terms (
    file_id INTEGER PRIMARY KEY REFERENCES ci_files(id) ON DELETE CASCADE,
    terms_blob BLOB NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ci_retrieval_embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    view TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    dimension INTEGER NOT NULL CHECK (dimension > 0),
    embedding BLOB NOT NULL,
    UNIQUE(view,model_revision,text_hash)
);
CREATE INDEX IF NOT EXISTS idx_ci_retrieval_embeddings_dim
    ON ci_retrieval_embeddings(view,model_revision,dimension);
CREATE TABLE IF NOT EXISTS ci_passage_vectors (
    passage_id INTEGER NOT NULL REFERENCES ci_passages(id) ON DELETE CASCADE,
    view TEXT NOT NULL,
    embedding_id INTEGER NOT NULL REFERENCES ci_retrieval_embeddings(id),
    PRIMARY KEY(passage_id,view)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_ci_passage_vectors_embedding ON ci_passage_vectors(embedding_id);
CREATE TABLE IF NOT EXISTS ci_passage_lengths (
    passage_id INTEGER NOT NULL REFERENCES ci_passages(id) ON DELETE CASCADE,
    field TEXT NOT NULL,
    length INTEGER NOT NULL CHECK (length >= 0),
    PRIMARY KEY(passage_id,field)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS trg_retrieval_generation_insert
AFTER INSERT ON ci_retrieval_files BEGIN
  INSERT INTO meta(key,value) VALUES ('retrieval_generation','1')
  ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_retrieval_generation_update
AFTER UPDATE ON ci_retrieval_files BEGIN
  INSERT INTO meta(key,value) VALUES ('retrieval_generation','1')
  ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_retrieval_generation_delete
AFTER DELETE ON ci_retrieval_files BEGIN
  INSERT INTO meta(key,value) VALUES ('retrieval_generation','1')
  ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1;
END;

-- ----------------------------------------------------------------------------
-- Context-rank: sessions, contexts (task descriptions / prompts / tool calls),
-- interactions (file/symbol touches), and per-session productivity scores.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cr_sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id    TEXT,                             -- claude session uuid
    started_at  INTEGER NOT NULL,
    ended_at    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_cr_sessions_agent ON cr_sessions(agent_id);

CREATE TABLE IF NOT EXISTS cr_contexts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES cr_sessions(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,                   -- task_input | step_title | tool_call | user_prompt | assistant_msg
    content     TEXT NOT NULL,
    iteration   INTEGER NOT NULL,
    embedding   BLOB,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cr_contexts_session ON cr_contexts(session_id);
CREATE INDEX IF NOT EXISTS idx_cr_contexts_kind ON cr_contexts(kind);

CREATE TABLE IF NOT EXISTS cr_interactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES cr_sessions(id) ON DELETE CASCADE,
    context_id    INTEGER REFERENCES cr_contexts(id) ON DELETE SET NULL,
    iteration     INTEGER NOT NULL,
    event_type    TEXT NOT NULL,                  -- read | edit | write | cited | dismissed
    target_kind   TEXT NOT NULL,                  -- file | symbol
    target_id     INTEGER,                         -- ci_files.id or ci_symbols.id (nullable for unresolved)
    target_path   TEXT,                            -- for file events
    weight        REAL NOT NULL DEFAULT 1.0,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cr_interactions_session ON cr_interactions(session_id);
CREATE INDEX IF NOT EXISTS idx_cr_interactions_target_path ON cr_interactions(target_path);
-- Lookup interactions by their anchoring user_prompt — the reactive
-- channel groups by turn (= context_id of the user_prompt that started
-- the turn) to apply per-turn decay on top of iteration decay.
CREATE INDEX IF NOT EXISTS idx_cr_interactions_context ON cr_interactions(context_id) WHERE context_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS cr_session_scores (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES cr_sessions(id) ON DELETE CASCADE,
    target_kind   TEXT NOT NULL,
    target_id     INTEGER,
    target_path   TEXT,
    score         REAL NOT NULL,
    pattern       TEXT NOT NULL,                  -- read_edit | edit_only | neutral | read_skipped | …
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cr_session_scores_session ON cr_session_scores(session_id);
CREATE INDEX IF NOT EXISTS idx_cr_session_scores_target ON cr_session_scores(target_path);

-- ----------------------------------------------------------------------------
-- Findings: explicit notes the agent (or the user) leaves for future runs.
-- Populated by the MCP `ken_remember` / `ken_recall` tools. Embedded so the
-- ranker can surface durable project knowledge near relevant prompts.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cr_findings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    topic       TEXT NOT NULL,
    content     TEXT NOT NULL,
    tags        TEXT NOT NULL DEFAULT '[]',   -- JSON array
    embedding   BLOB,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    workspace   TEXT
);
CREATE INDEX IF NOT EXISTS idx_cr_findings_topic ON cr_findings(topic);
CREATE UNIQUE INDEX IF NOT EXISTS uniq_cr_findings_topic ON cr_findings(topic);
CREATE INDEX IF NOT EXISTS idx_cr_findings_workspace ON cr_findings(workspace);

-- ----------------------------------------------------------------------------
-- Findings graph: a deterministic relationship graph over cr_findings.
--
--   cr_finding_refs  — finding → code bridge. Extracted from each finding's
--     prose (paths + identifiers) and resolved against ci_files / ci_symbols.
--     Grouped on the DURABLE text key (ref_key), never the churny symbol id.
--     file_id / symbol_id are an ADVISORY cache of the id resolved at build
--     time — no reader trusts them; they null out (ON DELETE SET NULL) when the
--     referenced node is reindexed.
--   cr_finding_edges — finding ↔ finding typed, evidence-carrying edges
--     (semantic | shared_file | shared_symbol | shared_tag). Undirected types
--     are stored canonically (src < dst); `directed` is reserved for later
--     supersedes/contradicts edges. Kept fresh by a full recompute on every
--     remember()/forget() (findings number in the tens–hundreds).
--
-- Both are self-created by findings_graph.ensure_finding_graph() as well, since
-- the CLI/MCP write paths call db.connect() without applying this schema.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cr_finding_refs (
    finding_id  INTEGER NOT NULL REFERENCES cr_findings(id) ON DELETE CASCADE,
    ref_kind    TEXT    NOT NULL,                 -- 'file' | 'symbol'
    ref_key     TEXT    NOT NULL,                 -- DURABLE: path, or qualname\x1fpath
    file_id     INTEGER REFERENCES ci_files(id)   ON DELETE SET NULL,   -- advisory cache
    symbol_id   INTEGER REFERENCES ci_symbols(id) ON DELETE SET NULL,   -- advisory cache
    method      TEXT    NOT NULL,                 -- path | traceback | ident | snake
    resolved    INTEGER NOT NULL DEFAULT 0,       -- 1 if it matched an indexed node at build time
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (finding_id, ref_kind, ref_key)
);
CREATE INDEX IF NOT EXISTS idx_cr_finding_refs_key ON cr_finding_refs(ref_kind, ref_key);
CREATE INDEX IF NOT EXISTS idx_cr_finding_refs_file ON cr_finding_refs(file_id) WHERE file_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS cr_finding_edges (
    src         INTEGER NOT NULL REFERENCES cr_findings(id) ON DELETE CASCADE,
    dst         INTEGER NOT NULL REFERENCES cr_findings(id) ON DELETE CASCADE,
    edge_type   TEXT    NOT NULL,                 -- semantic | shared_file | shared_symbol | shared_tag
    directed    INTEGER NOT NULL DEFAULT 0,       -- reserved for directed supersedes/contradicts edges
    weight      REAL    NOT NULL,                 -- native per-type strength, clamped [0,1]
    evidence    TEXT    NOT NULL DEFAULT '{}',    -- JSON: {"cosine":0.71} | {"keys":[...]} (nodes capped <=8)
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (src, dst, edge_type),
    CHECK (src <> dst AND weight >= 0 AND weight <= 1 AND (directed = 1 OR src < dst))
);
CREATE INDEX IF NOT EXISTS idx_cr_finding_edges_dst ON cr_finding_edges(dst);

-- ----------------------------------------------------------------------------
-- Commit history: each commit is a market-basket transaction of changed files.
-- Mined by ken_cochange for logical coupling imports can't see. Ingested
-- incrementally from `git log` (last SHA tracked in meta['cochange_last_sha']).
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cr_commits (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sha           TEXT NOT NULL UNIQUE,
    committed_at  INTEGER NOT NULL,             -- unix seconds
    author        TEXT,
    subject       TEXT,
    n_files       INTEGER NOT NULL DEFAULT 0    -- changed-file count (pre-cap)
);
CREATE INDEX IF NOT EXISTS idx_cr_commits_time ON cr_commits(committed_at);

CREATE TABLE IF NOT EXISTS cr_commit_files (
    commit_id     INTEGER NOT NULL REFERENCES cr_commits(id) ON DELETE CASCADE,
    path          TEXT NOT NULL                 -- repo-relative, forward slashes
);
CREATE INDEX IF NOT EXISTS idx_cr_commit_files_commit ON cr_commit_files(commit_id);
CREATE INDEX IF NOT EXISTS idx_cr_commit_files_path ON cr_commit_files(path);

-- ----------------------------------------------------------------------------
-- Literal/BM25 search: per-file body mirrored into an FTS5 index, kept fresh by
-- comparing ci_fts_state.content_hash against the live worktree. Powers ken_grep.
-- ----------------------------------------------------------------------------
CREATE VIRTUAL TABLE IF NOT EXISTS fts_files USING fts5(
    path,
    body,
    tokenize = "unicode61 tokenchars '_.-'"
);
CREATE TABLE IF NOT EXISTS ci_fts_state (
    path          TEXT PRIMARY KEY,
    content_hash  BLOB NOT NULL
);

-- ----------------------------------------------------------------------------
-- Vector store bookkeeping. The vectors themselves live in .ken/vectors/ as
-- memory-mapped segment files (see ken/vectors.py); what stays here is the part
-- that must be transactional.
--
-- Slot allocation is a SQLite row on purpose. ken has no application lock that
-- spans its writers — the daemon's IndexQueue, `ken install` and `ken reembed`
-- each hold their own connection — so allocation piggybacks on the write lock
-- SQLite already arbitrates. Once a writer owns a slot it owns it alone, and the
-- byte writes go to disjoint offsets needing no coordination at all.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ci_vec_alloc (
    space      TEXT PRIMARY KEY,        -- 'ci_files' | 'ci_symbols' | 'ci_intent_sources'
    next_slot  INTEGER NOT NULL         -- high-water mark; slots below may be free
);
CREATE TABLE IF NOT EXISTS ci_vec_free (
    space  TEXT NOT NULL,
    slot   INTEGER NOT NULL,
    PRIMARY KEY (space, slot)
);

-- The slot-reclaiming triggers are created in db._migrate, not here: SQLite
-- accepts a trigger referencing a column that does not exist yet and only fails
-- when it fires, so on a database predating `vec_slot` this script would install
-- three time bombs. _migrate runs them after the ALTER TABLE that adds it.

-- ----------------------------------------------------------------------------
-- Inverted index over name tokens. The lexical channel used to tokenise every
-- symbol name in Python on every query — 771 563 camel-splits per rank, 11.3 s
-- of the 22.6 s that channel cost. Its score depends only on how many query
-- tokens a row matches, never on the row's full token set, so a posting list
-- reproduces it exactly.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ci_name_tokens (
    token   TEXT NOT NULL,
    kind    INTEGER NOT NULL,           -- 0 = ci_files.id, 1 = ci_symbols.id
    row_id  INTEGER NOT NULL,
    PRIMARY KEY (kind, token, row_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_ci_name_tokens_row ON ci_name_tokens(kind, row_id);

-- row_id points into two different tables depending on `kind`, which no foreign
-- key can express, so the postings are swept by trigger instead. This has to
-- catch ON DELETE CASCADE the same way the slot triggers do: dropping a ci_files
-- row takes its symbols with it without any Python running.
CREATE TRIGGER IF NOT EXISTS trg_ci_files_drop_tokens
AFTER DELETE ON ci_files
BEGIN
    DELETE FROM ci_name_tokens WHERE kind = 0 AND row_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_ci_symbols_drop_tokens
AFTER DELETE ON ci_symbols
BEGIN
    DELETE FROM ci_name_tokens WHERE kind = 1 AND row_id = old.id;
END;
