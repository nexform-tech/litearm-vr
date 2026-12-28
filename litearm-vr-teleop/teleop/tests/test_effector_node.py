#!/usr/bin/env python3
"""Unit tests for the independent pluggable effector node and auto TCP-offset IK equivalence."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest

import numpy as np

from litearm_teleop.config import load as load_cfg
from litearm_teleop.effector_node import (
    CommandEffectorDriver,
    EffectorConfigError,
    EffectorController,
    EffectorDriver,
    GripperTcpDriver,
    HandTcpDriver,
    active_sides_from_config,
    load_driver,
    resolve_effector_selection,
)
from litearm_teleop.teleop_sim import LiteArmTeleopSim

TELEOP_DIR = Path(__file__).resolve().parent.parent


class _MockTcpLineServer:
    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self._sock.settimeout(0.1)
        self.port = int(self._sock.getsockname()[1])
        self.addr = f"127.0.0.1:{self.port}"
        self.messages: list[dict] = []
        self._stop = threading.Event()
        self._received = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _serve_client(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(0.1)
            buf = b""
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        self.messages.append(json.loads(line.decode("utf-8")))
                        self._received.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._serve_client, args=(conn,), daemon=True).start()

    def wait_count(self, count: int, timeout: float = 2.0) -> list[dict]:
        deadline = threading.Event()
        import time
        end = time.monotonic() + timeout
        while len(self.messages) < count and time.monotonic() < end:
            self._received.wait(0.05)
            self._received.clear()
        del deadline
        return list(self.messages)

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=1.0)


def _free_closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _rot_y(angle: float) -> np.ndarray:
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]])


def _mat_to_quat_xyzw(rot: np.ndarray) -> np.ndarray:
    from scipy.spatial.transform import Rotation
    return Rotation.from_matrix(rot).as_quat()


class EffectorResolutionTest(unittest.TestCase):
    def test_factory_defaults_keep_calibrated_offsets_unset_and_warn(self) -> None:
        cfg = load_cfg()
        bare = resolve_effector_selection(cfg)
        self.assertEqual(bare.kind, "none")
        self.assertEqual(bare.tcp_offset, (0.0, 0.0, 0.0))
        self.assertIsNone(bare.fallback_warning)

        grip = resolve_effector_selection(cfg, cli_gripper=True)
        self.assertEqual(grip.kind, "gripper")
        self.assertEqual(grip.remote, "127.0.0.1:9003")
        self.assertEqual(grip.tcp_offset, (0.0, 0.0, 0.0))
        self.assertIsNotNone(grip.fallback_warning)
        self.assertIn("gripper", grip.fallback_warning or "")

        hand = resolve_effector_selection(cfg, cli_hand=True)
        self.assertEqual(hand.kind, "hand")
        self.assertEqual(hand.remote, "127.0.0.1:9004")
        self.assertEqual(hand.tcp_offset, (0.0, 0.0, 0.0))
        self.assertIsNotNone(hand.fallback_warning)

    def test_mutual_exclusion_errors_and_precedence(self) -> None:
        cfg = {
            "tuning": {"tcp_offset": [0.0, 0.0, 0.0]},
            "effector": {
                "hand": True,
                "hand_remote": "127.0.0.1:9004",
                "hand_tcp_offset": [0.0, 0.0, 0.12],
                "gripper": False,
                "gripper_remote": "127.0.0.1:9003",
                "gripper_tcp_offset": [0.0, 0.0, 0.16],
            },
        }
        with self.assertRaises(EffectorConfigError):
            resolve_effector_selection(cfg, cli_gripper=True, cli_hand=True)
        with self.assertRaises(EffectorConfigError):
            resolve_effector_selection(cfg, cli_gripper=True, cli_effector="hand")
        with self.assertRaises(EffectorConfigError):
            resolve_effector_selection(cfg, cli_hand=True, cli_effector="none")
        with self.assertRaises(EffectorConfigError):
            resolve_effector_selection({"effector": {"hand": True, "gripper": True}})

        # Single positive CLI flag overrides config hand: true and selects gripper preset.
        sel_g = resolve_effector_selection(cfg, cli_gripper=True)
        self.assertEqual(sel_g.kind, "gripper")
        self.assertEqual(sel_g.tcp_offset, (0.0, 0.0, 0.16))
        self.assertEqual(sel_g.offset_source, "effector:gripper")
        self.assertIsNone(sel_g.fallback_warning)

        # Explicit --tcp-offset 0 0 0 overrides calibrated device offset.
        sel_zero = resolve_effector_selection(cfg, cli_gripper=True, cli_tcp_offset=[0.0, 0.0, 0.0])
        self.assertEqual(sel_zero.tcp_offset, (0.0, 0.0, 0.0))
        self.assertEqual(sel_zero.offset_source, "cli:--tcp-offset")

        # --no-gripper --no-hand restores bare arm.
        sel_bare = resolve_effector_selection(cfg, cli_gripper=False, cli_hand=False)
        self.assertEqual(sel_bare.kind, "none")
        self.assertEqual(sel_bare.tcp_offset, (0.0, 0.0, 0.0))

    def test_custom_profile_and_missing_remote(self) -> None:
        cfg = {
            "tuning": {"tcp_offset": [0.0, 0.0, 0.0]},
            "effector": {
                "profiles": {
                    "suction": {
                        "driver": "command",
                        "remote": "echo {cmd}:{side}",
                        "tcp_offset": [0.01, -0.02, 0.14],
                    }
                }
            },
        }
        sel = resolve_effector_selection(cfg, cli_effector="suction")
        self.assertEqual(sel.kind, "suction")
        self.assertEqual(sel.driver, "command")
        self.assertEqual(sel.tcp_offset, (0.01, -0.02, 0.14))

        with self.assertRaises(EffectorConfigError):
            resolve_effector_selection({"effector": {"gripper_remote": None}}, cli_gripper=True)

    def test_dual_arm_gripper_resolution_and_single_arm_upright_compat(self) -> None:
        cfg = load_cfg()
        # Dual-arm defaults route left to :9003 and right to :9005.
        dual_grip = resolve_effector_selection(cfg, cli_gripper=True, dual=True)
        self.assertEqual(dual_grip.kind, "gripper")
        self.assertEqual(dual_grip.remote, "127.0.0.1:9003")
        self.assertEqual(dual_grip.right_remote, "127.0.0.1:9005")

        # Single-arm upright (dual=False) must NOT pick up gripper_right_remote (:9005).
        single_grip = resolve_effector_selection(cfg, cli_gripper=True, dual=False)
        self.assertEqual(single_grip.remote, "127.0.0.1:9003")
        self.assertIsNone(single_grip.right_remote)

        # Explicit "none" disables right arm only or left arm only.
        left_only = resolve_effector_selection(
            cfg, cli_gripper=True, cli_gripper_right_remote="none", dual=True
        )
        self.assertEqual(left_only.remote, "127.0.0.1:9003")
        self.assertEqual(left_only.right_remote, "none")

        right_only = resolve_effector_selection(
            cfg, cli_gripper=True, cli_gripper_remote="none", dual=True
        )
        self.assertEqual(right_only.remote, "none")
        self.assertEqual(right_only.right_remote, "127.0.0.1:9005")

        with self.assertRaises(EffectorConfigError):
            resolve_effector_selection(
                cfg,
                cli_gripper=True,
                cli_gripper_remote="none",
                cli_gripper_right_remote="none",
                dual=True,
            )


class EffectorDriversAndControllerTest(unittest.TestCase):
    def test_gripper_and_hand_tcp_drivers(self) -> None:
        srv = _MockTcpLineServer()
        self.addCleanup(srv.close)

        g_drv = GripperTcpDriver(srv.addr)
        self.addCleanup(g_drv.shutdown)
        ok, _ = g_drv.check_health()
        self.assertTrue(ok)
        g_drv.close("left")
        g_drv.open("left")
        # Single-arm upright uses side="right" against the single primary endpoint.
        g_drv.close("right")
        msgs = srv.wait_count(3)
        self.assertEqual(msgs[:3], [{"cmd": "close"}, {"cmd": "open"}, {"cmd": "close"}])

        h_drv = HandTcpDriver(srv.addr)
        self.addCleanup(h_drv.shutdown)
        h_drv.close("right")
        h_drv.open("right")
        msgs = srv.wait_count(5)
        self.assertEqual(
            msgs[3:5],
            [{"cmd": "close", "side": "right"}, {"cmd": "open", "side": "right"}],
        )

    def test_dual_arm_gripper_driver_routes_left_and_right_independently(self) -> None:
        srv_left = _MockTcpLineServer()
        srv_right = _MockTcpLineServer()
        self.addCleanup(srv_left.close)
        self.addCleanup(srv_right.close)

        drv = load_driver("gripper", remote=srv_left.addr, right_remote=srv_right.addr)
        self.addCleanup(drv.shutdown)
        ok, detail = drv.check_health()
        self.assertTrue(ok, detail)
        self.assertIn("left=", detail)
        self.assertIn("right=", detail)

        ctrl = EffectorController(
            drv, sides=("left", "right"), debounce_s=0.05, min_close_s=0.5
        )
        # Left trigger only -> only left server receives close/open.
        ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.9}}, now=1.00)
        ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.9}}, now=1.06)
        self.assertEqual(srv_left.wait_count(1), [{"cmd": "close"}])
        self.assertEqual(srv_right.messages, [])

        # Right trigger only -> only right server receives close/open.
        ctrl.handle_frame({"rightController": {"tracked": True, "trigger": 0.9}}, now=1.10)
        ctrl.handle_frame({"rightController": {"tracked": True, "trigger": 0.9}}, now=1.16)
        self.assertEqual(srv_right.wait_count(1), [{"cmd": "close"}])
        self.assertEqual(len(srv_left.messages), 1)

        ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.0}}, now=1.60)
        ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.0}}, now=1.66)
        self.assertEqual(srv_left.wait_count(2), [{"cmd": "close"}, {"cmd": "open"}])
        self.assertEqual(len(srv_right.messages), 1)

        ctrl.handle_frame({"rightController": {"tracked": True, "trigger": 0.0}}, now=1.70)
        ctrl.handle_frame({"rightController": {"tracked": True, "trigger": 0.0}}, now=1.76)
        self.assertEqual(srv_right.wait_count(2), [{"cmd": "close"}, {"cmd": "open"}])

        # Explicit right_remote="none" disables right side without leaking into left.
        left_only_drv = GripperTcpDriver(srv_left.addr, right_remote="none")
        self.addCleanup(left_only_drv.shutdown)
        before_left = len(srv_left.messages)
        left_only_drv.close("right")
        left_only_drv.open("right")
        self.assertEqual(len(srv_left.messages), before_left)

        # Unreachable right endpoint fails combined health check.
        partial_drv = GripperTcpDriver(
            srv_left.addr, right_remote=f"127.0.0.1:{_free_closed_port()}"
        )
        self.addCleanup(partial_drv.shutdown)
        ok_p, detail_p = partial_drv.check_health()
        self.assertFalse(ok_p)
        self.assertIn("left=", detail_p)
        self.assertIn("right=", detail_p)

    def test_unreachable_health_check_warns_without_raising(self) -> None:
        drv = GripperTcpDriver(f"127.0.0.1:{_free_closed_port()}")
        self.addCleanup(drv.shutdown)
        ok, detail = drv.check_health()
        self.assertFalse(ok)
        self.assertIn("暂不可达", detail)

    def test_command_driver_and_dynamic_plugin_loader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "events.txt"
            cmd_drv = CommandEffectorDriver(
                f"{sys.executable} -c \"import sys; open(r'{out_file}', 'a').write(sys.argv[1]+':'+sys.argv[2]+'\\n')\" {{cmd}} {{side}}"
            )
            cmd_drv.close("left")
            cmd_drv.open("left")
            self.assertEqual(out_file.read_text(encoding="utf-8").splitlines(), ["close:left", "open:left"])

            plugin = Path(tmp) / "custom_eff.py"
            plugin.write_text(
                "class CustomDriver:\n"
                "    def __init__(self, remote=None, kind=None):\n"
                "        self.remote = remote\n"
                "        self.kind = kind\n"
                "        self.events = []\n"
                "    def on_frame(self, side, controller, now):\n"
                "        self.events.append(('frame', side, float(controller['trigger'])))\n"
                "    def close(self, side):\n"
                "        self.events.append(('close', side))\n"
                "    def open(self, side):\n"
                "        self.events.append(('open', side))\n"
                "    def check_health(self):\n"
                "        return (True, 'plugin-ok')\n"
                "    def shutdown(self):\n"
                "        self.events.append(('shutdown', ''))\n",
                encoding="utf-8",
            )
            drv = load_driver(f"{plugin}:CustomDriver", remote="custom://1", kind="custom_x")
            self.assertEqual(drv.remote, "custom://1")
            self.assertEqual(drv.kind, "custom_x")
            self.assertEqual(drv.check_health(), (True, "plugin-ok"))

            ctrl = EffectorController(drv, sides=("left",), debounce_s=0.05, min_close_s=0.5)
            ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.9}}, now=1.00)
            ctrl.handle_frame({"leftController": {"tracked": False, "trigger": 0.9}}, now=1.10)
            ctrl.handle_frame({"leftController": {"tracked": True, "trigger": float("nan")}}, now=1.11)
            self.assertFalse(any(e[0] == "close" for e in drv.events))
            ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.9}}, now=1.06)
            self.assertIn(("close", "left"), drv.events)
            # Release before min_close_s does not open yet.
            ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.0}}, now=1.20)
            ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.0}}, now=1.30)
            self.assertNotIn(("open", "left"), drv.events)
            # Once min_close_s elapsed, open fires.
            ctrl.handle_frame({"leftController": {"tracked": True, "trigger": 0.0}}, now=1.60)
            self.assertIn(("open", "left"), drv.events)
            ctrl.shutdown()
            self.assertIn(("shutdown", ""), drv.events)

        self.assertEqual(active_sides_from_config(dual=False, upright=False, side=True), ("left",))
        self.assertEqual(active_sides_from_config(dual=False, upright=True, side=False), ("right",))
        self.assertEqual(active_sides_from_config(dual=True), ("left", "right"))


class TcpOffsetWristRotationEquivalenceTest(unittest.TestCase):
    def _run_pure_wrist_rotation(self, tcp_offset: list[float]):
        sim = LiteArmTeleopSim(dual=False, side=True, viewer="none", ik_backend="pybullet",
                               tcp_offset=tcp_offset)
        try:
            arm = sim.arms()["left"]
            p0 = np.array([0.0, 0.0, 0.0])
            q0 = np.array([0.0, 0.0, 0.0, 1.0])
            sim.start("left", p0, q0, 0.0)
            rot_q = _mat_to_quat_xyzw(_rot_y(0.25))
            traj = []
            for step in range(1, 20):
                t = step / 60.0
                sim.update_pose("left", p0, rot_q, t)
                arm.tick(t)
                traj.append(np.array(sim.get_joint_states()[1][:7], dtype=float))
            tcp_pos, _ = arm._eef_pose()
            return traj, tcp_pos
        finally:
            sim.close()

    def test_auto_selected_offset_matches_manual_and_trigger_has_zero_arm_effect(self) -> None:
        cfg = {
            "tuning": {"tcp_offset": [0.0, 0.0, 0.0]},
            "effector": {
                "gripper_remote": "127.0.0.1:9003",
                "gripper_tcp_offset": [0.0, 0.0, 0.16],
            },
        }
        sel = resolve_effector_selection(cfg, cli_gripper=True)
        auto_traj, auto_tcp = self._run_pure_wrist_rotation(list(sel.tcp_offset))
        manual_traj, manual_tcp = self._run_pure_wrist_rotation([0.0, 0.0, 0.16])
        bare_traj, _ = self._run_pure_wrist_rotation([0.0, 0.0, 0.0])

        for a, m in zip(auto_traj, manual_traj):
            self.assertTrue(np.allclose(a, m, atol=1e-12))
        self.assertTrue(np.allclose(auto_tcp, manual_tcp, atol=1e-12))
        self.assertGreater(float(np.max(np.abs(auto_traj[-1] - bare_traj[-1]))), 1e-3)

        # Verify TeleopBridge is completely decoupled from gripper/hand state.
        srv_path = TELEOP_DIR / "scripts" / "ws_echo_server.py"
        spec = importlib.util.spec_from_file_location("_ws_echo_decoupled_test", srv_path)
        assert spec is not None and spec.loader is not None
        ws_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ws_mod)

        sim = LiteArmTeleopSim(dual=False, side=True, viewer="none", ik_backend="pybullet",
                               tcp_offset=list(sel.tcp_offset))
        try:
            bridge = ws_mod.TeleopBridge(sim)
            for attr in ("_hand", "_gripper", "_trigger_prev", "_trigger_raw", "_last_close"):
                self.assertFalse(hasattr(bridge, attr))
            q_before = list(sim.get_joint_states()[1])
            for trig in (0.0, 1.0, 1.0, 0.0):
                bridge.handle_frame({
                    "leftController": {
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                        "quaternion": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                        "gripActive": False,
                        "trigger": trig,
                        "tracked": True,
                    }
                })
                bridge.tick()
            self.assertEqual(list(sim.get_joint_states()[1]), q_before)
        finally:
            sim.close()


if __name__ == "__main__":
    unittest.main()
