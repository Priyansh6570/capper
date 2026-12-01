"""Scene effects: the vocabulary Claude tags script lines with, and how tagged lines become timed effects.

A line of the script can carry one effect (`fx`): weather or atmosphere drawn over the picture, an impact
(flash + camera shake), or just a sound for a fight. Stage 7 draws and mixes them. This module has no ffmpeg and no
drawing in it: it says WHAT happens WHEN, so the script engine, the exporter and the renderer agree.

Pacing rules (the user's brief): an effect lasts 5 s at most, roughly one every 1-2 minutes, and the loud ones
(thunder, fights, explosions) may come a little closer together than the ambient ones.
"""
from __future__ import annotations

import hashlib
import math
import random
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SFX_DIR = ROOT / "assets" / "fx" / "sfx"
SFX_EXTS = (".wav", ".mp3", ".ogg", ".flac", ".m4a", ".aac", ".oga")

MAX_SECONDS = 5.0          # no effect is on screen longer than this
AMBIENT_GAP_S = 55.0       # least time between the starts of two ambient effects (rain, snow, ...)
IMPACT_GAP_S = 14.0        # ... and of two impacts (thunder, explosion)
FIGHT_GAP_S = 32.0         # ... and of two fights (sword, fist): their hit sounds wear out fast
FIGHT_KEEP = 0.6           # share of the fights that pass the gap which really get hit sounds (the rest stay silent)
HIT_COUNTS = (1, 1, 1, 2, 2, 3)   # hits in one fight scene: mostly one or two, sometimes three
AMBIENT_PER_MINUTE = 1.0   # cap on ambient effects: about one a minute of video
ONE_SHOT_S = 4.5           # a thunderclap or blast rings out this long at most, past the picture's flash
START_OFFSET_S = 0.3       # an effect starts this long after its line does
SKIP_FIRST_S = 8.0         # nothing in the opening seconds, before the viewer is settled in


@dataclass(frozen=True)
class Kind:
    key: str
    label: str
    when: str                       # what the scene must show, as told to Claude
    impact: bool = False            # short and sharp (shares the impact cooldown) rather than ambient
    visual: str | None = None       # generator name in stages/fx_visuals.py, None = sound only
    opacity: float = 0.6            # how strongly the visual is blended over the picture (screen blend)
    seconds: float = MAX_SECONDS    # the visual's own length (an event is never longer than this)
    shake: float = 0.0              # seconds of camera shake at the start (0 = none)
    fade: tuple[float, float] = (0.5, 0.7)   # fade in / out of the visual
    sound: str | None = None        # base name of the sound file(s) in assets/fx/sfx
    sound_at: float = 0.0           # seconds into the event that the sound starts
    sound_gain: float = 1.0         # this kind's level relative to the project's effect volume
    fight: bool = False             # a fight: a few hit sounds at uneven moments instead of one long sound


KINDS: dict[str, Kind] = {k.key: k for k in (
    Kind("rain", "Rain", "rain is visibly falling in the scene, or the scene is plainly a rainy one",
         visual="rain", opacity=0.55, sound="rain", sound_gain=0.7),
    Kind("snow", "Snowfall", "snow or a blizzard is falling in the scene (not merely cold or winter-themed words)",
         visual="snow", opacity=0.7, sound="wind", sound_gain=0.5),
    Kind("thunder", "Thunder", "lightning or thunder strikes: a storm, heavenly tribulation lightning, a bolt of lightning "
         "attack", impact=True, visual="thunder", opacity=0.9, seconds=1.6, shake=0.55, fade=(0.0, 0.0),
         sound="thunder", sound_at=0.25, sound_gain=1.0),
    Kind("explosion", "Explosion", "a big blast, a crater-making impact or a shattering explosion",
         impact=True, visual="explosion", opacity=0.9, seconds=1.4, shake=0.6, fade=(0.0, 0.0),
         sound="explosion", sound_at=0.0, sound_gain=1.0),
    Kind("sword_fight", "Weapon clash", "characters fight with swords, spears or other metal weapons (only in the "
         "fighting panels themselves)", impact=True, fight=True, sound="sword", sound_gain=0.9),
    Kind("fist_fight", "Fist fight", "characters fight with fists, kicks or bare-handed martial arts (only in the "
         "fighting panels themselves)", impact=True, fight=True, sound="punch", sound_gain=0.95),
    Kind("embers", "Fire and embers", "fire, flames or burning, or a fiery power, is shown",
         visual="embers", opacity=0.75, sound="fire", sound_gain=0.6),
    Kind("fog", "Mist", "mist, fog or an eerie haze fills the scene",
         visual="fog", opacity=0.45, fade=(0.9, 1.1), sound=None),
    Kind("qi_aura", "Qi aura", "a character gathers, radiates or releases qi, energy or spiritual power (a glowing aura)",
         visual="qi_aura", opacity=0.7, sound="qi", sound_gain=0.6),
)}

PHASE_ONE = tuple(KINDS)    # the kinds Claude may tag today
NONE = "none"


def normalize(kind) -> str | None:
    """The kind's key when `kind` is one we can produce, else None (also for "none" or junk)."""
    return kind if isinstance(kind, str) and kind in KINDS else None


def prompt_rules() -> str:
    """What to tell Claude about the `fx` field of a block."""
    kinds = "\n".join(f"  - \"{k.key}\": {k.when}" for k in KINDS.values())
    return (
        "- `fx`: an optional scene effect the video shows over the block's frames, or \"none\". Most blocks are "
        "\"none\": pick one for roughly one block in eight at most, and only when the block's own scene plainly "
        "shows it (not when it is merely mentioned, remembered or compared to something). Never the same effect on "
        "two blocks in a row, and never invent one the scene does not call for. The choices:\n" + kinds + "\n")


def sound_files(name: str) -> list[Path]:
    """The sound files for `name`: `<name>.<ext>` and `<name>_<anything>.<ext>`, sorted."""
    if not SFX_DIR.is_dir():
        return []
    return sorted(p for p in SFX_DIR.iterdir() if p.suffix.lower() in SFX_EXTS
                  and (p.stem == name or p.stem.startswith(name + "_")))


def _hit_times(key: str, order: int, seconds: float) -> list[float]:
    """Offsets (s from the start of the scene) of the hit sounds: one to three, at uneven moments that differ from
    scene to scene (the same scene always gets the same ones)."""
    rng = random.Random(f"{key}|{order}")
    times, at = [], rng.uniform(0.3, 1.1)
    for _ in range(rng.choice(HIT_COUNTS)):
        if at + 0.3 > seconds:
            break
        times.append(round(at, 2))
        at += rng.uniform(0.55, 1.9)
    return times


def _pick(files: list[Path], *salt) -> Path | None:
    if not files:
        return None
    digest = hashlib.sha1("|".join(map(str, salt)).encode()).digest()
    return files[digest[0] % len(files)]


@dataclass
class Sound:
    file: Path
    at: float            # seconds from the start of the whole video
    seconds: float       # how long it plays (it is cut and faded to this)
    gain: float
    loop: bool = False   # repeat the file when it is shorter than `seconds`


@dataclass
class Event:
    kind: str
    order: int                    # the script line it belongs to
    start: float                  # seconds from the start of the whole video
    seconds: float
    shake: float = 0.0
    sounds: list[Sound] = field(default_factory=list)

    @property
    def spec(self) -> Kind:
        return KINDS[self.kind]


def settings_of(media: dict | None) -> dict:
    """The project's effect settings with defaults filled in. `media` is media_settings.json."""
    raw = (media or {}).get("fx") or {}
    return {"enabled": bool(raw.get("enabled", True)), "sound": bool(raw.get("sound", True)),
            "volume": max(0.0, min(2.0, float(raw.get("volume", 0.5)))),
            "opacity": max(0.1, min(1.0, float(raw.get("opacity", 1.0)))),
            "disabled": [k for k in (raw.get("disabled") or []) if k in KINDS]}


def plan(lines: list[dict], total_s: float, config: dict) -> list[Event]:
    """Events for the tagged lines. Each `lines` entry is {order, fx, start, seconds}: the line's tag and where it
    sits on the timeline. Applies the spacing rules (see the constants) and the project's switches; an event that
    breaks one is dropped, never moved."""
    cfg = settings_of({"fx": config})
    if not cfg["enabled"]:
        return []
    events: list[Event] = []
    last_ambient = last_impact = last_fight = -1e9
    ambient_cap = max(1, math.ceil(total_s / 60.0 * AMBIENT_PER_MINUTE))
    ambient_n = 0
    for line in sorted(lines, key=lambda x: x["start"]):
        key = normalize(line.get("fx"))
        if key is None or key in cfg["disabled"]:
            continue
        spec = KINDS[key]
        start = line["start"] + START_OFFSET_S
        if start < SKIP_FIRST_S:
            continue
        seconds = min(MAX_SECONDS, spec.seconds, max(0.0, line["seconds"] - START_OFFSET_S))
        if seconds < 0.8:
            continue
        if spec.fight:
            if start - last_fight < FIGHT_GAP_S or random.Random(f"keep|{line['order']}").random() > FIGHT_KEEP:
                continue
        elif spec.impact:
            if start - last_impact < IMPACT_GAP_S:
                continue
        else:
            if start - last_ambient < AMBIENT_GAP_S or ambient_n >= ambient_cap:
                continue
            if events and not events[-1].spec.impact and start < events[-1].start + events[-1].seconds:
                continue
        event = Event(key, line["order"], round(start, 3), round(seconds, 3), min(spec.shake, seconds))
        if cfg["sound"] and spec.sound:
            files = sound_files(spec.sound)
            if spec.fight:
                for i, offset in enumerate(_hit_times(key, line["order"], seconds)):
                    file = _pick(files, key, line["order"], i)
                    if file:
                        event.sounds.append(Sound(file, event.start + offset, min(1.6, seconds - offset),
                                                  spec.sound_gain * cfg["volume"]))
            else:
                file = _pick(files, key, line["order"])
                if file:
                    at = spec.sound_at
                    event.sounds.append(Sound(file, event.start + at, ONE_SHOT_S if spec.impact else max(0.5, seconds - at),
                                              spec.sound_gain * cfg["volume"], loop=spec.visual in
                                              ("rain", "snow", "embers", "qi_aura")))
        if not event.sounds and spec.visual is None:
            continue        # a fight with no sound files has nothing to show
        events.append(event)
        if spec.fight:
            last_fight = start
        elif spec.impact:
            last_impact = start
        else:
            last_ambient = start
            ambient_n += 1
    return events
