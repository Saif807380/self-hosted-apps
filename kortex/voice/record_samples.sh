#!/usr/bin/env bash
# Records the user's voice for the M5 benchmark (PRD FR-5.3): sentences Kortex
# will hear, "hey kortex" a few times, and some talk without it (to count false
# wake-ups). Run it in a terminal; it shows each line, counts down, records.
#
# Recordings stay on this machine, outside the repo, in a folder only you can read.
#
#   record_samples.sh [--sentences] [folder]    --sentences: only the sentences again
set -euo pipefail

ONLY_SENTENCES=false
if [[ "${1:-}" == "--sentences" ]]; then
  ONLY_SENTENCES=true
  shift
fi
OUT="${1:-$HOME/.local/share/kortex/voice-samples}"
mkdir -p "$OUT"
chmod 700 "$OUT"

SENTENCES=(
  "Set the brightness to forty percent and turn on dark mode."
  "Open Firefox and search for the weather in Bangalore tomorrow."
  "Find my Vietnam visa in Google Drive."
  "What does my lease agreement say about the notice period?"
  "Block sleep for two hours while I watch this."
  "Summarise the latest Pydantic AI release notes."
  "Switch the audio output to my headphones."
  "What's on my Sri Lanka itinerary for Mirissa?"
  "Turn the volume down to twenty five percent."
  "Show me the PDFs I added to Drive this month."
)
WAKE_TIMES=5
TALK_SECONDS=20

record() {  # file, seconds
  # SIGINT lets pw-record finish the WAV header properly.
  timeout -s INT "$2" pw-record --rate 16000 --channels 1 --format s16 "$1" || true
}

countdown() {
  local second  # its own variable: the sentence loop's file number is `n`
  for second in 3 2 1; do printf '%s… ' "$second"; sleep 1; done
  printf 'speak now\n'
}

echo "Recording to $OUT with the default microphone: $(wpctl inspect @DEFAULT_AUDIO_SOURCE@ | sed -n 's/.*node.description = "\(.*\)"/\1/p')"
echo "Speak normally, at your usual distance from the laptop."
echo

rm -f "$OUT"/sentence-*.wav
: > "$OUT/sentences.txt"
for i in "${!SENTENCES[@]}"; do
  n=$(printf '%02d' $((i + 1)))
  printf '\n[%s/%s] Read this aloud:\n    %s\n' "$n" "${#SENTENCES[@]}" "${SENTENCES[$i]}"
  countdown
  record "$OUT/sentence-$n.wav" 7
  printf '%s\t%s\n' "sentence-$n.wav" "${SENTENCES[$i]}" >> "$OUT/sentences.txt"
done

if $ONLY_SENTENCES; then
  echo
  echo "Done: ${#SENTENCES[@]} sentences in $OUT"
  exit 0
fi

for i in $(seq 1 "$WAKE_TIMES"); do
  printf '\n[wake %s/%s] Say "hey kortex", then pause.\n' "$i" "$WAKE_TIMES"
  countdown
  record "$OUT/wake-$i.wav" 3
done

printf '\nLast: talk for %s seconds about anything (your day, this room), without saying "hey kortex".\n' "$TALK_SECONDS"
countdown
record "$OUT/talk.wav" "$TALK_SECONDS"

echo
echo "Done: $(ls "$OUT"/*.wav | wc -l) recordings in $OUT"
