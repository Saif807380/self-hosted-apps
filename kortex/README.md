# kortex

A personal AI assistant for this KDE Plasma desktop: a floating chat window,
screen-region search, local file and Google Drive search, typed KDE system
control and, last, voice. It runs on Claude models through Pydantic AI. No
models run locally.

The plan, decisions and milestones are in
[`plans/personal-assistant.md`](../plans/personal-assistant.md).

**Status: M1–M6 done (2026-12-13; wake word deferred).** The daemon (chats,
desktop tools, commands and recipes, web search, file and document search,
approvals, spend log) and the chat window (**Meta+A**, circle-to-search
**Meta+Shift+A**) run as systemd user services that start with the Plasma
session. Push-to-talk (**Meta+S**) asks by voice and reads the reply aloud.
It also answers from Trove (games, deals, books; adds to the wishlist),
Streamcloud (finds and requests films and series through Seerr, with your
approval, and follows downloads) and Beszel (how the machine and each app are
doing).

> This directory used to be `cortex` — Ollama + Open WebUI + SearXNG. The local
> models and Open WebUI were removed on 2026-12-13; SearXNG stayed, because
> Trove depends on it. `plans/local-ai-stack.md` is the history.

---

## What runs here

| Service | Address | Starts on boot | Used by |
|---|---|---|---|
| `searxng.service` | `http://127.0.0.1:8888` | yes | Trove's worker (game reviews), Kortex's default web search |
| `kortex-postgres.service` | `127.0.0.1:5433`, db `kortex` | yes | Kortex: conversations, spend log, file index (pgvector) |

Both are rootless podman containers managed by systemd as user services (Quadlets).
Both bind to loopback only and are not published on the tailnet.

Kortex's Postgres is **separate from Trove's** (`infra_postgres_1` on 5432) on
purpose: neither app's restarts, upgrades or backups touch the other.

---

## Install / change configuration

```bash
kortex/scripts/install.sh                         # copies units, renders settings, sets +C
systemctl --user restart searxng kortex-postgres
```

The installed units under `~/.config/containers/systemd/` are **copies**.
Editing them directly works until the next install, which overwrites them.

`systemctl --user enable/disable` **does not work** on these units — Quadlet
units are generated into `/run` and systemd refuses to enable a generated unit.
Autostart is the `[Install]` section inside each `.container` file.

### Secrets

One file per container, both gitignored and mode 600. See `.env.example`.

| File | Holds |
|---|---|
| `kortex/.env.searxng` | `SEARXNG_SECRET` |
| `kortex/.env.postgres` | `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` — read **once**, on first boot |

### Connecting to the database

```bash
podman exec -it kortex-postgres psql -U kortex -d kortex
```

`kortex/db/init/` runs only on the first boot of an empty data directory (it
creates the `vector` extension). Schema changes go in `kortex/db/migrations/`.

Data lives in `~/.local/share/kortex/postgres` (copy-on-write off, set by
`install.sh` before first start). Deleting that directory resets the database
completely, including the password from `.env.postgres` being applied again.

---

## Services

`scripts/install.sh` installs everything and is safe to rerun: the Quadlets,
the venv (`uv sync --frozen`), and two user services tied to the Plasma
session, `kortex.service` (the daemon) and `kortex-ui.service` (the chat
window). Both start at login, stop at logout and restart if they crash. The
daemon runs with `NoNewPrivileges`, so nothing it runs can use sudo.

```bash
systemctl --user restart kortex kortex-ui     # after pulling changes
journalctl --user -u kortex -f                # the daemon's log
```

If `kortex-postgres` is down, the window says "The database is unavailable",
desktop commands like "volume 40" still work (unsaved), and everything
recovers by itself when it's back.

## The daemon

To run it by hand instead (stop the service first):

```bash
cd kortex
uv run --env-file .env.kortex --env-file .env.postgres \
  uvicorn daemon.app:app --host 127.0.0.1 --port 8765
```

`kortex/.env.kortex` holds `ANTHROPIC_API_KEY` (the same key as Trove's, mode
600, gitignored). The API is described at the top of `daemon/app.py` and in the
PRD §6. Migrations in `db/migrations/` apply at startup, or on first use if
Postgres was down then.

Quick check:

```bash
curl -s 127.0.0.1:8765/health
```

### Web search

Every mode searches through SearXNG (`web_search`) and reads pages with
`fetch_page`, which opens only links already in the chat and only public
addresses (PRD FR-6). A web question costs about $0.002 on Quick and a few
cents on Deep. Claude's own web search was tried for Deep and dropped: no
better, same cost (measurements in FR-6).

### Files

`find_files` finds files by name (typo-tolerant) and metadata across Google Drive,
`~/Documents`, `~/Downloads`, `~/Desktop`, `~/Projects` and `/srv/media` (PRD
FR-3). The daemon keeps a catalogue of them in Postgres: local folders are
rescanned every 2 minutes, and Drive is listed every 10 minutes with
`rclone lsjson`, which downloads nothing. The folders are `LOCAL_ROOTS` in
`tools/files.py`.

`search_documents` and `read_document` search and read inside documents only
(PDF, Office, OpenDocument, Markdown, text). A background worker extracts each
new or changed document once into Postgres; Drive documents are downloaded with
`rclone cat`. To see what couldn't be read and why:

```bash
psql -h 127.0.0.1 -p 5433 -U kortex kortex -c "SELECT problem, count(*) FROM documents WHERE problem IS NOT NULL GROUP BY 1"
```

### Commands, policy and recipes

Anything the typed tools don't cover goes through `run_command` (PRD FR-7): one
program and its arguments, no shell, secrets removed from its environment,
output capped. `policy.toml` decides what runs silently, what runs with a
notification, what always asks and what's refused; edit it and restart the
daemon. Everything else shows an approval card with **Allow once / Always
allow / Deny**. "Always allow" stores that exact command in the
`allowed_commands` table; ask Kortex to list or forget them, or:

```bash
psql -h 127.0.0.1 -p 5433 -U kortex kortex -c 'SELECT id, argv, last_used FROM allowed_commands'
```

`recipes/*.md` are how-to notes the model looks up with `find_recipe`. They
grant no permissions. Kortex offers to save new ones; saved ones appear in
`recipes/` for you to review and commit.

## The chat window

By hand (stop `kortex-ui` first):

```bash
/usr/bin/python3 kortex/ui/main.py
```

**Meta+A** shows and hides it; Escape hides it, and so does clicking anywhere
else. **Meta+Shift+A** is circle-to-search: select a screen region and the
window opens with it attached; ask about it, or press Enter for "What is this?".
**Meta+S** is push-to-talk: hold it, ask, let go. The transcript appears in the
chat and the reply is read aloud (Escape or Meta+S stops it). Speech never
leaves the machine; only the transcript goes to Claude. The voice models
(`~/.local/share/kortex/models`, fetched by `scripts/install.sh`) load on first
use and are dropped after 10 idle minutes. `KORTEX_VOICE` in `.env.kortex`
picks another Kokoro voice (e.g. `bm_george`).

A tray icon shows whether the daemon and its database are up (a warning icon
when either isn't), the
mode and today's spend; click it to open the chat, or use its menu to switch
mode or quit the window.

It runs on the **system** Python and its `pyside6` package, not the uv
venv: pip's PySide6 bundles its own Qt, which can't load KDE's layer-shell and
Breeze modules. The window registers both shortcuts itself, so they do
nothing while the window process isn't running, and they can be rebound in
System Settings → Shortcuts → Kortex.

### Tests

```bash
cd kortex
uv run --env-file .env.postgres pytest
```

They run against a throwaway `kortex_test` database on kortex-postgres, with a
scripted model in place of Claude, so they cost nothing.

---

## Troubleshooting

### SearXNG returns nothing to a client

```bash
curl -s "http://127.0.0.1:8888/search?q=test&format=json" | head -c 200
```

Empty or an error usually means `formats: [html, json]` didn't survive in
`searxng/settings.yml`. JSON output is off in stock SearXNG, and every client
here speaks only JSON.

### Something is listening beyond loopback

```bash
ss -ltnp | grep -E ':(8888|5433)\b'    # both must show 127.0.0.1 only
```

Both containers use host networking, so the bind address is the container's own
setting: `GRANIAN_HOST` for SearXNG (not `SEARXNG_BIND_ADDRESS`, which this image
ignores) and `listen_addresses` for Postgres. Re-check after any image bump.

---

## Layout

```
kortex/
├── quadlets/
│   ├── searxng.container           SearXNG (Trove depends on it)
│   └── kortex-postgres.container   Postgres 18 + pgvector on :5433
├── searxng/settings.yml            template, @SEARXNG_SECRET@ placeholder
├── db/
│   ├── init/                       first-boot SQL (extensions)
│   └── migrations/                 schema, applied by the daemon at startup
├── daemon/                         the API (FastAPI + Pydantic AI), safety tiers, policy, fast path
├── tools/                          desktop controls, keep-awake, run_command, recipes
├── policy.toml                     which commands run without asking
├── recipes/                        how-to notes for find_recipe
├── ui/                             the chat window (system PySide6 + QML)
├── tests/                          pytest, against a throwaway kortex_test database
├── pyproject.toml, uv.lock
├── scripts/install.sh              installs units, renders settings, sets +C
├── .env.example                    documents every .env.* file
├── .env.searxng                    gitignored, mode 600
├── .env.postgres                   gitignored, mode 600
└── .env.kortex                     ANTHROPIC_API_KEY; gitignored, mode 600
```
