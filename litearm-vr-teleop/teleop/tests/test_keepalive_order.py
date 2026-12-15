"""Offline command ordering checks, without a robot or running pollers."""
import json
from pathlib import Path
import socket
import sys
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import real_arm_client as client
sys.path.pop(0)


class KeepaliveOrder(unittest.TestCase):
    def setUp(self):
        with patch.object(threading.Thread, "start"):
            self.arm = client.RealArmClient()
        self.sock = Mock()
        self.arm._socks["left"] = self.sock
        self.arm._started["left"] = True
        self.arm.send_q("left", [1] * 7)
        self.arm._last_q_time["left"] -= 1
        self.arm._last_send["left"] -= 1

    def messages(self):
        return [json.loads(call.args[0]) for call in self.sock.sendall.call_args_list]

    def test_keepalive_cannot_be_overtaken(self):
        entered = threading.Event()
        resume = threading.Event()
        send = self.arm._send

        def pause(side, msg):
            if msg.get("q") == [1] * 7:
                entered.set()
                resume.wait(2)
            return send(side, msg)

        self.arm._send = pause
        worker = threading.Thread(target=self.arm._keepalive, args=("left",))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            lock = self.arm._send_locks["left"]
            if lock.acquire(blocking=False):
                lock.release()
                self.fail("keepalive lost ownership before send")
            self.arm.hold("right")
        finally:
            resume.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.arm.send_q("left", [2] * 7)
        self.assertEqual([m["q"][0] for m in self.messages()], [1, 1, 2])

    def test_hold_and_latch_cancel_old_commands(self):
        self.arm.hold("left")
        self.arm._keepalive("left")
        self.arm.latch("left")
        self.arm._keepalive("left")
        self.assertEqual([m["cmd"] for m in self.messages()], ["q", "hold", "hold", "latch"])

    def test_clock_jump_and_replay_interval(self):
        with patch.object(client.time, "monotonic", return_value=100), \
                patch.object(client.time, "time", return_value=-100):
            self.arm._last_q_time["left"] = 99.95
            self.arm._keepalive("left")
            self.arm._keepalive("left")
        self.assertEqual(len(self.messages()), 2)

    def test_nodelay(self):
        with patch.object(socket, "create_connection", return_value=self.sock):
            self.arm._connect("right")
        self.sock.setsockopt.assert_called_once_with(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
