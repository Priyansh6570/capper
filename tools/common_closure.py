"""Builds the shared closure clip (assets/closure/closure.mp4): the end-of-series thank-you every project can use.

Same family as the shared call-to-action (tools/common_cta.py, whose logo, icons, mascots, comic wall, halftone
background and sound effects it reuses): a 1080p manga-style animation, no project name in the words, so one
clip serves every series. The story is told with infographics: a chapter path that reaches its flag, a
"new chapter -> recap -> video -> you" loop, a heart burst of thanks, a comment box being typed in.

    python tools/common_closure.py --voice     # voice the 5 lines -> assets/closure/audio/ (once; edit LINES to redo)
    python tools/common_closure.py             # full render -> assets/closure/closure.mp4
    python tools/common_closure.py --preview   # 640x360, quicker
    python tools/common_closure.py --still 6.5 # one PNG at that second -> assets/closure/still.png
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
import common_cta as C                      # noqa: E402  (art, easing, compositing and sound helpers)
from common_cta import (H, W, FPS, RED, INK, PAPER, GREY, SR, clamp, prog, out_cubic, in_out, out_back, lerp,  # noqa: E402
                        Frame, background, comic_wall, speed_lines, flash, scene_logo)

OUT_DIR = ROOT / "assets" / "closure"
AUDIO_DIR = OUT_DIR / "audio"

# (pace, text): the approved script, with "this series" instead of the series name so one clip fits every project.
LINES = [
    ("calm", "We have reached the latest chapter of this series."),
    ("reveal", "But this is not the end. If new chapters come out, we will cover them right here, in this same series."),
    ("calm", "Thank you for staying with us until the very end. It truly means a lot to us."),
    ("calm", "We would love new suggestions. If there is a story you want us to recap next, "
             "tell us in the comments, and let us discuss it together."),
    ("calm", "Thank you for being such a wonderful audience. See you in the next story."),
]
LEAD, GAP, TAIL = 0.8, 0.5, 2.6


def mascot(*args, **kwargs):
    """No chibi characters in the closure video."""
    return None


def fnt(name, size):
    return ImageFont.truetype(str(C.ASSETS / "fonts" / name), size)


# --------------------------------------------------------------------------- voice
def make_voice():
    """Voice LINES with the same engine/voice a project without settings uses (stage 6), into assets/closure/audio."""
    from manifest import Manifest, Panel
    from stages import s6_tts as s6
    panels = [Panel(id=f"closure_{k:02d}", bbox=[0, 0, 0, 0], order=k, crop=None, emotion=pace, script_line=text)
              for k, (pace, text) in enumerate(LINES, start=1)]
    work = OUT_DIR / "_voice_work"
    work.mkdir(parents=True, exist_ok=True)
    s6.voice(Manifest(chapter_id="common_closure", source_pdf="", work_dir=str(work), beats=panels), work / "audio")
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    for k in range(1, len(LINES) + 1):
        src = next((work / "audio").glob(f"*{k:02d}*.wav"), None) or sorted((work / "audio").glob("*.wav"))[k - 1]
        (AUDIO_DIR / f"closure_{k:02d}.wav").write_bytes(src.read_bytes())
    print("voiced ->", AUDIO_DIR)


def voice_lengths():
    out = []
    for k in range(1, len(LINES) + 1):
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                            str(AUDIO_DIR / f"closure_{k:02d}.wav")], capture_output=True, text=True, check=True)
        out.append(float(r.stdout.strip()))
    return out


def timeline(lens):
    starts, t = [], LEAD
    for d in lens:
        starts.append(t)
        t += d + GAP
    return starts, t - GAP + TAIL


def build_scenes(starts, total):
    names = ["latest", "continues", "thanks", "suggest", "outro"]
    bounds = [0.0] + [s - 0.15 for s in starts[1:]] + [total]
    return {n: (bounds[i], bounds[i + 1] - bounds[i]) for i, n in enumerate(names)}


# --------------------------------------------------------------------------- extra sprites
class Art(C.Art):
    def __init__(self):
        super().__init__()
        self.flag = self._flag()
        self.play = self._play()
        self.stamp = None

    @staticmethod
    def _flag(size=340):
        s, ss = size, C.SS
        im = Image.new("RGBA", (s * ss, s * ss), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
        d.rounded_rectangle([s * ss * .16, s * ss * .06, s * ss * .22, s * ss * .96], radius=s * ss * .03, fill=PAPER)
        d.polygon([(s * ss * .22, s * ss * .08), (s * ss * .90, s * ss * .22), (s * ss * .22, s * ss * .52)], fill=RED, outline=PAPER)
        d.line([(s * ss * .22, s * ss * .08), (s * ss * .90, s * ss * .22), (s * ss * .22, s * ss * .52)], fill=PAPER, width=int(ss * 6), joint="curve")
        return im.resize((s, s), Image.LANCZOS)

    @staticmethod
    def _play(size=360):
        s, ss = size, C.SS
        im = Image.new("RGBA", (s * ss, s * ss), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
        d.rounded_rectangle([s * ss * .06, s * ss * .2, s * ss * .94, s * ss * .8], radius=s * ss * .14, fill=RED, outline=PAPER, width=int(ss * 12))
        d.polygon([(s * ss * .42, s * ss * .35), (s * ss * .42, s * ss * .65), (s * ss * .68, s * ss * .5)], fill=PAPER)
        return im.resize((s, s), Image.LANCZOS)


def text_sprite(text, font, fill=PAPER, shadow=RED, pad=14, off=5):
    probe = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    l, t, r, b = probe.textbbox((0, 0), text, font=font)
    im = Image.new("RGBA", (r - l + 2 * pad + off, b - t + 2 * pad + off), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    if shadow:
        d.text((pad - l + off, pad - t + off), text, font=font, fill=shadow)
    d.text((pad - l, pad - t), text, font=font, fill=fill)
    return im


_TXT = {}


def txt(text, size=64, face="Poppins-ExtraBold.ttf", fill=PAPER, shadow=RED):
    key = (text, size, face, fill, shadow)
    if key not in _TXT:
        _TXT[key] = text_sprite(text, fnt(face, size), fill, shadow)
    return _TXT[key]


def pill(w, h, fill=GREY, outline=PAPER, bw=6):
    ss = C.SS
    im = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    d.rounded_rectangle([bw * ss, bw * ss, (w - bw) * ss, (h - bw) * ss], radius=h * ss // 2 - bw * ss, fill=fill, outline=outline, width=bw * ss)
    return im.resize((w, h), Image.LANCZOS)


# --------------------------------------------------------------------------- scenes
def ring_sprite(frac, size=520, width=46, color=RED, track=(58, 58, 68)):
    """A circular progress ring filled to `frac` (0..1), drawn big and shrunk smooth."""
    ss = C.SS
    im = Image.new("RGBA", (size * ss, size * ss), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    box = [width * ss // 2 + 4, width * ss // 2 + 4, size * ss - width * ss // 2 - 4, size * ss - width * ss // 2 - 4]
    d.ellipse(box, outline=track, width=width * ss)
    if frac > 0.002:
        d.arc(box, -90, -90 + 360 * min(1.0, frac), fill=color, width=width * ss)
    return im.resize((size, size), Image.LANCZOS)


def scene_latest(fr, art, t, T):
    """Line 1: a progress ring fills to 100% (every chapter covered), turns into a check, and a stamp slams in."""
    s0, dur = T
    lt = t - s0
    head = out_back(prog(lt, 0.15, 0.5))
    fr.put(txt("LATEST CHAPTER REACHED", 78, "Anton-Regular.ttf"), W / 2, 190, head, alpha=min(1, head * 2))
    cx, cy = W / 2, 560
    frac = in_out(prog(lt, 0.4, 2.0))
    done = lt > 2.45
    pop = out_back(prog(lt, 0.3, 0.5))
    fr.put(ring_sprite(frac, color=(255, 255, 255) if done else RED), cx, cy, pop, alpha=min(1, pop * 2))
    if not done:
        fr.put(txt(f"{int(frac * 100)}%", 150, "Anton-Regular.ttf", shadow=None), cx, cy, pop)
        fr.put(txt("CHAPTERS COVERED", 34, shadow=None), cx, cy + 120, pop, alpha=min(1, pop * 2))
    else:
        cp = out_back(prog(lt, 2.45, 0.45), 2.2)
        d = fr.draw()
        pts = [(cx - 100, cy + 5), (cx - 30, cy + 78), (cx + 110, cy - 80)]
        k = clamp(cp)
        seg1 = clamp(k * 2); seg2 = clamp(k * 2 - 1)
        p1 = (lerp(pts[0][0], pts[1][0], seg1), lerp(pts[0][1], pts[1][1], seg1))
        d.line([pts[0], p1], fill=RED, width=40, joint="curve")
        if seg2 > 0:
            p2 = (lerp(pts[1][0], pts[2][0], seg2), lerp(pts[1][1], pts[2][1], seg2))
            d.line([pts[1], p2], fill=RED, width=40, joint="curve")
        if lt - 2.45 < 0.35:
            speed_lines(fr, lt * 3, (1 - (lt - 2.45) / .35) * .55, cx, cy, color=RED, inner=290)
    sp = out_back(prog(lt, 2.75, 0.35), 2.4)
    if sp > 0:
        lab = txt("ALL CAUGHT UP", 96, "Anton-Regular.ttf", fill=RED, shadow=None)
        box = Image.new("RGBA", (lab.width + 70, lab.height + 36), (0, 0, 0, 0))
        bd = ImageDraw.Draw(box)
        bd.rounded_rectangle([4, 4, box.width - 5, box.height - 5], radius=22, outline=RED, width=9, fill=(14, 14, 20, 235))
        box.alpha_composite(lab, (35, 18))
        fr.put(box, cx, 925, sp, rot=-4, alpha=min(1, sp * 2))


def arrow(fr, x0, x1, y, p, color=PAPER):
    if p <= 0:
        return
    xe = lerp(x0, x1, out_cubic(p))
    d = fr.draw()
    d.line([(x0, y), (xe, y)], fill=color, width=12)
    if p > 0.6:
        d.polygon([(xe + 26, y), (xe - 6, y - 24), (xe - 6, y + 24)], fill=color)


def scene_continues(fr, art, t, T):
    """Line 2: NEW CHAPTER -> RECAP -> VIDEO -> YOU, then a return line labelled SAME SERIES: it repeats."""
    s0, dur = T
    lt = t - s0
    head = out_back(prog(lt, 0.15, 0.5))
    fr.put(txt("THE STORY CONTINUES", 84, "Anton-Regular.ttf"), W / 2 + 40, 215, head, alpha=min(1, head * 2))
    steps = [(art.book, "NEW CHAPTER"), (art.pen, "NEW RECAP"), (art.play, "NEW VIDEO"), (art.heart, "YOU")]
    xs = [W / 2 + (i - 1.5) * 430 + 40 for i in range(4)]
    cy = H / 2 + 20
    t0s = [0.7, 1.9, 3.1, 4.3]
    for i, (ic, label) in enumerate(steps):
        p = prog(lt, t0s[i], 0.45)
        if p > 0:
            sc = lerp(1.6, 1.0, out_cubic(p)) * (1 + 0.015 * math.sin(lt * 3 + i))
            fr.put(art.panel, xs[i], cy, sc, rot=(-3 if i % 2 else 3), alpha=min(1, p * 2))
            fr.put(ic, xs[i] + 12, cy - 8, sc * (0.78 if i < 3 else 1.0), alpha=min(1, p * 2.2))
            fr.put(txt(label, 40, shadow=None), xs[i] + 12, cy + 270, min(1, p * 1.5), alpha=min(1, p * 2))
            if lt - t0s[i] < 0.3:
                speed_lines(fr, lt * 3, (1 - (lt - t0s[i]) / .3) * .45, xs[i], cy, color=RED, inner=170)
        if i < 3:
            arrow(fr, xs[i] + 190, xs[i + 1] - 200, cy, prog(lt, t0s[i] + 0.55, 0.5), RED)
    # the return line: a loop back under the cards
    rp = prog(lt, 5.1, 0.9)
    if rp > 0:
        d = fr.draw()
        yb = cy + 350
        xa, xb = xs[3], xs[0]
        xe = lerp(xa, xb, out_cubic(rp))
        d.line([(xa, cy + 310), (xa, yb)], fill=PAPER, width=10)
        d.line([(xa, yb), (xe, yb)], fill=PAPER, width=10)
        if rp > 0.95:
            d.line([(xb, yb), (xb, cy + 330)], fill=PAPER, width=10)
            d.polygon([(xb, cy + 300), (xb - 22, cy + 338), (xb + 22, cy + 338)], fill=PAPER)
        tag = prog(lt, 5.6, 0.4)
        if tag > 0:
            fr.put(txt("SAME SERIES, EVERY TIME", 40, shadow=None), (xa + xb) / 2, yb + 52, out_back(tag), alpha=min(1, tag * 2))
    fr.put(art.bell, W - 150, 170, 0.6 * out_back(prog(lt, 4.6, 0.5)), rot=math.sin(lt * 14) * 14 * math.exp(-max(0, lt - 4.6) * 1.2), glow=RED)
    mascot(fr, art, 12, "l", lt, 0.4, y=H - 150, scale=0.62, hold=dur - 0.4)
    mascot(fr, art, 8, "r", lt, 2.6, y=H - 150, scale=0.62, hold=dur - 0.4)


def scene_thanks(fr, art, t, T):
    """Line 3: a big heart beats over a burst of confetti and small hearts; THANK YOU drops in letter by letter."""
    s0, dur = T
    lt = t - s0
    hp = out_back(prog(lt, 0.2, 0.7), 2.2)
    beat = 1 + 0.07 * max(0, math.sin(lt * 5.2)) ** 3
    for k in range(3):
        ph = ((lt * 0.5 - k / 3) % 1.0)
        r = 200 + 520 * ph
        ring = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse([W / 2 - r, 400 - r, W / 2 + r, 400 + r], outline=RED + (int(220 * (1 - ph) * hp),), width=6)
        fr.im.alpha_composite(ring)
    big = C.icon_heart(420)
    fr.put(big, W / 2, 400, hp * beat, alpha=min(1, hp * 2))
    rng = np.random.default_rng(11)
    for i in range(46):                                       # confetti
        t0 = 0.6 + rng.uniform(0, 3.2)
        p = prog(lt, t0, 2.6)
        if p <= 0 or p >= 1:
            continue
        x = rng.uniform(120, W - 120) + 30 * math.sin(lt * 2 + i)
        y = lerp(-40, H + 40, p)
        col = (RED, PAPER, (255, 205, 205), (255, 140, 150))[i % 4]
        sp = Image.new("RGBA", (26, 14), col + (255,))
        fr.put(sp, x, y, 1.0, rot=(lt * 220 + i * 40) % 360, alpha=1 - 0.4 * p)
    for i in range(7):                                        # small hearts rising
        t0 = 1.0 + i * 0.45
        p = prog(lt, t0, 2.2)
        if 0 < p < 1:
            fr.put(art.heart, W / 2 + (i - 3) * 190 + 40 * math.sin(lt * 3 + i), 700 - 520 * out_cubic(p), 0.38 + 0.05 * (i % 3), alpha=(1 - p) * 1.0)
    word, d = "THANK YOU", fr.draw()
    f = art.wordmark
    total = sum(d.textlength(ch, font=f) for ch in word) + 14 * (len(word) - 1)
    x = W / 2 - total / 2
    for i, ch in enumerate(word):
        p = out_back(prog(lt, 1.0 + i * 0.07, 0.45))
        a = prog(lt, 1.0 + i * 0.07, 0.25)
        w_ = d.textlength(ch, font=f)
        if a > 0:
            layer = Image.new("RGBA", (W, H), (0, 0, 0, 0)); ld = ImageDraw.Draw(layer)
            y = 670 - (1 - p) * 70
            ld.text((x + 4, y + 5), ch, font=f, fill=RED + (int(255 * a),))
            ld.text((x, y), ch, font=f, fill=PAPER + (int(255 * a),))
            fr.im.alpha_composite(layer)
        x += w_ + 14
    sub = out_cubic(prog(lt, 2.2, 0.6))
    fr.put(txt("for staying until the very end", 50, shadow=None), W / 2, 935, 1.0, alpha=sub)
    mascot(fr, art, 6, "l", lt, 0.7, y=H - 180, scale=0.78, hold=dur - 0.3)
    mascot(fr, art, 5, "r", lt, 1.4, y=H - 180, scale=0.78, hold=dur - 0.3)


def scene_suggest(fr, art, t, T):
    """Line 4: a comment box types a suggestion, COMMENT is pressed, and bubbles pop up around it."""
    s0, dur = T
    lt = t - s0
    head = out_back(prog(lt, 0.15, 0.5))
    fr.put(txt("WHAT SHOULD WE RECAP NEXT?", 76, "Anton-Regular.ttf"), W / 2, 205, head, alpha=min(1, head * 2))
    bw, bh = 1240, 330
    bp = out_back(prog(lt, 0.5, 0.55))
    box = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    bd = ImageDraw.Draw(box)
    bd.rounded_rectangle([5, 5, bw - 6, bh - 6], radius=34, fill=(26, 26, 34, 245), outline=PAPER, width=7)
    bd.ellipse([48, 48, 128, 128], fill=RED, outline=PAPER, width=5)
    bd.text((88, 88), "Y", font=fnt("Poppins-ExtraBold.ttf", 46), fill=PAPER, anchor="mm")
    full = "Please recap this story next!"
    typed = int(clamp((lt - 1.3) / 2.2) * len(full))
    shown = full[:typed]
    placeholder = "Add a comment..."
    f = fnt("Poppins-Bold.ttf", 54)
    bd.text((160, 98), shown if typed else placeholder, font=f, fill=PAPER if typed else (120, 120, 132), anchor="lm")
    if int(lt * 2.4) % 2 == 0 and lt < 3.9:
        cx = 160 + bd.textlength(shown, font=f) + 6
        bd.rectangle([cx, 68, cx + 5, 128], fill=RED)
    bd.line([(48, 190), (bw - 48, 190)], fill=(70, 70, 82), width=3)
    fr.put(box, W / 2, 500, bp, alpha=min(1, bp * 2))
    # COMMENT button, pressed by the cursor
    sent = lt > 4.1
    press = 1 - 0.1 * math.sin(clamp((lt - 4.05) / 0.25) * math.pi)
    btn = art.sub_done if sent else Image.new("RGBA", (10, 10))
    cb = pill(330, 100, fill=(58, 58, 66) if sent else RED)
    fr.put(cb, W / 2 + 430, 590, bp * press, alpha=min(1, bp * 2))
    fr.put(txt("SENT!" if sent else "COMMENT", 44, shadow=None), W / 2 + 430, 590, bp * press, alpha=min(1, bp * 2))
    cp = in_out(prog(lt, 3.1, 0.9))
    cx, cy = lerp(W + 100, W / 2 + 470, cp), lerp(H + 100, 640, cp)
    if lt > 3.1:
        fr.put(art.cursor, cx, cy, 1.0 - 0.1 * (1 if 4.0 < lt < 4.2 else 0), alpha=1 - prog(lt, 5.0, .4))
    layout = [("heart", 330, 770, 0.8, "l", 4.3), ("star", W - 330, 770, 0.8, "r", 4.7), ("!", 230, 420, 0.8, "l", 5.1),
              ("?", W - 230, 420, 0.85, "r", 5.5), ("...", W / 2 - 40, 900, 0.7, "l", 5.9)]
    for kind, x, y, sc, side, t0 in layout:
        p = out_back(prog(lt, t0, 0.5), 2.0)
        if p <= 0:
            continue
        spr = (art.bub if side == "l" else art.bub_r)[kind]
        fr.put(spr, x, y + 10 * math.sin(lt * 1.7 + x), sc * p, alpha=min(1, p * 2.4))
        if 0 < lt - t0 < 0.3:
            speed_lines(fr, lt * 3, (1 - (lt - t0) / .3) * .4, x, y, color=RED, inner=130 * sc)
    mascot(fr, art, 12, "l", lt, 0.9, y=H - 120, scale=0.62, hold=dur - 0.3)
    mascot(fr, art, 11, "r", lt, 1.8, y=H - 120, scale=0.62, hold=dur - 0.3)


def scene_outro(fr, art, t, T):
    s0, dur = T
    lt = t - s0
    scene_logo(fr, art, t, T, outro=False)
    p = out_back(prog(lt, 1.4, 0.6))
    fr.put(txt("SEE YOU IN THE NEXT STORY", 62, shadow=RED), W / 2, 120, p, alpha=min(1, p * 2))


SCENE_FN = {"latest": scene_latest, "continues": scene_continues, "thanks": scene_thanks, "suggest": scene_suggest, "outro": scene_outro}
MOOD = {"latest": .5, "continues": .6, "thanks": .8, "suggest": .6, "outro": .35}


def render_frame(art, sc, t, total):
    name = max((k for k in sc if sc[k][0] <= t + 1e-6), key=lambda k: sc[k][0], default="latest")
    s0, dur = sc[name]
    lt = t - s0
    if name == "latest":                                  # opens on the flipping comic wall, then settles to the page
        dim = lerp(0.9, 0.0, in_out(prog(t, 0.2, 1.4)))
        base = background(t, MOOD[name])
        fr = Frame(C.Image.blend(comic_wall(t, max(dim, 0.001), 1.0), base, 1 - dim) if dim > 0.02 else base)
    else:
        fr = Frame(background(t, MOOD[name]))
    SCENE_FN[name](fr, art, t, (s0, dur))
    if name not in ("outro",):
        fr.put(art.logo_small, 130, 130, 1.0, alpha=out_cubic(prog(lt, 0, .5)) * .95)
    flash(fr, clamp(1 - lt / 0.22) * .5 if name != "latest" else 0)
    k = prog(t, 0, .5) * (1 - prog(t, total - 1.0, 1.0))
    if k < 1:
        fr.im.alpha_composite(Image.new("RGBA", (W, H), (0, 0, 0, int(255 * (1 - k)))))
    return fr.im.convert("RGB")


# --------------------------------------------------------------------------- audio
def mix_audio(starts, lens, total, sc, out_wav):
    n = int(total * SR) + SR
    track = np.zeros(n, np.float32); sfx = np.zeros(n, np.float32)

    def add(buf, x, t0, gain=1.0):
        i = int(t0 * SR)
        if i < 0:
            return
        x = x[: max(0, len(buf) - i)]
        buf[i:i + len(x)] += x * gain

    for k, s in enumerate(starts, start=1):
        add(track, C.read_voice(AUDIO_DIR / f"closure_{k:02d}.wav"), s)
    add(sfx, C.whoosh(0.7, 200, 2600), 0.0, 0.7)
    for i in range(14):
        add(sfx, C.tick(.05), 0.05 + i * (0.04 + i * 0.004), 1.2 - i * 0.04)
    s0 = sc["latest"][0]
    for i in range(20):                                   # the ring filling: ticks that speed up
        add(sfx, C.tick(.03), s0 + 0.4 + 2.0 * (i / 20) ** 0.9, .8)
    add(sfx, C.pop(480), s0 + .3, .8)
    add(sfx, C.chime(988, 1.6, .22), s0 + 2.45); add(sfx, C.thump(.5, 140, 45), s0 + 2.75, 1.0)
    s0 = sc["continues"][0]
    add(sfx, C.whoosh(.8, 200, 1500), s0 - .1, .6)
    for i, t0 in enumerate((0.7, 1.9, 3.1, 4.3)):
        add(sfx, C.thump(), s0 + t0 + .1, .9); add(sfx, C.chime([523, 659, 784, 988][i], 1.0, .14), s0 + t0 + .12)
        add(sfx, C.whoosh(.4, 300, 1200), s0 + t0 + .55, .35)
    add(sfx, C.bell_ring(2.2), s0 + 4.6); add(sfx, C.whoosh(.9, 250, 1400), s0 + 5.1, .4)
    s0 = sc["thanks"][0]
    add(sfx, C.whoosh(.8, 300, 1800), s0 - .1, .6); add(sfx, C.thump(.7, 150, 40), s0 + .35, 1.0); add(sfx, C.chime(784, 2.0, .3), s0 + .4)
    for i in range(9):
        add(sfx, C.pop(560 + i * 30, .14), s0 + 0.9 + i * .22, .35)
    add(sfx, C.chime(1175, 2.2, .18), s0 + 1.0)
    s0 = sc["suggest"][0]
    add(sfx, C.whoosh(.7, 250, 1500), s0 - .1, .5); add(sfx, C.pop(480), s0 + .55, 1.0)
    for i in range(int(2.2 * 12)):
        add(sfx, C.tick(.03), s0 + 1.3 + i / 12, .8)
    add(sfx, C.tick(.04), s0 + 4.08, 1.6); add(sfx, C.pop(400, .2), s0 + 4.1, .9); add(sfx, C.chime(988, 1.4, .2), s0 + 4.12)
    for i, t0 in enumerate((4.3, 4.7, 5.1, 5.5, 5.9)):
        add(sfx, C.pop(420 + i * 90), s0 + t0, 1.0); add(sfx, C.chime([659, 784, 880, 988, 1175][i], .9, .12), s0 + t0 + .04)
    s0 = sc["outro"][0]
    add(sfx, C.whoosh(1.0, 250, 1700), s0 - .05, .6); add(sfx, C.chime(660, 2.6, .3), s0 + .2); add(sfx, C.chime(990, 2.2, .16), s0 + .4)
    add(sfx, C.chime(1320, 2.0, .1), s0 + .6)
    p = C.pad(total) * 0.4
    vox = np.abs(track[:len(sfx)]); win = int(0.12 * SR)
    smooth = np.convolve(vox, np.ones(win, np.float32) / win, mode="same")
    duck = 1 - 0.75 * np.clip(smooth * 8, 0, 1)
    track = track / (np.percentile(np.abs(track[np.abs(track) > 0.01]), 99) or 1) * 0.85   # narration up to a clear level
    mixed = track + sfx * duck * 0.30 + np.pad(p, (0, n - len(p)))[:n] * duck
    mixed = mixed / max(1.0, np.max(np.abs(mixed)) / 0.95)
    mixed = mixed[: int(total * SR)]
    pcm = (np.clip(mixed, -1, 1) * 32767).astype("<i2")
    with wave.open(str(out_wav), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR); w.writeframes(pcm.tobytes())


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", action="store_true")
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--still", type=float)
    ap.add_argument("--out", default=str(OUT_DIR / "closure.mp4"))
    a = ap.parse_args()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if a.voice:
        make_voice(); return
    lens = voice_lengths()
    starts, total = timeline(lens)
    sc = build_scenes(starts, total)
    art = Art()
    print(f"voice {sum(lens):.1f}s, clip {total:.1f}s, scenes " + ", ".join(f"{k}@{v[0]:.1f}+{v[1]:.1f}" for k, v in sc.items()), flush=True)
    if a.still is not None:
        render_frame(art, sc, a.still, total).save(OUT_DIR / "still.png"); print("wrote", OUT_DIR / "still.png"); return
    wav = OUT_DIR / "_mix.wav"
    mix_audio(starts, lens, total, sc, wav)
    out = Path(a.out)
    size = (640, 360) if a.preview else (W, H)
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
           "-i", str(wav), "-vf", f"scale={size[0]}:{size[1]}:flags=lanczos,format=yuv420p",
           "-c:v", "libx264", "-preset", "medium" if not a.preview else "veryfast", "-crf", "17", "-profile:v", "high",
           "-r", str(FPS), "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "1", "-shortest", "-movflags", "+faststart", str(out)]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    nframes = int(total * FPS)
    for i in range(nframes):
        p.stdin.write(render_frame(art, sc, i / FPS, total).tobytes())
        if i % 60 == 0:
            print(f"  frame {i}/{nframes}", flush=True)
    p.stdin.close(); p.wait()
    wav.unlink(missing_ok=True)
    out.with_suffix(".json").write_text(json.dumps({"duration_s": round(total, 1), "size": [W, H], "shared": True}), encoding="utf-8")
    print("wrote", out)


if __name__ == "__main__":
    main()
