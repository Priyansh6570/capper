"""Project storage for the framer's project system - no Flask here.

A "project" is one manhwa/manhua/manga series. Its folder holds `project.json`
(name, source URL, media settings and the chapter index: count, numbers, titles)
plus one folder per chapter that has been worked on:

    <projects folder>/<slug>/       the app's projects/, or the shared (Drive) projects folder
      project.json
      assets/                       uploaded music / voice ref / watermark / background / intro / outro
      chapters/<n>/
        chapter.json                that chapter's status/tone/...; only exists once it has progress
        <chapter>.pdf               the downloaded chapter (projects with a remembered source)

      merged/                       merged videos (+ their _branded.mp4 finals), so they sync with the project

    projects/<slug>/                always on this PC's disk: working files that must not sync
      cache/branding/               normalized intro/outro clips (regenerable)
      chapters/<n>/
        work/                       download/ pages/ framer/ frames/ audio/ ...
        output/                     recap.mp4, video_plan.json

Every chapter's state is its own file, so two people saving different chapters of one shared
project never write the same file. Schema 1 projects (all chapters inside project.json) are
migrated on first load.

`config.chapter_work_dir()`/`chapter_output_dir()` are redirected to a
project's `chapters/<n>/{work,output}` via `config.chapter_scope()` - see
config.py. Nothing here imports Flask; app.py wires this to routes.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Optional

import app_settings
import claude_cli
import config
import quality
import fx as fx_module
import tones
from config import OUTPUT_DIR, PROJECTS_DIR, WORK_DIR
from stages import tts_kokoro
from publishing.labels import MAX_DESCRIPTION, clean_tags
from stages.s7_assemble import DEFAULT_QUALITY, QUALITY
from atomic_io import atomic_write_text, read_json_with_backup_fallback

# Status rank - forward-only transitions (never downgraded automatically).
STATUS_RANK = {"not_started": 0, "downloaded": 1, "boxed": 2, "rendered": 3, "complete": 4}
SCHEMA_VERSION = 4
CHAPTER_FILE = "chapter.json"

_LOCK = threading.RLock()  # guards read-modify-write of project and chapter files; re-entrant because load() migrates


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return s or "project"


def _roots() -> list[Path]:
    """Folders that hold projects: the app's own projects/ and, if set, the shared projects folder."""
    shared = app_settings.projects_folder()
    return [PROJECTS_DIR] + ([shared] if shared and shared != PROJECTS_DIR else [])


def unique_slug(name: str) -> str:
    base = slugify(name)
    slug = base
    i = 2
    while any((root / slug).exists() for root in _roots()):
        slug = f"{base}-{i}"
        i += 1
    return slug


# --------------------------------------------------------------------------- #
# paths
# --------------------------------------------------------------------------- #
def project_dir(slug: str) -> Path:
    """The project's folder: project.json, settings assets and the downloaded chapters. New projects
    go to the shared projects folder when one is set. A folder chosen for this one project wins."""
    chosen = app_settings.project_folders().get(slug)
    if chosen:
        return chosen
    for root in _roots():
        if (root / slug / "project.json").is_file():
            return root / slug
    return (app_settings.projects_folder() or PROJECTS_DIR) / slug


def local_dir(slug: str) -> Path:
    """The project's folder on this PC's own disk, for working files that must not sync."""
    return PROJECTS_DIR / slug


def project_json_path(slug: str) -> Path:
    return project_dir(slug) / "project.json"


def story_memory_path(slug: str) -> Path:
    return project_dir(slug) / "story_memory.json"


def assets_dir(slug: str) -> Path:
    d = project_dir(slug) / "assets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def chapter_dir(slug: str, n) -> Path:
    return local_dir(slug) / "chapters" / str(n)


def stored_chapter_dir(slug: str, n) -> Path:
    return project_dir(slug) / "chapters" / str(n)


def stored_pdf(slug: str, n) -> Optional[Path]:
    """The chapter's downloaded PDF in the project folder, if it was stored there."""
    return next(iter(sorted(stored_chapter_dir(slug, n).glob("*.pdf"))), None)


def store_pdf(slug: str, n, pdf: Path) -> Path:
    """Put a finished download into the project folder. It is renamed into place only once fully
    copied, so a syncing folder never picks up a half-written chapter."""
    folder = stored_chapter_dir(slug, n)
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / pdf.name
    partial = final.with_name(final.name + ".part")
    shutil.copy2(pdf, partial)
    os.replace(partial, final)
    return final


def chapter_work_path(slug: str, n) -> Path:
    """Where the chapter's working files live. Creates nothing, so reading a chapter that has not been
    worked on leaves no folder behind."""
    return chapter_dir(slug, n) / "work"


def chapter_output_path(slug: str, n) -> Path:
    return chapter_dir(slug, n) / "output"


def _restore_cleared(slug: str, n) -> None:
    """A chapter whose heavy files were cleared after a Drive backup gets them back the first time
    its folders are used again (chapter_backup.py)."""
    import chapter_backup
    chapter_backup.ensure_local(slug, n)


def chapter_work_dir(slug: str, n) -> Path:
    """chapter_work_path, created: for code that is about to write into it."""
    _restore_cleared(slug, n)
    d = chapter_work_path(slug, n)
    d.mkdir(parents=True, exist_ok=True)
    return d


def chapter_output_dir(slug: str, n) -> Path:
    _restore_cleared(slug, n)
    d = chapter_output_path(slug, n)
    d.mkdir(parents=True, exist_ok=True)
    return d


def chapter_video_path(slug: str, n) -> Path:
    return chapter_output_path(slug, n) / "recap.mp4"


def merged_dir(slug: str) -> Path:
    """Merged videos live with the project (the shared/Drive folder when it is in one), so the
    result of a merge is shared too. Merges made before that, kept on this PC's disk, are moved
    over the first time the folder is used."""
    d = project_dir(slug) / "merged"
    d.mkdir(parents=True, exist_ok=True)
    legacy = local_dir(slug) / "merged"
    if legacy != d and legacy.is_dir():
        for old in legacy.iterdir():
            if old.is_file() and not (d / old.name).exists():
                shutil.move(str(old), str(d / old.name))
    return d


def branding_cache_dir(slug: str) -> Path:
    d = local_dir(slug) / "cache" / "branding"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _atomic_write(path: Path, text: str) -> None:
    # See atomic_io.py: temp file + os.replace (never a half-written
    # project.json/media_settings.json) plus a rolling `<path>.bak`.
    atomic_write_text(path, text)


# --------------------------------------------------------------------------- #
# schema helpers (dataclasses used only for shape/defaults; disk format is dict)
# --------------------------------------------------------------------------- #
def _default_watermark() -> dict:
    return {"enabled": False, "type": "text", "text": "", "file": None,
            "opacity": 0.12, "size": 0.12, "spacing": 1.0, "angle": -30}


def _default_background() -> dict:
    return {"mode": "blur", "file": None, "dim": 0.85}


def default_settings() -> dict:
    return {
        "music": {"mode": "default", "file": None},
        # Gains stage 7 applies to the narration and the music bed (1.0 = unchanged); the defaults
        # are s7_assemble's NARRATION_VOL / MUSIC_VOL.
        "audio": {"narration_vol": 2.5, "music_vol": 0.03},
        # engine: "chatterbox" clones the reference voice (mode/file); "kokoro" has no cloning and
        # speaks with one of its own voices (stages/tts_kokoro.py).
        "voice": {"mode": "default", "file": None, "engine": "chatterbox",
                  "kokoro_voice": tts_kokoro.DEFAULT_VOICE},
        "watermark": _default_watermark(),
        # mode: "blur" (default) | "image" | "video" - a video background is
        # played LOOPED behind the frames (see s7_assemble._resolve_video_
        # background); "dim" applies to either custom mode (brightness for
        # image, an approximate eq=brightness offset for video).
        "background": _default_background(),
        # Shorts (stages/s8_shorts.py) look like the main video unless `own_look` gives them a watermark
        # and a background of their own, with the same fields as the main ones.
        # `layout`: "frame" shows each frame whole over the background, "cover" fills the screen with it and puts
        # the watermark above.
        # `own_audio` gives them a music track and narration / music volumes of their own too (`music`, `audio`,
        # the same fields as the main ones).
        # `look`: the design of the quote shorts (amv/looks.py: ember, scroll, royal, neon, blood, frost); "auto" gives each series its own.
        # `auto_make`: the Shorts pipeline runs by itself for the chapters a pipeline run has rendered. On by
        # default (every short is a quote short, amv/styles.py `quote`); switch it off to make shorts only when asked.
        # `library`: the shorts' own music, tracks {id, name, theme, duration_s, drop_s, file} (short_music.py); stage 8 picks
        # the one that fits a short's theme, runs the short as long as it and mixes it in at `music_share` (the
        # narration gets the rest). With no tracks the music settings above apply.
        "shorts": {"layout": "frame", "auto_make": True, "look": "auto", "own_look": False, "watermark": _default_watermark(),
                   "library": [], "music_share": 0.4,
                   "background": _default_background(),
                   "own_audio": False, "music": {"mode": "default", "file": None},
                   "audio": {"narration_vol": 2.5, "music_vol": 0.03}},
        # Frame entry/exit animation for stage 7's render. "fade"/0.35s matches the crossfade
        # s7_assemble.py has always hardcoded. `zoom` alternates a slow zoom in / out per still
        # (peak scale `zoom_amount`), independent of the transition style; see s7_assemble.
        "animation": {"style": "fade", "direction": "left", "duration": 0.35,
                      "zoom": True, "zoom_amount": 1.06},
        # Text in frames is never blurred unless this is switched on; it then lets the editor's
        # manual blur regions reach the exported frames.
        "framing": {"blur_text": False},
        # Scene effects (fx.py): weather, flashes and fight sounds the video shows where the script tags them.
        # opacity scales every effect's picture; volume is the effects' level against the narration; `disabled`
        # lists effect keys switched off for this project.
        "fx": {"enabled": True, "sound": True, "volume": 0.5, "opacity": 1.0, "disabled": []},
        # Output size preset for the render, one of s7_assemble.QUALITY.
        "video": {"quality": DEFAULT_QUALITY, "layout": "frame"},
        # Intro/outro joined onto MERGED videos only (see branding.py). `file`
        # is a custom upload; None means the bundled recapper_intro/outro.mp4.
        # The flags are the project's remembered choice for its next merge.
        "branding": {"intro": {"enabled": True, "file": None},
                     "outro": {"enabled": True, "file": None}},
        # The voice the script is written in and the narration is delivered in. `tone` is the
        # project's default; a chapter can override it.
        "script": {"tone": tones.DEFAULT_TONE, "narration_type": "first_person", "style_reference": ""},
        # min_frame_s: the least time any one frame stays on screen (caps frames per block).
        # quality: how much of each panel the script step shows Claude (quality.py); a chapter can set its own.
        # balanced_max_side: the long edge, in px, of the panel images Balanced sends.
        "claude": {"series_brief": "", "comprehension_model": "opus", "narration_model": "sonnet",
                   "min_frame_s": 3, "quality": quality.DEFAULT,
                   "balanced_max_side": quality.DEFAULT_BALANCED_SIDE},
        # Batch automation (batch.py): wait for the user's review of each chapter's frames
        # before audio; Claude work is held once subscription usage reaches these percentages.
        # auto_wait_five_hour: wait out a reached five-hour limit and resume by itself (the weekly one
        # always asks); notifications: desktop toasts for finished / failed chapters and limit holds.
        # auto_offload: once a chapter's video is rendered and free disk space is under offload_below_gb,
        # back the chapter up to the project's Drive folder and clear it from this PC (chapter_backup.py).
        "batch": {"review_before_audio": False, "five_hour_pct": 70, "seven_day_pct": 60,
                  "auto_wait_five_hour": True, "notifications": True,
                  "auto_offload": False, "offload_below_gb": 10},
        # What the project's videos are uploaded with (see publishing/): the connected channel (its id), the title,
        # description, tags and thumbnail of the full videos, where {series}, {chapters} and {part} are filled in,
        # and whether finished shorts are queued for upload by themselves.
        "youtube": {"channel": None, "title": "{series} Recap | Chapters {chapters}",
                    "description": "Recap of {series}, chapters {chapters}.", "tags": [], "thumbnail": None,
                    "auto_shorts": True,
                    # a playlist link added to every short's description and posted as its first comment
                    "shorts_playlist": ""},
        # How often the project uploads (see services/planning.py): on which weekdays (0 = Monday, all seven =
        # daily) and the least video minutes each upload must hold.
        "plan": {"days": list(range(7)), "min_minutes": 30},
    }


def _default_title(n: int) -> str:
    return f"Episode {n}"


def _default_state() -> dict:
    return {"status": "not_started", "pdf": None, "video": None, "updated_at": None, "tone": None,
            "quality": None, "script_mode": None}


def _default_chapter(n: int, title: str = "") -> dict:
    return {"n": n, "title": title or _default_title(n), **_default_state()}


def new_project(name: str, url: str, slug: Optional[str] = None) -> dict:
    slug = slug or unique_slug(name)
    now = _now_iso()
    return {
        "schema": SCHEMA_VERSION, "slug": slug, "name": name.strip() or slug,
        "url": (url or "").strip(), "series_title": None, "source": "manual",
        "site": None,
        "created_at": now, "updated_at": now,
        "chapters": [], "settings": default_settings(),
    }


# --------------------------------------------------------------------------- #
# load / save / list
# --------------------------------------------------------------------------- #
def exists(slug: str) -> bool:
    return project_json_path(slug).is_file()


def _to_ranges(numbers: list[int]) -> list[list[int]]:
    ranges: list[list[int]] = []
    for n in sorted(numbers):
        if ranges and n == ranges[-1][1] + 1:
            ranges[-1][1] = n
        else:
            ranges.append([n, n])
    return ranges


def _from_ranges(ranges: list[list[int]]) -> list[int]:
    return [n for first, last in ranges for n in range(first, last + 1)]


def _chapter_state_path(slug: str, n) -> Path:
    return stored_chapter_dir(slug, n) / CHAPTER_FILE


_STATES_CACHE: dict[str, tuple[float, dict]] = {}
_STATES_REFRESHING: set[str] = set()
_STATES_TTL = 30.0  # seconds between background re-reads of a project's chapter files
_STATES_READERS = 16  # opening a file on Drive costs ~0.3s of latency, not bandwidth, so read many at once
_STATES_GUARD = threading.Lock()


def _states_disk_path(slug: str) -> Path:
    """A copy of the chapter states on this PC's own disk, so starting the app never waits on Drive."""
    return PROJECTS_DIR / ".state_cache" / f"{slug}.json"


def _states_key(slug: str) -> str:
    """The cache key: the slug plus where its folder is, so moving a project (or a test reusing a slug) never
    serves another folder's states."""
    return f"{slug}|{os.path.normcase(str(project_dir(slug)))}"


def _load_states_disk(slug: str) -> Optional[dict[int, dict]]:
    try:
        raw = json.loads(_states_disk_path(slug).read_text(encoding="utf-8"))
        if raw.get("key") != _states_key(slug):
            return None
        return {int(k): v for k, v in raw["states"].items()}
    except (OSError, ValueError, AttributeError, KeyError):
        return None


def _save_states_disk(slug: str, states: dict[int, dict]) -> None:
    try:
        path = _states_disk_path(slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"key": _states_key(slug), "states": {str(k): v for k, v in states.items()}}),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass   # only a cache


def _refresh_states(slug: str) -> None:
    try:
        states = _read_stored_states(slug)
        with _STATES_GUARD:
            _STATES_CACHE[_states_key(slug)] = (time.monotonic(), states)
        _save_states_disk(slug, states)
    except Exception:  # noqa: BLE001 - keep serving the stale copy
        pass
    finally:
        _STATES_REFRESHING.discard(_states_key(slug))


def _refresh_states_later(slug: str) -> None:
    with _STATES_GUARD:
        if _states_key(slug) in _STATES_REFRESHING:
            return
        _STATES_REFRESHING.add(_states_key(slug))
    threading.Thread(target=_refresh_states, args=(slug,), daemon=True).start()


def _stored_states(slug: str) -> dict[int, dict]:
    """The state of every chapter that has a chapter.json, keyed by chapter number. Never waits on Drive once
    the project has been read before: the copy in memory (or, after a restart, the one saved on this PC's disk)
    is returned at once and a background thread refreshes it when it is older than _STATES_TTL. Only the very
    first read of a project ever blocks. save_chapter updates the cache in place."""
    import copy
    hit = _STATES_CACHE.get(_states_key(slug))
    if hit is None:
        disk = _load_states_disk(slug)
        if disk is not None:
            hit = (0.0, disk)          # stale on purpose: the refresh below corrects it
            _STATES_CACHE[_states_key(slug)] = hit
    if hit:
        if time.monotonic() - hit[0] >= _STATES_TTL:
            _refresh_states_later(slug)
        return copy.deepcopy(hit[1])
    states = _read_stored_states(slug)
    _STATES_CACHE[_states_key(slug)] = (time.monotonic(), copy.deepcopy(states))
    _save_states_disk(slug, states)
    return states


def _read_stored_states(slug: str) -> dict[int, dict]:
    root = project_dir(slug) / "chapters"
    try:
        folders = [f for f in root.iterdir() if f.name.isdigit()] if root.is_dir() else []
    except OSError:
        folders = []

    def read(folder: Path):
        try:
            return int(folder.name), read_json_with_backup_fallback(folder / CHAPTER_FILE)
        except (OSError, ValueError):
            return None

    with ThreadPoolExecutor(_STATES_READERS) as pool:
        return dict(r for r in pool.map(read, folders) if r)


def save_chapter(slug: str, ch: dict) -> None:
    """Write chapter `ch`'s state to its own file, in its own folder, and only when it has any: two people
    saving different chapters never write the same file."""
    state = {k: v for k, v in ch.items() if k not in ("n", "title")}
    path = _chapter_state_path(slug, ch["n"])
    if state == _default_state() and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps({"n": ch["n"], **state}, indent=2, ensure_ascii=False))
    with _STATES_GUARD:      # keep the cache current instead of dropping it (a re-read waits on Drive)
        hit = _STATES_CACHE.get(_states_key(slug))
        if hit:
            hit[1][int(ch["n"])] = {"n": ch["n"], **state}
            _save_states_disk(slug, hit[1])


def _migrate_chapters(slug: str, data: dict) -> None:
    """Schema 1 kept every chapter in project.json. Move each chapter's state into its own file and
    rewrite project.json without them. The old file is kept once as project.json.v1, and a chapter
    file that already exists (written by someone who migrated first) is never replaced."""
    legacy = project_json_path(slug)
    original = legacy.with_name(legacy.name + ".v1")
    if not original.exists():
        shutil.copy2(legacy, original)
    for ch in data["chapters"]:
        if not _chapter_state_path(slug, ch["n"]).exists():
            save_chapter(slug, {**_default_chapter(ch["n"]), **ch})
    data["schema"] = 2
    save(data)


def _chapters_from_index(slug: str, data: dict) -> list[dict]:
    titles = data.get("chapter_titles", {})
    states = _stored_states(slug)
    chapters = []
    for n in _from_ranges(data.get("chapter_ranges", [])):
        ch = _default_chapter(n, titles.get(str(n), ""))
        ch.update({k: v for k, v in states.get(n, {}).items() if k not in ("n", "title")})
        chapters.append(ch)
    return chapters


def _has_legacy_settings(data: dict) -> bool:
    settings = data.get("settings", {})
    return "gemini" in settings or "script_engine" in settings


def _migrate_settings(slug: str, data: dict) -> None:
    """Schema 2 kept the script voice under settings.gemini, beside a Gemini model and a script engine
    choice. Keep the voice as settings.script and drop the rest. The old file is kept once as
    project.json.v2."""
    path = project_json_path(slug)
    original = path.with_name(path.name + ".v2")
    if not original.exists():
        shutil.copy2(path, original)
    settings = data["settings"]
    voice = settings.pop("gemini", {})
    settings.pop("script_engine", None)
    settings["script"] = {**{k: voice[k] for k in ("tone", "narration_type", "style_reference") if k in voice},
                          **settings.get("script", {})}
    data["schema"] = 3
    _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False))


def _migrate_auto_shorts(slug: str, data: dict) -> None:
    """Schema 3 made shorts by themselves after a pipeline run. Schema 4 pauses that (settings.shorts.auto_make
    is off by default), including in projects that had saved it on. The old file is kept once as project.json.v3."""
    path = project_json_path(slug)
    original = path.with_name(path.name + ".v3")
    if not original.exists():
        shutil.copy2(path, original)
    if "shorts" in data.get("settings", {}):
        data["settings"]["shorts"]["auto_make"] = False
    data["schema"] = SCHEMA_VERSION
    _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False))


def load(slug: str) -> dict:
    # Falls back to project.json.bak if the primary file is missing, empty,
    # or unparsable - see atomic_io.py.
    data = read_json_with_backup_fallback(project_json_path(slug))
    if "chapters" in data:
        with _LOCK:
            data = read_json_with_backup_fallback(project_json_path(slug))   # it may have been migrated while we waited
            if "chapters" in data:
                _migrate_chapters(slug, data)
                data = read_json_with_backup_fallback(project_json_path(slug))
    if _has_legacy_settings(data):
        with _LOCK:
            data = read_json_with_backup_fallback(project_json_path(slug))
            if _has_legacy_settings(data):
                _migrate_settings(slug, data)
                data = read_json_with_backup_fallback(project_json_path(slug))
    if data.get("schema", SCHEMA_VERSION) < SCHEMA_VERSION:
        with _LOCK:
            data = read_json_with_backup_fallback(project_json_path(slug))
            if data.get("schema", SCHEMA_VERSION) < SCHEMA_VERSION:
                _migrate_auto_shorts(slug, data)
                data = read_json_with_backup_fallback(project_json_path(slug))
    data["chapters"] = _chapters_from_index(slug, data)
    data.setdefault("schema", SCHEMA_VERSION)
    data.setdefault("site", None)
    data.setdefault("settings", default_settings())
    settings = default_settings()
    _deep_merge(settings, data["settings"])
    data["settings"] = settings
    for ch in data["chapters"]:
        ch["tone"] = tones.normalize(ch.get("tone"))
        ch["quality"] = quality.normalize(ch.get("quality"))
        ch["script_mode"] = quality.normalize(ch.get("script_mode"))
    data["settings"]["script"]["tone"] = tones.normalize(data["settings"]["script"].get("tone")) or tones.DEFAULT_TONE
    return data


def _deep_merge(base: dict, override: dict) -> None:
    """Fold `override` into `base`, keeping only keys `base` defines so retired settings drop out."""
    for k, v in (override or {}).items():
        if k not in base:
            continue
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


def save(project: dict) -> None:
    """Write the project-level data: settings, the source and the chapter index (count, numbers, titles).
    A chapter's own state is saved with save_chapter."""
    chapters = project["chapters"]
    project["updated_at"] = _now_iso()
    document = {k: v for k, v in project.items() if k not in ("chapters", "detail_limit")}
    document.update(
        chapter_count=len(chapters), chapter_ranges=_to_ranges([ch["n"] for ch in chapters]),
        chapter_titles={str(ch["n"]): ch["title"] for ch in chapters if ch["title"] != _default_title(ch["n"])})
    _atomic_write(project_json_path(project["slug"]), json.dumps(document, indent=2, ensure_ascii=False))


def create(name: str, url: str) -> dict:
    project = new_project(name, url)
    project_dir(project["slug"]).mkdir(parents=True, exist_ok=True)
    assets_dir(project["slug"])
    save(project)
    return project


def delete(slug: str) -> None:
    """Remove everything of the project: its folder in every projects folder (the shared one included)
    and any chapter folders a run left in the app's legacy work/ and output/ trees. Raises OSError,
    listing what is left, if something could not be removed."""
    folders = [root / slug for root in _roots()]
    if slug in app_settings.project_folders():
        folders.append(app_settings.project_folders()[slug])
    folders += [d for tree in (WORK_DIR, OUTPUT_DIR) if tree.is_dir() for d in tree.glob(f"{slug}_ch*")]
    leftovers = []
    for folder in filter(Path.exists, folders):
        shutil.rmtree(folder, onexc=lambda _func, path, _exc: leftovers.append(str(path)))
    if leftovers:
        raise OSError("Couldn't delete: " + ", ".join(sorted(set(leftovers))[:5]))


def relocate(slug: str, folder: str, move: bool = True) -> Path:
    """Make `folder` the project's folder on this PC (empty: back to <projects folder>/<slug>). With
    `move` the existing project folder is moved there, absolute paths stored in its JSON files
    included; without it the folder is only pointed at (it must then already hold the project).
    Raises ValueError for an unusable folder."""
    old = project_dir(slug)
    target = Path(folder.strip()).expanduser() if folder.strip() else (app_settings.projects_folder() or PROJECTS_DIR) / slug
    if target.resolve() == old.resolve():
        return old
    if move:
        if target.exists() and any(target.iterdir()):
            raise ValueError(f"{target} is not empty. Choose an empty or new folder, or untick 'Move the files'.")
        if str(target.resolve()).lower().startswith(str(old.resolve()).lower() + os.sep):
            raise ValueError("The new folder can't be inside the project's current folder.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.rmdir()
        shutil.move(str(old), str(target))
        _rebase_paths(target, str(old), str(target))
    elif not (target / "project.json").is_file():
        raise ValueError(f"{target} doesn't contain a project (project.json is missing).")
    default = (app_settings.projects_folder() or PROJECTS_DIR) / slug
    app_settings.set_project_folder(slug, "" if target == default else str(target))
    write_all_media_snapshots(slug)
    return target


def _cover_stamp(folder: Path) -> int:
    """The cover file's mtime (0 when there is none), so the page can cache-bust a new cover."""
    try:
        return int((folder / "cover.jpg").stat().st_mtime)
    except OSError:
        return 0


def _running_chapters(folder: Path) -> int:
    """Chapters still going through a live batch (batch.json), for the Projects screen."""
    try:
        batch = json.loads((folder / "batch.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if batch.get("status") not in ("running", "paused"):
        return 0
    return sum(1 for c in batch.get("chapters", []) if c.get("state") not in ("done", "failed", "cancelled"))


def list_projects() -> list[dict]:
    out = []
    seen = set()
    chosen = app_settings.project_folders()
    folders = [chosen[s] for s in sorted(chosen)]
    folders += sorted(d for root in _roots() if root.is_dir() for d in root.iterdir())
    for d in folders:
        slug = next((s for s, p in chosen.items() if p == d), d.name)
        if slug in seen or not (d / "project.json").is_file():
            continue
        seen.add(slug)
        try:
            p = load(slug)
        except Exception:  # noqa: BLE001 - a corrupt project.json must not sink the list
            continue
        counts: dict[str, int] = {}
        for ch in p["chapters"]:
            counts[ch["status"]] = counts.get(ch["status"], 0) + 1
        out.append({
            "slug": p["slug"], "name": p["name"], "url": p["url"],
            "chapters": len(p["chapters"]), "counts": counts, "running": _running_chapters(d),
            "description": p.get("description") or "", "cover": _cover_stamp(d),
            "updated_at": max([p.get("updated_at") or "", *(ch["updated_at"] or "" for ch in p["chapters"])]),
        })
    out.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
    return out


# --------------------------------------------------------------------------- #
# chapters
# --------------------------------------------------------------------------- #
def fill_chapters(project: dict, chapters: list[dict]) -> dict:
    """Replace the chapter list, preserving status/pdf/video for numbers that
    already existed (a re-fetch or a manual range must not reset progress)."""
    existing = {ch["n"]: ch for ch in project.get("chapters", [])}
    out = []
    for c in chapters:
        n = c["n"]
        if n in existing:
            merged = dict(existing[n])
            if c.get("title"):
                merged["title"] = c["title"]
            out.append(merged)
        else:
            out.append(_default_chapter(n, c.get("title", "")))
    project["chapters"] = sorted(out, key=lambda c: c["n"])
    return project


def manual_range(project: dict, start: int, end: int) -> dict:
    chapters = [{"n": n, "title": f"Episode {n}"} for n in range(start, end + 1)]
    return fill_chapters(project, chapters)


def get_chapter(project: dict, n) -> Optional[dict]:
    n = int(n)
    for ch in project["chapters"]:
        if ch["n"] == n:
            return ch
    return None


def set_status(slug: str, n, status: str, *, force: bool = False) -> dict:
    """Read-modify-write a chapter's status. Forward-only unless force=True
    (used by the manual "Mark complete" / "reset" actions)."""
    if status not in STATUS_RANK:
        raise ValueError(f"unknown status: {status}")
    with _LOCK:
        project = load(slug)
        ch = get_chapter(project, n)
        if ch is None:
            raise KeyError(f"no chapter {n} in project {slug}")
        if force or STATUS_RANK[status] > STATUS_RANK.get(ch["status"], 0):
            ch["status"] = status
            ch["updated_at"] = _now_iso()
            save_chapter(slug, ch)
        return ch


def chapter_tone(project: dict, n) -> str:
    """The tone chapter `n` is written and voiced in: its own, else the project's default."""
    return get_chapter(project, n)["tone"] or project["settings"]["script"]["tone"]


def set_chapter_tone(slug: str, n, tone: Optional[str]) -> dict:
    """Store chapter `n`'s tone (None goes back to the project's default) and refresh its media snapshot."""
    if tone is not None and tones.normalize(tone) is None:
        raise ValueError(f"unknown tone: {tone}")
    with _LOCK:
        project = load(slug)
        ch = get_chapter(project, n)
        if ch is None:
            raise KeyError(f"no chapter {n} in project {slug}")
        ch["tone"] = tones.normalize(tone)
        save_chapter(slug, ch)
    write_media_snapshot(slug, n)
    return ch


def chapter_quality(project: dict, n) -> str:
    """The quality mode chapter `n`'s script is written in: its own, else the project's default."""
    return get_chapter(project, n)["quality"] or project["settings"]["claude"]["quality"]


def set_chapter_quality(slug: str, n, mode: Optional[str]) -> dict:
    """Store chapter `n`'s quality mode (None goes back to the project's default)."""
    if mode is not None and quality.normalize(mode) is None:
        raise ValueError(f"unknown quality mode: {mode}")
    with _LOCK:
        project = load(slug)
        ch = get_chapter(project, n)
        if ch is None:
            raise KeyError(f"no chapter {n} in project {slug}")
        ch["quality"] = mode
        save_chapter(slug, ch)
    return ch


def record_script_mode(slug: str, n, mode: str) -> None:
    """Remember the quality mode chapter `n`'s script was last generated with."""
    with _LOCK:
        ch = get_chapter(load(slug), n)
        ch["script_mode"] = mode
        save_chapter(slug, ch)


def _apply_derived_status(slug: str, ch: dict) -> bool:
    """Set `ch`'s status from what's on disk (pdf -> downloaded, mapping.json -> boxed, recap.mp4 ->
    rendered), keeping the stored status when it ranks higher. A manually-set "complete" is kept only
    while its recap.mp4 still exists. Returns whether the chapter changed."""
    work = chapter_dir(slug, ch["n"]) / "work"
    derived = "not_started"
    if (work / "download").is_dir() and any((work / "download").glob("*.pdf")):
        derived = "downloaded"
    if (work / "framer" / "mapping.json").is_file():
        derived = "boxed"
    import chapter_backup
    if (chapter_dir(slug, ch["n"]) / "output" / "recap.mp4").is_file() or "video" in chapter_backup.cleared_kinds(slug, ch["n"]):
        derived = "rendered"       # a video cleared after a Drive backup still counts
    video_gone = ch["status"] in ("rendered", "complete") and derived != "rendered"
    if STATUS_RANK[derived] > STATUS_RANK.get(ch["status"], 0) or video_gone:
        ch["status"] = derived
        ch["updated_at"] = _now_iso()
        return True
    return False


def derive_status(slug: str, n) -> dict:
    """Re-derive one chapter's status from disk and store it (see _apply_derived_status)."""
    with _LOCK:
        project = load(slug)
        ch = get_chapter(project, n)
        if ch is None:
            raise KeyError(f"no chapter {n} in project {slug}")
        if _apply_derived_status(slug, ch):
            save_chapter(slug, ch)
        return ch


def derive_all(slug: str) -> dict:
    """derive_status for every chapter with one load; only the chapters that changed are written.
    Returns the project."""
    with _LOCK:
        project = load(slug)
        for ch in project["chapters"]:
            if _apply_derived_status(slug, ch):
                save_chapter(slug, ch)
        return project


# --------------------------------------------------------------------------- #
# settings + media snapshot for stage 7 (see stages/s7_assemble.py)
# --------------------------------------------------------------------------- #
VALID_ASSET_KINDS = ("music", "voice", "watermark", "background", "intro", "outro",
                     "shorts_watermark", "shorts_background", "shorts_music", "thumbnail")
_ASSET_EXTS = {
    "music": {".mp3", ".wav", ".m4a", ".ogg", ".oga", ".aac", ".flac"},
    "voice": {".wav"},          # Chatterbox reference clip - wav only
    "watermark": {".png", ".jpg", ".jpeg", ".webp"},
    # Both image AND video extensions - the SAME upload slot serves either,
    # depending on the project's `background.mode` ("image" or "video"; see
    # default_settings()). save_asset() below doesn't otherwise care which.
    "background": {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".webm", ".mkv", ".m4v"},
    "intro": {".mp4", ".mov", ".webm", ".mkv", ".m4v"},
    "outro": {".mp4", ".mov", ".webm", ".mkv", ".m4v"},
}
_ASSET_EXTS["shorts_watermark"] = _ASSET_EXTS["watermark"]
_ASSET_EXTS["shorts_background"] = _ASSET_EXTS["background"]
_ASSET_EXTS["shorts_music"] = _ASSET_EXTS["music"]
_ASSET_EXTS["thumbnail"] = _ASSET_EXTS["watermark"]


def update_settings(slug: str, settings: dict) -> dict:
    with _LOCK:
        project = load(slug)
        _deep_merge(project["settings"], settings)
        # clamp numeric sliders into sane ranges regardless of what the client sent
        shorts = project["settings"]["shorts"]
        shorts["own_look"] = bool(shorts.get("own_look"))
        shorts["auto_make"] = bool(shorts.get("auto_make"))
        from amv import looks as quote_looks
        if shorts.get("look") != "auto" and shorts.get("look") not in quote_looks.LOOKS:
            shorts["look"] = "auto"         # the quote shorts' design (amv/looks.py): "auto" = the series' own
        shorts["music_share"] = max(0.1, min(0.7, float(shorts.get("music_share") or 0.4)))
        if shorts.get("layout") not in ("frame", "cover"):
            shorts["layout"] = "frame"
        for wm in (project["settings"]["watermark"], shorts["watermark"]):
            wm["opacity"] = max(0.0, min(1.0, float(wm.get("opacity", 0.12))))
            wm["size"] = max(0.02, min(0.6, float(wm.get("size", 0.12))))
            wm["spacing"] = max(0.0, min(4.0, float(wm.get("spacing", 1.0))))
            wm["angle"] = max(-90, min(90, float(wm.get("angle", -30))))
        voice = project["settings"]["voice"]
        if voice.get("engine") not in ("chatterbox", "kokoro"):
            voice["engine"] = "chatterbox"
        if voice.get("kokoro_voice") not in tts_kokoro.VOICES:
            voice["kokoro_voice"] = tts_kokoro.DEFAULT_VOICE
        shorts["own_audio"] = bool(shorts.get("own_audio"))
        for music, audio in ((project["settings"]["music"], project["settings"]["audio"]),
                             (shorts["music"], shorts["audio"])):
            if music.get("mode") not in ("default", "file", "none"):
                music["mode"] = "default"
            audio["narration_vol"] = max(0.5, min(6.0, float(audio.get("narration_vol", 2.5))))
            audio["music_vol"] = max(0.0, min(0.3, float(audio.get("music_vol", 0.03))))
        for bg in (project["settings"]["background"], shorts["background"]):
            bg["dim"] = max(0.1, min(1.0, float(bg.get("dim", 0.85))))
            if bg.get("mode") not in ("blur", "image", "video"):
                bg["mode"] = "blur"
        anim = project["settings"]["animation"]
        if anim.get("style") not in ("cut", "fade", "slide", "zoom"):
            anim["style"] = "fade"
        if anim.get("direction") not in ("left", "right", "up", "down"):
            anim["direction"] = "left"
        anim["duration"] = max(0.05, min(1.0, float(anim.get("duration", 0.35))))
        anim["zoom"] = bool(anim.get("zoom"))
        anim["zoom_amount"] = max(1.0, min(1.08, float(anim.get("zoom_amount") or 1.06)))
        project["settings"]["framing"]["blur_text"] = bool(project["settings"]["framing"].get("blur_text"))
        scene_fx = project["settings"]["fx"]
        scene_fx.update(fx_module.settings_of({"fx": scene_fx}))
        if project["settings"]["video"].get("quality") not in QUALITY:
            project["settings"]["video"]["quality"] = DEFAULT_QUALITY
        if project["settings"]["video"].get("layout") not in ("frame", "cover"):
            project["settings"]["video"]["layout"] = "frame"
        for clip in project["settings"]["branding"].values():
            clip["enabled"] = bool(clip.get("enabled"))
        script = project["settings"]["script"]
        script["tone"] = tones.normalize(script.get("tone")) or tones.DEFAULT_TONE
        if script.get("narration_type") not in ("first_person", "third_person", "mixed"):
            script["narration_type"] = "first_person"
        script["style_reference"] = str(script.get("style_reference") or "")[:12000]
        cl = project["settings"]["claude"]
        cl["series_brief"] = str(cl.get("series_brief") or "")[:12000]
        for key in ("comprehension_model", "narration_model"):
            if cl.get(key) not in claude_cli.MODELS:
                cl[key] = default_settings()["claude"][key]
        cl["min_frame_s"] = max(1.0, min(10.0, float(cl.get("min_frame_s") or 3)))
        cl["quality"] = quality.normalize(cl.get("quality")) or quality.DEFAULT
        cl["balanced_max_side"] = quality.balanced_side(cl.get("balanced_max_side"))
        bt = project["settings"]["batch"]
        for key in ("review_before_audio", "auto_wait_five_hour", "notifications", "auto_offload"):
            bt[key] = bool(bt.get(key))
        bt["offload_below_gb"] = max(1, min(5000, int(bt.get("offload_below_gb") or 10)))
        for key, default in (("five_hour_pct", 70), ("seven_day_pct", 60)):
            bt[key] = max(1, min(100, int(bt.get(key) or default)))
        yt, defaults = project["settings"]["youtube"], default_settings()["youtube"]
        yt["channel"] = str(yt["channel"]) if yt.get("channel") else None
        yt["title"] = str(yt.get("title") or "").strip()[:300] or defaults["title"]
        yt["description"] = str(yt.get("description") or "")[:MAX_DESCRIPTION]
        yt["tags"] = clean_tags(yt.get("tags"))
        yt["auto_shorts"] = bool(yt.get("auto_shorts"))
        link = str(yt.get("shorts_playlist") or "").strip()[:300]
        yt["shorts_playlist"] = link if link.startswith(("https://", "http://")) else ""
        plan = project["settings"]["plan"]
        plan["days"] = sorted({d for d in plan.get("days") or [] if isinstance(d, int) and d in range(7)}) or list(range(7))
        plan["min_minutes"] = max(1, min(600, int(plan.get("min_minutes") or 30)))
        save(project)
    write_all_media_snapshots(slug)
    return project


def save_asset(slug: str, kind: str, filename: str, file_storage) -> str:
    """Save an uploaded file into projects/<slug>/assets/, returning the path
    stored in project.json (relative to the project folder). Any OTHER
    `<kind>.*` file already there is removed first - matters most for
    "background", whose extension can now change kind (an image swapped for
    a video, or vice versa): without this, the old file would linger and
    find_asset()'s `background.*` glob could resolve to the WRONG one for
    the delete/preview routes."""
    if kind not in VALID_ASSET_KINDS:
        raise ValueError(f"unknown asset kind: {kind}")
    ext = Path(filename or "").suffix.lower()
    if ext not in _ASSET_EXTS[kind]:
        raise ValueError(f"unsupported file type for {kind}: {ext or '(none)'}")
    safe_name = f"{kind}{ext}"
    for stale in assets_dir(slug).glob(f"{kind}.*"):
        if stale.name != safe_name:
            stale.unlink(missing_ok=True)
    dest = assets_dir(slug) / safe_name
    file_storage.save(str(dest))
    return f"assets/{safe_name}"


def find_asset(slug: str, kind: str) -> Optional[Path]:
    """The saved asset file for `kind` (music/watermark/background), regardless
    of its extension - used by the settings live-preview routes."""
    matches = sorted(assets_dir(slug).glob(f"{kind}.*"))
    return matches[0] if matches else None


def resolve_asset_path(slug: str, rel_path: Optional[str]) -> Optional[Path]:
    if not rel_path:
        return None
    p = (project_dir(slug) / rel_path).resolve()
    try:
        p.relative_to(project_dir(slug).resolve())
    except ValueError:
        return None
    return p if p.is_file() else None


def _resolved_str(slug: str, rel_path: Optional[str]) -> Optional[str]:
    """str(resolve_asset_path(...)) but WITHOUT turning a missing file into the
    literal string "None" (str(None) == "None", a truthy non-empty string
    that downstream `if cfg.get("file")` checks in s7/s6 would treat as "yes,
    there's a file" - silently defeating the very check meant to skip a
    missing/deleted asset)."""
    p = resolve_asset_path(slug, rel_path)
    return str(p) if p is not None else None


def _watermark_snapshot(slug: str, watermark: dict) -> Optional[dict]:
    if not watermark.get("enabled"):
        return None
    return {**watermark,
            "file": _resolved_str(slug, watermark.get("file")) if watermark.get("type") == "image" else None}


def _background_snapshot(slug: str, background: dict) -> Optional[dict]:
    if background.get("mode") not in ("image", "video"):
        return None
    # "kind" (not "mode") is what s7_assemble._load_background / _resolve_video_background branch on
    return {"file": _resolved_str(slug, background.get("file")), "dim": background.get("dim", 0.85),
            "kind": background.get("mode")}


def _music_snapshot(slug: str, music: dict, audio: dict) -> dict:
    """A music track and the volumes as stage 7 reads them: `music`, `music_off` and `audio`."""
    return {"music": _resolved_str(slug, music.get("file")) if music.get("mode") == "file" else None,
            "music_off": music.get("mode") == "none", "audio": dict(audio)}


def _library_snapshot(slug: str, library: list) -> list[dict]:
    """The shorts' music library as stage 8 reads it: absolute paths, tracks whose file is gone left out."""
    found = []
    for track in library:
        path = resolve_asset_path(slug, track.get("file"))
        if path:
            found.append({"id": track["id"], "file": str(path), "theme": track["theme"],
                          "duration_s": track["duration_s"], "drop_s": track.get("drop_s"), "name": track["name"]})
    return found


def media_settings_snapshot(slug: str, n, project: Optional[dict] = None) -> dict:
    """Resolve a project's settings into ABSOLUTE paths for stages 6+7 to
    consume, with defaults folded in (None fields mean "use the built-in
    default"). `voice` and `tts` are read by stage 6 (s6_tts) for Chatterbox cloning or Kokoro;
    `music`/`watermark`/`background` are read by stage 7 (s7_assemble). `tone` is chapter `n`'s
    tone, which stage 6 turns into voice delivery. `project` is the already loaded project, when the
    caller has it (loading reads every chapter's file)."""
    project = project or load(slug)
    s = project["settings"]
    voice = s["voice"]
    out = {
        **_music_snapshot(slug, s["music"], s["audio"]),
        "voice": _resolved_str(slug, voice.get("file")) if voice.get("mode") == "file" else None,
        "tts": {"engine": voice["engine"], "kokoro_voice": voice["kokoro_voice"]},
        "tone": chapter_tone(project, n),
        "watermark": _watermark_snapshot(slug, s["watermark"]),
        "background": _background_snapshot(slug, s["background"]),
        # `look`: what the shorts show in place of the main watermark and background, when they have their own;
        # `sound`: their music and volumes in place of the main ones (same keys as above)
        "shorts": {"layout": s["shorts"]["layout"], "music_share": s["shorts"]["music_share"],
                   "library": _library_snapshot(slug, s["shorts"]["library"]),
                   "sound": _music_snapshot(slug, s["shorts"]["music"], s["shorts"]["audio"])
                            if s["shorts"]["own_audio"] else None,
                   "look": {"watermark": _watermark_snapshot(slug, s["shorts"]["watermark"]),
                            "background": _background_snapshot(slug, s["shorts"]["background"])}
                           if s["shorts"]["own_look"] else None},
        # No paths to resolve here (style/direction/duration are plain
        # scalars) - passed straight through; load()'s deep-merge guarantees
        # this key exists even for a project.json saved before this setting
        # existed, so stage 7 always gets a value, never a missing key.
        "animation": s["animation"],
        "fx": s["fx"],
        "quality": s["video"]["quality"],
        "layout": s["video"]["layout"],
    }
    return out


def write_media_snapshot(slug: str, n, project: Optional[dict] = None) -> Optional[Path]:
    """Write the resolved media_settings.json into one chapter's work dir, if
    that chapter has ever been worked on (its work dir already exists)."""
    work = chapter_dir(slug, n) / "work"
    if not work.is_dir():
        return None
    path = work / "media_settings.json"
    text = json.dumps(media_settings_snapshot(slug, n, project), indent=2, ensure_ascii=False)
    try:
        if path.read_text(encoding="utf-8") == text:
            return path   # unchanged: no write, and nothing for a synced drive to re-upload
    except OSError:
        pass
    _atomic_write(path, text)
    return path


def write_all_media_snapshots(slug: str) -> list[Path]:
    project = load(slug)
    written = []
    for ch in project["chapters"]:
        p = write_media_snapshot(slug, ch["n"], project)
        if p:
            written.append(p)
    return written


# --------------------------------------------------------------------------- #
# export / import - a project is fully self-contained under projects/<slug>/
# (downloads, frames, audio, renders, assets, settings), so a backup is just
# that folder as a zip. The chapters' JSON files (manifest, framer mapping)
# store ABSOLUTE paths, so import rewrites the exporting machine's project
# folder prefix to the new one; media_settings.json is regenerated outright.
# --------------------------------------------------------------------------- #
EXPORT_INFO = "export_info.json"


def export_archive(slug: str, dest: Path, include_videos: bool = True) -> None:
    root = project_dir(slug)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for folder, dirs, files in os.walk(root):
            rel_folder = Path(folder).relative_to(root)
            if not include_videos and rel_folder.parts[:1] == ("merged",):
                dirs.clear()
                continue
            for name in files:
                if not include_videos and name.lower().endswith(".mp4"):
                    continue
                zf.write(Path(folder) / name, (rel_folder / name).as_posix())
        zf.writestr(EXPORT_INFO, json.dumps({"slug": slug, "project_dir": str(root)}))


def _rebase_paths(root: Path, old: str, new: str) -> None:
    """Replace the old project folder prefix with the new one in every JSON file
    under `root`, in plain, forward-slash and JSON-escaped spellings."""
    spellings = (lambda p: p, lambda p: p.replace("\\", "/"), lambda p: json.dumps(p)[1:-1])
    pairs = [(f(old), f(new)) for f in spellings]
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in (".json", ".bak"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rebased = text
        for a, b in pairs:
            rebased = rebased.replace(a, b)
        if rebased != text:
            path.write_text(rebased, encoding="utf-8")


def import_archive(archive: Path) -> dict:
    """Unpack an export_archive() zip as a new project (renamed if its slug is
    taken) and return the loaded project. Raises ValueError for a bad archive."""
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as e:
        raise ValueError("That file is not a valid project export (.zip).") from e
    with zf:
        names = zf.namelist()
        if "project.json" not in names:
            raise ValueError("That zip is not a project export (project.json is missing).")
        for n in names:
            parts = PurePosixPath(n).parts
            if PurePosixPath(n).is_absolute() or ".." in parts or ":" in n:
                raise ValueError(f"Unsafe path in archive: {n}")
        info = json.loads(zf.read(EXPORT_INFO)) if EXPORT_INFO in names else {}
        meta = json.loads(zf.read("project.json"))
        slug = unique_slug(meta.get("slug") or meta.get("name") or "project")
        PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=PROJECTS_DIR.parent, prefix=".import_"))
        try:
            zf.extractall(staging)
            (staging / EXPORT_INFO).unlink(missing_ok=True)
            if info.get("project_dir"):
                _rebase_paths(staging, info["project_dir"], str(project_dir(slug)))
            shutil.move(str(staging), str(project_dir(slug)))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    project = load(slug)
    project["slug"] = slug
    save(project)
    write_all_media_snapshots(slug)
    return project
