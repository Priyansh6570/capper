"""Turns the raw sound files in effects/SFX into the trimmed, levelled ones the renderer uses (assets/fx/sfx).

    python tools/prepare_sfx.py            # every file in effects/SFX
    python tools/prepare_sfx.py thunder    # only names starting with that

What it does, by the file name's base (thunder_2 -> thunder):
  * one-shots (thunder, explosion, sword, punch): leading silence cut so the hit lands at 0.0 s (thunder and explosion
    keep a short lead-in so the crack is not clipped), length capped, faded out, levelled by PEAK;
  * ambient beds (rain, wind, fire, qi): the best `bed` seconds are picked (the steadiest stretch; for qi the strongest),
    faded in and out, levelled by loudness (RMS);
  * a file that sounds exactly like another one of the same name is skipped (it only wastes a variant).
The originals are never changed. Output is 48 kHz stereo wav.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import gpu  # noqa: E402

SRC = ROOT / "effects" / "SFX"
DEST = ROOT / "assets" / "fx" / "sfx"
SR = 8000          # analysis rate only

# base name -> how to cut and level it
SPEC = {
    "thunder":   {"kind": "shot", "length": 4.5, "fade": 1.6, "lead": 0.12, "peak_db": -1.0},
    "explosion": {"kind": "shot", "length": 4.0, "fade": 1.5, "lead": 0.05, "peak_db": -1.0},
    "sword":     {"kind": "shot", "length": 1.2, "fade": 0.25, "lead": 0.01, "peak_db": -2.0},
    "punch":     {"kind": "shot", "length": 1.0, "fade": 0.2, "lead": 0.01, "peak_db": -2.0},
    "rain":      {"kind": "bed", "length": 8.0, "fade": 0.6, "rms_db": -22.0, "pick": "steady"},
    "wind":      {"kind": "bed", "length": 8.0, "fade": 0.6, "rms_db": -21.0, "pick": "steady"},
    "fire":      {"kind": "bed", "length": 8.0, "fade": 0.6, "rms_db": -21.0, "pick": "steady"},
    "qi":        {"kind": "bed", "length": 8.0, "fade": 0.8, "rms_db": -21.0, "pick": "strong"},
}


def decode(path: Path) -> np.ndarray:
    raw = subprocess.run([gpu.ffmpeg_path(), "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)


def envelope_db(x: np.ndarray, win: float = 0.05) -> np.ndarray:
    n, size = len(x) // int(SR * win), int(SR * win)
    return 20 * np.log10(np.sqrt(np.mean(x[:n * size].reshape(n, size) ** 2, axis=1)) + 1e-9)


def onset(x: np.ndarray) -> float:
    """Seconds until the sound first gets within 20 dB of its loudest 50 ms."""
    env = envelope_db(x)
    hit = np.argmax(env >= env.max() - 20.0)
    return hit * 0.05


def best_bed(x: np.ndarray, length: float, pick: str) -> float:
    """Start (s) of the `length`-second stretch to keep: the steadiest (smallest swing in loudness) or the strongest."""
    env = envelope_db(x, 0.25)
    span = int(length / 0.25)
    if len(env) <= span:
        return 0.0
    margin = min(8, (len(env) - span) // 4)          # not the very start or end of the recording
    best, best_start = None, 0
    for i in range(margin, len(env) - span - margin + 1):
        window = env[i:i + span]
        score = -window.mean() if pick == "strong" else window.std() + 0.15 * abs(window.mean() - np.median(env))
        if best is None or score < best:
            best, best_start = score, i
    return best_start * 0.25


def signature(x: np.ndarray) -> tuple:
    env = envelope_db(x, 0.5)[:24]
    return tuple(np.round(env / 2).astype(int))


def process(path: Path, seen: dict) -> str:
    base = path.stem.rsplit("_", 1)[0] if path.stem.rsplit("_", 1)[-1].isdigit() else path.stem
    spec = SPEC.get(base)
    if spec is None:
        return f"{path.name}: skipped (no recipe for '{base}')"
    x = decode(path)
    sig = (base, signature(x))
    if sig in seen:
        return f"{path.name}: skipped (sounds exactly like {seen[sig]})"
    seen[sig] = path.name
    if spec["kind"] == "shot":
        start = max(0.0, onset(x) - spec["lead"])
        length = min(spec["length"], len(x) / SR - start)
    else:
        length = min(spec["length"], len(x) / SR)
        start = best_bed(x, length, spec["pick"])
    seg = x[int(start * SR):int((start + length) * SR)]
    if spec["kind"] == "shot":
        gain_db = spec["peak_db"] - 20 * np.log10(np.abs(seg).max() + 1e-9)
    else:
        gain_db = spec["rms_db"] - 20 * np.log10(np.sqrt(np.mean(seg ** 2)) + 1e-9)
    fade_in = 0.005 if spec["kind"] == "shot" else spec["fade"]
    out = DEST / f"{path.stem}.wav"
    DEST.mkdir(parents=True, exist_ok=True)
    chain = (f"atrim=start={start:.3f}:duration={length:.3f},asetpts=PTS-STARTPTS,"
             f"volume={gain_db:.2f}dB,afade=t=in:st=0:d={fade_in},"
             f"afade=t=out:st={max(0.0, length - spec['fade']):.3f}:d={spec['fade']},alimiter=limit=0.89")
    subprocess.run([gpu.ffmpeg_path(), "-y", "-v", "error", "-i", str(path), "-af", chain, "-ar", "48000", "-ac", "2",
                    str(out)], check=True)
    return f"{path.name}: {start:.2f}s +{length:.1f}s, {gain_db:+.1f} dB -> {out.name}"


def main() -> None:
    only = sys.argv[1:]
    seen: dict = {}
    for path in sorted(SRC.iterdir()):
        if path.suffix.lower() in (".wav", ".mp3", ".ogg", ".flac", ".m4a", ".aac") and \
                (not only or any(path.name.startswith(o) for o in only)):
            print(process(path, seen))


if __name__ == "__main__":
    main()
