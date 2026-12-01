"""Scene effects: which lines become effects, and the spacing rules (fx.py)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fx


def line(order, kind, start, seconds=6.0):
    return {"order": order, "fx": kind, "start": start, "seconds": seconds}


class Planning(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        for name in ("thunder.wav", "sword_1.wav", "sword_2.wav", "rain.wav"):
            (Path(self.dir.name) / name).write_bytes(b"x")
        patch = mock.patch.object(fx, "SFX_DIR", Path(self.dir.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.dir.cleanup)

    def kinds(self, lines, config=None, total=600):
        return [(e.kind, round(e.start)) for e in fx.plan(lines, total, config or {})]

    def test_unknown_tags_and_none_make_nothing(self):
        self.assertEqual(self.kinds([line(1, "none", 20), line(2, "banana", 40), line(3, None, 60)]), [])

    def test_nothing_in_the_opening_seconds(self):
        self.assertEqual(self.kinds([line(1, "thunder", 2)]), [])

    def test_ambient_effects_are_spaced_out(self):
        got = self.kinds([line(1, "rain", 20), line(2, "rain", 50), line(3, "rain", 90)])
        self.assertEqual(got, [("rain", 20), ("rain", 90)])

    def test_impacts_may_come_closer_than_ambient_ones(self):
        got = self.kinds([line(1, "thunder", 20), line(2, "thunder", 26), line(3, "thunder", 40)])
        self.assertEqual(got, [("thunder", 20), ("thunder", 40)])

    def test_an_effect_never_runs_longer_than_five_seconds(self):
        event = fx.plan([line(1, "rain", 20, seconds=30)], 600, {})[0]
        self.assertLessEqual(event.seconds, fx.MAX_SECONDS)

    def test_a_project_can_switch_effects_or_one_kind_off(self):
        lines = [line(1, "rain", 20), line(2, "thunder", 60)]
        self.assertEqual(self.kinds(lines, {"enabled": False}), [])
        self.assertEqual(self.kinds(lines, {"disabled": ["rain"]}), [("thunder", 60)])

    def fights(self, count, kind="sword_fight", gap=40):
        return fx.plan([line(i, kind, 20 + i * gap) for i in range(count)], 20 + count * gap + 60, {})

    def test_fights_get_hit_sounds_inside_the_line_and_no_picture(self):
        events = self.fights(10)
        self.assertTrue(events)
        for event in events:
            self.assertIsNone(event.spec.visual)
            self.assertTrue(event.sounds)
            for sound in event.sounds:
                self.assertLessEqual(sound.at, event.start + event.seconds)

    def test_hit_counts_and_spacing_are_not_a_fixed_pattern(self):
        events = self.fights(40)
        counts = {len(e.sounds) for e in events}
        self.assertGreaterEqual(len(counts), 2)
        self.assertLessEqual(max(counts), 3)
        patterns = {tuple(round(s.at - e.start, 2) for s in e.sounds) for e in events}
        self.assertGreater(len(patterns), 5)

    def test_a_scene_always_gets_the_same_hits(self):
        self.assertEqual([[s.at for s in e.sounds] for e in self.fights(10)],
                         [[s.at for s in e.sounds] for e in self.fights(10)])

    def test_fights_are_spaced_out_and_some_stay_silent(self):
        events = self.fights(30, gap=36)
        self.assertLess(len(events), 30)
        for a, b in zip(events, events[1:]):
            self.assertGreaterEqual(b.start - a.start, fx.FIGHT_GAP_S)

    def test_a_fight_without_sound_files_is_dropped(self):
        for name in ("sword_1.wav", "sword_2.wav"):
            (Path(self.dir.name) / name).unlink()
        self.assertEqual(self.fights(20), [])

    def test_sound_can_be_switched_off(self):
        event = fx.plan([line(1, "thunder", 20)], 600, {"sound": False})[0]
        self.assertEqual(event.sounds, [])

    def test_thunder_shakes_the_picture(self):
        self.assertGreater(fx.plan([line(1, "thunder", 20)], 600, {})[0].shake, 0)

    def test_ambient_effects_are_capped_by_length(self):
        lines = [line(i, "rain", 20 + i * 60) for i in range(8)]
        self.assertEqual(len(fx.plan(lines, 120, {})), 2)


class Vocabulary(unittest.TestCase):
    def test_every_kind_has_a_picture_or_a_sound(self):
        for kind in fx.KINDS.values():
            self.assertTrue(kind.visual or kind.sound, kind.key)

    def test_every_picture_has_a_generator(self):
        from stages import fx_visuals
        for kind in fx.KINDS.values():
            if kind.visual:
                self.assertIn(kind.visual, fx_visuals.GENERATORS)

    def test_the_prompt_names_every_kind(self):
        text = fx.prompt_rules()
        for key in fx.PHASE_ONE:
            self.assertIn(f'"{key}"', text)


if __name__ == "__main__":
    unittest.main()
