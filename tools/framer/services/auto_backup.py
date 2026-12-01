"""Backs chapters whose video is rendered up to the project's Drive folder and clears them from this PC, by itself, for as long
as the app is open - also while a pipeline runs. It uses chapter_backup (every kind is verified in
Drive before it is deleted here, and a cleared chapter is copied back when it is used), and it leaves alone anything
that is in use: chapters of a running batch or job, and a project that is being merged."""
from __future__ import annotations

import json
import threading
import time

import app_settings
import chapter_backup
import projects
from services import jobs
from services.merging import MERGE_JOBS

FIRST_DELAY_S = 90        # let the app finish starting before the first pass
INTERVAL_S = 300          # then every five minutes
KINDS = ("script", "frames", "video")   # all that is ever backed up here; the rest of a chapter's files are left alone
MIN_AGE_S = 600           # a chapter whose newest local file is younger than this may still be being written

STATE: dict = {"enabled": True, "running": False, "current": None, "last_pass": None,
               "freed_bytes": 0, "chapters_done": 0, "error": None}
_started = threading.Event()
_wake = threading.Event()


def enabled() -> bool:
    return app_settings.auto_backup_enabled()


def set_enabled(value: bool) -> None:
    app_settings.set_auto_backup(value)
    STATE["enabled"] = value
    if value:
        _wake.set()


def start() -> None:
    if _started.is_set():
        return
    _started.set()
    threading.Thread(target=_loop, name="auto-backup", daemon=True).start()


def _loop() -> None:
    time.sleep(FIRST_DELAY_S)
    while True:
        STATE["enabled"] = enabled()
        if STATE["enabled"]:
            try:
                sweep()
                STATE["error"] = None
            except Exception as e:  # noqa: BLE001 - one bad pass (drive offline, ...) must not end the loop
                STATE["error"] = f"{type(e).__name__}: {e}"
                print(f"[auto-backup] {STATE['error']}", flush=True)
        _wake.wait(INTERVAL_S)
        _wake.clear()


def _batch_busy(slug: str) -> set[int]:
    busy: set[int] = set()
    for name in ("batch.json", "shorts_batch.json"):
        try:
            data = json.loads((projects.local_dir(slug) / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("status") in ("running", "paused"):
            busy |= {c["n"] for c in data.get("chapters", []) if c.get("state") not in ("done", "failed", "cancelled")}
    return busy


def _job_busy(slug: str) -> set[int]:
    busy: set[int] = set()
    with jobs.JOBS_LOCK:
        live = [j for j in jobs.JOBS.values() if j.slug == slug and j.status in ("queued", "running")]
    for j in live:
        try:
            if j.ch_no is not None:
                busy.add(int(j.ch_no))
        except (TypeError, ValueError):
            pass
        busy.update(int(n) for n in j.chapters)
    return busy


def _video_done(slug: str, n: int) -> bool:
    """The chapter's video was rendered (it is here, or it was already cleared after a backup). A chapter that
    only got as far as its script is never touched."""
    return (projects.chapter_dir(slug, n) / "output" / "recap.mp4").is_file()         or "video" in chapter_backup.cleared_kinds(slug, n)


def _pending(slug: str, n: int) -> list[str]:
    """The kinds with local files that Drive does not have in full yet, or that can be cleared from here."""
    local, drive = projects.chapter_dir(slug, n), projects.stored_chapter_dir(slug, n)
    cleared = set(chapter_backup.cleared_kinds(slug, n))
    todo = []
    for key in KINDS:
        kind = chapter_backup.KINDS[key]
        if key in cleared:
            continue
        pairs = chapter_backup._pairs(kind, local)
        if pairs and (kind.clearable or not all(chapter_backup._same(local / r, drive / d) for r, d in pairs)):
            todo.append(key)
    return todo


def _offload(slug: str, n: int, kinds: list[str]) -> int:
    """Back the kinds up, then clear the heavy ones that are verified in Drive. Returns the bytes freed."""
    freed = 0
    for key in kinds:
        chapter_backup.backup_kind(slug, n, key)
    for key in kinds:
        if chapter_backup.KINDS[key].clearable:
            freed += chapter_backup.clear_kind(slug, n, key)
    return freed


def _settled(slug: str, n: int) -> bool:
    video = projects.chapter_dir(slug, n) / "output" / "recap.mp4"
    try:
        return time.time() - video.stat().st_mtime > MIN_AGE_S
    except OSError:
        return True      # no local video (already cleared or never rendered): nothing is being written


def sweep() -> None:
    STATE["running"] = True
    try:
        for entry in projects.list_projects():
            slug = entry["slug"]
            if not chapter_backup.is_shared(slug):
                continue
            for ch in projects.load(slug)["chapters"]:
                if not enabled():
                    return
                n = ch["n"]
                if not _video_done(slug, n):
                    continue
                if slug in MERGE_JOBS or n in _batch_busy(slug) or n in _job_busy(slug):
                    continue
                todo = _pending(slug, n)
                if not todo or not _settled(slug, n):
                    continue
                STATE["current"] = f"{slug} ch{n}"
                try:
                    with chapter_backup._lock(slug, n):
                        freed = _offload(slug, n, todo)
                except (OSError, ValueError, chapter_backup.BackupUnavailable) as e:
                    print(f"[auto-backup] {slug} ch{n}: {e}", flush=True)
                    continue
                STATE["freed_bytes"] += freed
                STATE["chapters_done"] += 1
    finally:
        STATE.update(running=False, current=None, last_pass=time.strftime("%Y-%m-%d %H:%M:%S"))
