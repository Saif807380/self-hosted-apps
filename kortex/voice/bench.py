"""M5's benchmark (PRD FR-5.3): speech-to-text and the wake word, on the user's own
recordings from record_samples.sh.

Speech-to-text: Parakeet TDT 0.6B v2 (int8, sherpa-onnx) against Whisper small.en
(int8, faster-whisper): word error rate, time per sentence, load time and peak memory.
Each engine runs in its own process, so peak memory is its own, with 4 CPU threads.

Wake word: sherpa-onnx's keyword spotter listening for "hey kortex" (and "hey
cortex", which sounds the same): how many of the wake recordings it catches, and how
often it fires on everything else, at a few sensitivity settings.

    uv run --with sherpa-onnx --with faster-whisper --with soundfile --with sentencepiece \\
        python voice/bench.py [samples-folder]
"""

import json
import re
import resource
import subprocess
import sys
import time
from pathlib import Path

MODELS = Path.home() / ".local/share/kortex/models"
SAMPLES = Path.home() / ".local/share/kortex/voice-samples"
PARAKEET = MODELS / "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
KWS = MODELS / "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
THREADS = 4
ENGINES = ("parakeet", "whisper-small.en")
WAKE_PHRASES = ("HEY KORTEX", "HEY CORTEX")
KWS_SETTINGS = [(threshold, score) for threshold in (0.15, 0.25, 0.35) for score in (1.0, 2.0)]

ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen " \
       "sixteen seventeen eighteen nineteen".split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def number_words(n: int) -> str:
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])
    if n < 1000:
        return ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + number_words(n % 100))
    return str(n)


def words(text: str) -> list[str]:
    """Text compared fairly: lower case, '40%' as 'forty percent', no punctuation."""
    text = text.lower().replace("%", " percent").replace("-", " ")
    text = re.sub(r"\d+", lambda m: number_words(int(m.group())), text)
    text = re.sub(r"[^a-z' ]", " ", text).replace("summarize", "summarise")
    return text.split()


def word_errors(reference: list[str], heard: list[str]) -> int:
    """Edit distance in words: substitutions, insertions and deletions."""
    row = list(range(len(heard) + 1))
    for i, ref_word in enumerate(reference, 1):
        previous, row[0] = row[0], i
        for j, heard_word in enumerate(heard, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (ref_word != heard_word))
    return row[-1]


def load_audio(path: Path):
    import soundfile

    audio, rate = soundfile.read(path, dtype="float32")
    assert rate == 16000, f"{path} is {rate} Hz"
    return audio


def transcriber(engine: str):
    """A function from 16 kHz float32 audio to text."""
    if engine == "parakeet":
        import sherpa_onnx

        recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(PARAKEET / "encoder.int8.onnx"), decoder=str(PARAKEET / "decoder.int8.onnx"),
            joiner=str(PARAKEET / "joiner.int8.onnx"), tokens=str(PARAKEET / "tokens.txt"),
            model_type="nemo_transducer", num_threads=THREADS,
        )

        def transcribe(audio) -> str:
            stream = recognizer.create_stream()
            stream.accept_waveform(16000, audio)
            recognizer.decode_stream(stream)
            return stream.result.text

        return transcribe
    from faster_whisper import WhisperModel

    model = WhisperModel("small.en", device="cpu", compute_type="int8", cpu_threads=THREADS,
                         download_root=str(MODELS / "faster-whisper"))

    def transcribe(audio) -> str:
        segments, _ = model.transcribe(audio, beam_size=1, language="en", vad_filter=True)
        return " ".join(segment.text.strip() for segment in segments)

    return transcribe


def run_engine(engine: str, samples: Path) -> dict:
    """In its own process: load the engine, transcribe every sentence, report."""
    started = time.monotonic()
    transcribe = transcriber(engine)
    load_s = time.monotonic() - started
    rows = []
    for line in (samples / "sentences.txt").read_text().splitlines():
        name, reference = line.split("\t", 1)
        audio = load_audio(samples / name)
        started = time.monotonic()
        heard = transcribe(audio)
        seconds = time.monotonic() - started
        rows.append({"file": name, "reference": reference, "heard": heard, "seconds": seconds,
                     "errors": word_errors(words(reference), words(heard)), "words": len(words(reference))})
    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    return {"engine": engine, "load_s": load_s, "peak_mb": peak_mb, "rows": rows}


def wake_word(samples: Path) -> list[dict]:
    """Catches on the wake recordings and false alarms on everything else, per setting."""
    import sentencepiece
    import sherpa_onnx

    pieces = sentencepiece.SentencePieceProcessor(model_file=str(KWS / "bpe.model"))
    keywords = KWS.parent / "kortex-keywords.txt"
    keywords.write_text("".join(
        " ".join(pieces.encode(phrase, out_type=str)) + " @HEY_KORTEX\n" for phrase in WAKE_PHRASES
    ))
    wakes = sorted(samples.glob("wake-*.wav"))
    others = sorted(samples.glob("sentence-*.wav")) + [samples / "talk.wav"]
    results = []
    for threshold, score in KWS_SETTINGS:
        spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(KWS / "tokens.txt"),
            encoder=str(KWS / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            decoder=str(KWS / "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            joiner=str(KWS / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            keywords_file=str(keywords), num_threads=1,
            keywords_threshold=threshold, keywords_score=score,
        )

        def detections(path: Path) -> int:
            import numpy

            stream = spotter.create_stream()
            audio = numpy.concatenate([load_audio(path), numpy.zeros(16000, dtype="float32")])
            found = 0
            for start in range(0, len(audio), 1600):  # 100 ms chunks, as a microphone delivers them
                stream.accept_waveform(16000, audio[start:start + 1600])
                while spotter.is_ready(stream):
                    spotter.decode_stream(stream)
                    if spotter.get_result(stream):
                        found += 1
                        spotter.reset_stream(stream)
            return found

        caught = sum(detections(path) > 0 for path in wakes)
        false_alarms = sum(detections(path) for path in others)
        seconds_of_other = sum(len(load_audio(path)) for path in others) / 16000
        results.append({"threshold": threshold, "score": score, "caught": caught, "of": len(wakes),
                        "false_alarms": false_alarms, "other_seconds": round(seconds_of_other)})
    return results


def main() -> None:
    if len(sys.argv) > 2 and sys.argv[1] == "--engine":
        print(json.dumps(run_engine(sys.argv[2], Path(sys.argv[3]))))
        return
    samples = Path(sys.argv[1]) if len(sys.argv) > 1 else SAMPLES
    reports = [
        json.loads(subprocess.run([sys.executable, __file__, "--engine", engine, str(samples)],
                                  check=True, capture_output=True, text=True).stdout.splitlines()[-1])
        for engine in ENGINES
    ]
    print("\nSpeech-to-text\n")
    print(f"{'engine':18} {'word errors':>12} {'per sentence':>13} {'slowest':>8} {'load':>6} {'peak RAM':>9}")
    for report in reports:
        rows = report["rows"]
        errors, total = sum(r["errors"] for r in rows), sum(r["words"] for r in rows)
        mean = sum(r["seconds"] for r in rows) / len(rows)
        print(f"{report['engine']:18} {errors:>4}/{total} {errors / total:>5.1%} {mean:>11.2f} s"
              f" {max(r['seconds'] for r in rows):>6.2f} s {report['load_s']:>4.1f} s {report['peak_mb']:>6.0f} MB")
    print("\nMistakes\n")
    for report in reports:
        for row in report["rows"]:
            if row["errors"]:
                print(f"  {report['engine']:16} {row['file']}: heard {row['heard']!r}")
    print("\nWake word (\"hey kortex\")\n")
    for result in wake_word(samples):
        print(f"  threshold {result['threshold']:.2f}, score {result['score']:.1f}: caught {result['caught']}/"
              f"{result['of']}, false alarms {result['false_alarms']} in {result['other_seconds']} s of other speech")


if __name__ == "__main__":
    main()
