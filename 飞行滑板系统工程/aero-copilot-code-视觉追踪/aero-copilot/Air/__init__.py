"""Air：机载 RDK 控飞端 —— 接地面 task、校验 ack、驱动 PX4、上报 status。

遥控切换模型是本包的安全前提：机载不切模式、不解锁，
只有遥控把飞控拨到 OFFBOARD 后，地面任务才会被接受与执行（见 rc_gate.py）。

模块：
- link.OnboardLink      TCP server 链路（NDJSON、心跳、断链）
- executor.MissionExecutor  任务准入/去重/执行/status
- mavlink_fc.PymavlinkFc    pymavlink → PX4 适配（另有 NullFc 联调用）
- fc_base / frames / px4_modes / rc_gate / pose_store / config  底层
"""

from .config import OnboardConfig, apply_overrides
from .fc_base import Command, FcMode, FcState, FlightController
from .link import OnboardLink
from .mavlink_fc import NullFc, PymavlinkFc
from .executor import MissionExecutor
from .pose_store import PoseStore
from .sim_fc import SimFc

__all__ = [
    "OnboardConfig",
    "apply_overrides",
    "Command",
    "FcMode",
    "FcState",
    "FlightController",
    "OnboardLink",
    "MissionExecutor",
    "PymavlinkFc",
    "NullFc",
    "PoseStore",
    "SimFc",
]
