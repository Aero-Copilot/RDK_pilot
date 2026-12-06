"""pymavlink 飞控适配层：把 FlightController 抽象落到 PX4（MAVLink）。

- 状态：HEARTBEAT（模式/解锁）、LOCAL_POSITION_NED（位置/速度）、ATTITUDE（偏航）、
  EXTENDED_SYS_STATE（landed）、SYS_STATUS/BATTERY_STATUS（电量）。
- 控制：SET_POSITION_TARGET_LOCAL_NED，统一 PX4 本地 NED（n 北 / e 东 / d 下，yaw 自北顺时针）。
- 不主动切模式、不主动解锁：模式切换权在遥控（见 rc_gate.py），本层只发设定点与停桨请求。

依赖 pymavlink（`pip install pymavlink`）。延迟导入：未安装时构造即报清晰错误。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Optional

from .fc_base import Command, FcMode, FcState, FlightController
from .frames import wrap_deg
from .px4_modes import (
    MASK_POS_YAW,
    MASK_VEL_YAWRATE,
    MAV_FRAME_LOCAL_NED,
    decode_px4_mode,
    is_armed,
)

logger = logging.getLogger("air.mavlink")

MAV_LANDED_STATE_ON_GROUND = 1
MAV_DATA_STREAM_ALL = 0


class PymavlinkFc(FlightController):
    def __init__(
        self,
        connection: str = "udpin:0.0.0.0:14540",
        baud: int = 921600,
        source_system: int = 1,
        source_component: int = 191,
        stream_rate_hz: int = 20,
    ) -> None:
        self.connection = connection
        self.baud = baud
        self.source_system = source_system
        self.source_component = source_component
        self.stream_rate_hz = stream_rate_hz

        self._mav = None
        self._conn_lock = threading.Lock()
        self._state_lock = threading.Lock()
        # 空闲流线程、任务线程与接收线程（心跳/数据流请求）会并发写串口，
        # MAVLink 帧必须串行化，否则可能交错写坏。
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False

        self._state = FcState()
        self._last_pos_t: Optional[float] = None
        self._last_hb_t: Optional[float] = None
        self._target_sys = 1
        self._target_comp = 1
        self._streams_requested = False
        self._mode_logged: Optional[FcMode] = None
        self._last_actuator_log = 0.0

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._started:
            return
        try:
            from pymavlink import mavutil
        except ImportError as exc:  # pragma: no cover - 环境问题
            raise RuntimeError(
                "未安装 pymavlink：请先 `pip3 install pymavlink`（RDK 上可用 apt/pip 安装）"
            ) from exc
        self._mavutil = mavutil
        mav = mavutil.mavlink_connection(
            self.connection,
            baud=self.baud,
            source_system=self.source_system,
            source_component=self.source_component,
        )
        with self._conn_lock:
            self._mav = mav
        self._started = True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="air-mavlink", daemon=True)
        self._thread.start()
        logger.info("MAVLink 已连接：%s", self.connection)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        with self._conn_lock:
            mav = self._mav
            self._mav = None
        if mav is not None:
            try:
                mav.close()
            except Exception:
                pass
        self._started = False
        logger.info("MAVLink 已断开")

    # ---------- 接口实现 ----------

    def get_state(self) -> FcState:
        with self._state_lock:
            st = FcState(**self._state.__dict__)
        if self._last_pos_t is not None:
            st.pos_age_s = time.monotonic() - self._last_pos_t
        else:
            st.pos_age_s = float("inf")
        if self._last_hb_t is None or time.monotonic() - self._last_hb_t > 2.0:
            st.connected = False
        return st

    def send_setpoint(self, cmd: Command) -> None:
        with self._conn_lock:
            mav = self._mav
        if mav is None:
            return
        try:
            with self._send_lock:
                if cmd.kind == "pos":
                    mav.mav.set_position_target_local_ned_send(
                        0,  # time_boot_ms 由飞控忽略
                        self._target_sys,
                        self._target_comp,
                        MAV_FRAME_LOCAL_NED,
                        MASK_POS_YAW,
                        float(cmd.a), float(cmd.b), float(cmd.c),  # NED 位置
                        0.0, 0.0, 0.0,
                        0.0, 0.0, 0.0,
                        math.radians(float(cmd.yaw_deg)), 0.0,
                    )
                else:
                    mav.mav.set_position_target_local_ned_send(
                        0,
                        self._target_sys,
                        self._target_comp,
                        MAV_FRAME_LOCAL_NED,
                        MASK_VEL_YAWRATE,
                        0.0, 0.0, 0.0,
                        float(cmd.a), float(cmd.b), float(cmd.c),  # NED 速度
                        0.0, 0.0, 0.0,
                        0.0, math.radians(float(cmd.yaw_rate_dps)),
                    )
        except Exception as exc:
            logger.warning("发送设定点失败：%s", exc)

    def disarm(self) -> bool:
        with self._conn_lock:
            mav = self._mav
        if mav is None:
            return False
        try:
            with self._send_lock:
                mav.mav.command_long_send(
                    self._target_sys,
                    self._target_comp,
                    self._mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                    0,
                    0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,  # param1=0 停桨
                )
            logger.info("已发送 disarm 请求")
            return True
        except Exception as exc:
            logger.warning("发送 disarm 失败：%s", exc)
            return False

    # ---------- 接收循环 ----------

    def _loop(self) -> None:
        util = self._mavutil
        last_hb_send = 0.0
        while not self._stop.is_set():
            with self._conn_lock:
                mav = self._mav
            if mav is None:
                break
            try:
                msg = mav.recv_match(blocking=True, timeout=0.5)
            except Exception as exc:
                logger.warning("MAVLink 接收异常：%s", exc)
                time.sleep(0.5)
                continue
            if msg is None:
                continue

            # 单条消息解析失败不能杀掉接收线程，否则状态与设定点全断
            try:
                self._handle_message(mav, msg, util)
            except Exception as exc:
                logger.warning("处理 MAVLink %s 失败：%s", msg.get_type(), exc)

            # GCS 心跳 1 Hz，维持链路
            now = time.monotonic()
            if now - last_hb_send >= 1.0:
                try:
                    with self._send_lock:
                        mav.mav.heartbeat_send(
                            util.mavlink.MAV_TYPE_GCS,
                            util.mavlink.MAV_AUTOPILOT_INVALID,
                            0, 0, 0,
                        )
                except Exception:
                    pass
                last_hb_send = now

    def _handle_message(self, mav, msg, util) -> None:
        mtype = msg.get_type()
        if mtype == "HEARTBEAT":
            if msg.get_srcSystem() in (0, self.source_system) and msg.type == util.mavlink.MAV_TYPE_GCS:
                return  # 忽略自己发出的 GCS 心跳
            self._target_sys = msg.get_srcSystem()
            self._target_comp = msg.get_srcComponent()
            self._last_hb_t = time.monotonic()
            mode = decode_px4_mode(msg.autopilot, msg.base_mode, msg.custom_mode)
            armed = is_armed(msg.base_mode)
            with self._state_lock:
                self._state.connected = True
                self._state.mode = mode
                self._state.armed = armed
            if mode is not self._mode_logged:
                logger.info("PX4 模式：%s -> %s（armed=%s）",
                            self._mode_logged.value if self._mode_logged else "?",
                            mode.value, armed)
                self._mode_logged = mode
            if not self._streams_requested:
                self._request_streams(mav)
                self._streams_requested = True
        elif mtype == "STATUSTEXT":
            # PX4 的模式拒绝/失效保护原因多从这里给出
            severity = int(getattr(msg, "severity", 6))
            text = str(getattr(msg, "text", ""))
            level = logging.WARNING if severity <= 4 else logging.INFO
            logger.log(level, "PX4 STATUSTEXT[%d]: %s", severity, text)
        elif mtype == "ACTUATOR_OUTPUT_STATUS":
            now = time.monotonic()
            if now - self._last_actuator_log >= 1.0:
                self._last_actuator_log = now
                outputs = list(getattr(msg, "actuator", []))[:6]
                logger.debug("ACTUATOR outputs=%s", [round(v, 3) for v in outputs])
        elif mtype == "LOCAL_POSITION_NED":
            self._last_pos_t = time.monotonic()
            with self._state_lock:
                self._state.n = float(msg.x)
                self._state.e = float(msg.y)
                self._state.d = float(msg.z)
                self._state.vn = float(msg.vx)
                self._state.ve = float(msg.vy)
                self._state.vd = float(msg.vz)
        elif mtype == "ATTITUDE":
            with self._state_lock:
                self._state.yaw_deg = wrap_deg(math.degrees(float(msg.yaw)))
        elif mtype == "EXTENDED_SYS_STATE":
            landed = getattr(msg, "landed_state", None) == MAV_LANDED_STATE_ON_GROUND
            with self._state_lock:
                self._state.landed = bool(landed)
        elif mtype == "SYS_STATUS":
            pct = getattr(msg, "battery_remaining", -1)
            if isinstance(pct, (int, float)) and 0 <= pct <= 100:
                with self._state_lock:
                    self._state.battery_pct = float(pct)
        elif mtype == "BATTERY_STATUS":
            pct = getattr(msg, "battery_remaining", -1)
            if isinstance(pct, (int, float)) and 0 <= pct <= 100:
                with self._state_lock:
                    self._state.battery_pct = float(pct)

    def _request_streams(self, mav) -> None:
        try:
            with self._send_lock:
                mav.mav.request_data_stream_send(
                    self._target_sys,
                    self._target_comp,
                    MAV_DATA_STREAM_ALL,
                    self.stream_rate_hz,
                    1,
                )
                # ACTUATOR_OUTPUT_STATUS 与姿态/位置间隔：诊断"有设定点但电机不动"
                for msgid, interval_us in ((375, 200000), (30, 100000), (32, 100000), (245, 1000000)):
                    mav.mav.command_long_send(
                        self._target_sys, self._target_comp,
                        self._mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
                        0, float(msgid), float(interval_us), 0, 0, 0, 0, 0,
                    )
            logger.info("已请求数据流 %d Hz（含 ACTUATOR_OUTPUT_STATUS）", self.stream_rate_hz)
        except Exception as exc:
            logger.warning("请求数据流失败：%s", exc)


class NullFc(FlightController):
    """无飞控调试：链路/协议联调时使用，永远“未连接”，执行器会拒绝任务。"""

    def get_state(self) -> FcState:
        return FcState(connected=False, mode=FcMode.UNKNOWN)

    def send_setpoint(self, cmd: Command) -> None:
        logger.debug("NullFc 忽略设定点：%s", cmd)

    def disarm(self) -> bool:
        return False