#!/usr/bin/env bash
# Get indexers working again after the failure back-offs lock them out, then
# re-search the requests that got stuck meanwhile. Run by heal-indexers.timer.
#
# Why (README: "If every indexer is disabled for 24 hours"): Prowlarr and
# Sonarr/Radarr each double an indexer's back-off after every failure, up to
# 24h, and only a successful request or Test resets it. The ISP resets
# connections to the indexer sites now and then, so ordinary flakiness ends as
# a permanent outage: on 2026-12-13 four of five indexers had been off for days
# and a Haikyu!! request had sat untouched since October.
#
# What it does, only when Prowlarr has an indexer backed off or Sonarr/Radarr
# report failing indexers:
#   1. Test all indexers in Prowlarr (its back-off answers 429 without trying
#      the site, so it goes first), then in Sonarr and Radarr. Retried, since a
#      single failed test means nothing here.
#   2. If indexers pass again, re-search Seerr requests that are approved but
#      have nothing downloading: series by season, films by id, a few per run,
#      and each at most once a day. Not every missing item: hundreds of searches
#      at once would hit the indexers' request limits and start the cycle again.
#      Once a day because a request with no release to find stays stuck, and
#      searching it every run (a series falls back to one search per episode)
#      uses up the indexers' request limits, which the next run would "heal"
#      and search again, every 30 minutes.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "$PROJECT_ROOT/.env" ]]; then
  set -a; source "$PROJECT_ROOT/.env"; set +a
fi

: "${PROWLARR_URL:=http://127.0.0.1:9696}"
: "${SONARR_URL:=http://127.0.0.1:8989}"
: "${RADARR_URL:=http://127.0.0.1:7878}"
: "${SEERR_URL:=http://127.0.0.1:5055}"
: "${PROWLARR_API_KEY:?PROWLARR_API_KEY missing — fill in $PROJECT_ROOT/.env}"
: "${SONARR_API_KEY:?SONARR_API_KEY missing — fill in $PROJECT_ROOT/.env}"
: "${RADARR_API_KEY:?RADARR_API_KEY missing — fill in $PROJECT_ROOT/.env}"
: "${SEERR_API_KEY:?SEERR_API_KEY missing — fill in $PROJECT_ROOT/.env}"

ATTEMPTS=3         # tests per app before giving up until the next run
PAUSE=30           # seconds between attempts
MAX_SEARCHES=5     # re-searches per run, to stay under the indexers' limits
SEARCH_EVERY=$((24 * 3600))  # seconds before the same request is searched again
STATE_FILE="${XDG_STATE_HOME:-$HOME/.local/state}/streamcloud/heal-indexers-searched.json"

_log() { printf '[%s] %s\n' "$(date -Is)" "$*"; }

# api URL KEY METHOD PATH [JSON]: the body, whatever the status (a failing
# test-all answers 400 with the per-indexer results).
api() {
  local url=$1 key=$2 method=$3 path=$4 body=${5:-}
  curl -sS --max-time 300 -X "$method" -H "X-Api-Key: $key" \
    ${body:+-H "Content-Type: application/json" --data "$body"} "$url$path"
}

main() {
  local in_prowlarr in_sonarr in_radarr
  in_prowlarr=$(api "$PROWLARR_URL" "$PROWLARR_API_KEY" GET /api/v1/indexerstatus | jq 'length')
  in_sonarr=$(arr_indexer_warnings "$SONARR_URL" "$SONARR_API_KEY")
  in_radarr=$(arr_indexer_warnings "$RADARR_URL" "$RADARR_API_KEY")
  if (( in_prowlarr + in_sonarr + in_radarr == 0 )); then
    _log "every indexer is healthy; nothing to do"
    return 0
  fi
  _log "backed off: $in_prowlarr in Prowlarr; indexer warnings: $in_sonarr in Sonarr, $in_radarr in Radarr; testing"

  test_all Prowlarr "$PROWLARR_URL" "$PROWLARR_API_KEY" v1 || true
  local healed=0
  test_all Sonarr "$SONARR_URL" "$SONARR_API_KEY" v3 && healed=1
  test_all Radarr "$RADARR_URL" "$RADARR_API_KEY" v3 && healed=1
  if (( healed )); then
    search_stuck_requests
  else
    _log "indexers still failing; trying again next run"
  fi
}

# arr_indexer_warnings URL KEY: how many of Sonarr's or Radarr's health warnings
# are about failing indexers (IndexerStatusCheck, IndexerLongTermStatusCheck…).
arr_indexer_warnings() {
  api "$1" "$2" GET /api/v3/health | jq '[.[] | select(.source | test("^Indexer.*StatusCheck$"))] | length'
}

# test_all NAME URL KEY VERSION: test every indexer until all pass or the
# attempts run out. Succeeds if at least one indexer passes in the end.
test_all() {
  local name=$1 url=$2 key=$3 version=$4 names results failed attempt
  names=$(api "$url" "$key" GET "/api/$version/indexer" | jq 'map({(.id | tostring): .name}) | add // {}')
  for attempt in $(seq "$ATTEMPTS"); do
    results=$(api "$url" "$key" POST "/api/$version/indexer/testall")
    failed=$(jq -r --argjson names "$names" \
      '[.[] | select(.isValid | not) | $names[.id | tostring] // "id \(.id)"] | join(", ")' <<<"$results")
    if [[ -z $failed ]]; then
      _log "$name: every indexer passes"
      return 0
    fi
    _log "$name: attempt $attempt of $ATTEMPTS, still failing: $failed"
    (( attempt < ATTEMPTS )) && sleep "$PAUSE"
  done
  jq -e 'any(.[]; .isValid)' <<<"$results" >/dev/null
}

# Seerr requests that are approved, not available, and not downloading; each
# season or film searched at most once every SEARCH_EVERY (times in STATE_FILE).
search_stuck_requests() {
  local searches
  searches=$(api "$SEERR_URL" "$SEERR_API_KEY" GET "/api/v1/request?take=50&skip=0&filter=processing&sort=added" | jq -c '
    .results[]
    | select(.status == 2 and .media.status == 3 and ((.media.downloadStatus // []) | length) == 0)
    | select(.media.externalServiceId != null)
    | .media.externalServiceId as $id
    | if .type == "movie"
      then {key: "movie:\($id)", app: "radarr", command: {name: "MoviesSearch", movieIds: [$id]}}
      else .seasons[]?.seasonNumber as $season
        | {key: "tv:\($id):\($season)", app: "sonarr", command: {name: "SeasonSearch", seriesId: $id, seasonNumber: $season}}
      end')
  if [[ -z $searches ]]; then
    _log "no stuck requests to re-search"
    return 0
  fi
  mkdir -p "$(dirname "$STATE_FILE")"
  local state now done=0 search key last
  state=$(cat "$STATE_FILE" 2>/dev/null || echo '{}')
  now=$(date +%s)
  while IFS= read -r search; do
    key=$(jq -r .key <<<"$search")
    last=$(jq -r --arg key "$key" '.[$key] // 0' <<<"$state")
    if (( now - last < SEARCH_EVERY )); then
      _log "$key searched $(( (now - last) / 3600 )) h ago; next search after $(( SEARCH_EVERY / 3600 )) h"
      continue
    fi
    (( done++ < MAX_SEARCHES )) || break
    if [[ $(jq -r .app <<<"$search") == radarr ]]; then
      api "$RADARR_URL" "$RADARR_API_KEY" POST /api/v3/command "$(jq -c .command <<<"$search")" >/dev/null
    else
      api "$SONARR_URL" "$SONARR_API_KEY" POST /api/v3/command "$(jq -c .command <<<"$search")" >/dev/null
    fi
    _log "re-searching $key"
    state=$(jq --arg key "$key" --argjson now "$now" '.[$key] = $now' <<<"$state")
  done <<<"$searches"
  # Forget searches older than a week, so the file doesn't grow.
  jq --argjson now "$now" 'with_entries(select($now - .value < 7 * 86400))' <<<"$state" >"$STATE_FILE"
}

main "$@"
