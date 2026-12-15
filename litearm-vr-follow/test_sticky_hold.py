"""Regression tests for STM32 target filtering without an attached arm."""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

FOLLOW = Path(__file__).resolve().parent
with patch.object(sys, "path", [str(FOLLOW), *sys.path]), patch.dict(
    sys.modules, {"litearm": MagicMock(), "litearm.errors": MagicMock()}
):
    from arm_follow_server_stm32 import ArmFollowServer


class StickyHoldTest(unittest.TestCase):
    def make_server(self):
        server = ArmFollowServer.__new__(ArmFollowServer)
        server._max_speed = [2.0] * 7
        server._max_accel = [6.0] * 7
        server._reset_slew([0.0] * 7)
        return server

    def test_stable_target_preserves_slew_while_catching_up(self):
        server = self.make_server()
        reference = self.make_server()
        for frame in range(1, 91):
            angle = min(frame, 12) * 0.025
            target = [angle, -angle] + [0.0] * 5
            actual = server._slew_target(server._sticky_hold(target), 1 / 60)
            expected = reference._slew_target(target, 1 / 60)
            self.assertEqual(actual, expected, f"frame {frame}")
            self.assertEqual(server._dq_cmd, reference._dq_cmd)
        self.assertEqual(actual, target)
        self.assertEqual(server._dq_cmd, [0.0] * 7)

    def test_rest_noise_is_filtered_and_new_motion_releases_anchor(self):
        server = self.make_server()
        for _ in range(server.HOLD_FRAMES + 1):
            target = server._sticky_hold([server.REST_EPS / 2] * 7)
            server._slew_target(target, 1 / 60)
        self.assertEqual(server._q_cmd, [0.0] * 7)
        self.assertEqual(server._dq_cmd, [0.0] * 7)
        new_target = [2 * server.BREAK_EPS] * 7
        self.assertEqual(server._sticky_hold(new_target), new_target)
