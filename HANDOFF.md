# HANDOFF - session of 2026-11-30 (read CLAUDE.md first, then this)

Everything below was done in one session and is in the working tree, **not committed**. The full per-change log is the
end of `work_log.md` (append-only). The app must be **restarted** for any of it to apply.

## 1. Small settings
- Script lane workers 5 -> **3** (`batch.LANE_WORKERS["script"]`, `services/jobs.CLAUDE_SLOTS`).
- Story context chapters 5 -> **7** (`claude_engine.RECENT_CHAPTERS`).

## 2. Merge with intro/outro in one pass (done, unit + real-ffmpeg tested)
See CLAUDE.md "Merge". Files: `services/merging.py` (rewritten `prepare_merge`/`run_plan`/`merge_videos`), `routes/merge.py`,
`services/autopublish.py` (no separate brand job any more), `tray_launcher.py` (MERGE_JOBS values are now proc lists),
`static/js/app.js` + `index.html` (the "Add intro & outro" checkbox `mergeIntroOutro`). Tests updated: `test_cta`, `test_publishing`,
`test_planner`. Smoke test: 1080p + 720p chapter + intro = correct 13 s file. NOT yet run on the 100 real Magic Emperor chapters.

## 3. Auto backup (done; running state not observed)
`services/auto_backup.py`; only script/frames/video of video-done chapters (see CLAUDE.md). Dry run found work for magic-emperor
(199 chapters), nano-machine (85), the-count (1). `GET/POST /api/auto_backup`. No UI button.

## 4. Tone commentary (done)
`tones.py` `commentary` per tone + `COMMENTARY_RULE`. Only affects scripts generated from now on.

## 5. Scene effects, phase one (done and approved by the user)
`fx.py`, `stages/fx_visuals.py`, s7 `_fx_filters`/`_fx_events`, tagging in `claude_engine` (schema `fx` + `fx.prompt_rules()`),
plumbing in `services/editor_state.py`, `services/batching.py`, `services/frames.py`, settings in `projects.py` (`settings.fx`,
snapshot key `fx`). Sound files: user's raw ones in `effects/SFX`, processed ones in `assets/fx/sfx/` by `python tools/prepare_sfx.py`
(re-run after adding/replacing files; `thunder_4` is skipped as a duplicate of `thunder_1`). `assets/fx/sfx/README.txt` lists names.
Test clips (keyword-tagged, NOT Claude-tagged) are in `effects/tests/`; `effects/render_tests.py <slug>:<chapter>:<label>` makes
more (`NOFX=1` = baseline). User review: "everything is great", then asked for fewer, irregular sword sounds -> done (fights: own
32 s cooldown, 60% kept, 1-3 uneven hits). A 175 s test clip renders in ~45 s with effects (same as without).

**Not done (phase two):** underwater ripples, sun rays, pink petals (+ sounds `water`, `bubbles`, `sunny`, `petals`), no UI for
`settings.fx`, no effects for old scripts (user decision: new scripts only), shorts/CTA get effects only if their mapping lines
carry `fx` (they currently don't). Effects have not been run through a real Claude-tagged script yet: check the first real
chapter's tags (should be ~1 block in 8 at most) and that `fx` survives into `mapping.json`.

## 6. OPEN ISSUE - the pipeline was wedged when this session ended
Mount Hua Sect batch: script jobs ch116/117/118 frozen ~70+ min at "Splitting the strip into panels". py-spy dump showed one
thread inside EasyOCR `test_net` (CUDA) on a single 700x945 panel the whole time, holding `ocr._LOCK`; GPU 100% util at 30 W, VRAM
3.9/4 GB (app 2.9 GB + voice process 0.9 GB); ch110's voice ran 6-10 s/line. It began exactly when the audio lane started.
Not caused by this session's changes. **Nothing was killed or restarted.** Next steps for the user/agent: restart the app (batches
resume), then (if wanted) build the OCR CPU fallback (CPU when free VRAM < ~1.5 GB or a voice job is running, `torch.cuda.empty_cache()`
after each chapter) in `tools/framer/ocr.py`. py-spy lives only in the session scratchpad (installed with `--target`, not in the venv).

## 7. Other facts worth knowing
- Pre-existing failing tests (not from this session): `tests.test_planner.Shorts` (3), `test_publishing.TestWorker.test_a_short_waits_for_its_slot`,
  `test_shorts` job-command/range tests (`job.amv`), `test_server...test_events_arrive_as_they_are_produced`. They appear to come from the
  user's in-progress shorts work; unverified for the server one.
- Heredocs containing Python with `'''` strings sometimes broke in the Bash tool; write patch scripts to a file and run them.
- Never run `pip install` into the main venv without re-checking `torch.cuda.is_available()` (see CLAUDE.md).
- C: free ~36 GB, D: 25 GB, G: (Drive) 34 GB at the time of writing.
