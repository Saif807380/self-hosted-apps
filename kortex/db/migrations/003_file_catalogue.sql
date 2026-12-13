-- The file catalogue (PRD FR-3): one row per file in the chosen folders and
-- Google Drive, with metadata only. Rebuilt per root by tools/files.py.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE files (
    path     text PRIMARY KEY,             -- absolute; Drive files under the ~/gdrive mount
    root     text NOT NULL,                -- the chosen folder it was found under
    name     text NOT NULL,
    relpath  text NOT NULL,                -- path below root, for matching folder names
    ext      text NOT NULL,                -- lower-case, without the dot; '' if none
    kind     text NOT NULL,                -- document, ebook, image, video, audio, archive, code, other
    size     bigint,                       -- NULL for Google Docs exported on read
    modified timestamptz NOT NULL
);

CREATE INDEX files_relpath_trgm ON files USING gin (lower(relpath) gin_trgm_ops);
CREATE INDEX files_kind_modified ON files (kind, modified DESC);
CREATE INDEX files_root ON files (root);
