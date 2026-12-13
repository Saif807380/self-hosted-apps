-- Commands the user always-allowed from an approval card (PRD FR-7.4).
-- Each is an exact argument list; patterns only come from policy.toml.
CREATE TABLE allowed_commands (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    argv       text[] NOT NULL UNIQUE,
    from_chat  text,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_used  timestamptz
);
