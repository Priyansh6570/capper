"""Merging chapter videos into one: ffmpeg commands and the merge job registry."""
from __future__ import annotations

import contextlib
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import branding
import chapter_backup
import cta
import gpu
import projects
from config import NO_CONSOLE, ROOT
from services.common import Refused
from services.jobs import ACTIVE_CHAPTERS, JOBS_LOCK


# --------------------------------------------------------------------------- #
# merge multiple chapters' rendered videos into one, in chapter order. Purely
# a framer-side feature over already-rendered recap.mp4 files - it reads
# finished output, nothing about the manifest/orchestrator/pipeline stages
# needs to change for this.
# --------------------------------------------------------------------------- #
MERGE_JOBS: dict[str, "list | None"] = {}


MERGE_LOCK = threading.Lock()


def write_concat_list(paths: list[Path], dest: Path) -> None:
    """ffmpeg concat-demuxer list file. Forward slashes side-step that format's
    own backslash-escaping rules, which Windows paths would otherwise trip."""
    lines = [f"file '{str(Path(p).resolve()).replace(chr(92), '/')}'" for p in paths]
    dest.write_text("\n".join(lines), encoding="utf-8")


def build_merge_cmd_copy(ffmpeg: str, list_file: Path, out: Path) -> list[str]:
    """Fast path: every input already shares video+audio codec and resolution,
    so just concatenate the encoded bitstream - no re-encode, near-instant."""
    return [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-stats",
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy", str(out)]


def build_merge_cmd_reencode(ffmpeg: str, size: tuple[int, int], paths: list[Path], out: Path) -> list[str]:
    """Safe path for mismatched inputs: scale/letterbox every video to
    the first video's size @24fps (never cropped or stretched) and resample audio to a
    common format before concatenating, so a stray non-standard render can't
    corrupt or desync the merge."""
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-stats"]
    for p in paths:
        cmd += ["-i", str(p)]
    parts, vlabels, alabels = [], [], []
    for i in range(len(paths)):
        parts.append(f"[{i}:v]scale={size[0]}:{size[1]}:force_original_aspect_ratio=decrease,"
                     f"pad={size[0]}:{size[1]}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24,format=yuv420p[v{i}]")
        parts.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=mono[a{i}]")
        vlabels.append(f"[v{i}]")
        alabels.append(f"[a{i}]")
    concat_inputs = "".join(v + a for v, a in zip(vlabels, alabels))
    parts.append(f"{concat_inputs}concat=n={len(paths)}:v=1:a=1[vout][aout]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "[vout]", "-map", "[aout]"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "30", "-c:a", "aac", "-b:a", "64k",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    return cmd


# --------------------------------------------------------------------------- #
# merged videos: the on-disk list, intro/outro "final" renders (queued like any
# other job, see _run_brand_job) and deletion. Branding never touches chapter
# renders - see branding.py.
# --------------------------------------------------------------------------- #
def brand_key(slug: str, name: str) -> str:
    return f"brand:{slug}:{name}"


def _busy(key: str) -> bool:
    with JOBS_LOCK:
        return key in ACTIVE_CHAPTERS


@contextlib.contextmanager
def merge_slot(slug: str):
    """Hold the project's one merge at a time; Refused when another is running."""
    with MERGE_LOCK:
        if slug in MERGE_JOBS:
            raise Refused("A merge is already running for this project.", 409)
        MERGE_JOBS[slug] = None
    try:
        yield
    finally:
        with MERGE_LOCK:
            MERGE_JOBS.pop(slug, None)


@dataclass
class MergePlan:
    out: Path
    notes: list[str]                 # what was checked and how the videos will be joined, in order
    tmp: Path | None = None          # scratch folder (local disk), removed after the run
    transcodes: list[tuple[str, list[str]]] = field(default_factory=list)   # (label, cmd): chapters in another format
    fade: tuple[str, list[str]] | None = None    # first chapter's audio rising after the intro
    final: list[str] = field(default_factory=list)   # the stream-copy join


IO_MARKER = "_io"      # in a merge's file name: the intro/outro are already in it (no "Render final" needed)
TRANSCODES_AT_ONCE = 3


def _run_quietly(cmd: list, duration: float, on_fraction) -> None:
    """branding.Runner for the short clips a merge prepares: run ffmpeg, raise on failure."""
    done = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, **NO_CONSOLE)
    if done.returncode:
        raise RuntimeError(f"ffmpeg exited {done.returncode}: {done.stderr.strip()[-300:]}")
    on_fraction(1.0)


def _fps(rate) -> float:
    num, _, den = str(rate or "24/1").partition("/")
    try:
        return round(float(num) / float(den or 1), 2)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _fits(info: dict, target: dict) -> bool:
    """True when `info`'s file can be stream-copied next to clips made in `target`'s format."""
    v, a = info["video"], info.get("audio") or {}
    return (int(v.get("width") or 0) == target["width"] and int(v.get("height") or 0) == target["height"]
            and v.get("codec_name") == "h264" and (v.get("pix_fmt") or "yuv420p") == target["pix_fmt"]
            and _fps(v.get("r_frame_rate")) == _fps(target["fps"])
            and a.get("codec_name") == "aac" and int(a.get("sample_rate") or 0) == target["sample_rate"]
            and int(a.get("channels") or 0) == target["channels"])


def _transcode_cmd(ffmpeg: str, src: Path, out: Path, target: dict, nvenc: bool) -> list[str]:
    """One chapter into the target format. On the GPU when it can (minutes, not hours)."""
    w, h = target["width"], target["height"]
    layout = "stereo" if target["channels"] == 2 else "mono"
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
          f"fps={target['fps']},format={target['pix_fmt']}")
    if nvenc:
        video = ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "24", "-b:v", "0",
                 "-profile:v", target["profile"] or "high"]
    else:
        video = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22"] + (
            ["-profile:v", target["profile"]] if target["profile"] else [])
    return [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0", "-vf", vf, *video,
            "-af", f"aresample={target['sample_rate']},aformat=channel_layouts={layout}",
            "-c:a", "aac", "-b:a", branding.AUDIO_BITRATE, "-ar", str(target["sample_rate"]),
            "-ac", str(target["channels"]), "-f", "mp4", str(out)]


def _extra_clip(slug: str, clip: Path, target: dict, what: str) -> tuple[Path, dict]:
    try:
        clip = branding.normalized_clip(slug, clip, target, _run_quietly, lambda f: None)
    except (RuntimeError, ValueError) as e:
        raise Refused(f"Could not prepare the {what}: {e}") from e
    info = branding.probe(clip)
    if info is None:
        raise Refused(f"Could not read the {what}.")
    return clip, info


def prepare_merge(slug: str, chapters: list[int], cta_after: int | None = None, closure: bool = False,
                  intro_outro: bool = False) -> MergePlan:
    """Check that every chapter has its video (restoring it from a Drive backup when it was cleared) and
    plan the join. With `cta_after` (one of the chapters) the project's call-to-action clip is placed right
    after that chapter's video; with `closure` the closure video goes after the last chapter; with
    `intro_outro` the project's enabled intro and outro are added around everything (a 1s black gap between
    each and the video, the first chapter's audio fading in). Chapters whose format differs from the rest are
    re-encoded one by one (on the GPU, a few at a time) and everything is then joined by stream copy - never
    one giant re-encode. Raises Refused naming what is wrong."""
    paths: list[Path] = []
    for n in chapters:
        if projects.get_chapter(projects.load(slug), n) is None:
            raise Refused(f"No chapter {n} in this project.", 404)
        try:
            chapter_backup.restore(slug, n, ["video"])
        except chapter_backup.BackupUnavailable as e:
            raise Refused(str(e), 503) from e
        video = projects.chapter_video_path(slug, n)
        if not video.is_file():
            raise Refused(f"Chapter {n} has no rendered recap.mp4.")
        paths.append(video)

    notes, infos = [f"Probing {len(paths)} video(s)…"], []
    for n, path in zip(chapters, paths):
        info = branding.probe(path)
        if info is None:
            raise Refused(f"Could not read video info for ch {n}.")
        if not info["audio"]:
            raise Refused(f"Chapter {n}'s video has no audio track.")
        infos.append(info)
    # the biggest picture wins, so a few 720p chapters are brought up to 1080p, not the other way round
    lead = max(infos, key=lambda i: int(i["video"]["width"]) * int(i["video"]["height"]))
    target = branding.target_format(lead)

    kinds: list[str] = []
    if intro_outro:
        settings = projects.load(slug)["settings"]["branding"]
        kinds = [k for k in branding.CLIP_KINDS if settings[k]["enabled"]]
        if not kinds:
            notes.append("Intro and outro are both switched off for this project - merging without them.")

    folder = projects.merged_dir(slug)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    tmp = ROOT / "cache" / "merge_tmp" / f"{slug}-{stamp}"
    tmp.mkdir(parents=True, exist_ok=True)
    ffmpeg = gpu.ffmpeg_path()
    plan = MergePlan(out=Path(), notes=notes, tmp=tmp)

    try:
        todo = [i for i, info in enumerate(infos) if not _fits(info, target)]
        nvenc = gpu.nvenc_works(ffmpeg) if todo else False
        main: list[Path] = []
        for i, (n, path) in enumerate(zip(chapters, paths)):
            if i in todo:
                out = tmp / f"ch{n}.mp4"
                plan.transcodes.append((f"ch {n}", _transcode_cmd(ffmpeg, path, out, target, nvenc)))
                main.append(out)
            else:
                main.append(path)
        if todo:
            notes.append(f"{len(todo)} chapter(s) differ from {target['width']}x{target['height']}@"
                         f"{_fps(target['fps']):g} - re-encoding them on the {'GPU' if nvenc else 'CPU'}, "
                         f"then joining by stream copy.")
        else:
            notes.append("All chapters share one size and codec - stream copy, no re-encode.")

        if cta_after is not None:
            if cta_after not in chapters:
                raise Refused(f"Chapter {cta_after} is not in this merge, so the call-to-action video cannot go after it.")
            clip = cta.clip_path(slug)
            if not clip.is_file():
                raise Refused("Make the call-to-action video first.")
            clip, info = _extra_clip(slug, clip, target, "call-to-action video")
            main.insert(chapters.index(cta_after) + 1, clip)
            notes.append(f"Call-to-action video goes after chapter {cta_after} ({info['duration']:.0f}s).")
        if closure:
            clip = cta.clip_path(slug, "closure")
            if not clip.is_file():
                raise Refused("Make the closure video first.")
            clip, info = _extra_clip(slug, clip, target, "closure video")
            main.append(clip)
            notes.append(f"Closure video goes after the last chapter, {chapters[-1]} ({info['duration']:.0f}s).")

        before: list[Path] = []
        after: list[Path] = []
        if kinds:
            gap = branding.silent_gap(slug, target, _run_quietly, lambda f: None)
            for kind in kinds:
                try:
                    clip = branding.normalized_clip(slug, branding.clip_source(slug, kind), target,
                                                    _run_quietly, lambda f: None)
                except (FileNotFoundError, RuntimeError, ValueError) as e:
                    raise Refused(f"Could not prepare the {kind}: {e}") from e
                if kind == "intro":
                    before += [clip, gap]
                else:
                    after += [gap, clip]
            notes.append("Adding " + " and ".join(kinds) + " (1s gap; the first chapter's audio fades in).")
            if "intro" in kinds:
                faded = tmp / "first_faded.mp4"
                plan.fade = ("fade-in", branding._fade_in_cmd(ffmpeg, main[0], faded, target))
                main[0] = faded

        marker = (f"_cta{cta_after}" if cta_after is not None else "") + ("_closure" if closure else "") \
            + (IO_MARKER if kinds else "")
        plan.out = folder / f"merged_{stamp}{marker}_ch{branding.chapters_label(chapters)}.mp4"
        list_file = tmp / "join.txt"
        write_concat_list(before + main + after, list_file)
        plan.final = build_merge_cmd_copy(ffmpeg, list_file, plan.out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return plan


def run_plan(plan: MergePlan, procs: list):
    """Carry the plan out, yielding log lines. Every ffmpeg process started is appended to `procs`
    (so a caller can terminate them). Raises RuntimeError when a step fails."""
    import queue
    from concurrent.futures import ThreadPoolExecutor

    def start(cmd):
        proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, bufsize=1, encoding="utf-8",
                                errors="replace", **NO_CONSOLE)
        procs.append(proc)
        return proc

    def quiet(cmd) -> tuple[int, str]:
        proc = start(cmd)
        out = proc.communicate()[0] or ""
        return proc.returncode, out.strip()[-300:]

    try:
        if plan.transcodes:
            events: "queue.Queue[str]" = queue.Queue()
            total = len(plan.transcodes)

            def one(item):
                label, cmd = item
                code, tail = quiet(cmd)
                if code:
                    raise RuntimeError(f"re-encoding {label} failed ({code}): {tail}")
                events.put(label)

            with ThreadPoolExecutor(max_workers=TRANSCODES_AT_ONCE) as pool:
                futures = [pool.submit(one, item) for item in plan.transcodes]
                finished = 0
                while finished < total:
                    failed = next((f for f in futures if f.done() and f.exception()), None)
                    if failed:
                        for f in futures:
                            f.cancel()
                        for p in procs:
                            if p.poll() is None:
                                p.terminate()
                        raise failed.exception()
                    try:
                        label = events.get(timeout=1)
                    except queue.Empty:
                        continue
                    finished += 1
                    yield f"Re-encoded {label} ({finished}/{total})"
        if plan.fade:
            yield "Fading in the first chapter's audio…"
            code, tail = quiet(plan.fade[1])
            if code:
                raise RuntimeError(f"fade-in failed ({code}): {tail}")
        yield "Joining…"
        proc = start(plan.final)
        for line in proc.stdout:
            yield line.rstrip("\n")
        proc.wait()
        if proc.returncode or not plan.out.is_file():
            raise RuntimeError(f"ffmpeg exited {proc.returncode}.")
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        if plan.tmp is not None:
            shutil.rmtree(plan.tmp, ignore_errors=True)


def merge_videos(slug: str, chapters: list[int], cta_after: int | None = None, closure: bool = False,
                 intro_outro: bool = False) -> str:
    """Merge the chapters' videos and return the merged file's name. Raises Refused, or RuntimeError when ffmpeg fails."""
    with merge_slot(slug):
        plan = prepare_merge(slug, chapters, cta_after, closure, intro_outro)
        for _ in run_plan(plan, []):
            pass
        return plan.out.name
