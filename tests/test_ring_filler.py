import math
import unittest

import numpy as np

from gta_clips import ring_filler as rf


class RingFillerTest(unittest.TestCase):
    def test_frames_are_the_filler_panel_size(self):
        scene = rf.Scene(seed=1)
        self.assertEqual(len(scene.frame()), rf.WIDTH * rf.HEIGHT * 3)

    def test_ball_stays_inside_until_it_escapes_through_a_gap(self):
        scene = rf.Scene(seed=3)
        broken = 0
        for _ in range(rf.FPS * 40):
            before = sum(scene.alive)
            for _ in range(rf.SUBSTEPS):
                scene.step(1 / rf.FPS / rf.SUBSTEPS)
            ring = scene.current()
            if ring is not None:
                limit = scene.radii[ring] + rf.THICKNESS / 2 + rf.BALL + 1
                self.assertLess(float(np.hypot(*(scene.pos - rf.CENTER))), limit)
            broken += max(0, before - sum(scene.alive))
        self.assertGreater(broken, rf.RINGS)  # Rings break and new rounds start.

    def test_same_seed_gives_the_same_footage(self):
        a, b = rf.Scene(seed=5), rf.Scene(seed=5)
        for _ in range(20):
            self.assertEqual(a.frame(), b.frame())

    def test_gap_check_wraps_around_a_full_turn(self):
        scene = rf.Scene(seed=1)
        scene.rotation[0] = 2 * math.pi - 0.1
        self.assertTrue(scene.in_gap(0, 0.2))
        self.assertFalse(scene.in_gap(0, math.pi))


if __name__ == "__main__":
    unittest.main()
