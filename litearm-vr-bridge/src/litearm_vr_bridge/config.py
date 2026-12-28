"""配置：环境变量为底，命令行可覆盖。

命名与默认值见 docs/DESIGN.md 第 7 节。

两件事在这里定死，其余都从环境变量来：

* **上游在哪** —— 受管的上游是两个 submodule（teleop / follow），路径从 `__file__`
  推出来（`repo_root()`）。布局是仓库的一部分，不是"这台机器的特性"，所以默认值
  不进 env 文件；上游确实放在 submodule 之外时才用 `TELEOP_REPO` / `FOLLOW_REPO`
  指路，那是部署特性。
* **上游怎么起** —— 交给上游自己的启动脚本（teleop 的
  `launch/run_teleop_webxr.py`、follow 的 `run_*_server.sh`）。conda 环境、
  `litearm` SDK、ROS2、灵巧手 SDK 这些知识在上游那边只有一份，桥复制一份就是
  "手工能起、服务起不来"这类现场故障的源头。
  桥只管这台机器的特性：监听在哪、串口/CAN 口、正装还是侧装、接不接真机。
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from . import settings
from .protocol import DEFAULT_ARM_ID, PREFIX

log = logging.getLogger(__name__)

__all__ = [
    "ArmConfig",
    "Config",
    "ProcessSpec",
    "SUBMODULES",
    "TELEOP_DIR",
    "FOLLOW_DIR",
    "TELEOP_RECORDER_SCRIPT",
    "TELEOP_EFFECTOR_SCRIPT",
    "RECORDER_PROCESS",
    "GRIPPER_SERVER_PROCESS",
    "DEFAULT_RIGHT_ARM_ID",
    "DEFAULT_FOLLOW_RIGHT_PORT",
    "DEFAULT_FOLLOW_RIGHT_SERIAL",
    "DEFAULT_FOLLOW_RIGHT_CAN",
    "DEFAULT_GRIPPER_PORT",
    "DEFAULT_GRIPPER_RIGHT_PORT",
    "DEFAULT_GRIPPER_RIGHT_CAN",
    "DEFAULT_Q_HOME",
    "DEFAULT_SINGLE_Q_HOME",
    "DEFAULT_TCP_OFFSET",
    "DEFAULT_TELEOP_TELEMETRY_TCP",
    "DEFAULT_FOLLOW_TELEMETRY_TCP",
    "KIND_TELEOP",
    "KIND_EFFECTOR",
    "KIND_GRIPPER",
    "KIND_FOLLOW_STM32",
    "KIND_FOLLOW_SDK",
    "KIND_AGGREGATOR",
    "KIND_RECORDER",
    "KIND_CUSTOM",
    "repo_root",
    "parse_endpoint",
    "format_endpoint",
    "is_local_host",
    "LEGACY_ENV_PREFIX",
    "VIEWERS",
    "replace_viewer",
    "option_value",
    "with_teleop_telemetry",
    "with_follow_telemetry",
    "build_recorder_spec",
    "reconfigure_effector",
    "rebuild_teleop_spec",
    "home_key_for_mount",
]

# ── 环境变量的旧名字（metavr → teleop 改名留下的） ──────────────────────────
#
# 2026-10 之前桥管上游叫 metavr，现场那份 /etc/litearm-vr-bridge.env 里写的是
# `METAVR_*`。改名之后那些键会被**静默忽略**，而其中两个的"缺席"是会出事的：
#
#   * `METAVR_CMD=`（显式留空）的语义是"这个进程我不要"（见 `_build_processes`）；
#     忽略掉就回落到默认命令，把一个本该不托管 teleop 的真机现场把它拉起来。
#   * `METAVR_ARM_HOST=`（显式留空）的语义是"只跑仿真"；忽略掉就默认接真机。
#
# 所以旧名字**继续认**，并且记在 `Config.legacy_env` 里，由启动日志和 `--doctor`
# 提示迁移。新名字优先；两个都在时不告警（那是迁移途中的正常状态）。
LEGACY_ENV_PREFIX = "METAVR_"

# 前缀换了、但尾巴也变了的特例（不是简单的前缀替换）
_LEGACY_ALIASES = {"METAVR_PY": "TELEOP_SERVER_PY"}

DEFAULT_BRIDGE_HOST = "0.0.0.0"
DEFAULT_BRIDGE_PORT = 8765
DEFAULT_TELEOP_PORT = 8766
DEFAULT_FOLLOW_SERVER_PORT = 9001
DEFAULT_FOLLOW_RIGHT_PORT = 9002
DEFAULT_FOLLOW_RIGHT_SERIAL = "/dev/ttyACM1"
DEFAULT_FOLLOW_RIGHT_CAN = "can1"
DEFAULT_RIGHT_ARM_ID = "armB"
DEFAULT_GRIPPER_PORT = 9003
DEFAULT_GRIPPER_RIGHT_PORT = 9005
DEFAULT_GRIPPER_RIGHT_CAN = "can1"
DEFAULT_Q_HOME: tuple[float, ...] = (-1.5708, 0.6, 0.0, -1.7, 0.0, 0.0, 0.0)
DEFAULT_SINGLE_Q_HOME: tuple[float, ...] = (0.0, -0.5, 0.0, -2.1, 0.0, 0.0, 0.0)
DEFAULT_TCP_OFFSET: tuple[float, float, float] = (0.0, 0.0, 0.0)
DEFAULT_TELEOP_TELEMETRY_TCP = "127.0.0.1:9101"
DEFAULT_FOLLOW_TELEMETRY_TCP = "127.0.0.1:9102"
RECORDER_PROCESS = "telemetry_recorder"
GRIPPER_SERVER_PROCESS = "gripper_server"

# ── 上游 submodule 在仓库里的位置（见 .gitmodules） ─────────────────────────

SUBMODULE_DIR = "submodules"
TELEOP_DIR = f"{SUBMODULE_DIR}/litearm-vr-teleop"
FOLLOW_DIR = f"{SUBMODULE_DIR}/litearm-vr-follow"

# ⚠ teleop 仓 2026-10-15 重构：代码整体移进了 `teleop/` 子目录，启动脚本也从
#   `scripts/run_teleop_webxr.sh` 换成 `launch/run_teleop_webxr.py`。上游把环境准备
#   （找 metavr-arm 解释器、source ROS2、起 rviz、清残留进程、查端口）全收编进了那个
#   launcher，启动参数也从环境变量改成了命令行。所以桥**调它**，不再自己拼
#   `ws_echo_server.py` 的命令行 —— 那等于把上游的环境知识复制一份。
TELEOP_SUBDIR = "teleop"

# ⚠ 下面两组是**上游仓内**的相对路径，不是相对桥仓库的 —— 上游仓根由
# `_repo_dir()` 解析（`TELEOP_REPO` / `FOLLOW_REPO` 可覆写，默认取 submodule）。
TELEOP_LAUNCHER = f"{TELEOP_SUBDIR}/launch/run_teleop_webxr.py"
TELEOP_SCRIPT = f"{TELEOP_SUBDIR}/scripts/ws_echo_server.py"
TELEOP_EFFECTOR_SCRIPT = f"{TELEOP_SUBDIR}/scripts/effector_node.py"
TELEOP_RECORDER_SCRIPT = f"{TELEOP_SUBDIR}/scripts/joint_telemetry_tool.py"
FOLLOW_LAUNCHERS = {
    "stm32": "run_stm32_server.sh",
    "sdk": "run_sdk_server.sh",
}
FOLLOW_SCRIPTS = {
    "stm32": "arm_follow_server_stm32.py",
    "sdk": "arm_follow_server_sdk.py",
}

# `--doctor` 会挨个检查这两个 submodule 在不在、是哪个 commit、有没有被就地改过
SUBMODULES: tuple[str, ...] = (TELEOP_DIR, FOLLOW_DIR)

# 受管进程是哪一种上游：preflight 按它决定该去查什么（串口？CAN？conda 环境？）
KIND_TELEOP = "teleop"
KIND_EFFECTOR = "effector"
KIND_GRIPPER = "gripper-server"
KIND_FOLLOW_STM32 = "follow-stm32"
KIND_FOLLOW_SDK = "follow-sdk"
KIND_AGGREGATOR = "aggregator"
KIND_RECORDER = "recorder"
KIND_CUSTOM = "custom"

#: 状态汇总服务（`litearm-vr-follow/status_aggregator.py`）的默认发布频率由
#: follow.yaml 的 `aggregator.publish_hz` 决定；这里只在显式设了
#: `AGGREGATOR_PUBLISH_HZ` 时才覆盖它。0 = 不传，交给 follow.yaml。
DEFAULT_AGGREGATOR_LAUNCHER = "run_status_aggregator.sh"
DEFAULT_AGGREGATOR_SCRIPT = "status_aggregator.py"
DEFAULT_GRIPPER_LAUNCHER = "run_gripper_server.sh"
DEFAULT_GRIPPER_SCRIPT = "gripper_server.py"

# 上游 follow_server 的 --mode 默认是 jf（固件内伺服环 + 重力前馈，需板上固件 ≥ 1.9.0）；
# 桥默认与之保持一致，使 follow.yaml 的分级增益开箱生效。旧固件或换控制律用 FOLLOW_SERVER_CTRL_MODE 覆盖。
DEFAULT_FOLLOW_CTRL_MODE = "jf"

_SCHEMES = ("ws://", "wss://", "tcp://", "http://", "https://")
_LOCAL_HOSTS = ("", "127.0.0.1", "localhost", "::1", "0.0.0.0", "::", "*")


def is_local_host(host: str) -> bool:
    """Return True if `host` refers to this machine (local managed service)."""
    return (host or "").strip().lower() in _LOCAL_HOSTS


def parse_endpoint(value: str, default_port: int) -> tuple[str, int]:
    """把 `host:port` / `ws://host:port/path` 解析成 (host, port)。

    端口缺省时用 default_port；解析不出端口则抛 ValueError。
    """
    raw = (value or "").strip()
    for scheme in _SCHEMES:
        if raw.lower().startswith(scheme):
            raw = raw[len(scheme):]
            break
    raw = raw.split("/", 1)[0].strip()
    if not raw:
        raise ValueError(f"空地址: {value!r}")

    if raw.startswith("["):  # IPv6 字面量 [::1]:9001
        host, _, rest = raw[1:].partition("]")
        port_s = rest.lstrip(":")
        port = int(port_s) if port_s else default_port
        return host, port

    if ":" in raw:
        host, _, port_s = raw.rpartition(":")
        if not port_s:
            return host, default_port
        try:
            return host, int(port_s)
        except ValueError as exc:
            raise ValueError(f"端口非法: {value!r}") from exc
    return raw, default_port


def format_endpoint(host: str, port: int) -> str:
    return f"{host}:{port}"


def repo_root(start: Path | None = None) -> Path | None:
    """桥自己所在的仓库根 —— 上游 submodule 就在它下面。

    从 `__file__` 往上找第一个带 `.git` / `pyproject.toml` 的目录。以非 editable
    方式装进 site-packages 时找不到，那种情况下默认命令推导不出来（status 里会
    说明原因），用 BRIDGE_ROOT 指路，或者干脆用 `*_CMD` 自己写命令行。
    """
    here = (start or Path(__file__)).resolve()
    for parent in here.parents:
        if (parent / ".git").exists() or (parent / "pyproject.toml").is_file():
            return parent
    return None


@dataclass(frozen=True)
class ProcessSpec:
    """一个受管进程：名字 + 启动命令。"""

    name: str
    argv: tuple[str, ...]
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    # 这条命令属于哪一种上游；`*_CMD` 自定义的算 custom
    kind: str = KIND_CUSTOM
    # 已知仓库布局时，这条命令最终会跑到的那个 .py —— 参数对拍与硬件检查要看它
    # （命令本身是 `bash run_xxx.sh`，光看 argv 看不出是哪一版 follow_server）
    probe_script: str | None = None

    def label(self) -> str:
        """给人/界面看的一行。

        env 拼在前面：不然状态页和日志里只剩一条光秃秃的命令，看不出我们到底让它
        按什么参数跑、又额外带了什么环境。
        """
        env_part = " ".join(f"{k}={v}" for k, v in sorted(self.env.items()))
        cmd = " ".join(self.argv)
        return f"{env_part} {cmd}" if env_part else cmd


@dataclass(frozen=True)
class ArmConfig:
    """桥托管的一条机械臂配置（单臂 1 条，双臂 2 条：armA=left / armB=right）。"""

    arm_id: str
    side: str
    follow_host: str
    follow_port: int
    follow_serial: str
    follow_can: str
    process_name: str
    gripper_can: str = ""
    gripper_endpoint: str = ""
    gripper_process_name: str = ""

    @property
    def follow_endpoint(self) -> str:
        return format_endpoint(self.follow_host, self.follow_port)


@dataclass(frozen=True)
class Config:
    # 头显连这里（只想服务头显 —— 上位机走 zenoh，不经过这个口）
    bridge_host: str = DEFAULT_BRIDGE_HOST
    bridge_port: int = DEFAULT_BRIDGE_PORT

    # 对内目标
    teleop_host: str = "127.0.0.1"
    teleop_port: int = DEFAULT_TELEOP_PORT
    follow_host: str = "127.0.0.1"
    follow_port: int = DEFAULT_FOLLOW_SERVER_PORT
    follow_right_host: str = "127.0.0.1"
    follow_right_port: int = DEFAULT_FOLLOW_RIGHT_PORT

    # 阈值与频率
    frame_warn_ms: float = 200.0
    frame_fallback_ms: float = 500.0
    status_hz: float = 10.0
    ping_hz: float = 4.0
    event_ttl_ms: float = 20_000.0
    forward_timeout_ms: float = 500.0
    fallback_enabled: bool = True

    # 真机状态来源（第 8 节待实测：实测前默认 follow_server）
    arm_source: str = "follow_server"

    # ── zenoh（对外接口：帧给 teleop、状态与动作给上位机） ──────────────────
    #
    # `arm_id` 是话题里那一段，**必须与 teleop / 上位机填的一致**；它同时决定了
    # 本服务与 `litearm-server` 在不在同一棵话题树上（都是 `litearm/v4/{arm}/...`）。
    zenoh_arm_id: str = DEFAULT_ARM_ID
    #: 双臂构型下的右臂话题中段（默认 armB）
    zenoh_right_arm_id: str = DEFAULT_RIGHT_ARM_ID
    # peer：既连出去（router）也让别人连进来（teleop、以及同机的 ctl）
    zenoh_mode: str = "peer"
    # 听在这。默认全网卡，头显那台机器之外的 router 才连得进来；只想本机用就改 127.0.0.1
    zenoh_listen_endpoints: tuple[str, ...] = ("tcp/0.0.0.0:7447",)
    # 主动连谁。留空 = 只等对端连进来（现场通常由 zenoh-bridge-remote-api 反向连本机）
    zenoh_connect_endpoints: tuple[str, ...] = ()
    # 动作的应答上限（秒）。冷启动 teleop.start 要等端口 + 等上游，约 14s，别调小
    zenoh_reply_timeout_s: float = 20.0

    log_level: str = "INFO"
    log_format: str = "text"
    log_file: Path | None = None
    stop_processes_on_exit: bool = True

    # ── 这台机器的构型（config.schema 与快照的 `arm` 段读它们） ──────────────
    #
    # 这些是从环境变量折出来的**生效值**，不再单独存在于某处；`real_arm` 与
    # `processes` 是"最终会怎么做"，这里是"操作员怎么说的"。两者不一致时（比如
    # 没托管 teleop），页面上的配置面仍要能如实显示意图。
    teleop_real: bool = True
    teleop_side: bool = True          # 默认单臂水平侧装（origin/main 起的构型）
    #: 整机构型：single_side / single_upright / dual_side / dual_upright
    teleop_mount: str = "single_side"
    #: 侧装七关节 home 位姿覆盖（single_side / dual_side，JSON 数组字符串）；空 = 用 teleop.yaml q_home
    teleop_q_home: str = ""
    #: 正装七关节 home 位姿覆盖（single_upright / dual_upright，JSON 数组字符串）；空 = 用 teleop.yaml single_q_home
    teleop_single_q_home: str = ""
    teleop_viewer: str = "gui"
    teleop_hand: bool = False
    teleop_gripper: bool = False
    effector_kind: str = "none"
    effector_explicit: bool = False
    effector_driver: str = ""
    effector_remote: str = ""
    effector_right_remote: str = ""
    effector_conflict: str = ""
    teleop_tcp_offset: tuple[float, float, float] | None = None
    #: 夹爪 TCP 偏置覆盖（JSON 数组字符串）；空 = 回退 TELEOP_TCP_OFFSET / teleop.yaml
    gripper_tcp_offset: str = ""
    #: 是否由 teleop.start 按次显式指定了 tcp_offset（优先级高于配置项）
    teleop_tcp_offset_runtime: bool = False
    teleop_yaml_loaded: bool = False
    teleop_yaml_q_home: tuple[float, ...] = DEFAULT_Q_HOME
    teleop_yaml_single_q_home: tuple[float, ...] = DEFAULT_SINGLE_Q_HOME
    teleop_yaml_tcp_offset: tuple[float, float, float] = DEFAULT_TCP_OFFSET
    teleop_yaml_gripper_tcp_offset: tuple[float, float, float] | None = None
    teleop_yaml_hand_tcp_offset: tuple[float, float, float] | None = None
    follow_mode: str = "stm32"
    follow_ctrl_mode: str = DEFAULT_FOLLOW_CTRL_MODE
    follow_serial: str = "/dev/ttyACM0"
    follow_right_serial: str = DEFAULT_FOLLOW_RIGHT_SERIAL
    follow_can: str = "can0"
    follow_right_can: str = DEFAULT_FOLLOW_RIGHT_CAN
    #: 单臂或双臂左臂夹爪的 CAN 口（空 = 该臂没有夹爪）
    gripper_can: str = ""
    #: 双臂右臂夹爪的 CAN 口（空 = 右臂没有夹爪）
    gripper_right_can: str = ""
    #: 单臂或双臂左臂夹爪服务端点（`host:port`）；空 = 没有夹爪
    gripper_endpoint: str = ""
    #: 双臂右臂夹爪服务端点（`host:port`）；空 = 右臂没有夹爪
    gripper_right_endpoint: str = ""
    #: 单臂落在哪个槽（`left` / `right`）；双臂时空串（一条记录只能报一条臂）
    arm_side: str = "left"
    #: 显式臂清单（空时由 resolved_arms() 按构型推导：单臂 1 条，双臂 2 条）
    arms: tuple[ArmConfig, ...] = ()
    #: 显式指定的汇总发布频率；0 = 用 follow.yaml 的 aggregator.publish_hz
    aggregator_publish_hz: float = 0.0
    #: 汇总服务的 zenoh 端点（client 模式连桥的监听端点）
    aggregator_zenoh_endpoint: str = "tcp/127.0.0.1:7447"

    # 受管进程（M3）
    processes: dict[str, ProcessSpec] = field(default_factory=dict)
    process_log_dir: Path = Path("logs")

    # ── 会话遥测自动录制（up.sh --record / BRIDGE_RECORD） ───────────────────
    # 默认关闭：不启录制进程、不开额外 TCP 端口、不改上游默认启动参数。
    record_telemetry: bool = False
    record_dir: Path | None = None
    teleop_telemetry_tcp: str = DEFAULT_TELEOP_TELEMETRY_TCP
    follow_telemetry_tcp: str = DEFAULT_FOLLOW_TELEMETRY_TCP
    teleop_telemetry_tcp_explicit: bool = False
    follow_telemetry_tcp_explicit: bool = False
    recorder_cmd: tuple[str, ...] | None = None

    # 桥自己所在的仓库根（上游 submodule 在它下面）；推不出来时为 None
    repo_root: Path | None = None
    #: 上游仓库根（`config.schema` 的只读项 / 排障用）；没托管就是空串
    teleop_repo: str = ""
    follow_repo: str = ""

    # 这次从环境里认出来的遗留变量名（`METAVR_*`）；空 = 已迁干净。
    # 启动日志与 `--doctor` 靠它提示迁移，见 LEGACY_ENV_PREFIX 那段注释。
    legacy_env: tuple[str, ...] = ()

    # ── 配置覆盖层 / 臂映射记录（config.schema / arms.set） ──────────────────
    #
    # `overrides` 是**启动时已经套上**的覆盖层；`base_env` 是没折覆盖层之前的
    # 环境（运行中改 live 项时要从它重新算默认）。`*_path` 为 None = 这一版桥
    # 没有可写的配置文件（以非源码 / 非 systemd 方式起的时候）。
    overrides: dict[str, Any] = field(default_factory=dict)
    overrides_path: Path | None = None
    manifest_path: Path | None = None
    base_env: dict[str, str] | None = None

    @property
    def zenoh_listen(self) -> str:
        return ",".join(self.zenoh_listen_endpoints)

    @property
    def zenoh_connect(self) -> str:
        return ",".join(self.zenoh_connect_endpoints)

    @property
    def teleop_endpoint(self) -> str:
        return format_endpoint(self.teleop_host, self.teleop_port)

    @property
    def follow_endpoint(self) -> str:
        return format_endpoint(self.follow_host, self.follow_port)

    @property
    def follow_right_endpoint(self) -> str:
        return format_endpoint(self.follow_right_host, self.follow_right_port)

    @property
    def is_dual(self) -> bool:
        return self.teleop_mount in ("dual_side", "dual_upright")

    def resolved_arms(self) -> tuple[ArmConfig, ...]:
        """返回本桥管理的臂清单（单臂 1 条，双臂 2 条：armA=left / armB=right）。"""
        if self.arms:
            return self.arms
        if self.is_dual:
            left_id = self.zenoh_arm_id
            right_id = self.zenoh_right_arm_id
            if not right_id or right_id == left_id:
                right_id = DEFAULT_RIGHT_ARM_ID if left_id != DEFAULT_RIGHT_ARM_ID else f"{left_id}_right"
            return (
                ArmConfig(
                    arm_id=left_id,
                    side="left",
                    follow_host=self.follow_host,
                    follow_port=self.follow_port,
                    follow_serial=self.follow_serial,
                    follow_can=self.follow_can,
                    process_name=f"follow_server_{left_id}",
                    gripper_can=self.gripper_can,
                    gripper_endpoint=self.gripper_endpoint,
                    gripper_process_name=f"{GRIPPER_SERVER_PROCESS}_{left_id}",
                ),
                ArmConfig(
                    arm_id=right_id,
                    side="right",
                    follow_host=self.follow_right_host,
                    follow_port=self.follow_right_port,
                    follow_serial=self.follow_right_serial,
                    follow_can=self.follow_right_can,
                    process_name=f"follow_server_{right_id}",
                    gripper_can=self.gripper_right_can,
                    gripper_endpoint=self.gripper_right_endpoint,
                    gripper_process_name=f"{GRIPPER_SERVER_PROCESS}_{right_id}",
                ),
            )
        return (
            ArmConfig(
                arm_id=self.zenoh_arm_id,
                side=self.arm_side,
                follow_host=self.follow_host,
                follow_port=self.follow_port,
                follow_serial=self.follow_serial,
                follow_can=self.follow_can,
                process_name="follow_server",
                gripper_can=self.gripper_can,
                gripper_endpoint=self.gripper_endpoint,
                gripper_process_name=GRIPPER_SERVER_PROCESS,
            ),
        )

    def arm_config(self, arm_id: str) -> ArmConfig | None:
        for arm in self.resolved_arms():
            if arm.arm_id == arm_id:
                return arm
        return None

    def follow_process_names(self) -> tuple[str, ...]:
        return tuple(arm.process_name for arm in self.resolved_arms())

    def gripper_process_names(self) -> tuple[str, ...]:
        return tuple(
            arm.gripper_process_name
            or (f"{GRIPPER_SERVER_PROCESS}_{arm.arm_id}" if self.is_dual else GRIPPER_SERVER_PROCESS)
            for arm in self.resolved_arms()
        )

    @property
    def teleop_url(self) -> str:
        return f"ws://{self.teleop_endpoint}/"

    @property
    def ping_interval_s(self) -> float:
        return 1.0 / max(self.ping_hz, 0.1)

    @property
    def real_arm(self) -> bool:
        """teleop 是不是接真机（`--real`）。

        `up.sh` 靠它决定"要不要先让人确认工作区无人、急停在手，再拉起上游"；
        自定义命令（`TELEOP_CMD`）里的 `--real` 也算数。
        """
        spec = self.processes.get("teleop")
        if spec is None:
            return False
        return spec.env.get("REAL") == "1" or "--real" in spec.argv

    def home_key(self) -> str:
        """当前构型对应的 teleop.yaml home 键名。"""
        return home_key_for_mount(self.teleop_mount)

    def home_setting_path(self, key: str | None = None) -> str:
        """返回 home 键（默认当前构型）对应的 settings 路径。"""
        target = self.home_key() if key is None else key
        return "teleop.single_q_home" if target == "single_q_home" else "teleop.q_home"

    def default_home_pose(self, key: str | None = None) -> tuple[float, ...]:
        """不设覆盖时指定构型（默认当前构型）生效的 home 位姿（优先 teleop.yaml，否则出厂常量）。"""
        target = self.home_key() if key is None else key
        return (
            self.teleop_yaml_single_q_home
            if target == "single_q_home"
            else self.teleop_yaml_q_home
        )

    def home_pose_for_key(
        self,
        key: str,
        effective_overrides: Mapping[str, Any] | None = None,
    ) -> tuple[tuple[float, ...], str]:
        """返回指定 home 键的 `(7 关节弧度 tuple, source)`，source 为 override/env/yaml/default。"""
        overrides = self.overrides if effective_overrides is None else effective_overrides
        setting_path = self.home_setting_path(key)
        raw = self.teleop_single_q_home if key == "single_q_home" else self.teleop_q_home
        if raw:
            try:
                parsed = settings.parse_home_pose(raw, path=setting_path)
            except settings.SettingsError:
                parsed = []
            if len(parsed) == 7:
                src = "override" if setting_path in overrides else "env"
                return tuple(parsed), src
        return self.default_home_pose(key), ("yaml" if self.teleop_yaml_loaded else "default")

    def effective_home_pose(
        self, effective_overrides: Mapping[str, Any] | None = None
    ) -> tuple[tuple[float, ...], str]:
        """返回当前构型生效的 `(7 关节弧度 tuple, source)`，source 为 override/env/yaml/default。"""
        return self.home_pose_for_key(self.home_key(), effective_overrides)

    def effective_gripper_tcp_offset(self) -> tuple[float, float, float] | None:
        """返回夹爪 TCP 偏置（覆盖优先，其次 teleop.yaml 的 effector.gripper_tcp_offset）。"""
        if self.gripper_tcp_offset:
            try:
                parsed = settings.parse_tcp_offset(self.gripper_tcp_offset)
            except settings.SettingsError:
                parsed = []
            if len(parsed) == 3:
                return (parsed[0], parsed[1], parsed[2])
        return self.teleop_yaml_gripper_tcp_offset

    def cli_tcp_offset(self) -> tuple[float, float, float] | None:
        """传给 teleop `--tcp-offset` 的显式覆盖；None 表示交由 teleop.yaml 决定。"""
        if self.teleop_tcp_offset_runtime and self.teleop_tcp_offset is not None:
            return self.teleop_tcp_offset
        if self.effector_kind == "gripper" and self.gripper_tcp_offset:
            try:
                parsed = settings.parse_tcp_offset(self.gripper_tcp_offset)
            except settings.SettingsError:
                parsed = []
            if len(parsed) == 3:
                return (parsed[0], parsed[1], parsed[2])
        return self.teleop_tcp_offset

    def effective_tcp_offset(
        self, effective_overrides: Mapping[str, Any] | None = None
    ) -> tuple[tuple[float, float, float], str]:
        """返回当前生效的 `(tcp_offset[3], source)`。"""
        overrides = self.overrides if effective_overrides is None else effective_overrides
        if self.teleop_tcp_offset_runtime and self.teleop_tcp_offset is not None:
            return self.teleop_tcp_offset, "runtime"
        if self.effector_kind == "gripper" and self.gripper_tcp_offset:
            try:
                parsed = settings.parse_tcp_offset(self.gripper_tcp_offset)
            except settings.SettingsError:
                parsed = []
            if len(parsed) == 3:
                src = "override" if "effector.gripper_tcp_offset" in overrides else "env"
                return (parsed[0], parsed[1], parsed[2]), src
        if self.teleop_tcp_offset is not None:
            return self.teleop_tcp_offset, "env"
        if self.effector_kind == "gripper" and self.teleop_yaml_gripper_tcp_offset is not None:
            return self.teleop_yaml_gripper_tcp_offset, "yaml"
        if self.effector_kind == "hand" and self.teleop_yaml_hand_tcp_offset is not None:
            return self.teleop_yaml_hand_tcp_offset, "yaml"
        return self.teleop_yaml_tcp_offset, ("yaml" if self.teleop_yaml_loaded else "default")

    def with_overrides(self, **kwargs: object) -> "Config":
        clean = {k: v for k, v in kwargs.items() if v is not None}
        return replace(self, **clean)  # type: ignore[arg-type]

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        *,
        overrides: dict[str, Any] | None = None,
        overrides_path: Path | None = None,
        manifest_path: Path | None = None,
    ) -> "Config":
        """环境变量为底，再压上覆盖层（`overrides.json`）。

        **显式传 `env` 时不读用户机器上的覆盖层** —— 用例与 `--print-config` 这类
        调用不该被某台开发机 `~/.config` 里的东西影响。生产入口（`env=None`）才
        默认读 `$XDG_CONFIG_HOME/litearm-vr-bridge/overrides.json`；也可以显式给
        `overrides` / `overrides_path`（运行中重建配置就走这条路）。

        `manifest_path` 同理：显式传的优先；`BRIDGE_MANIFEST_FILE` 在两种入口下都认
        （那是操作员明确写下的）；只有生产入口才会回落到 XDG 默认路径。
        """
        explicit = env is not None
        raw_env = dict(os.environ if env is None else env)

        if overrides is None:
            if overrides_path is None:
                pointed = (raw_env.get("BRIDGE_OVERRIDES_FILE") or "").strip()
                if pointed:
                    overrides_path = Path(os.path.expanduser(pointed))
                elif not explicit:
                    overrides_path = settings.default_overrides_path(raw_env)
            overrides = (
                settings.load_overrides(overrides_path)
                if overrides_path is not None else {}
            )
        overrides = dict(overrides or {})
        merged = settings.apply_overrides_to_env(raw_env, overrides)

        e, legacy = _absorb_legacy_env(merged)

        host = _str(e, "BRIDGE_HOST", DEFAULT_BRIDGE_HOST)
        port = _int(e, "BRIDGE_PORT", DEFAULT_BRIDGE_PORT)

        teleop_host, teleop_port = parse_endpoint(
            _str(e, "TELEOP_ENDPOINT", f"127.0.0.1:{DEFAULT_TELEOP_PORT}"),
            DEFAULT_TELEOP_PORT,
        )
        follow_host, follow_port = parse_endpoint(
            _str(e, "FOLLOW_SERVER_ENDPOINT", f"127.0.0.1:{DEFAULT_FOLLOW_SERVER_PORT}"),
            DEFAULT_FOLLOW_SERVER_PORT,
        )
        follow_endpoint = format_endpoint(follow_host, follow_port)
        default_right_port = (
            DEFAULT_FOLLOW_RIGHT_PORT
            if follow_port != DEFAULT_FOLLOW_RIGHT_PORT
            else follow_port + 1
        )
        follow_right_host, follow_right_port = parse_endpoint(
            _str(e, "FOLLOW_SERVER_RIGHT_ENDPOINT", f"{follow_host}:{default_right_port}"),
            default_right_port,
        )

        dual, single_upright = _mount_kind(e)
        dual_upright = dual and (
            _bool(e, "TELEOP_UPRIGHT", False)
            or _bool(e, "TELEOP_DUAL_UPRIGHT", False)
        )
        teleop_mount = (
            "dual_upright" if dual_upright
            else "dual_side" if dual
            else "single_upright" if single_upright
            else "single_side"
        )
        teleop_q_home = _str(e, "TELEOP_Q_HOME", "")
        if teleop_q_home:
            try:
                parsed_q = settings.parse_home_pose(teleop_q_home, path="teleop.q_home")
                teleop_q_home = "" if not parsed_q else json.dumps(parsed_q)
            except settings.SettingsError as exc:
                log.warning("TELEOP_Q_HOME 不合规，回退到 teleop.yaml：%s", exc)
                teleop_q_home = ""
        teleop_single_q_home = _str(e, "TELEOP_SINGLE_Q_HOME", "")
        if teleop_single_q_home:
            try:
                parsed_sq = settings.parse_home_pose(
                    teleop_single_q_home, path="teleop.single_q_home"
                )
                teleop_single_q_home = "" if not parsed_sq else json.dumps(parsed_sq)
            except settings.SettingsError as exc:
                log.warning("TELEOP_SINGLE_Q_HOME 不合规，回退到 teleop.yaml：%s", exc)
                teleop_single_q_home = ""
        gripper_tcp_offset = _str(e, "TELEOP_GRIPPER_TCP_OFFSET", "")
        if gripper_tcp_offset:
            try:
                parsed_grip_tcp = settings.parse_tcp_offset(gripper_tcp_offset)
                gripper_tcp_offset = "" if not parsed_grip_tcp else json.dumps(parsed_grip_tcp)
            except settings.SettingsError as exc:
                log.warning("TELEOP_GRIPPER_TCP_OFFSET 不合规，回退到默认：%s", exc)
                gripper_tcp_offset = ""
        yaml_defaults = _read_teleop_yaml_defaults(_repo_dir(e, "TELEOP_REPO", TELEOP_DIR))
        eff_kind, eff_explicit, eff_driver, eff_remote, eff_conflict = _resolve_effector_env(
            e, follow_host
        )
        teleop_gripper = (eff_kind == "gripper")
        teleop_hand = (eff_kind == "hand")
        raw_gripper_can = (e.get("GRIPPER_CAN") or "").strip()
        left_grip_disabled = (
            raw_gripper_can.lower() == "none"
            or (teleop_gripper and eff_remote.lower() == "none")
        )
        if left_grip_disabled:
            gripper_can = ""
            gripper_endpoint = ""
            if teleop_gripper:
                eff_remote = "none"
        else:
            gripper_can = raw_gripper_can or ("can0" if teleop_gripper else "")
            if gripper_can:
                gripper_endpoint = (
                    eff_remote
                    if (teleop_gripper and eff_remote)
                    else _str(e, "TELEOP_GRIPPER_REMOTE", f"{follow_host}:{DEFAULT_GRIPPER_PORT}")
                )
            else:
                gripper_endpoint = ""

        gripper_right_can = ""
        gripper_right_endpoint = ""
        eff_right_remote = ""
        if dual:
            left_grip_port = DEFAULT_GRIPPER_PORT
            if gripper_endpoint:
                try:
                    _, left_grip_port = parse_endpoint(gripper_endpoint, DEFAULT_GRIPPER_PORT)
                except ValueError:
                    left_grip_port = DEFAULT_GRIPPER_PORT
            default_right_grip_port = (
                DEFAULT_GRIPPER_RIGHT_PORT
                if left_grip_port != DEFAULT_GRIPPER_RIGHT_PORT
                else left_grip_port + 1
            )
            default_right_grip_ep = format_endpoint(
                follow_right_host, default_right_grip_port
            )
            raw_right_can = (e.get("GRIPPER_RIGHT_CAN") or "").strip()
            raw_right_remote = (
                e.get("EFFECTOR_RIGHT_REMOTE")
                or e.get("TELEOP_GRIPPER_RIGHT_REMOTE")
                or ""
            ).strip()
            right_grip_disabled = (
                raw_right_can.lower() == "none"
                or raw_right_remote.lower() == "none"
            )
            if right_grip_disabled:
                gripper_right_can = ""
                gripper_right_endpoint = ""
                if teleop_gripper:
                    eff_right_remote = "none"
            elif teleop_gripper:
                gripper_right_can = raw_right_can or DEFAULT_GRIPPER_RIGHT_CAN
                eff_right_remote = raw_right_remote or default_right_grip_ep
                gripper_right_endpoint = eff_right_remote
            else:
                gripper_right_can = raw_right_can
                gripper_right_endpoint = (
                    (raw_right_remote or default_right_grip_ep)
                    if gripper_right_can else ""
                )
                if eff_kind not in ("", "none", "hand"):
                    eff_right_remote = raw_right_remote
        zenoh_listen = _endpoints(
            e, "ZENOH_LISTEN_ENDPOINTS", ("tcp/0.0.0.0:7447",)
        )

        cfg = cls(
            bridge_host=host,
            bridge_port=port,
            teleop_host=teleop_host,
            teleop_port=teleop_port,
            follow_host=follow_host,
            follow_port=follow_port,
            follow_right_host=follow_right_host,
            follow_right_port=follow_right_port,
            frame_warn_ms=_float(e, "FRAME_WARN_MS", 200.0),
            frame_fallback_ms=_float(e, "FRAME_FALLBACK_MS", 500.0),
            status_hz=_float(e, "STATUS_HZ", 10.0),
            ping_hz=_float(e, "PING_HZ", 4.0),
            event_ttl_ms=_float(e, "EVENT_TTL_MS", 20_000.0),
            forward_timeout_ms=_float(e, "FORWARD_TIMEOUT_MS", 500.0),
            fallback_enabled=_bool(e, "FALLBACK_ENABLED", True),
            arm_source=_str(e, "ARM_SOURCE", "follow_server"),
            teleop_real=bool(_arm_host(e, follow_endpoint)),
            teleop_side=(_bool(e, "TELEOP_SIDE", True) if dual else not single_upright),
            teleop_mount=teleop_mount,
            teleop_q_home=teleop_q_home,
            teleop_single_q_home=teleop_single_q_home,
            teleop_viewer=_viewer(e),
            teleop_hand=teleop_hand,
            teleop_gripper=teleop_gripper,
            effector_kind=eff_kind,
            effector_explicit=eff_explicit,
            effector_driver=eff_driver,
            effector_remote=eff_remote,
            effector_right_remote=eff_right_remote,
            effector_conflict=eff_conflict,
            teleop_tcp_offset=_parse_tcp_offset(e.get("TELEOP_TCP_OFFSET")),
            gripper_tcp_offset=gripper_tcp_offset,
            teleop_tcp_offset_runtime=False,
            teleop_yaml_loaded=bool(yaml_defaults["loaded"]),
            teleop_yaml_q_home=yaml_defaults["q_home"],
            teleop_yaml_single_q_home=yaml_defaults["single_q_home"],
            teleop_yaml_tcp_offset=yaml_defaults["tcp_offset"],
            teleop_yaml_gripper_tcp_offset=yaml_defaults["gripper_tcp_offset"],
            teleop_yaml_hand_tcp_offset=yaml_defaults["hand_tcp_offset"],
            follow_mode=_follow_mode(e),
            follow_ctrl_mode=_str(
                e, "FOLLOW_SERVER_CTRL_MODE", DEFAULT_FOLLOW_CTRL_MODE
            ),
            follow_serial=_str(e, "FOLLOW_SERVER_SERIAL", "/dev/ttyACM0"),
            follow_right_serial=_str(
                e, "FOLLOW_SERVER_RIGHT_SERIAL", DEFAULT_FOLLOW_RIGHT_SERIAL
            ),
            follow_can=_str(e, "FOLLOW_SERVER_CAN", "can0"),
            follow_right_can=_str(
                e, "FOLLOW_SERVER_RIGHT_CAN", DEFAULT_FOLLOW_RIGHT_CAN
            ),
            gripper_can=gripper_can,
            gripper_right_can=gripper_right_can,
            gripper_endpoint=gripper_endpoint,
            gripper_right_endpoint=gripper_right_endpoint,
            arm_side="" if dual else ("right" if single_upright else "left"),
            aggregator_publish_hz=_float(e, "AGGREGATOR_PUBLISH_HZ", 0.0),
            aggregator_zenoh_endpoint=_client_endpoint(zenoh_listen),
            log_level=_str(e, "LOG_LEVEL", "INFO"),
            log_format=_str(e, "LOG_FORMAT", "text"),
            log_file=_opt_path(e.get("LOG_FILE")),
            process_log_dir=Path(_str(e, "PROCESS_LOG_DIR", "logs")),
            record_telemetry=(
                _bool(e, "BRIDGE_RECORD", False)
                or _bool(e, "TELEMETRY_RECORD", False)
            ),
            record_dir=_opt_expanded_path(
                e.get("BRIDGE_RECORD_DIR") or e.get("TELEMETRY_RECORD_DIR")
            ),
            teleop_telemetry_tcp=_str(
                e, "TELEOP_TELEMETRY_TCP", DEFAULT_TELEOP_TELEMETRY_TCP
            ),
            follow_telemetry_tcp=_str(
                e, "FOLLOW_TELEMETRY_TCP", DEFAULT_FOLLOW_TELEMETRY_TCP
            ),
            teleop_telemetry_tcp_explicit=bool(
                (e.get("TELEOP_TELEMETRY_TCP") or "").strip()
            ),
            follow_telemetry_tcp_explicit=bool(
                (e.get("FOLLOW_TELEMETRY_TCP") or "").strip()
            ),
            recorder_cmd=(
                tuple(cmd)
                if (cmd := _split_cmd(e.get("TELEMETRY_RECORDER_CMD")))
                else None
            ),
            stop_processes_on_exit=_bool(e, "STOP_PROCESSES_ON_EXIT", True),
            zenoh_arm_id=_str(e, "ZENOH_ARM_ID", DEFAULT_ARM_ID),
            zenoh_right_arm_id=_str(e, "ZENOH_RIGHT_ARM_ID", DEFAULT_RIGHT_ARM_ID),
            zenoh_mode=_zenoh_mode(e),
            zenoh_listen_endpoints=zenoh_listen,
            zenoh_connect_endpoints=_endpoints(e, "ZENOH_CONNECT_ENDPOINTS", ()),
            zenoh_reply_timeout_s=_float(e, "ZENOH_REPLY_TIMEOUT_S", 20.0),
            repo_root=_bridge_root(e),
            teleop_repo=str(_repo_dir(e, "TELEOP_REPO", TELEOP_DIR) or ""),
            follow_repo=str(_repo_dir(e, "FOLLOW_REPO", FOLLOW_DIR) or ""),
            legacy_env=legacy,
            overrides=overrides,
            overrides_path=overrides_path,
            manifest_path=_manifest_path(raw_env, explicit, manifest_path),
            base_env=raw_env,
        )
        cfg = cfg.with_overrides(arms=cfg.resolved_arms())
        return cfg.with_overrides(processes=_build_processes(e, cfg))


def _manifest_path(
    env: dict[str, str], explicit_env: bool, given: Path | None
) -> Path | None:
    if given is not None:
        return given
    raw = (env.get("BRIDGE_MANIFEST_FILE") or "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    # 显式传 env（用例 / --print-config）不碰用户家目录
    return None if explicit_env else settings.default_manifest_path(env)


def _mount_kind(env: dict[str, str]) -> tuple[bool, bool]:
    """`(dual, single_upright)` —— 构型判据只在 `_launcher_argv` 与 `from_env` 一处。"""
    dual = _bool(env, "TELEOP_DUAL", False)
    upright = _bool(env, "TELEOP_UPRIGHT", False)
    single_upright = not dual and (upright or not _bool(env, "TELEOP_SIDE", True))
    return dual, single_upright


def _client_endpoint(listen_endpoints: tuple[str, ...]) -> str:
    """汇总服务该连的端点：桥的监听端点，换成回环地址。

    `tcp/0.0.0.0:7447` 是监听地址，不能拿来 connect；同机汇总服务连
    `tcp/127.0.0.1:7447`。**保留监听端点的协议**（`udp/`、`tls/` 等）：写成
    `tcp/...` 会让汇总服务连一个没人听的口。桥没监听任何可用端口时按默认端口
    给一个 —— 用户可以用 `ZENOH_CONNECT_ENDPOINTS` 或 `STATUS_AGGREGATOR_CMD`
    自己指路。
    """
    hostport_schemes = ("tcp", "udp", "tls", "quic", "ws", "wss")
    for endpoint in listen_endpoints:
        raw = endpoint.strip()
        if not raw:
            continue
        scheme, sep, hostport = raw.partition("/")
        if not sep:
            scheme, hostport = "tcp", raw
        if scheme not in hostport_schemes:
            # 不是 host:port 形式的监听（如 unixsock-stream）：换不出可连的地址，
            # 看下一个；别硬拼一个 tcp 端点出来。
            continue
        host, _, port = hostport.rpartition(":")
        if not host:
            host, port = hostport, "7447"
        if host in ("0.0.0.0", "::", "[::]", "*"):
            host = "127.0.0.1"
        return f"{scheme}/{host}:{port}"
    return "tcp/127.0.0.1:7447"



def _absorb_legacy_env(env: dict[str, str]) -> tuple[dict[str, str], tuple[str, ...]]:
    """把遗留的 `METAVR_*` 折成 `TELEOP_*`。

    返回 `(折好的 env, 用到的旧名字)`。新名字优先；两个都在时不算"用了旧的"
    —— 那是迁移途中的正常状态，不该一直告警。

    为什么非认不可：见 `LEGACY_ENV_PREFIX` 那段 —— 有两个键的**缺席**会改变行为，
    而且都是往危险的方向（把不托管的进程拉起来、把仿真变成接真机）。
    """
    out = dict(env)
    used: list[str] = []
    for key in env:
        if not key.startswith(LEGACY_ENV_PREFIX):
            continue
        new = _LEGACY_ALIASES.get(key) or ("TELEOP_" + key[len(LEGACY_ENV_PREFIX):])
        if new in env:
            continue
        out[new] = env[key]
        used.append(key)
    return out, tuple(sorted(used))


def _build_processes(env: dict[str, str], cfg: Config) -> dict[str, ProcessSpec]:
    """从环境变量构造受管进程。

    默认命令 = **上游自己的启动脚本**，位置由仓库布局（submodule）推出；
    `TELEOP_CMD` / `FOLLOW_SERVER_CMD` / `EFFECTOR_CMD` 给完整命令行可以整个换掉。
    显式留空（变量在、内容为空）= 这个进程桥不托管；推导不出布局同样不托管。
    """
    specs: dict[str, ProcessSpec] = {}
    teleop_dir = _repo_dir(env, "TELEOP_REPO", TELEOP_DIR)
    teleop = _teleop_spec(env, cfg, teleop_dir)
    if teleop is not None:
        specs["teleop"] = teleop
    effector = _effector_spec(env, cfg, teleop_dir)
    if effector is not None:
        specs["effector"] = effector
    follow_dir = _repo_dir(env, "FOLLOW_REPO", FOLLOW_DIR)
    for follow_name, follow_spec in _follow_specs(env, cfg, follow_dir).items():
        specs[follow_name] = follow_spec
    for grip_name, grip_spec in _gripper_server_specs(env, cfg, follow_dir).items():
        specs[grip_name] = grip_spec
    aggregator = _aggregator_spec(env, cfg, follow_dir)
    if aggregator is not None:
        specs["status_aggregator"] = aggregator
    return specs


def _bridge_root(env: dict[str, str]) -> Path | None:
    """桥仓库根：BRIDGE_ROOT 可以显式指路；没设就按 `__file__` 推。"""
    explicit = (env.get("BRIDGE_ROOT") or "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit))
    return repo_root()


def _repo_dir(env: dict[str, str], key: str, default_rel: str) -> Path | None:
    """上游仓库根目录。

    `<KEY>`（`TELEOP_REPO` / `FOLLOW_REPO`）显式给了就用它 —— 现场把上游放在
    submodule 之外时才需要。没给就按桥的 submodule 布局推；推不出来（没 init
    submodule、也不是从源码树里跑的）返回 None，表示这个进程桥不托管。

    ⚠ 别把"指路的**空值**"当成"推导不出来"：显式留空走的是 `*_CMD` 那条路
    （见 `_build_processes` 的注释），语义是"这个进程我不要"。
    """
    explicit = (env.get(key) or "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit.rstrip("/")))
    root = _bridge_root(env)
    return (root / default_rel) if root is not None else None


def _teleop_spec(
    env: dict[str, str], cfg: Config, teleop_dir: Path | None
) -> ProcessSpec | None:
    custom = _split_cmd(env.get("TELEOP_CMD"))
    if custom:
        return ProcessSpec(
            name="teleop", argv=tuple(custom), cwd=_str(env, "TELEOP_CWD", "") or None
        )
    if env.get("TELEOP_CMD") is not None or teleop_dir is None:
        return None
    return ProcessSpec(
        name="teleop",
        argv=tuple(_launcher_argv(env, cfg, teleop_dir)),
        cwd=_str(env, "TELEOP_CWD", "") or None,
        env=_child_env(env),
        kind=KIND_TELEOP,
        probe_script=str(teleop_dir / TELEOP_SCRIPT),
    )


def _launcher_argv(env: dict[str, str], cfg: Config, teleop_dir: Path) -> list[str]:
    """跑上游 launcher（`teleop/launch/run_teleop_webxr.py`）的命令行。"""
    argv = [
        _str(env, "TELEOP_LAUNCH_PY", "python3"),
        str(teleop_dir / TELEOP_LAUNCHER),
        "--host", _str(env, "TELEOP_BIND_HOST", "127.0.0.1"),
        "--port", str(cfg.teleop_port),
    ]
    server_py = (env.get("TELEOP_SERVER_PY") or "").strip()
    if server_py:
        argv += ["--metavr-py", server_py]

    dual, single_upright = _mount_kind(env)
    if dual:
        argv.append("--dual")
        if _bool(env, "TELEOP_UPRIGHT", False) or _bool(env, "TELEOP_DUAL_UPRIGHT", False):
            argv.append("--upright")
    elif single_upright:
        argv.append("--upright")
    else:
        argv.append("--side")

    upright = (
        dual and (
            _bool(env, "TELEOP_UPRIGHT", False)
            or _bool(env, "TELEOP_DUAL_UPRIGHT", False)
        )
    ) or (not dual and single_upright)
    home_setting = "teleop.single_q_home" if upright else "teleop.q_home"
    raw_home = cfg.teleop_single_q_home if upright else cfg.teleop_q_home
    if raw_home:
        try:
            home_pose = settings.parse_home_pose(raw_home, path=home_setting)
        except settings.SettingsError as exc:
            log.warning("%s 不合规，忽略：%s", home_setting, exc)
            home_pose = []
        if home_pose:
            argv += ["--single-q-home" if upright else "--q-home"] + [
                f"{v:g}" for v in home_pose
            ]

    argv += ["--viewer", _viewer(env)]

    ik = (env.get("TELEOP_IK") or "").strip()
    if ik:
        argv += ["--ik", ik]

    cli_tcp = cfg.cli_tcp_offset()
    if cli_tcp is not None:
        argv += ["--tcp-offset", *(f"{v:g}" for v in cli_tcp)]

    arm_host = _arm_host(env, cfg.follow_endpoint)
    real_left = (env.get("TELEOP_REAL_LEFT") or "").strip()
    real_right = (env.get("TELEOP_REAL_RIGHT") or "").strip()
    if arm_host:
        if dual:
            left_addr = real_left or cfg.follow_endpoint
            if real_right:
                right_addr = real_right
            elif (
                "TELEOP_ARM_HOST" in env
                and "TELEOP_REAL" not in env
                and arm_host != left_addr
            ):
                # 兼容旧 start.sh 写法：TELEOP_REAL_LEFT=9001 + TELEOP_ARM_HOST=9002
                right_addr = arm_host
            else:
                right_addr = cfg.follow_right_endpoint
            argv += ["--real", "--real-left", left_addr, "--real-right", right_addr]
            real_left = ""
        elif not single_upright:
            argv += ["--real", "--real-left", real_left or arm_host]
            real_left = ""
        else:
            argv += ["--real", "--real-right", real_right or arm_host]
    if real_left:
        argv += ["--real-left", real_left]

    # 末端控制运行在独立的 processes["effector"]；这里只把预设传给 teleop 用于启动时选 tcp_offset，
    # 并传 --no-spawn-effector 防止 launcher 自己再拉起或误杀桥托管的 effector 进程。
    argv.extend(_teleop_effector_flags(env, cfg))
    return argv


def _teleop_effector_flags(env: dict[str, str], cfg: Config) -> list[str]:
    kind = cfg.effector_kind
    if kind == "gripper":
        remote = cfg.effector_remote or _str(env, "TELEOP_GRIPPER_REMOTE", f"{cfg.follow_host}:9003")
        out = ["--no-spawn-effector", "--gripper", "--gripper-remote", remote]
        if cfg.is_dual and cfg.effector_right_remote:
            out += ["--gripper-right-remote", cfg.effector_right_remote]
        out.append("--no-hand")
        return out
    if kind == "hand":
        remote = cfg.effector_remote or _str(env, "TELEOP_HAND_REMOTE", f"{cfg.follow_host}:9004")
        return ["--no-spawn-effector", "--hand", "--hand-remote", remote, "--no-gripper"]
    if kind not in ("", "none"):
        out = ["--no-spawn-effector", "--effector", kind, "--no-gripper", "--no-hand"]
        if cfg.effector_driver:
            out += ["--effector-driver", cfg.effector_driver]
        if cfg.effector_remote:
            out += ["--effector-remote", cfg.effector_remote]
        if cfg.is_dual and cfg.effector_right_remote:
            out += ["--effector-right-remote", cfg.effector_right_remote]
        return out
    if cfg.effector_explicit:
        return ["--no-spawn-effector", "--no-gripper", "--no-hand", "--no-effector"]
    return []


def _effector_spec(
    env: dict[str, str], cfg: Config, teleop_dir: Path | None
) -> ProcessSpec | None:
    custom = _split_cmd(env.get("EFFECTOR_CMD"))
    if custom:
        return ProcessSpec(
            name="effector",
            argv=tuple(custom),
            cwd=_str(env, "EFFECTOR_CWD", "") or None,
            env=_child_env(env),
        )
    if env.get("EFFECTOR_CMD") is not None or teleop_dir is None:
        return None
    if cfg.effector_conflict or cfg.effector_kind in ("", "none"):
        return None
    dual, single_upright = _mount_kind(env)
    argv = [
        _str(env, "EFFECTOR_PYTHON", sys.executable),
        str(teleop_dir / TELEOP_EFFECTOR_SCRIPT),
        "--source", "zenoh",
        "--arm-id", cfg.zenoh_arm_id,
        "--zenoh-mode", "peer",
        "--zenoh-connect", cfg.aggregator_zenoh_endpoint,
    ]
    if dual:
        argv.append("--dual")
        if _bool(env, "TELEOP_UPRIGHT", False) or _bool(env, "TELEOP_DUAL_UPRIGHT", False):
            argv.append("--upright")
    elif single_upright:
        argv.append("--upright")
    else:
        argv.append("--side")
    argv += ["--effector", cfg.effector_kind]
    if cfg.effector_driver:
        argv += ["--effector-driver", cfg.effector_driver]
    if cfg.effector_remote:
        argv += ["--effector-remote", cfg.effector_remote]
    if cfg.is_dual and cfg.effector_right_remote:
        argv += ["--effector-right-remote", cfg.effector_right_remote]
    return ProcessSpec(
        name="effector",
        argv=tuple(argv),
        cwd=_str(env, "EFFECTOR_CWD", "") or None,
        env=_child_env(env),
        kind=KIND_EFFECTOR,
        probe_script=str(teleop_dir / TELEOP_EFFECTOR_SCRIPT),
    )


def reconfigure_effector(
    cfg: Config,
    *,
    kind: str,
    driver: str = "",
    remote: str = "",
    right_remote: str = "",
    tcp_offset: tuple[float, float, float] | None = None,
) -> Config:
    """Rebuild `teleop`, `effector`, and `gripper_server*` specs in-memory for a runtime switch."""
    norm_kind = (kind or "none").strip() or "none"
    if norm_kind.lower() == "none":
        norm_kind = "none"
    merged_base = settings.apply_overrides_to_env(dict(cfg.base_env or {}), cfg.overrides)
    env, _ = _absorb_legacy_env(merged_base)
    env["EFFECTOR_KIND"] = norm_kind
    env["TELEOP_GRIPPER"] = "1" if norm_kind == "gripper" else "0"
    env["TELEOP_HAND"] = "1" if norm_kind == "hand" else "0"
    if driver:
        env["EFFECTOR_DRIVER"] = driver
    elif "EFFECTOR_DRIVER" in env:
        env.pop("EFFECTOR_DRIVER")
    if remote:
        env["EFFECTOR_REMOTE"] = remote
        if norm_kind == "gripper":
            env["TELEOP_GRIPPER_REMOTE"] = remote
        elif norm_kind == "hand":
            env["TELEOP_HAND_REMOTE"] = remote
    if right_remote:
        env["EFFECTOR_RIGHT_REMOTE"] = right_remote
        if norm_kind == "gripper":
            env["TELEOP_GRIPPER_RIGHT_REMOTE"] = right_remote

    eff_remote = remote
    if not eff_remote:
        if norm_kind == "gripper":
            eff_remote = _str(env, "TELEOP_GRIPPER_REMOTE", f"{cfg.follow_host}:9003")
        elif norm_kind == "hand":
            eff_remote = _str(env, "TELEOP_HAND_REMOTE", f"{cfg.follow_host}:9004")

    if tcp_offset is not None:
        env["TELEOP_TCP_OFFSET"] = " ".join(f"{v:g}" for v in tcp_offset)
        next_tcp = tuple(float(v) for v in tcp_offset)
        next_tcp_runtime = True
    else:
        next_tcp = cfg.teleop_tcp_offset
        next_tcp_runtime = cfg.teleop_tcp_offset_runtime

    raw_left_can = (env.get("GRIPPER_CAN") or "").strip()
    left_disabled = (
        raw_left_can.lower() == "none"
        or (norm_kind == "gripper" and eff_remote.lower() == "none")
    )
    if left_disabled:
        next_gripper_can = ""
        next_gripper_endpoint = ""
        if norm_kind == "gripper":
            eff_remote = "none"
    elif norm_kind == "gripper":
        next_gripper_can = raw_left_can or cfg.gripper_can or "can0"
        next_gripper_endpoint = eff_remote
    else:
        next_gripper_can = raw_left_can
        next_gripper_endpoint = (
            _str(env, "TELEOP_GRIPPER_REMOTE", f"{cfg.follow_host}:{DEFAULT_GRIPPER_PORT}")
            if next_gripper_can else ""
        )

    next_right_can = ""
    next_right_endpoint = ""
    eff_right_remote = ""
    if cfg.is_dual:
        left_grip_port = DEFAULT_GRIPPER_PORT
        if next_gripper_endpoint:
            try:
                _, left_grip_port = parse_endpoint(next_gripper_endpoint, DEFAULT_GRIPPER_PORT)
            except ValueError:
                left_grip_port = DEFAULT_GRIPPER_PORT
        default_right_port = (
            DEFAULT_GRIPPER_RIGHT_PORT
            if left_grip_port != DEFAULT_GRIPPER_RIGHT_PORT
            else left_grip_port + 1
        )
        default_right_ep = format_endpoint(cfg.follow_right_host, default_right_port)
        raw_right_can = (env.get("GRIPPER_RIGHT_CAN") or "").strip()
        raw_right_remote = (
            right_remote
            or (env.get("EFFECTOR_RIGHT_REMOTE") or env.get("TELEOP_GRIPPER_RIGHT_REMOTE") or "").strip()
        )
        right_disabled = (
            raw_right_can.lower() == "none"
            or raw_right_remote.lower() == "none"
        )
        if right_disabled:
            next_right_can = ""
            next_right_endpoint = ""
            if norm_kind == "gripper":
                eff_right_remote = "none"
        elif norm_kind == "gripper":
            next_right_can = raw_right_can or cfg.gripper_right_can or DEFAULT_GRIPPER_RIGHT_CAN
            eff_right_remote = raw_right_remote or cfg.gripper_right_endpoint or default_right_ep
            next_right_endpoint = eff_right_remote
        else:
            next_right_can = raw_right_can
            next_right_endpoint = (
                (raw_right_remote or default_right_ep) if next_right_can else ""
            )
            if norm_kind not in ("", "none", "hand"):
                eff_right_remote = raw_right_remote

    updated = replace(
        cfg,
        effector_kind=norm_kind,
        effector_explicit=True,
        effector_driver=driver,
        effector_remote=(eff_remote if norm_kind != "none" else ""),
        effector_right_remote=(eff_right_remote if norm_kind != "none" else ""),
        effector_conflict="",
        teleop_gripper=(norm_kind == "gripper"),
        teleop_hand=(norm_kind == "hand"),
        gripper_can=next_gripper_can,
        gripper_right_can=next_right_can,
        gripper_endpoint=next_gripper_endpoint,
        gripper_right_endpoint=next_right_endpoint,
        arms=(),
        teleop_tcp_offset=next_tcp,  # type: ignore[arg-type]
        teleop_tcp_offset_runtime=next_tcp_runtime,
        base_env=env,
    )
    updated = replace(updated, arms=updated.resolved_arms())
    teleop_dir = _repo_dir(env, "TELEOP_REPO", TELEOP_DIR)
    follow_dir = _repo_dir(env, "FOLLOW_REPO", FOLLOW_DIR)
    specs = dict(updated.processes)
    if (teleop := _teleop_spec(env, updated, teleop_dir)) is not None:
        specs["teleop"] = teleop
    if (eff := _effector_spec(env, updated, teleop_dir)) is not None:
        specs["effector"] = eff
    else:
        specs.pop("effector", None)
    for old_grip in {GRIPPER_SERVER_PROCESS, *cfg.gripper_process_names(), *updated.gripper_process_names()}:
        specs.pop(old_grip, None)
    for grip_name, grip_spec in _gripper_server_specs(env, updated, follow_dir).items():
        specs[grip_name] = grip_spec
    return replace(updated, processes=specs)


def home_key_for_mount(mount: str) -> str:
    """构型名 → 对应的 teleop.yaml home 键名。"""
    return "single_q_home" if mount in ("single_upright", "dual_upright") else "q_home"


def rebuild_teleop_spec(
    cfg: Config,
    *,
    base_env: Mapping[str, str],
    effective_overrides: Mapping[str, Any],
) -> ProcessSpec | None:
    """按最新运行态配置重建受管 `teleop` 命令行（保留运行时末端与 tcp_offset 状态）。"""
    existing = cfg.processes.get("teleop")
    if existing is None or existing.kind != KIND_TELEOP:
        return None
    merged = settings.apply_overrides_to_env(dict(base_env), effective_overrides)
    e, _ = _absorb_legacy_env(merged)
    if cfg.effector_explicit:
        e["EFFECTOR_KIND"] = cfg.effector_kind
        e["TELEOP_GRIPPER"] = "1" if cfg.effector_kind == "gripper" else "0"
        e["TELEOP_HAND"] = "1" if cfg.effector_kind == "hand" else "0"
        if cfg.effector_driver:
            e["EFFECTOR_DRIVER"] = cfg.effector_driver
        else:
            e.pop("EFFECTOR_DRIVER", None)
        if cfg.effector_remote:
            e["EFFECTOR_REMOTE"] = cfg.effector_remote
            if cfg.effector_kind == "gripper":
                e["TELEOP_GRIPPER_REMOTE"] = cfg.effector_remote
            elif cfg.effector_kind == "hand":
                e["TELEOP_HAND_REMOTE"] = cfg.effector_remote
        if cfg.effector_right_remote:
            e["EFFECTOR_RIGHT_REMOTE"] = cfg.effector_right_remote
            if cfg.effector_kind == "gripper":
                e["TELEOP_GRIPPER_RIGHT_REMOTE"] = cfg.effector_right_remote
    if cfg.teleop_q_home:
        e["TELEOP_Q_HOME"] = cfg.teleop_q_home
    else:
        e.pop("TELEOP_Q_HOME", None)
    if cfg.teleop_single_q_home:
        e["TELEOP_SINGLE_Q_HOME"] = cfg.teleop_single_q_home
    else:
        e.pop("TELEOP_SINGLE_Q_HOME", None)
    if cfg.gripper_tcp_offset:
        e["TELEOP_GRIPPER_TCP_OFFSET"] = cfg.gripper_tcp_offset
    else:
        e.pop("TELEOP_GRIPPER_TCP_OFFSET", None)
    teleop_dir = _repo_dir(e, "TELEOP_REPO", TELEOP_DIR)
    return _teleop_spec(e, cfg, teleop_dir)


def _strip_yaml_comment(line: str) -> str:
    quote: str | None = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _read_teleop_yaml_defaults(teleop_dir: Path | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "loaded": False,
        "q_home": DEFAULT_Q_HOME,
        "single_q_home": DEFAULT_SINGLE_Q_HOME,
        "tcp_offset": DEFAULT_TCP_OFFSET,
        "gripper_tcp_offset": None,
        "hand_tcp_offset": None,
    }
    if teleop_dir is None:
        return out
    yaml_path = teleop_dir / TELEOP_SUBDIR / "config" / "teleop.yaml"
    try:
        text = yaml_path.read_text(encoding="utf-8")
    except OSError:
        return out
    out["loaded"] = True
    section = ""
    for raw in text.splitlines():
        line = _strip_yaml_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            key, sep, rest = stripped.partition(":")
            if sep and not rest.strip():
                section = key.strip()
            else:
                section = ""
            continue
        if indent != 2 or section not in ("sim", "tuning", "effector"):
            continue
        key, sep, rest = stripped.partition(":")
        if not sep:
            continue
        key = key.strip()
        val = rest.strip()
        if not val or val.lower() in ("~", "null"):
            continue
        try:
            if section == "sim" and key in ("q_home", "single_q_home"):
                nums = settings.parse_home_pose(val)
                if len(nums) == 7:
                    out[key] = tuple(nums)
            elif section == "tuning" and key == "tcp_offset":
                nums = settings.parse_tcp_offset(val)
                if len(nums) == 3:
                    out["tcp_offset"] = (nums[0], nums[1], nums[2])
            elif section == "effector" and key in ("gripper_tcp_offset", "hand_tcp_offset"):
                nums = settings.parse_tcp_offset(val)
                if len(nums) == 3:
                    out[key] = (nums[0], nums[1], nums[2])
        except settings.SettingsError:
            continue
    return out


def _parse_tcp_offset(raw: str | None) -> tuple[float, float, float] | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        vals = settings.parse_tcp_offset(text)
    except settings.SettingsError:
        return None
    if len(vals) != 3:
        return None
    return (vals[0], vals[1], vals[2])


def _resolve_effector_env(
    env: dict[str, str], follow_host: str
) -> tuple[str, bool, str, str, str]:
    """Return `(kind, explicit, driver, remote, conflict)` from env + custom TELEOP_CMD."""
    raw_kind = (env.get("EFFECTOR_KIND") or "").strip()
    if raw_kind.lower() == "none":
        norm_kind = "none"
    else:
        norm_kind = raw_kind
    opt_g = _opt_bool(env, "TELEOP_GRIPPER")
    opt_h = _opt_bool(env, "TELEOP_HAND")
    driver = (env.get("EFFECTOR_DRIVER") or "").strip()
    remote = (env.get("EFFECTOR_REMOTE") or "").strip()

    explicit = bool(raw_kind) or (opt_g is not None) or (opt_h is not None)
    positives: list[str] = []
    if opt_g is True:
        positives.append("gripper")
    if opt_h is True:
        positives.append("hand")
    if norm_kind and norm_kind != "none":
        positives.append(norm_kind)

    conflict = ""
    unique_pos = sorted(set(positives))
    if len(unique_pos) > 1:
        conflict = (
            "末端执行器配置冲突：同时启用了 " + "、".join(unique_pos)
            + "（一次只能启用一种末端执行器）"
        )
        kind = unique_pos[0]
    elif norm_kind == "none" and unique_pos:
        conflict = (
            "末端执行器配置冲突：EFFECTOR_KIND=none 不能与 "
            + "、".join(unique_pos) + " 同时使用"
        )
        kind = "none"
    elif unique_pos:
        kind = unique_pos[0]
    else:
        kind = "none"

    # Respect custom TELEOP_CMD effector flags when EFFECTOR_KIND is not overriding them.
    custom = _split_cmd(env.get("TELEOP_CMD"))
    if custom and not raw_kind and not conflict:
        cmd_eff = option_value(tuple(custom), "--effector")
        has_no_eff = "--no-effector" in custom or (cmd_eff is not None and cmd_eff.lower() == "none")
        cmd_pos: list[str] = []
        if "--gripper" in custom:
            cmd_pos.append("gripper")
        if "--hand" in custom:
            cmd_pos.append("hand")
        if cmd_eff and cmd_eff.lower() != "none":
            cmd_pos.append(cmd_eff)
        if len(set(cmd_pos)) > 1:
            conflict = "自定义 TELEOP_CMD 中同时包含多个末端执行器参数：" + "、".join(sorted(set(cmd_pos)))
        elif has_no_eff or ("--no-gripper" in custom and "--no-hand" in custom):
            kind = "none"
            explicit = True
        elif cmd_pos:
            kind = cmd_pos[0]
            explicit = True
        else:
            if "--no-gripper" in custom and kind == "gripper":
                kind = "none"
            if "--no-hand" in custom and kind == "hand":
                kind = "none"

    if not remote:
        if kind == "gripper":
            remote = _str(env, "TELEOP_GRIPPER_REMOTE", f"{follow_host}:9003")
        elif kind == "hand":
            remote = _str(env, "TELEOP_HAND_REMOTE", f"{follow_host}:9004")
    return kind, explicit, driver, remote, conflict


def _build_single_follow_spec(
    env: dict[str, str],
    arm: ArmConfig,
    follow_dir: Path | None,
    *,
    custom_key: str,
) -> ProcessSpec | None:
    custom = _split_cmd(env.get(custom_key))
    if custom:
        return ProcessSpec(
            name=arm.process_name,
            argv=tuple(custom),
            cwd=_str(env, "FOLLOW_SERVER_CWD", "") or None,
        )
    if env.get(custom_key) is not None or follow_dir is None:
        return None

    mode = _follow_mode(env)
    argv = [
        "bash", str(follow_dir / FOLLOW_LAUNCHERS[mode]),
        "--host", _str(env, "FOLLOW_SERVER_BIND_HOST", "127.0.0.1"),
        "--tcp-port", str(arm.follow_port),
    ]
    if mode == "stm32":
        argv += [
            "--mode", _str(env, "FOLLOW_SERVER_CTRL_MODE", DEFAULT_FOLLOW_CTRL_MODE),
            "--port", arm.follow_serial,
        ]
    else:
        argv += ["--iface", arm.follow_can]
        if _bool(env, "FOLLOW_SERVER_DRY_RUN", False):
            argv.append("--dry-run")
    return ProcessSpec(
        name=arm.process_name,
        argv=tuple(argv),
        cwd=_str(env, "FOLLOW_SERVER_CWD", "") or None,
        kind=KIND_FOLLOW_STM32 if mode == "stm32" else KIND_FOLLOW_SDK,
        probe_script=str(follow_dir / FOLLOW_SCRIPTS[mode]),
    )


def _follow_specs(
    env: dict[str, str], cfg: Config, follow_dir: Path | None
) -> dict[str, ProcessSpec]:
    arms = cfg.resolved_arms()
    if not cfg.is_dual:
        spec = _build_single_follow_spec(
            env, arms[0], follow_dir, custom_key="FOLLOW_SERVER_CMD"
        )
        return {arms[0].process_name: spec} if spec is not None else {}

    # 双臂构型：FOLLOW_SERVER_CMD= 显式留空且没配左右独立命令时，整体关闭托管
    has_side_cmd = (
        env.get("FOLLOW_SERVER_LEFT_CMD") is not None
        or env.get("FOLLOW_SERVER_RIGHT_CMD") is not None
    )
    if env.get("FOLLOW_SERVER_CMD") is not None and not _split_cmd(env.get("FOLLOW_SERVER_CMD")) and not has_side_cmd:
        return {}

    out: dict[str, ProcessSpec] = {}
    for arm in arms:
        side_key = "FOLLOW_SERVER_LEFT_CMD" if arm.side == "left" else "FOLLOW_SERVER_RIGHT_CMD"
        if env.get(side_key) is not None:
            key = side_key
        elif arm.side == "left" and _split_cmd(env.get("FOLLOW_SERVER_CMD")):
            key = "FOLLOW_SERVER_CMD"
        else:
            key = side_key
        spec = _build_single_follow_spec(env, arm, follow_dir, custom_key=key)
        if spec is not None:
            out[arm.process_name] = spec
    return out


def _aggregator_spec(
    env: dict[str, str], cfg: Config, follow_dir: Path | None
) -> ProcessSpec | None:
    custom = _split_cmd(env.get("STATUS_AGGREGATOR_CMD"))
    if custom:
        return ProcessSpec(name="status_aggregator", argv=tuple(custom))
    if env.get("STATUS_AGGREGATOR_CMD") is not None or follow_dir is None:
        return None
    launcher = follow_dir / DEFAULT_AGGREGATOR_LAUNCHER
    if not launcher.exists():
        return None

    argv = [
        "bash", str(launcher),
        "--prefix", PREFIX,
        "--zenoh-mode", "client",
        "--zenoh-connect", cfg.aggregator_zenoh_endpoint,
    ]
    gripper_specs: list[str] = []
    for arm in cfg.resolved_arms():
        device = arm.follow_serial if cfg.follow_mode == "stm32" else arm.follow_can
        arm_spec = (
            f"{arm.arm_id}={device}@{arm.follow_endpoint}"
            if device else f"{arm.arm_id}={arm.follow_endpoint}"
        )
        argv += ["--arm", arm_spec]
        if arm.gripper_can and arm.gripper_endpoint:
            gripper_specs.append(f"{arm.arm_id}={arm.gripper_can}@{arm.gripper_endpoint}")
    if not gripper_specs:
        argv += ["--gripper", "none"]
    else:
        for g_spec in gripper_specs:
            argv += ["--gripper", g_spec]
    if cfg.aggregator_publish_hz > 0:
        argv += ["--publish-hz", f"{cfg.aggregator_publish_hz:g}"]
    return ProcessSpec(
        name="status_aggregator",
        argv=tuple(argv),
        kind=KIND_AGGREGATOR,
        probe_script=str(follow_dir / DEFAULT_AGGREGATOR_SCRIPT),
    )


def _gripper_child_env(env: dict[str, str], *, side: str = "") -> dict[str, str]:
    out = _child_env(env)
    sdk = (env.get("LITEGRIP_SDK") or "").strip()
    if sdk:
        out["LITEGRIP_SDK"] = sdk
    calib = ""
    if side == "right":
        calib = (env.get("LITEGRIP_RIGHT_CALIB") or "").strip()
    elif side == "left":
        calib = (env.get("LITEGRIP_LEFT_CALIB") or "").strip()
    if not calib:
        calib = (env.get("LITEGRIP_CALIB") or "").strip()
    if calib:
        out["LITEGRIP_CALIB"] = calib
    return out


def _build_single_gripper_spec(
    env: dict[str, str],
    cfg: Config,
    arm: ArmConfig,
    follow_dir: Path | None,
    *,
    custom_key: str,
) -> ProcessSpec | None:
    proc_name = arm.gripper_process_name or GRIPPER_SERVER_PROCESS
    side_tag = arm.side if cfg.is_dual else ""
    custom = _split_cmd(env.get(custom_key))
    if custom:
        return ProcessSpec(
            name=proc_name,
            argv=tuple(custom),
            cwd=_str(env, "GRIPPER_SERVER_CWD", "") or None,
            env=_gripper_child_env(env, side=side_tag),
            kind=KIND_CUSTOM,
        )
    if env.get(custom_key) is not None:
        return None
    if cfg.effector_conflict or cfg.effector_kind != "gripper":
        return None
    if follow_dir is None:
        return None
    launcher = follow_dir / DEFAULT_GRIPPER_LAUNCHER
    if not launcher.exists():
        return None

    if cfg.is_dual:
        if not arm.gripper_can or not arm.gripper_endpoint:
            return None
        endpoint = arm.gripper_endpoint
    else:
        endpoint = (
            cfg.effector_remote
            or arm.gripper_endpoint
            or cfg.gripper_endpoint
            or f"{cfg.follow_host}:{DEFAULT_GRIPPER_PORT}"
        )
        if not endpoint or endpoint.lower() == "none":
            return None
        if not arm.gripper_can and (env.get("GRIPPER_CAN") or "").strip().lower() == "none":
            return None

    default_port = (
        DEFAULT_GRIPPER_RIGHT_PORT
        if (cfg.is_dual and arm.side == "right")
        else DEFAULT_GRIPPER_PORT
    )
    try:
        host, port = parse_endpoint(endpoint, default_port)
    except ValueError:
        return None
    if not is_local_host(host):
        return None

    default_can = (
        DEFAULT_GRIPPER_RIGHT_CAN
        if (cfg.is_dual and arm.side == "right")
        else "can0"
    )
    argv = [
        "bash", str(launcher),
        "--can", arm.gripper_can or default_can,
        "--host", _str(env, "GRIPPER_SERVER_BIND_HOST", "127.0.0.1"),
        "--port", str(port),
    ]

    def _side_opt(base_key: str, right_key: str, left_key: str) -> str:
        if cfg.is_dual and arm.side == "right":
            val = (env.get(right_key) or "").strip()
            if val:
                return val
        elif cfg.is_dual and arm.side == "left":
            val = (env.get(left_key) or "").strip()
            if val:
                return val
        return (env.get(base_key) or "").strip()

    can_id = _side_opt("GRIPPER_CAN_ID", "GRIPPER_RIGHT_CAN_ID", "GRIPPER_LEFT_CAN_ID")
    if can_id:
        argv += ["--can-id", can_id]
    mount = _side_opt("GRIPPER_MOUNT", "GRIPPER_RIGHT_MOUNT", "GRIPPER_LEFT_MOUNT").lower()
    if mount in ("normal", "reverse"):
        argv += ["--mount", mount]
    calib = _side_opt("GRIPPER_CALIB", "GRIPPER_RIGHT_CALIB", "GRIPPER_LEFT_CALIB")
    if calib:
        argv += ["--calib", calib]
    return ProcessSpec(
        name=proc_name,
        argv=tuple(argv),
        cwd=_str(env, "GRIPPER_SERVER_CWD", "") or None,
        env=_gripper_child_env(env, side=side_tag),
        kind=KIND_GRIPPER,
        probe_script=str(follow_dir / DEFAULT_GRIPPER_SCRIPT),
    )


def _gripper_server_specs(
    env: dict[str, str], cfg: Config, follow_dir: Path | None
) -> dict[str, ProcessSpec]:
    arms = cfg.resolved_arms()
    if not cfg.is_dual:
        spec = _build_single_gripper_spec(
            env, cfg, arms[0], follow_dir, custom_key="GRIPPER_SERVER_CMD"
        )
        return {spec.name: spec} if spec is not None else {}

    # 双臂构型：GRIPPER_SERVER_CMD= 显式留空且没配左右独立命令时，整体关闭托管
    has_side_cmd = (
        env.get("GRIPPER_SERVER_LEFT_CMD") is not None
        or env.get("GRIPPER_SERVER_RIGHT_CMD") is not None
    )
    if (
        env.get("GRIPPER_SERVER_CMD") is not None
        and not _split_cmd(env.get("GRIPPER_SERVER_CMD"))
        and not has_side_cmd
    ):
        return {}

    out: dict[str, ProcessSpec] = {}
    for arm in arms:
        side_key = (
            "GRIPPER_SERVER_LEFT_CMD"
            if arm.side == "left"
            else "GRIPPER_SERVER_RIGHT_CMD"
        )
        if env.get(side_key) is not None:
            key = side_key
        elif arm.side == "left" and _split_cmd(env.get("GRIPPER_SERVER_CMD")):
            key = "GRIPPER_SERVER_CMD"
        else:
            key = side_key
        spec = _build_single_gripper_spec(
            env, cfg, arm, follow_dir, custom_key=key
        )
        if spec is not None:
            out[spec.name] = spec
    return out


def _child_env(env: dict[str, str]) -> dict[str, str]:
    """透传给受管进程的额外环境变量（PYTHONPATH 之类）。

    上游自己拼环境（conda / ROS2 / litearm SDK），所以这里默认什么都不加；
    留着是为了 `TELEOP_PYTHONPATH` 这类逃生口，以及少见的就地调试。
    """
    parts: list[str] = []
    for key in ("PYTHONPATH", "TELEOP_PYTHONPATH"):
        value = (env.get(key) or "").strip()
        if value:
            parts.append(value)
    out: dict[str, str] = {}
    if parts:
        out["PYTHONPATH"] = os.pathsep.join(parts)
    return out


def _follow_mode(env: dict[str, str]) -> str:
    mode = _str(env, "FOLLOW_SERVER_MODE", "stm32").strip().lower()
    return mode if mode in FOLLOW_LAUNCHERS else "stm32"


def _arm_host(env: dict[str, str], follow_endpoint: str) -> str:
    """真机 follow_server 的地址。空串 = 只跑仿真。

    三种写法，优先级从高到低：

    * `TELEOP_REAL=1/0` —— 配置面板写的就是它（`machine.real`）。`1` 接到本服务的
      follow_server，`0` 只跑仿真；
    * `TELEOP_ARM_HOST=<host:port>` —— 老写法；显式留空（`TELEOP_ARM_HOST=`）
      表示只跑仿真（这是**缺席会变危险**的那类键，见 LEGACY_ENV_PREFIX）；
    * 都没写 = 默认接本服务的 follow_server。
    """
    if "TELEOP_REAL" in env:
        return follow_endpoint if _bool(env, "TELEOP_REAL", True) else ""
    if "TELEOP_ARM_HOST" in env:
        return (env.get("TELEOP_ARM_HOST") or "").strip()
    return follow_endpoint


def _viewer(env: dict[str, str]) -> str:
    viewer = _str(env, "TELEOP_VIEWER", "gui")
    return viewer if viewer in ("gui", "rviz") else "gui"


#: `teleop.start` 按次覆盖 `--viewer` 的允许值。`none` = 无窗口（pybullet DIRECT，
#: 也不起 RViz2）—— 调用方自己已有视图时才用（Studio 的 3D 预览就是）。部署配置
#: `TELEOP_VIEWER` 仍只认 gui/rviz：无头是**这次会话**的选择，不是这台机器的事实。
VIEWERS = ("gui", "rviz", "none")


def replace_viewer(argv: tuple[str, ...], viewer: str) -> tuple[str, ...]:
    """返回把 `--viewer` 的值换掉的 argv；没有这个参数就原样返回。

    只换值、不追加：自定义 `TELEOP_CMD` 认不认 `--viewer` 是操作员的事，替它加一个
    不认识的参数只会把"进程起不来"变成更难查的错。
    """
    args = list(argv)
    for index, token in enumerate(args):
        if token == "--viewer" and index + 1 < len(args):
            args[index + 1] = viewer
            break
        if token.startswith("--viewer="):
            args[index] = f"--viewer={viewer}"
            break
    return tuple(args)


def option_value(argv: tuple[str, ...], flag: str) -> str | None:
    """读取 argv 中 `--flag 值` 或 `--flag=值` 的最后一个有效取值；不存在返回 None。"""
    found: str | None = None
    for index, token in enumerate(argv):
        if token == flag and index + 1 < len(argv):
            candidate = argv[index + 1]
            if not candidate.startswith("--"):
                found = candidate
        elif token.startswith(flag + "="):
            found = token.split("=", 1)[1]
    return found


def with_teleop_telemetry(
    spec: ProcessSpec, endpoint: str
) -> tuple[tuple[str, ...], dict[str, str], str]:
    """为单次录制会话注入 teleop 侧本地 TCP 遥测参数（不修改配置原件）。

    返回 `(argv, env_overrides, effective_endpoint)`：
    * 若命令行已显式带 `--joint-tcp`，直接沿用该地址；
    * 标准托管 teleop（`KIND_TELEOP`）追加 `--joint-telemetry --joint-tcp <endpoint>`
      （并移除可能存在的 `--no-joint-telemetry`），覆盖 yaml 而不必手改配置文件；
    * 自定义命令（`KIND_CUSTOM`）不擅自追加未知 flag，仅通过环境变量告知端点。
    """
    existing = option_value(spec.argv, "--joint-tcp")
    if existing:
        return spec.argv, {}, existing
    if spec.kind == KIND_TELEOP:
        args = [tok for tok in spec.argv if tok != "--no-joint-telemetry"]
        if "--joint-telemetry" not in args:
            args.append("--joint-telemetry")
        args += ["--joint-tcp", endpoint]
        return tuple(args), {}, endpoint
    return spec.argv, {"LITEARM_TELEMETRY_TCP": endpoint}, endpoint


def with_follow_telemetry(
    spec: ProcessSpec,
    endpoint: str,
    *,
    arm_side: str = "",
    arm_id: str = "",
) -> tuple[tuple[str, ...], dict[str, str], str]:
    """为单次录制会话注入 follow_server 侧本地 TCP 遥测参数（不修改配置原件）。"""
    existing = option_value(spec.argv, "--telemetry-tcp")
    if existing:
        return spec.argv, {}, existing
    if spec.kind in (KIND_FOLLOW_STM32, KIND_FOLLOW_SDK):
        args = [tok for tok in spec.argv if tok != "--no-telemetry"]
        args += ["--telemetry-tcp", endpoint]
        if arm_side in ("left", "right") and option_value(spec.argv, "--arm") is None:
            args += ["--arm", arm_side]
        if arm_id and option_value(spec.argv, "--arm-id") is None:
            args += ["--arm-id", arm_id]
        return tuple(args), {}, endpoint
    return spec.argv, {"LITEARM_TELEMETRY_TCP": endpoint}, endpoint


def build_recorder_spec(
    cfg: Config,
    out_path: Path,
    endpoints: tuple[str, ...],
) -> ProcessSpec | None:
    """构造单次 VR 会话的关节遥测录制受管进程。"""
    if cfg.recorder_cmd:
        args = list(cfg.recorder_cmd)
        if option_value(tuple(args), "--out") is None:
            args += ["--out", str(out_path)]
        if option_value(tuple(args), "--tcp") is None:
            for ep in endpoints:
                args += ["--tcp", ep]
        return ProcessSpec(
            name=RECORDER_PROCESS,
            argv=tuple(args),
            env={
                "LITEARM_RECORD_OUT": str(out_path),
                "LITEARM_RECORD_ENDPOINTS": ",".join(endpoints),
            },
            kind=KIND_CUSTOM,
        )

    teleop_repo = (
        Path(cfg.teleop_repo)
        if cfg.teleop_repo
        else ((cfg.repo_root / TELEOP_DIR) if cfg.repo_root is not None else None)
    )
    if teleop_repo is None:
        return None
    script = teleop_repo / TELEOP_RECORDER_SCRIPT
    argv = [
        sys.executable,
        str(script),
        "record",
        "--no-zenoh",
        "--out",
        str(out_path),
    ]
    for ep in endpoints:
        argv += ["--tcp", ep]
    return ProcessSpec(
        name=RECORDER_PROCESS,
        argv=tuple(argv),
        env=_child_env(cfg.base_env or {}),
        kind=KIND_RECORDER,
        probe_script=str(script),
    )


def _split_cmd(value: str | None) -> list[str] | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return shlex.split(text)
    except ValueError:
        return None


_ZENOH_MODES = ("peer", "client", "router")


def _zenoh_mode(env: dict[str, str]) -> str:
    """zenoh 会话模式。认不出来就用 peer —— 那是本服务唯一说得通的一种：

    peer 既连出去又让人连进来（teleop 与同机的 ctl 都靠它）；client 只能连出去，
    会把"等对端连进来"这条路掐掉。
    """
    mode = _str(env, "ZENOH_MODE", "peer").strip().lower()
    return mode if mode in _ZENOH_MODES else "peer"


def _endpoints(env: dict[str, str], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """逗号分隔的端点表。

    **显式留空（变量在、内容为空）= 空表**，不是"用默认值" —— 与 `*_CMD` 那套语义
    一致：留空是一个决定，不是没配置。所以要"不听任何端口"就写 `X=`。
    """
    if key not in env:
        return default
    raw = (env.get(key) or "").strip()
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _str(env: dict[str, str], key: str, default: str) -> str:
    value = env.get(key)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _int(env: dict[str, str], key: str, default: int) -> int:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float(env: dict[str, str], key: str, default: float) -> float:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _bool(env: dict[str, str], key: str, default: bool) -> bool:
    raw = (env.get(key) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "y", "on"):
        return True
    if raw in ("0", "false", "no", "n", "off"):
        return False
    return default


def _opt_bool(env: dict[str, str], key: str) -> bool | None:
    raw = (env.get(key) or "").strip().lower()
    if not raw:
        return None
    if raw in ("1", "true", "yes", "y", "on"):
        return True
    if raw in ("0", "false", "no", "n", "off"):
        return False
    return None


def _opt_path(value: str | None) -> Path | None:
    text = (value or "").strip()
    return Path(text) if text else None


def _opt_expanded_path(value: str | None) -> Path | None:
    text = (value or "").strip()
    return Path(os.path.expanduser(text)) if text else None
