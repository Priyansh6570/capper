"""Renders short test clips of real chapters with scene effects, into effects/tests/.
The effect tags here come from simple keyword rules over the narration (the real pipeline gets them from Claude's
script pass); everything else (frames, voice, music, watermark, zoom) is the project's own render."""
import json, re, sys, time
from pathlib import Path
ROOT = Path(r'D:\Work\manhwa-recap')
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tools' / 'framer'))
import config, fx, chapter_backup
import projects as P
from manifest import Manifest
from stages import s7_assemble as s7

OUT = ROOT / 'effects' / 'tests'
OUT.mkdir(exist_ok=True)

RULES = [  # first match wins, most specific first
    ('thunder', r'\b(thunder|lightning|tribulation)\b'),
    ('explosion', r'\b(explosion|exploded|explodes|blast|detonat\w+)\b'),
    ('snow', r'\b(snow|snowfall|blizzard)\b'),
    ('rain', r'\b(rain|downpour)\b'),
    ('fist_fight', r'\b(punch\w*|fists?|kick\w*)\b'),
    ('sword_fight', r'\b(sword|blade|blades|spear|clash\w*|slash\w*)\b'),
    ('embers', r'\b(flames?|burning|inferno)\b'),
    ('fog', r'\b(mist|fog)\b'),
    ('qi_aura', r'\b(aura|qi)\b'),
]


def tag(text):
    for kind, rx in RULES:
        if re.search(rx, text, re.I):
            return kind
    return None


def window(lines, beats, seconds=170):
    """The run of consecutive lines of about `seconds` holding the most different tagged kinds."""
    best, best_i, best_j = -1, 0, 0
    for i in range(len(lines)):
        t, j, kinds, n = 0.0, i, set(), 0
        while j < len(lines) and t < seconds:
            t += beats[j].duration_s or 4
            k = tag(lines[j].get('text', ''))
            if k:
                kinds.add(k); n += 1
            j += 1
        score = len(kinds) * 10 + min(n, 8)
        if score > best:
            best, best_i, best_j = score, i, j
    return best_i, best_j


def render(slug, n, label):
    chapter_backup.restore(slug, n, ['frames', 'audio', 'pages'])
    work, out = P.chapter_work_dir(slug, n), P.chapter_output_dir(slug, n)
    with config.chapter_scope(work, out):
        cid = f'{slug}_ch{n}'
        m = Manifest.load(work)
        mapping = s7.load_mapping(m.chapter_id)
        settings = s7.load_media_settings(m.chapter_id)
        beats = [b for b in m.kept_panels() if b.order in mapping]
        lines = [mapping[b.order] for b in beats]
        i, j = window(lines, beats)
        beats, lines = beats[i:j], lines[i:j]
        sub = {}
        for b, ln in zip(beats, lines):
            k = tag(ln.get('text', ''))
            sub[b.order] = {**ln, **({'fx': k} if k else {})}
        print(f'{label}: lines {i+1}-{j} of {len(mapping)}, tags: ' +
              ', '.join(f"{o}:{v['fx']}" for o, v in sub.items() if v.get('fx')))
        if __import__('os').environ.get('NOFX'):
            settings = {**settings, 'fx': {'enabled': False}}
        plan = s7.prepare_render(beats, sub, settings, cover=settings.get('layout') == 'cover')
        out_file = OUT / f'{label}.mp4'
        out_file.unlink(missing_ok=True)
        t0 = time.time()
        s7.execute_render(plan, out_file)
        print(f'{label}: {plan.total:.0f}s rendered in {time.time()-t0:.0f}s -> {out_file}')


if __name__ == '__main__':
    for slug, n, label in [a.split(':') for a in sys.argv[1:]]:
        render(slug, int(n), label)
