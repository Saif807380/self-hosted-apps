-- First boot only (the entrypoint skips this once the data directory exists).
-- Tables come from kortex/db/migrations, applied by the daemon.
CREATE EXTENSION IF NOT EXISTS vector;
