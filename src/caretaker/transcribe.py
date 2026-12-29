"""Speech-to-text for voice messages, so audio uploads reach the session as text.

Slack voice memos arrive as m4a with no transcript of their own (the workspace's
own transcription is usually `{"status": "none"}`), and a claude session cannot
listen to audio. faster-whisper does it locally on CPU — but it drags in
ctranslate2/av/onnxruntime (~115 MB), which nothing else needs. So it stays OUT of the project dependencies: this
module runs itself as a script in an ephemeral `uv run --with faster-whisper`
environment (cached after the first call) and reads back the text on stdout.

    from caretaker import transcribe
    if transcribe.is_audio(path):
        text = transcribe.transcribe(path)

Model files land in ~/.cache/huggingface on first use. `base` int8 runs about
real-time on a single core in ~200 MB; WHISPER_MODEL overrides it
(`tiny` is lighter, `small` more accurate and too big for 512 MB of RAM).

The ephemeral env resolves fresh every time the cache misses, so an upstream
release can break it with no change here: av 19.0.1 dropped the
`metadata_errors` argument faster-whisper 1.2.1 still passes to `av.open()`,
and every voice message failed until av was pinned below it (2026-10-10).
Hence AV_PIN — raise it once faster-whisper itself moves.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

AUDIO_SUFFIXES = {".m4a", ".mp3", ".wav", ".ogg", ".oga", ".opus", ".webm", ".aac", ".flac"}
AV_PIN = os.environ.get("WHISPER_AV_PIN", "av<19")
MODEL = os.environ.get("WHISPER_MODEL", "base")
TIMEOUT_S = int(os.environ.get("WHISPER_TIMEOUT_S", "600"))


def is_audio(path):
    return Path(path).suffix.lower() in AUDIO_SUFFIXES


def uv_bin():
    return os.environ.get("UV_BIN") or shutil.which("uv") \
        or str(Path.home() / ".local" / "bin" / "uv")


def transcribe(path, timeout_s=TIMEOUT_S):
    """Return the spoken text of an audio file. Raises if the subprocess fails."""
    result = subprocess.run(
        [uv_bin(), "run", "--no-project", "--with", "faster-whisper",
         "--with", AV_PIN,
         "python", str(Path(__file__).resolve()), str(path)],
        capture_output=True, text=True, timeout=timeout_s)
    if result.returncode != 0:
        raise RuntimeError(f"transcription failed: {result.stderr.strip()[-400:]}")
    return result.stdout.strip()


def main(argv):
    from faster_whisper import WhisperModel  # only present in the ephemeral env

    model = WhisperModel(MODEL, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(argv[1])
    print(" ".join(segment.text.strip() for segment in segments).strip())


if __name__ == "__main__":
    main(sys.argv)
