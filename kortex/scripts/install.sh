#!/usr/bin/env bash
# Install the kortex Quadlets (SearXNG, Postgres) into the user systemd manager.
#
# Copies rather than symlinks: the Quadlet generator runs early in the user
# manager's startup, and a symlink into a home directory that isn't mounted yet
# is a failure mode nobody enjoys debugging. Matches how streamcloud/systemd-user
# is already deployed.
#
# Rerunnable. No sudo -- everything here is rootless and user-scoped.
set -euo pipefail

KORTEX="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
QUADLET_DIR="$HOME/.config/containers/systemd"
DATA_ROOT="$HOME/.local/share/kortex"
PG_DATA="$DATA_ROOT/postgres"
SEARXNG_RUNTIME="$DATA_ROOT/searxng"

for name in .env.searxng .env.postgres; do
  f="$KORTEX/$name"
  if [[ ! -f "$f" ]]; then
    echo "kortex/$name is missing. See kortex/.env.example for what goes in it." >&2
    exit 1
  fi
  # The Quadlets hand these to podman as --env-file. Any mode wider than 600
  # means every user on the box can read the secrets in them.
  mode=$(stat -c '%a' "$f")
  if [[ "$mode" != "600" ]]; then
    echo "kortex/$name is mode $mode; tightening to 600." >&2
    chmod 600 "$f"
  fi
done

mkdir -p "$QUADLET_DIR"

# Postgres rewrites pages in place, which btrfs copy-on-write fragments badly.
# +C only takes effect on an EMPTY directory and is inherited by everything
# created inside it, so it has to be set before the first start.
if [[ ! -d "$PG_DATA" ]]; then
  mkdir -p "$PG_DATA"
  if chattr +C "$PG_DATA" 2>/dev/null; then
    echo "Set +C (no CoW) on $PG_DATA"
  else
    echo "Could not set +C on $PG_DATA -- not btrfs, or unsupported. Continuing." >&2
  fi
fi

# Render SearXNG's settings.yml with the secret substituted in.
#
# The tracked template carries a @SEARXNG_SECRET@ placeholder so no secret ever
# reaches git. Rendering it here rather than letting the image's entrypoint
# rewrite the file in place is deliberate: the entrypoint's sed needs a writable
# settings.yml, which would mean either mounting the repo file read-write and
# watching a secret get written into a tracked path, or dropping :ro on the
# mount. This keeps the mount read-only and the repo clean.
mkdir -p "$SEARXNG_RUNTIME"
secret=$(grep -E '^SEARXNG_SECRET=' "$KORTEX/.env.searxng" | cut -d= -f2-)
if [[ -z "$secret" ]]; then
  echo "SEARXNG_SECRET is empty in kortex/.env.searxng. Generate one: openssl rand -hex 32" >&2
  exit 1
fi
umask 077
sed "s|@SEARXNG_SECRET@|$secret|" \
  "$KORTEX/searxng/settings.yml" > "$SEARXNG_RUNTIME/settings.yml"
# The container runs SearXNG as its own unprivileged user, which maps into the
# subuid range -- not to this user. It has to be able to read the file.
chmod 644 "$SEARXNG_RUNTIME/settings.yml"
umask 022
echo "Rendered $SEARXNG_RUNTIME/settings.yml"

for unit in "$KORTEX"/quadlets/*.container; do
  install -m 644 "$unit" "$QUADLET_DIR/$(basename "$unit")"
  echo "Installed $(basename "$unit")"
done

systemctl --user daemon-reload

echo
echo "Generated units:"
systemctl --user list-unit-files 'searxng.service' 'kortex-postgres.service' --no-pager 2>/dev/null || true

cat <<'NEXT'

Next:
  systemctl --user restart searxng kortex-postgres
  systemctl --user status searxng kortex-postgres
NEXT
