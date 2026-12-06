"""坐标系与角度工具。

任务系（契约 §2.3 所称 ENU）：原点 = 起飞点，x 轴 = 起飞时机头方向，
x 前 / y 左 / z 上，偏航角右偏为正。PX4 本地系是 NED。两者之间是一次平移、
一次绕垂直轴旋转和一次镜像；下面的 2×2 矩阵 [[c, s], [s, -c]] 是对合的（自己是自己的逆），
所以正反变换共用同一个函数。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Tuple

from .fc_base import Command, FcState


def wrap_deg(angle: float) -> float:
    """折到 (-180, 180]。"""
    angle = math.fmod(angle, 360.0)
    if angle > 180.0:
        angle -= 360.0
    elif angle <= -180.0:
        angle += 360.0
    return angle


def clip(value: float, limit: float) -> float:
    return max(-limit, min(limit, value))


def forward_vec(yaw_deg: float) -> Tuple[float, float]:
    """任务系下，偏航 yaw 时机头指向的单位向量（右偏为正 → y 变负）。"""
    r = math.radians(yaw_deg)
    return math.cos(r), -math.sin(r)


def left_vec(yaw_deg: float) -> Tuple[float, float]:
    r = math.radians(yaw_deg)
    return math.sin(r), math.cos(r)


def body_to_frame(forward: float, left: float, yaw_deg: float) -> Tuple[float, float]:
    """机体系（前、左）分量 → 任务系 (x, y)。"""
    fx, fy = forward_vec(yaw_deg)
    lx, ly = left_vec(yaw_deg)
    return forward * fx + left * lx, forward * fy + left * ly


@dataclass(frozen=True)
class FrameAnchor:
    n0: float = 0.0
    e0: float = 0.0
    d0: float = 0.0
    yaw0_deg: float = 0.0

    @staticmethod
    def from_state(state: FcState) -> "FrameAnchor":
        return FrameAnchor(state.n, state.e, state.d, state.yaw_deg)

    def _rot(self, a: float, b: float) -> Tuple[float, float]:
        r = math.radians(self.yaw0_deg)
        c, s = math.cos(r), math.sin(r)
        return a * c + b * s, a * s - b * c

    def pos_from_ned(self, n: float, e: float, d: float) -> Tuple[float, float, float]:
        x, y = self._rot(n - self.n0, e - self.e0)
        return x, y, -(d - self.d0)

    def vel_from_ned(self, vn: float, ve: float, vd: float) -> Tuple[float, float, float]:
        x, y = self._rot(vn, ve)
        return x, y, -vd

    def yaw_from_ned(self, yaw_deg: float) -> float:
        return wrap_deg(yaw_deg - self.yaw0_deg)

    def pos_to_ned(self, x: float, y: float, z: float) -> Tuple[float, float, float]:
        n, e = self._rot(x, y)
        return n + self.n0, e + self.e0, self.d0 - z

    def vel_to_ned(self, vx: float, vy: float, vz: float) -> Tuple[float, float, float]:
        n, e = self._rot(vx, vy)
        return n, e, -vz

    def yaw_to_ned(self, yaw_deg: float) -> float:
        return wrap_deg(yaw_deg + self.yaw0_deg)

    def command_to_ned(self, cmd: Command) -> Command:
        if cmd.kind == "pos":
            n, e, d = self.pos_to_ned(cmd.a, cmd.b, cmd.c)
            return Command.position(n, e, d, self.yaw_to_ned(cmd.yaw_deg))
        n, e, d = self.vel_to_ned(cmd.a, cmd.b, cmd.c)
        return Command.velocity(n, e, d, cmd.yaw_rate_dps)
