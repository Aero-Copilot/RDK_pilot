"""飞控抽象：状态、设定点、接口。执行层只依赖这里，不感知 MAVLink。

飞控侧一律是 PX4 本地 NED（N 北 / E 东 / D 下，偏航自北顺时针为正，单位 m、deg）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class FcMode(str, Enum):
    UNKNOWN = "UNKNOWN"
    MANUAL = "MANUAL"
    ALTCTL = "ALTCTL"
    POSCTL = "POSCTL"
    AUTO = "AUTO"
    ACRO = "ACRO"
    STABILIZED = "STABILIZED"
    OFFBOARD = "OFFBOARD"
    OTHER = "OTHER"


@dataclass
class FcState:
    connected: bool = False
    mode: FcMode = FcMode.UNKNOWN
    armed: bool = False
    n: float = 0.0
    e: float = 0.0
    d: float = 0.0
    vn: float = 0.0
    ve: float = 0.0
    vd: float = 0.0
    yaw_deg: float = 0.0
    battery_pct: Optional[float] = None  # None = 飞控未给出
    landed: Optional[bool] = None  # None = 飞控未给出（EXTENDED_SYS_STATE 未收到）
    pos_age_s: float = float("inf")  # 距上一次位置更新的时长

    def fresh(self, timeout_s: float) -> bool:
        return self.connected and self.pos_age_s <= timeout_s


@dataclass(frozen=True)
class Command:
    """设定点。kind="pos"：(a,b,c)=位置，yaw_deg 为绝对偏航；
    kind="vel"：(a,b,c)=速度，yaw_rate_dps 为偏航角速度。
    坐标系由使用方约定：控制器给任务系（x 前 / y 左 / z 上），送飞控前换成 NED。"""

    kind: str
    a: float
    b: float
    c: float
    yaw_deg: float = 0.0
    yaw_rate_dps: float = 0.0

    @staticmethod
    def position(x: float, y: float, z: float, yaw_deg: float) -> "Command":
        return Command("pos", x, y, z, yaw_deg=yaw_deg)

    @staticmethod
    def velocity(vx: float, vy: float, vz: float, yaw_rate_dps: float = 0.0) -> "Command":
        return Command("vel", vx, vy, vz, yaw_rate_dps=yaw_rate_dps)


class FlightController:
    """飞控接口。get_state 必须返回快照，且可被多线程调用。"""

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def get_state(self) -> FcState:
        raise NotImplementedError

    def send_setpoint(self, cmd: Command) -> None:
        """cmd 已是 NED：pos → (n,e,d)；vel → (vn,ve,vd)。"""
        raise NotImplementedError

    def disarm(self) -> bool:
        """请求停桨（非强制）。返回是否已发出。"""
        raise NotImplementedError
