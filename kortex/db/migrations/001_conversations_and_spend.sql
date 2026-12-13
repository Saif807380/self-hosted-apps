-- Conversations, stored the way pydantic-ai's ConversationStore expects: an
-- append-only log of entries (one message each, linked to the one before it)
-- and one record per conversation pointing at its newest entry.
--
-- Both keep the pydantic-ai object whole as JSON. The columns beside it are
-- only what queries filter, sort or join on.

CREATE TABLE conversation_entries (
    id         text PRIMARY KEY,
    parent_id  text REFERENCES conversation_entries (id),
    entry      jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX conversation_entries_parent_idx ON conversation_entries (parent_id);

CREATE TABLE conversations (
    conversation_id text PRIMARY KEY,
    scope           text,
    revision        text NOT NULL,
    head_id         text REFERENCES conversation_entries (id),
    updated_at      timestamptz NOT NULL,
    record          jsonb NOT NULL
);
CREATE INDEX conversations_updated_idx ON conversations (updated_at DESC);

-- One row per agent run. Kept when a conversation is deleted, so the spend
-- history stays whole.
CREATE TABLE spend (
    id                 bigserial PRIMARY KEY,
    conversation_id    text,
    mode               text NOT NULL,
    model              text NOT NULL,
    requests           integer NOT NULL,
    input_tokens       integer NOT NULL,
    output_tokens      integer NOT NULL,
    cache_read_tokens  integer NOT NULL,
    cache_write_tokens integer NOT NULL,
    cost_usd           numeric(12, 6) NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX spend_created_idx ON spend (created_at);
