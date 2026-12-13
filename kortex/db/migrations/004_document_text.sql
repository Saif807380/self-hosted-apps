-- Text extracted from document-kind files (PRD FR-3.5), for search_documents and
-- read_document. Kept apart from `files`, which is rebuilt on every rescan: a document
-- is extracted again only when its modified time changes.
CREATE TABLE documents (
    path         text PRIMARY KEY,
    modified     timestamptz NOT NULL,       -- the file's modified time when extracted
    extracted_at timestamptz NOT NULL DEFAULT now(),
    passages     int NOT NULL,
    problem      text                        -- why no text came out, if none did
);

CREATE TABLE passages (
    path text NOT NULL REFERENCES documents (path) ON DELETE CASCADE,
    n    int NOT NULL,                       -- from 1, in reading order
    text text NOT NULL,
    tsv  tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    PRIMARY KEY (path, n)
);

CREATE INDEX passages_tsv ON passages USING gin (tsv);
