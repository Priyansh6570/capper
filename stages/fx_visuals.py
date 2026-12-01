"""Draws the scene effects' pictures (see fx.py) as small black-background clips, once, and caches them.

Every clip is light on black, so stage 7 can lay it over the video with a `screen` blend: black changes nothing, the
light adds to the frame, and the blend's opacity decides how strong it is. The clips are drawn at half of full HD
(they are soft by nature) and scaled up by the render. Nothing here is random between runs: a seeded generator makes
the same clip every time, so the cache is stable.
"""
from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fx  # noqa: E402
import gpu  # noqa: E402
from config import NO_CONSOLE, ROOT  # noqa: E402

CACHE = ROOT / "cache" / "fx"
FPS = 24
LANDSCAPE = (960, 540)
PORTRAIT = (540, 960)
VERSION = 1       # bump to redraw every cached clip


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _blank(size):
    img = Image.new("RGB", size, (0, 0, 0))
    return img, ImageDraw.Draw(img)


def _glow(img: Image.Image, radius: float, strength: float = 1.0) -> Image.Image:
    """The image with a soft bloom added (so lines and sparks shine instead of looking drawn)."""
    blur = img.filter(ImageFilter.GaussianBlur(radius))
    return Image.fromarray(np.clip(np.asarray(img, np.float32) + np.asarray(blur, np.float32) * strength, 0, 255)
                           .astype(np.uint8))


def _rgb(color, level: float):
    return tuple(int(max(0, min(255, c * level))) for c in color)


def _noise(size, cells: int, rng) -> np.ndarray:
    """Smooth noise in 0..1, `cells` blobs wide."""
    w, h = size
    small = rng.random((max(2, int(cells * h / w)), cells)).astype(np.float32)
    img = Image.fromarray((small * 255).astype(np.uint8)).resize((w, h), Image.BICUBIC)
    return np.asarray(img, np.float32) / 255.0


# --------------------------------------------------------------------------- #
# each generator yields PIL frames; `size` is (w, h) and `n` the number of frames
# --------------------------------------------------------------------------- #
def rain(size, n, rng):
    w, h = size
    layers = []
    for count, speed, length, width, level in ((220, 1300, 26, 1, 0.55), (110, 1900, 46, 2, 0.9)):
        layers.append({"x": rng.random(count) * (w + 200) - 100, "y": rng.random(count) * h,
                       "speed": speed * (0.85 + 0.3 * rng.random(count)), "length": length * (0.8 + 0.4 * rng.random(count)),
                       "width": width, "level": level})
    slant = 0.18
    for f in range(n):
        img, draw = _blank(size)
        for layer in layers:
            y = (layer["y"] + layer["speed"] * f / FPS) % (h + 60) - 30
            x = (layer["x"] - slant * (layer["speed"] * f / FPS)) % (w + 200) - 100
            for xi, yi, ln in zip(x, y, layer["length"]):
                draw.line((xi, yi, xi - slant * ln, yi + ln), fill=_rgb((190, 205, 235), layer["level"]), width=layer["width"])
        yield img.filter(ImageFilter.GaussianBlur(0.6))


def snow(size, n, rng):
    w, h = size
    flakes = []
    for count, speed, radius, level, blur in ((140, 60, 1.6, 0.6, 0.6), (70, 110, 2.6, 0.85, 0.9), (22, 180, 5.5, 0.9, 2.2)):
        flakes.append({"x": rng.random(count) * w, "y": rng.random(count) * h, "speed": speed * (0.8 + 0.4 * rng.random(count)),
                       "r": radius * (0.7 + 0.6 * rng.random(count)), "phase": rng.random(count) * 6.28,
                       "sway": 18 + 26 * rng.random(count), "level": level, "blur": blur})
    for f in range(n):
        t = f / FPS
        base = Image.new("RGB", size, (0, 0, 0))
        for layer in flakes:
            img, draw = _blank(size)
            y = (layer["y"] + layer["speed"] * t) % (h + 20) - 10
            x = (layer["x"] + layer["sway"] * np.sin(t * 1.3 + layer["phase"])) % w
            for xi, yi, r in zip(x, y, layer["r"]):
                draw.ellipse((xi - r, yi - r, xi + r, yi + r), fill=_rgb((235, 242, 255), layer["level"]))
            base = Image.fromarray(np.maximum(np.asarray(base), np.asarray(img.filter(ImageFilter.GaussianBlur(layer["blur"])))))
        yield base


def embers(size, n, rng):
    w, h = size
    count = 130
    x0, y0 = rng.random(count) * w, rng.random(count) * h
    speed, sway, phase = 45 + 90 * rng.random(count), 12 + 30 * rng.random(count), rng.random(count) * 6.28
    radius, life = 1.2 + 2.4 * rng.random(count), 3.0 + 3.0 * rng.random(count)
    heat = rng.random(count)
    for f in range(n):
        t = f / FPS
        img, draw = _blank(size)
        for i in range(count):
            age = ((t + x0[i] / w * life[i]) % life[i]) / life[i]          # 0 = born at the bottom, 1 = gone at the top
            y = h * (1.05 - age * 1.1)
            x = x0[i] + sway[i] * math.sin(t * 1.7 + phase[i]) + speed[i] * 0.15 * age
            level = math.sin(math.pi * min(1.0, age * 1.15)) ** 0.7 * (0.75 + 0.25 * math.sin(t * 17 + phase[i] * 3))
            color = (255, int(110 + 100 * heat[i] * (1 - age)), int(30 + 40 * heat[i]))
            r = radius[i] * (1.0 - 0.45 * age)
            draw.ellipse((x - r, y - r, x + r, y + r), fill=_rgb(color, level))
        yield _glow(img, 2.5, 0.9)


def fog(size, n, rng):
    w, h = size
    wide = (w * 2, h)
    layers = [(_noise(wide, 6, rng), 14.0, 0.7), (_noise(wide, 11, rng), -24.0, 0.45)]
    for f in range(n):
        t = f / FPS
        total = np.zeros((h, w), np.float32)
        for field_, speed, weight in layers:
            shift = int(speed * t * 3) % w
            total += field_[:, shift:shift + w] * weight
        total = np.clip((total - 0.35) * 1.6, 0, 1) * 0.65
        rise = np.linspace(0.55, 1.0, h, dtype=np.float32)[:, None]      # thicker toward the ground
        grey = (total * rise * 255).astype(np.uint8)
        yield Image.fromarray(np.stack([grey * 0.92, grey * 0.97, grey], axis=-1).astype(np.uint8))


def qi_aura(size, n, rng):
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    count = 90
    x0, speed, phase = rng.random(count) * w, 70 + 110 * rng.random(count), rng.random(count) * 6.28
    radius, born = 1.3 + 2.2 * rng.random(count), rng.random(count)
    for f in range(n):
        t = f / FPS
        pulse = 0.65 + 0.35 * math.sin(t * 4.2)
        glow = np.clip(1.0 - np.abs(xx - w / 2) / (w * 0.62), 0, 1) ** 1.6 * np.clip((yy / h) * 1.15 - 0.15, 0, 1) ** 1.3
        rim = np.clip(1.0 - (np.hypot((xx - w / 2) / (w / 2), (yy - h / 2) / (h / 2)) - 0.55) * 2.0, 0, 1) * 0.0
        field_ = (glow * pulse + rim) * 0.75
        base = np.stack([field_ * 120, field_ * 200, field_ * 255], axis=-1)
        img = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))
        draw = ImageDraw.Draw(img)
        for i in range(count):
            age = (t * speed[i] / h + born[i]) % 1.0
            y = h * (1.05 - age * 1.15)
            x = x0[i] + 22 * math.sin(t * 2.0 + phase[i])
            level = math.sin(math.pi * age) * (0.7 + 0.3 * math.sin(t * 13 + phase[i]))
            r = radius[i]
            draw.ellipse((x - r, y - r, x + r, y + r), fill=_rgb((190, 235, 255), level))
        yield _glow(img, 3.0, 0.6)


def _bolt(draw, rng, size, x_start, level):
    """A forked lightning bolt from the top edge: a jagged main line with a few shorter branches."""
    w, h = size
    def path(x, y, length, spread, steps):
        points = [(x, y)]
        for _ in range(steps):
            x += rng.normal(0, spread)
            y += length / steps
            points.append((x, y))
        return points
    main = path(x_start, -5, h * 0.95, 26, 14)
    draw.line(main, fill=_rgb((235, 240, 255), level), width=4)
    draw.line(main, fill=_rgb((255, 255, 255), level), width=2)
    for _ in range(3):
        k = int(rng.integers(3, len(main) - 3))
        branch = path(main[k][0], main[k][1], h * rng.uniform(0.18, 0.35), 24, 6)
        branch = [(x + (i * 7 * (1 if rng.random() > 0.5 else -1)), y) for i, (x, y) in enumerate(branch)]
        draw.line(branch, fill=_rgb((225, 232, 255), level * 0.8), width=2)


def thunder(size, n, rng):
    w, h = size
    bolt_x = w * rng.uniform(0.3, 0.7)
    flashes = ((0.10, 0.9, 0.30), (0.62, 0.45, 0.22))      # (start s, peak, decay s)
    for f in range(n):
        t = f / FPS
        level = 0.0
        for start, peak, decay in flashes:
            if t >= start:
                level = max(level, peak * math.exp(-(t - start) / decay * 2.2))
        img = Image.new("RGB", size, _rgb((205, 215, 255), level * 0.55))
        draw = ImageDraw.Draw(img)
        if 0.10 <= t < 0.42:
            _bolt(draw, np.random.default_rng(7), size, bolt_x, min(1.0, 0.4 + 1.6 * math.exp(-(t - 0.10) * 6)))
        if 0.62 <= t < 0.82:
            _bolt(draw, np.random.default_rng(11), size, w - bolt_x * 0.8, 0.7 * math.exp(-(t - 0.62) * 8))
        yield _glow(img, 6.0, 1.0)


def explosion(size, n, rng):
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    cx, cy = w * 0.5, h * 0.52
    dist = np.hypot(xx - cx, yy - cy) / (w * 0.5)
    sparks = rng.random((70, 3))
    for f in range(n):
        t = f / FPS
        flash = math.exp(-t * 9.0)
        core = np.clip(1.0 - dist / (0.25 + t * 0.9), 0, 1) ** 1.5 * flash
        ring_r = t * 1.5
        ring = np.exp(-((dist - ring_r) ** 2) / 0.004) * math.exp(-t * 2.4)
        field_ = np.clip(core * 1.3 + ring * 0.55, 0, 1)
        img = Image.fromarray(np.stack([field_ * 255, field_ * 205, field_ * 150], axis=-1).astype(np.uint8))
        draw = ImageDraw.Draw(img)
        for angle, speed, size_ in sparks:
            a = angle * 6.2832
            d = (0.1 + speed * 1.1) * t * w * 0.55
            x, y = cx + math.cos(a) * d, cy + math.sin(a) * d * 0.8 + 60 * t * t * size_
            level = max(0.0, 1.0 - t / 1.1)
            draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=_rgb((255, 200, 120), level))
        yield _glow(img, 5.0, 0.7)


GENERATORS = {"rain": rain, "snow": snow, "embers": embers, "fog": fog, "qi_aura": qi_aura,
              "thunder": thunder, "explosion": explosion}


# --------------------------------------------------------------------------- #
# the cache
# --------------------------------------------------------------------------- #
def clip_path(kind: str, portrait: bool = False) -> Path | None:
    """The cached clip for effect `kind` (drawn now when it is not there yet), or None when it has no picture
    or drawing it failed. Never raises: a missing effect must not fail a render."""
    spec = fx.KINDS.get(kind)
    if spec is None or spec.visual is None or spec.visual not in GENERATORS:
        return None
    size = PORTRAIT if portrait else LANDSCAPE
    out = CACHE / f"v{VERSION}_{spec.visual}_{size[0]}x{size[1]}.mp4"
    if out.is_file():
        return out
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        frames = int(round(spec.seconds * FPS))
        rng = np.random.default_rng(sum(map(ord, spec.visual)))
        part = out.with_name(out.name + ".part")
        cmd = [gpu.ffmpeg_path(), "-y", "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{size[0]}x{size[1]}", "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast",
               "-crf", "14", "-pix_fmt", "yuv420p", "-f", "mp4", str(part)]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, **NO_CONSOLE)
        try:
            for frame in GENERATORS[spec.visual](size, frames, rng):
                proc.stdin.write(frame.convert("RGB").tobytes())
            proc.stdin.close()
            if proc.wait() != 0:
                raise RuntimeError("ffmpeg could not encode the clip")
        finally:
            if proc.poll() is None:
                proc.kill()
        part.replace(out)
        return out
    except Exception as e:  # noqa: BLE001
        print(f"  [fx] could not draw {kind}: {type(e).__name__}: {e}")
        return None


if __name__ == "__main__":      # python -m stages.fx_visuals [kind ...]: draw (and time) the clips
    import time
    for name in sys.argv[1:] or list(fx.KINDS):
        for portrait in (False, True):
            t0 = time.perf_counter()
            path = clip_path(name, portrait)
            if path:
                print(f"{name:12s} {'portrait ' if portrait else 'landscape'} {path.stat().st_size / 1e3:7.0f} KB  {time.perf_counter() - t0:5.1f}s  {path}")
