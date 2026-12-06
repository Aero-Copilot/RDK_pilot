"""无飞控演示用的模拟 PX4：简单运动学模型 + 可模拟遥控拨杆。

用途：没有飞控/机架时，在笔记本或 RDK 上演示完整链路
（地面站 client → Air server → 设定点 → 状态上报）。

与真机的边界：
- 只在 armed 且 OFFBOARD 时跟随设定点，其余状态悬停——复现"遥控拨出 OFFBOARD 即失权"；
- 不模拟姿态动力学、风扰、视觉；数值只用于演示与联调协议。
"""

from __future__ import annotations

import math
import threading
import time
from typing import Optional

from .fc_base import Command, FcMode, FcState, FlightController
from .frames import clip, wrap_deg


class SimFc(FlightController):
    def __init__(
        self,
        mode: FcMode = FcMode.POSCTL,
        armed: bool = False,
        battery: float = 95.0,
        rate_hz: float = 50.0,
    ) -> None:
        self._lock = threading.Lock()
        self._mode = mode
        self._armed = armed
        self._battery = float(battery)
        self._rate = max(10.0, float(rate_hz))
        self._n = self._e = 0.0
        self._d = 0.0
        self._vn = self._ve = self._vd = 0.0
        self._yaw = 0.0
        self._cmd: Optional[Command] = None
        self._last_t = time.monotonic()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="air-sim-fc", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ---------- 遥控模拟 ----------

    def set_mode(self, mode: FcMode) -> None:
        with self._lock:
            self._mode = mode

    def arm(self) -> None:
        with self._lock:
            self._armed = True

    def print_status(self) -> str:
        with self._lock:
            return "mode=%s armed=%s n=%.2f e=%.2f z=%.2f yaw=%.1f batt=%.0f%%" % (
                self._mode.value, self._armed, self._n, self._e, -self._d,
                wrap_deg(self._yaw), self._battery,
            )

    # ---------- FlightController ----------

    def get_state(self) -> FcState:
        with self._lock:
            landed = self._d >= -0.05 and abs(self._vd) < 0.1
            return FcState(
                connected=True, mode=self._mode, armed=self._armed,
                n=self._n, e=self._e, d=self._d,
                vn=self._vn, ve=self._ve, vd=self._vd,
                yaw_deg=wrap_deg(self._yaw), battery_pct=self._battery,
                landed=landed, pos_age_s=time.monotonic() - self._last_t,
            )

    def send_setpoint(self, cmd: Command) -> None:
        with self._lock:
            self._cmd = cmd

    def disarm(self) -> bool:
        with self._lock:
            self._armed = False
        return True

    # ---------- 积分 ----------

    def _loop(self) -> None:
        dt = 1.0 / self._rate
        while not self._stop.is_set():
            with self._lock:
                self._integrate(dt)
                self._last_t = time.monotonic()
            self._stop.wait(dt)

    def _integrate(self, dt: float) -> None:
        can_fly = self._armed and self._mode is FcMode.OFFBOARD and self._cmd is not None
        if not can_fly:
            self._vn = self._ve = self._vd = 0.0
            return

        cmd = self._cmd
        if cmd.kind == "pos":
            vn, ve, vd = clip(cmd.a - self._n, 2.0), clip(cmd.b - self._e, 2.0), clip(cmd.c - self._d, 1.0)
            yaw_rate = clip(3.0 * wrap_deg(cmd.yaw_deg - self._yaw), 120.0)
        else:
            vn, ve, vd = clip(cmd.a, 2.0), clip(cmd.b, 2.0), clip(cmd.c, 1.0)
            yaw_rate = clip(cmd.yaw_rate_dps, 120.0)

        alpha = min(1.0, dt / 0.15)  # 一阶速度响应
        self._vn += (vn - self._vn) * alpha
        self._ve += (ve - self._ve) * alpha
        self._vd += (vd - self._vd) * alpha
        self._n += self._vn * dt
        self._e += self._ve * dt
        self._d += self._vd * dt
        self._yaw = wrap_deg(self._yaw + yaw_rate * dt)

        if self._d > -0.03:  # 地面：不能穿地
            self._d = -0.03
            if self._vd > 0:
                self._vd = 0.0

    # ---------- 演示辅助 ----------

    def place(self, n: float = 0.0, e: float = 0.0, z: float = 0.0, yaw: float = 0.0) -> None:
        """把模拟机放到指定位置（演示中途起飞/降落时用）。"""
        with self._lock:
            self._n, self._e, self._d = n, e, -abs(z)
            self._yaw = wrap_deg(yaw)
            self._vn = self._ve = self._vd = 0.0


def yaw_from_heading(dx: float, dy: float) -> float:
    """任务系 (x 前 / y 左) 方向 → 右偏为正的偏航角。"""
    return math.degrees(math.atan2(-dy, dx))
