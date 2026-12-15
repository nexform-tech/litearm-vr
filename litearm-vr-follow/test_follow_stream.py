#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""固定频率插值重发（--stream-hz）的离线回归测试。

用假臂替换 Stm32Arm，不碰串口/CAN，也不依赖 litearm SDK：
  1. 收到一帧 q 后，jf 帧按 stream_hz 连续重发，目标小步推进（不是 60Hz 阶跃）
  2. 停止发命令超过 STREAM_IDLE_TIMEOUT 后停止重发（固件看门狗 fail-soft 语义）
  3. hold 由保活命令维持重发
  4. j 模式保持「收到一帧发一帧」，不起重发线程
  5. latch 后停止重发
"""
import ast
import math
from pathlib import Path
import threading
import time
import unittest


def _to7(v):
    try:
        vals = [float(x) for x in v]
    except (TypeError, ValueError):
        return None
    return vals if len(vals) == 7 else None


class FakeArm:
    """Stm32Arm 的最小替身，只记录下发的帧。"""

    instances = []

    def __init__(self, port=None, transport_factory=None):
        self.n = 7
        self.sent = []
        self.movej_calls = []
        FakeArm.instances.append(self)

    def get_joint_limits(self):
        return ([-2.0] * 7, [2.0] * 7)

    def enable(self):
        return True

    def get_state(self):
        return {"seq": 1, "mode": 0, "mode_name": "INIT", "flags": [],
                "n": 7, "enabled": True, "joint_fault": 0,
                "joints": [(0.0, 0.0, 0.0, 25.0, 25.0, 0)] * 7}

    def get_q(self):
        return [0.0] * 7

    def measured_state(self, request_id):
        return {"ok": True, "cmd": "state", "request_id": request_id,
                "valid": True, "q": [0.0] * 7, "age_s": 0.0}

    def move_j_stream(self, q, sp=0.5):
        self.sent.append(("j", time.monotonic(), list(q), []))

    def move_js_stream(self, q, dq):
        self.sent.append(("js", time.monotonic(), list(q), list(dq)))

    def joint_follow_stream(self, q, dq, kp, kd):
        self.sent.append(("jf", time.monotonic(), list(q), list(dq)))

    def send_mit_all(self, q, kp, kd):
        self.sent.append(("mit", time.monotonic(), list(q), []))

    def movej(self, q, sp=0.5):
        self.movej_calls.append(list(q))
        return True

    def emergency(self):
        return None

    def home(self, timeout=30.0):
        return True


def server_class(**dependencies):
    """Load ArmFollowServer without importing the optional hardware SDK."""
    tree = ast.parse((Path(__file__).parent / "arm_follow_server_stm32.py").read_text())
    node = next(n for n in tree.body
                if isinstance(n, ast.ClassDef) and n.name == "ArmFollowServer")
    namespace = {"_to7": _to7, "LiteArmError": RuntimeError, "math": math,
                 "threading": threading, "time": time,
                 "Stm32Arm": FakeArm, **dependencies}
    exec(compile(ast.Module(body=[node], type_ignores=[]),
                 "arm_follow_server_stm32.py", "exec"), namespace)
    return namespace["ArmFollowServer"]


class StreamRateTest(unittest.TestCase):
    def setUp(self):
        FakeArm.instances.clear()
        self.cls = server_class()
        self.srv = self.cls(port=None, mode="jf", stream_hz=200.0)
        self.addCleanup(self.srv._stop_stream)

    def _sent(self, kind):
        return [s for s in self.srv._arm.sent if s[0] == kind]

    def test_q_is_resampled_at_stream_rate(self):
        self.srv.handle({"cmd": "start"})
        self.srv.handle({"cmd": "q", "q": [0.2] * 7})
        time.sleep(0.12)

        sent = self._sent("jf")
        # 200Hz × 0.12s ≈ 24 帧；留出线程启动余量。
        self.assertGreaterEqual(len(sent), 12)
        self.assertLessEqual(len(sent), 40)

        qs = [s[2][0] for s in sent]
        self.assertGreater(qs[-1], qs[0])          # 目标在推进
        self.assertLessEqual(max(qs), 0.2 + 1e-9)  # 不越目标
        steps = [b - a for a, b in zip(qs, qs[1:])]
        self.assertLess(max(steps), 0.02)          # 每帧小步，不是一帧跳到位

    def test_stream_stops_without_new_commands(self):
        self.srv.handle({"cmd": "start"})
        self.srv.handle({"cmd": "q", "q": [0.1] * 7})
        time.sleep(0.1)
        time.sleep(0.35)   # > STREAM_IDLE_TIMEOUT

        n = len(self.srv._arm.sent)
        time.sleep(0.1)
        self.assertEqual(len(self.srv._arm.sent), n)

    def test_hold_keeps_streaming_with_keepalive(self):
        self.srv.handle({"cmd": "start"})
        self.srv.handle({"cmd": "q", "q": [0.05] * 7})
        time.sleep(0.05)
        self.srv.handle({"cmd": "hold"})
        time.sleep(0.06)

        n = len(self.srv._arm.sent)
        for _ in range(4):
            time.sleep(0.06)
            self.srv.handle({"cmd": "hold"})
        self.assertGreater(len(self.srv._arm.sent), n + 5)

    def test_j_mode_sends_only_on_received_frames(self):
        srv = self.cls(port=None, mode="j", stream_hz=200.0)
        self.addCleanup(srv._stop_stream)

        srv.handle({"cmd": "start"})
        srv.handle({"cmd": "q", "q": [0.1] * 7})
        time.sleep(0.1)

        sent = [s for s in srv._arm.sent if s[0] == "j"]
        self.assertEqual(len(sent), 1)

    def test_latch_stops_streaming(self):
        self.srv.handle({"cmd": "start"})
        self.srv.handle({"cmd": "q", "q": [0.1] * 7})
        time.sleep(0.08)
        self.srv.handle({"cmd": "latch"})
        time.sleep(0.05)

        n = len(self.srv._arm.sent)
        time.sleep(0.1)
        self.assertEqual(len(self.srv._arm.sent), n)


if __name__ == "__main__":
    unittest.main()
