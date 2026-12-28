"""臂映射记录（`manifest.py`）：校验、落盘、重建命令行。"""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from litearm_vr_bridge.config import (
    KIND_AGGREGATOR,
    KIND_CUSTOM,
    KIND_FOLLOW_SDK,
    KIND_FOLLOW_STM32,
    Config,
    ProcessSpec,
)
from litearm_vr_bridge.manifest import Manifest, ManifestError


def follow_spec(device: str = "/dev/ttyACM0") -> ProcessSpec:
    return ProcessSpec(
        name="follow_server",
        argv=("bash", "run_stm32_server.sh", "--host", "127.0.0.1",
              "--tcp-port", "9001", "--mode", "js", "--port", device),
        kind=KIND_FOLLOW_STM32,
    )


def aggregator_spec(device: str = "/dev/ttyACM0", gripper: str = "none") -> ProcessSpec:
    return ProcessSpec(
        name="status_aggregator",
        argv=("bash", "run_status_aggregator.sh", "--prefix", "litearm/v4",
              "--zenoh-mode", "client", "--zenoh-connect", "tcp/127.0.0.1:7447",
              "--arm", f"armA={device}@127.0.0.1:9001", "--gripper", gripper),
        kind=KIND_AGGREGATOR,
    )


class ManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "arms.json"
        self.cfg = Config(
            zenoh_arm_id="armA",
            follow_mode="stm32",
            follow_serial="/dev/ttyACM0",
            gripper_can="can0",
            gripper_endpoint="127.0.0.1:9003",
            arm_side="left",
            manifest_path=self.path,
            processes={
                "follow_server": follow_spec(),
                "status_aggregator": aggregator_spec(),
            },
        )

    def test_defaults_come_from_config(self) -> None:
        manifest = Manifest.load(self.cfg)
        record = manifest.record("armA")
        assert record is not None
        self.assertEqual(record.device, "/dev/ttyACM0")
        self.assertFalse(hasattr(record, "gripper"))
        self.assertEqual(record.side, "left")
        self.assertEqual(record.source, "config")
        self.assertIsNone(record.confirmed_at)
        eff = manifest.effector("armA")
        assert eff is not None
        self.assertEqual(eff.kind, "gripper")
        self.assertEqual(eff.device, "can0")

    def test_prepare_confirms_only_changed_arms(self) -> None:
        manifest = Manifest.load(self.cfg)
        changed, records = manifest.prepare({"armA": "/dev/ttyUSB0"}, {})
        self.assertEqual(changed, ["armA"])
        record = records["armA"]
        self.assertEqual(record.device, "/dev/ttyUSB0")
        self.assertEqual(record.source, "record")
        self.assertIsNotNone(record.confirmed_at)
        # 没改到的末端记录保持原样
        self.assertEqual(records.effectors["armA"].device, "can0")

    def test_no_change(self) -> None:
        manifest = Manifest.load(self.cfg)
        changed, _ = manifest.prepare({"armA": "/dev/ttyACM0"}, {})
        self.assertEqual(changed, [])

    def test_invalid_inputs(self) -> None:
        manifest = Manifest.load(self.cfg)
        with self.assertRaises(ManifestError):
            manifest.prepare({}, {})
        with self.assertRaises(ManifestError):
            manifest.prepare({"armB": "/dev/ttyACM1"}, {})
        with self.assertRaises(ManifestError):
            manifest.prepare({"armA": "  "}, {})
        with self.assertRaises(ManifestError):
            manifest.prepare({}, {"armA": ""})

    def test_duplicate_ports_rejected_across_the_whole_set(self) -> None:
        from litearm_vr_bridge.manifest import ArmRecord

        manifest = Manifest(
            self.path,
            {
                "armA": ArmRecord("armA", "left", "/dev/ttyACM0"),
                "armB": ArmRecord("armB", "right", "/dev/ttyACM1"),
            },
        )
        with self.assertRaises(ManifestError) as ctx:
            manifest.prepare({"armB": "/dev/ttyACM0"}, {})
        self.assertIn("同一个口", str(ctx.exception))

    def test_empty_ports_are_not_duplicates(self) -> None:
        from litearm_vr_bridge.manifest import ArmRecord

        manifest = Manifest(
            self.path,
            {
                "armA": ArmRecord("armA", "left", ""),
                "armB": ArmRecord("armB", "right", ""),
            },
        )
        changed, records = manifest.prepare({"armB": "/dev/ttyUSB1"}, {})
        self.assertEqual(changed, ["armB"])
        self.assertEqual(records["armB"].device, "/dev/ttyUSB1")

    def test_view_reports_the_device_the_current_mode_uses(self) -> None:
        from litearm_vr_bridge.manifest import ArmRecord, EffectorRecord

        manifest = Manifest(
            self.path,
            {"armA": ArmRecord("armA", "left", "/dev/ttyUSB0")},
            effectors={"armA": EffectorRecord("armA", "gripper", "can0", "127.0.0.1:9003")},
        )
        sdk_cfg = replace(self.cfg, follow_mode="sdk", follow_can="can0")
        view = manifest.view(sdk_cfg)
        self.assertEqual(view[0]["device"], "can0")
        self.assertEqual(view[0]["gripper"], "can0")
        self.assertEqual(view[0]["effector"]["kind"], "gripper")
        self.assertEqual(view[0]["follow"], sdk_cfg.follow_endpoint)

    def test_save_and_reload_roundtrip_and_v1_migration(self) -> None:
        manifest = Manifest.load(self.cfg)
        _, records = manifest.prepare({"armA": "/dev/ttyUSB0"}, {"armA": "can7"})
        manifest.save(records)
        manifest.commit(records)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["arms"]["armA"]["device"], "/dev/ttyUSB0")
        self.assertNotIn("gripper", payload["arms"]["armA"])
        self.assertEqual(payload["effectors"]["armA"]["device"], "can7")

        reloaded = Manifest.load(self.cfg)
        record = reloaded.record("armA")
        eff = reloaded.effector("armA")
        assert record is not None and eff is not None
        self.assertEqual(record.device, "/dev/ttyUSB0")
        self.assertEqual(eff.device, "can7")
        self.assertEqual(record.source, "record")

        # Legacy v1 arms.<id>.gripper automatically migrates into effectors.<id>.
        self.path.write_text(
            json.dumps({
                "version": 1,
                "arms": {"armA": {"side": "left", "device": "/dev/ttyACM9", "gripper": "can3", "source": "record"}},
            }),
            encoding="utf-8",
        )
        migrated = Manifest.load(self.cfg)
        assert migrated.effector("armA") is not None
        self.assertEqual(migrated.effector("armA").device, "can3")
        self.assertEqual(migrated.record("armA").device, "/dev/ttyACM9")

    def test_prepare_accepts_decoupled_effectors_mapping(self) -> None:
        manifest = Manifest.load(self.cfg)
        changed, prepared = manifest.prepare(
            {}, effectors={"armA": {"kind": "hand", "device": "can2", "endpoint": "127.0.0.1:9004"}}
        )
        self.assertEqual(changed, ["armA"])
        self.assertEqual(prepared.effectors["armA"].kind, "hand")
        self.assertEqual(prepared.effectors["armA"].endpoint, "127.0.0.1:9004")

    def test_config_side_beats_a_stale_recorded_side(self) -> None:
        self.path.write_text(
            json.dumps(
                {"version": 1, "arms": {"armA": {"side": "left", "device": "/dev/ttyACM0"}}}
            ),
            encoding="utf-8",
        )
        cfg = replace(self.cfg, arm_side="right")
        manifest = Manifest.load(cfg)
        record = manifest.record("armA")
        assert record is not None
        self.assertEqual(record.side, "right")

    def test_dual_mount_clears_a_stale_recorded_side(self) -> None:
        self.path.write_text(
            json.dumps({"version": 1, "arms": {"armA": {"side": "left"}}}),
            encoding="utf-8",
        )
        cfg = replace(self.cfg, arm_side="")
        manifest = Manifest.load(cfg)
        record = manifest.record("armA")
        assert record is not None
        self.assertEqual(record.side, "")

    def test_unknown_arms_in_file_are_ignored(self) -> None:
        self.path.write_text(
            json.dumps({"arms": {"armZ": {"device": "/dev/x"}}}), encoding="utf-8"
        )
        manifest = Manifest.load(self.cfg)
        self.assertEqual(manifest.arm_ids, ("armA",))
        self.assertEqual(manifest.record("armA").device, "/dev/ttyACM0")

    def test_apply_rewrites_follow_and_aggregator(self) -> None:
        manifest = Manifest.load(self.cfg)
        _, records = manifest.prepare({"armA": "/dev/ttyUSB0"}, {"armA": "can7"})
        manifest.commit(records)
        specs = manifest.apply_to_processes(self.cfg)

        follow = specs["follow_server"].argv
        self.assertEqual(follow[follow.index("--port") + 1], "/dev/ttyUSB0")
        self.assertEqual(follow[follow.index("--tcp-port") + 1], "9001")

        agg = specs["status_aggregator"].argv
        self.assertEqual(
            agg[agg.index("--arm") + 1], "armA=/dev/ttyUSB0@127.0.0.1:9001"
        )
        self.assertEqual(agg[agg.index("--gripper") + 1], "armA=can7@127.0.0.1:9003")

    def test_apply_uses_iface_for_sdk(self) -> None:
        cfg = replace(
            self.cfg,
            follow_mode="sdk",
            follow_can="can0",
            processes={
                "follow_server": ProcessSpec(
                    name="follow_server",
                    argv=("bash", "run_sdk_server.sh", "--host", "127.0.0.1",
                          "--tcp-port", "9001", "--iface", "can0"),
                    kind=KIND_FOLLOW_SDK,
                )
            },
        )
        manifest = Manifest.load(cfg)
        _, records = manifest.prepare({"armA": "can1"}, {})
        manifest.commit(records)
        specs = manifest.apply_to_processes(cfg)
        argv = specs["follow_server"].argv
        self.assertEqual(argv[argv.index("--iface") + 1], "can1")

    def test_serial_record_is_not_passed_to_sdk_mode(self) -> None:
        from litearm_vr_bridge.manifest import ArmRecord, EffectorRecord

        cfg = replace(
            self.cfg,
            follow_mode="sdk",
            follow_can="can0",
            processes={
                "follow_server": ProcessSpec(
                    name="follow_server",
                    argv=("bash", "run_sdk_server.sh", "--iface", "can0"),
                    kind=KIND_FOLLOW_SDK,
                )
            },
        )
        manifest = Manifest(
            None,
            {"armA": ArmRecord("armA", "left", "/dev/ttyACM0")},
            effectors={"armA": EffectorRecord("armA", "gripper", "can0")},
        )
        specs = manifest.apply_to_processes(cfg)
        argv = specs["follow_server"].argv
        self.assertEqual(argv[argv.index("--iface") + 1], "can0")

    def test_custom_commands_are_left_alone(self) -> None:
        cfg = replace(
            self.cfg,
            processes={
                "follow_server": ProcessSpec(
                    name="follow_server", argv=("my-follow", "--serial", "/dev/x"),
                    kind=KIND_CUSTOM,
                )
            },
        )
        manifest = Manifest.load(cfg)
        _, records = manifest.prepare({"armA": "/dev/ttyUSB0"}, {})
        manifest.commit(records)
        specs = manifest.apply_to_processes(cfg)
        self.assertEqual(specs["follow_server"].argv, ("my-follow", "--serial", "/dev/x"))

    def test_apply_rewrites_gripper_server_and_drops_remote(self) -> None:
        from litearm_vr_bridge.config import KIND_GRIPPER

        cfg = replace(
            self.cfg,
            processes={
                "follow_server": follow_spec(),
                "gripper_server": ProcessSpec(
                    name="gripper_server",
                    argv=("bash", "run_gripper_server.sh", "--can", "can0", "--host", "127.0.0.1", "--port", "9003"),
                    kind=KIND_GRIPPER,
                ),
            },
        )
        manifest = Manifest.load(cfg)
        _, records = manifest.prepare(
            {},
            effectors={"armA": {"kind": "gripper", "device": "can5", "endpoint": "127.0.0.1:9015"}},
        )
        manifest.commit(records)
        specs = manifest.apply_to_processes(cfg)
        argv = specs["gripper_server"].argv
        self.assertEqual(argv[argv.index("--can") + 1], "can5")
        self.assertEqual(argv[argv.index("--port") + 1], "9015")

        # Remote endpoint removes managed gripper_server.
        _, remote_rec = manifest.prepare(
            {},
            effectors={"armA": {"kind": "gripper", "device": "can5", "endpoint": "10.0.0.9:9015"}},
        )
        manifest.commit(remote_rec)
        remote_specs = manifest.apply_to_processes(cfg)
        self.assertNotIn("gripper_server", remote_specs)

        # Custom gripper_server command is untouched.
        custom_cfg = replace(
            self.cfg,
            processes={
                "follow_server": follow_spec(),
                "gripper_server": ProcessSpec(
                    name="gripper_server",
                    argv=("my-grip", "--can", "can0"),
                    kind=KIND_CUSTOM,
                ),
            },
        )
        custom_specs = manifest.apply_to_processes(custom_cfg)
        self.assertEqual(custom_specs["gripper_server"].argv, ("my-grip", "--can", "can0"))

    def test_save_without_path_fails(self) -> None:
        cfg = replace(self.cfg, manifest_path=None)
        manifest = Manifest.load(cfg)
        with self.assertRaises(ManifestError):
            manifest.save()

    def test_dual_mount_loads_both_arms_saves_and_rewrites_processes(self) -> None:
        dual_cfg = Config(
            zenoh_arm_id="armA",
            zenoh_right_arm_id="armB",
            teleop_mount="dual_side",
            arm_side="",
            follow_mode="stm32",
            follow_serial="/dev/ttyACM0",
            follow_right_serial="/dev/ttyACM1",
            follow_host="127.0.0.1",
            follow_port=9001,
            follow_right_host="127.0.0.1",
            follow_right_port=9002,
            manifest_path=self.path,
            processes={
                "follow_server_armA": ProcessSpec(
                    name="follow_server_armA",
                    argv=("bash", "run_stm32_server.sh", "--host", "127.0.0.1",
                          "--tcp-port", "9001", "--mode", "jf", "--port", "/dev/ttyACM0"),
                    kind=KIND_FOLLOW_STM32,
                ),
                "follow_server_armB": ProcessSpec(
                    name="follow_server_armB",
                    argv=("bash", "run_stm32_server.sh", "--host", "127.0.0.1",
                          "--tcp-port", "9002", "--mode", "jf", "--port", "/dev/ttyACM1"),
                    kind=KIND_FOLLOW_STM32,
                ),
                "status_aggregator": ProcessSpec(
                    name="status_aggregator",
                    argv=(
                        "bash", "run_status_aggregator.sh",
                        "--arm", "armA=/dev/ttyACM0@127.0.0.1:9001",
                        "--arm", "armB=/dev/ttyACM1@127.0.0.1:9002",
                        "--gripper", "none",
                    ),
                    kind=KIND_AGGREGATOR,
                ),
            },
        )
        manifest = Manifest.load(dual_cfg)
        self.assertEqual(manifest.arm_ids, ("armA", "armB"))
        self.assertEqual(manifest.record("armA").side, "left")
        self.assertEqual(manifest.record("armB").side, "right")
        self.assertEqual(manifest.record("armA").device, "/dev/ttyACM0")
        self.assertEqual(manifest.record("armB").device, "/dev/ttyACM1")

        # Reject duplicate serial across armA and armB
        with self.assertRaises(ManifestError):
            manifest.prepare({"armB": "/dev/ttyACM0"}, {})

        # Update both arms, save, reload, and rewrite processes
        changed, prepared = manifest.prepare(
            {"armA": "/dev/ttyUSB0", "armB": "/dev/ttyUSB1"}, {}
        )
        self.assertEqual(changed, ["armA", "armB"])
        manifest.save(prepared)
        manifest.commit(prepared)

        reloaded = Manifest.load(dual_cfg)
        self.assertEqual(reloaded.record("armA").device, "/dev/ttyUSB0")
        self.assertEqual(reloaded.record("armB").device, "/dev/ttyUSB1")
        self.assertEqual(reloaded.record("armA").side, "left")
        self.assertEqual(reloaded.record("armB").side, "right")

        view = {item["arm_id"]: item for item in reloaded.view(dual_cfg)}
        self.assertEqual(view["armA"]["follow"], "127.0.0.1:9001")
        self.assertEqual(view["armB"]["follow"], "127.0.0.1:9002")

        specs = reloaded.apply_to_processes(dual_cfg)
        fa = specs["follow_server_armA"].argv
        fb = specs["follow_server_armB"].argv
        self.assertEqual(fa[fa.index("--port") + 1], "/dev/ttyUSB0")
        self.assertEqual(fb[fb.index("--port") + 1], "/dev/ttyUSB1")

        agg = specs["status_aggregator"].argv
        arm_vals = [agg[i + 1] for i, tok in enumerate(agg) if tok == "--arm"]
        self.assertEqual(
            arm_vals,
            [
                "armA=/dev/ttyUSB0@127.0.0.1:9001",
                "armB=/dev/ttyUSB1@127.0.0.1:9002",
            ],
        )

    def test_dual_mount_grippers_load_validate_and_rewrite_processes(self) -> None:
        from litearm_vr_bridge.config import KIND_EFFECTOR, KIND_GRIPPER, KIND_TELEOP

        dual_cfg = Config(
            zenoh_arm_id="armA",
            zenoh_right_arm_id="armB",
            teleop_mount="dual_side",
            arm_side="",
            follow_mode="stm32",
            follow_serial="/dev/ttyACM0",
            follow_right_serial="/dev/ttyACM1",
            effector_kind="gripper",
            effector_remote="127.0.0.1:9003",
            effector_right_remote="127.0.0.1:9005",
            gripper_can="can0",
            gripper_right_can="can1",
            gripper_endpoint="127.0.0.1:9003",
            gripper_right_endpoint="127.0.0.1:9005",
            manifest_path=self.path,
            processes={
                "follow_server_armA": ProcessSpec(
                    name="follow_server_armA",
                    argv=("bash", "run_stm32_server.sh", "--port", "/dev/ttyACM0"),
                    kind=KIND_FOLLOW_STM32,
                ),
                "follow_server_armB": ProcessSpec(
                    name="follow_server_armB",
                    argv=("bash", "run_stm32_server.sh", "--port", "/dev/ttyACM1"),
                    kind=KIND_FOLLOW_STM32,
                ),
                "gripper_server_armA": ProcessSpec(
                    name="gripper_server_armA",
                    argv=("bash", "run_gripper_server.sh", "--can", "can0", "--host", "127.0.0.1", "--port", "9003"),
                    kind=KIND_GRIPPER,
                ),
                "gripper_server_armB": ProcessSpec(
                    name="gripper_server_armB",
                    argv=("bash", "run_gripper_server.sh", "--can", "can1", "--host", "127.0.0.1", "--port", "9005"),
                    kind=KIND_GRIPPER,
                ),
                "effector": ProcessSpec(
                    name="effector",
                    argv=(
                        "python3", "effector_node.py", "--dual", "--effector", "gripper",
                        "--effector-remote", "127.0.0.1:9003",
                        "--effector-right-remote", "127.0.0.1:9005",
                    ),
                    kind=KIND_EFFECTOR,
                ),
                "teleop": ProcessSpec(
                    name="teleop",
                    argv=(
                        "python3", "run_teleop_webxr.py", "--dual", "--gripper",
                        "--gripper-remote", "127.0.0.1:9003",
                        "--gripper-right-remote", "127.0.0.1:9005",
                    ),
                    kind=KIND_TELEOP,
                ),
                "status_aggregator": ProcessSpec(
                    name="status_aggregator",
                    argv=(
                        "bash", "run_status_aggregator.sh",
                        "--arm", "armA=/dev/ttyACM0@127.0.0.1:9001",
                        "--arm", "armB=/dev/ttyACM1@127.0.0.1:9002",
                        "--gripper", "armA=can0@127.0.0.1:9003",
                        "--gripper", "armB=can1@127.0.0.1:9005",
                    ),
                    kind=KIND_AGGREGATOR,
                ),
            },
        )
        manifest = Manifest.load(dual_cfg)
        self.assertEqual(manifest.effector("armA").device, "can0")
        self.assertEqual(manifest.effector("armB").device, "can1")
        self.assertEqual(manifest.effector("armB").endpoint, "127.0.0.1:9005")

        # Duplicate gripper CAN across armA and armB is rejected.
        with self.assertRaises(ManifestError):
            manifest.prepare({}, {"armB": "can0"})

        # Duplicate gripper endpoint across armA and armB is rejected.
        with self.assertRaises(ManifestError):
            manifest.prepare(
                {},
                effectors={"armB": {"kind": "gripper", "device": "can1", "endpoint": "127.0.0.1:9003"}},
            )

        # Updating both arms rewrites both gripper_server_* specs, effector, teleop, and status_aggregator.
        changed, prepared = manifest.prepare(
            {},
            effectors={
                "armA": {"kind": "gripper", "device": "can2", "endpoint": "127.0.0.1:9103"},
                "armB": {"kind": "gripper", "device": "can3", "endpoint": "127.0.0.1:9105"},
            },
        )
        self.assertEqual(changed, ["armA", "armB"])
        manifest.save(prepared)
        manifest.commit(prepared)

        specs = manifest.apply_to_processes(dual_cfg)
        ga = specs["gripper_server_armA"].argv
        gb = specs["gripper_server_armB"].argv
        self.assertEqual(ga[ga.index("--can") + 1], "can2")
        self.assertEqual(ga[ga.index("--port") + 1], "9103")
        self.assertEqual(gb[gb.index("--can") + 1], "can3")
        self.assertEqual(gb[gb.index("--port") + 1], "9105")
        eff_argv = specs["effector"].argv
        self.assertEqual(eff_argv[eff_argv.index("--effector-remote") + 1], "127.0.0.1:9103")
        self.assertEqual(eff_argv[eff_argv.index("--effector-right-remote") + 1], "127.0.0.1:9105")
        t_argv = specs["teleop"].argv
        self.assertEqual(t_argv[t_argv.index("--gripper-remote") + 1], "127.0.0.1:9103")
        self.assertEqual(t_argv[t_argv.index("--gripper-right-remote") + 1], "127.0.0.1:9105")
        agg = specs["status_aggregator"].argv
        grip_vals = [agg[i + 1] for i, tok in enumerate(agg) if tok == "--gripper"]
        self.assertEqual(
            grip_vals,
            ["armA=can2@127.0.0.1:9103", "armB=can3@127.0.0.1:9105"],
        )

        # Remote armA drops ONLY gripper_server_armA while still rewriting local gripper_server_armB.
        _, mixed = manifest.prepare(
            {},
            effectors={
                "armA": {"kind": "gripper", "device": "can2", "endpoint": "10.0.0.9:9103"},
                "armB": {"kind": "gripper", "device": "can4", "endpoint": "127.0.0.1:9205"},
            },
        )
        manifest.commit(mixed)
        mixed_specs = manifest.apply_to_processes(dual_cfg)
        self.assertNotIn("gripper_server_armA", mixed_specs)
        self.assertIn("gripper_server_armB", mixed_specs)
        gb_mixed = mixed_specs["gripper_server_armB"].argv
        self.assertEqual(gb_mixed[gb_mixed.index("--can") + 1], "can4")
        self.assertEqual(gb_mixed[gb_mixed.index("--port") + 1], "9205")


if __name__ == "__main__":
    unittest.main()
