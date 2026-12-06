"""机载任务执行器：task → PX4 设定点 → status 上报。

职责边界（适配地面端 ground_station 已定协议）：
- 接单校验：MissionTask.from_payload/validate 等价校验 → ack 4001/4002；
  正忙 4003；电量 4004；遥控未在 OFFBOARD 时拒绝（4003 + reason，模式切换权在遥控）。
- 去重：同一 (task_id, seq) 只补发 ack，不重复执行（契约 §5）。
- 执行：TAKEOFF / TURN / BACK / LAND（四相位）/ FOLLOW，控制环 20 Hz 发设定点，
  status 5 Hz（200 ms），终态只发一次（契约 §2.3/§5/§6.2）。
- 位姿：status.pose 用任务系（相对起飞点 ENU，x 前 / y 左 / z 上），由 FrameAnchor 从
  PX4 NED 换算；distance/yaw_error 仅在 LAND/FOLLOW 有目标时有效，否则 -1 / 0。
- 异常：飞控数据失联、遥控拨出 OFFBOARD、链路断开（3 s 无消息）→ 中止任务并悬停。

本模块不依赖 pymavlink，只依赖 Air.fc_base.FlightController 抽象，便于单测。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Callable, Dict, Optional, Tuple

from ground_station.models import (
    AckCode,
    ErrorCode,
    InvalidParams,
    LandingPhase,
    Message,
    MissionTask,
    TaskState,
    TaskType,
    UnsupportedTaskType,
    now_ms,
)

from .config import OnboardConfig
from .fc_base import Command, FcState, FlightController
from .frames import FrameAnchor, clip, forward_vec, wrap_deg
from .pose_store import PoseStore, TargetPose
from .rc_gate import RcGate

logger = logging.getLogger("air.executor")



class TaskAbort(Exception):
    def __init__(self, code: int, detail: str) -> None:
        super().__init__(detail)
        self.code = int(code)
        self.detail = detail


class MissionExecutor:
    def __init__(
        self,
        fc: FlightController,
        link,
        cfg: Optional[OnboardConfig] = None,
        pose_store: Optional[PoseStore] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.fc = fc
        self.link = link
        self.cfg = cfg or OnboardConfig()
        self.poses = pose_store
        self._clock = clock
        self._gate = RcGate(self.cfg.offboard_debounce_s, self.cfg.fc_timeout_s)

        self._lock = threading.Lock()
        self._task: Optional[MissionTask] = None
        self._anchor = FrameAnchor()
        self._anchor_ready = False
        self._abort: Optional[str] = None
        self._seen_acks: Dict[Tuple[int, int], Tuple[bool, int, str]] = {}
        self._distance = -1.0
        self._yaw_error = 0.0
        self._phase: Optional[LandingPhase] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()
        self._ticker: Optional[threading.Thread] = None
        self._streamer: Optional[threading.Thread] = None

    # ---------- 对外 ----------

    def handle_task(self, message: Message) -> None:
        """链路线程调用：接单校验 → ack → 起执行线程。"""
        key = (message.task_id, message.seq)
        cached = self._seen_acks.get(key)
        if cached is not None:
            # 契约 §5：重复 (task_id, seq) 只补发 ack，不重复执行
            accepted, code, reason = cached
            self.link.send_ack(message.task_id, message.seq, accepted, code, reason)
            logger.info("重复任务 task_id=%s seq=%s，仅补发 ack", message.task_id, message.seq)
            return

        with self._lock:
            busy = self._task is not None
        if busy:
            self._ack(message, False, int(AckCode.BUSY), "busy")
            return

        try:
            task = MissionTask.from_payload(message.task_id, message.payload)
        except UnsupportedTaskType as exc:
            self._ack(message, False, int(AckCode.UNSUPPORTED), str(exc))
            return
        except InvalidParams as exc:
            self._ack(message, False, int(AckCode.BAD_PARAMS), str(exc))
            return
        ok, reason = task.validate()
        if not ok:
            self._ack(message, False, int(AckCode.BAD_PARAMS), reason)
            return

        # 电量门限（README：>25% 才放飞；电量未知时拒飞）
        st = self.fc.get_state()
        if self.cfg.require_battery:
            if st.battery_pct is None:
                self._ack(message, False, int(AckCode.LOW_BATTERY), "battery unknown")
                return
            if st.battery_pct < self.cfg.min_battery_pct:
                self._ack(message, False, int(AckCode.LOW_BATTERY), "battery %.1f%% < %.0f%%" % (
                    st.battery_pct, self.cfg.min_battery_pct))
                return

        # 遥控门控：只有遥控拨到 OFFBOARD 才放行自主任务（rc_gate）
        gate = self._gate.update(st, self._clock())
        if not gate.ok:
            self._ack(message, False, int(AckCode.BUSY), gate.reason)
            return

        # 机载不解锁：未解锁时任何运动任务都不可能生效，提前拒单，避免 5 s 后才报 5001
        if not st.armed:
            self._ack(message, False, int(AckCode.BUSY), "vehicle not armed (arm on RC first)")
            return

        self._ack(message, True, int(AckCode.OK), "")
        logger.info(
            "接单 task_id=%s type=%s params=%s（armed=%s mode=%s z=%.2f）",
            task.task_id, task.task_type.value, task.params,
            st.armed, st.mode.value, -st.d,
        )
        with self._lock:
            self._task = task
            self._abort = None
        self.link.busy = True
        self._thread = threading.Thread(target=self._execute, args=(task,), name="air-exec", daemon=True)
        self._thread.start()

    # ---------- 生命周期 ----------

    def start(self) -> None:
        """启动门控心跳线程：让 RcGate 的去抖计时始终在走，首个任务不会被误判 debouncing。"""
        if self._ticker is not None:
            return
        self._stop_evt.clear()
        self._ticker = threading.Thread(target=self._tick_loop, name="air-gate", daemon=True)
        self._ticker.start()
        self._streamer = threading.Thread(target=self._stream_loop, name="air-stream", daemon=True)
        self._streamer.start()

    def _tick_loop(self) -> None:
        while not self._stop_evt.is_set():
            self._gate.update(self.fc.get_state(), self._clock())
            self._stop_evt.wait(0.1)

    def _stream_loop(self) -> None:
        """空闲时保持设定点流。

        PX4 只有在已经收到持续（≥2 Hz）的 offboard 设定点流时才允许切入 OFFBOARD——
        否则 QGC/遥控会报 "No offboard signal"。任务执行期间由任务线程负责发流，
        这里只在空闲时补一条零速度保持设定点（无任务时不会与任务设定点混发）。
        """
        interval = 1.0 / max(1.0, self.cfg.control_hz)
        while not self._stop_evt.is_set():
            try:
                with self._lock:
                    busy = self._task is not None
                if not busy:
                    st = self.fc.get_state()
                    if st.connected and st.fresh(self.cfg.fc_timeout_s):
                        self.fc.send_setpoint(Command.velocity(0.0, 0.0, 0.0))
            except Exception:  # 空闲流异常不能打断任务与门控
                logger.exception("空闲设定点流异常")
            self._stop_evt.wait(interval)

    def stop(self) -> None:
        """外部急停（CANCELED 预留）：中止当前任务并以 FAILED/5999 收尾，随后悬停。"""
        self._stop_evt.set()
        with self._lock:
            self._abort = "stopped by ground"

    def on_link_change(self, up: bool) -> None:
        if not up:
            with self._lock:
                if self._task is not None:
                    self._abort = "link lost"

    def is_busy(self) -> bool:
        with self._lock:
            return self._task is not None

    # ---------- ack ----------

    def _ack(self, message: Message, accepted: bool, code: int, reason: str) -> None:
        self._seen_acks[(message.task_id, message.seq)] = (accepted, code, reason)
        if len(self._seen_acks) > 200:
            self._seen_acks.pop(next(iter(self._seen_acks)))
        self.link.send_ack(message.task_id, message.seq, accepted, code, reason)
        if not accepted:
            logger.warning("拒绝 task_id=%s：code=%s %s", message.task_id, code, reason)

    # ---------- 执行 ----------

    def _execute(self, task: MissionTask) -> None:
        try:
            self._emit(task, TaskState.ACCEPTED)
            st = self.fc.get_state()
            if not self._anchor_ready:
                self._anchor = FrameAnchor.from_state(st)
                self._anchor_ready = True
            runner = {
                TaskType.TAKEOFF: self._run_takeoff,
                TaskType.TURN: self._run_turn,
                TaskType.BACK: self._run_back,
                TaskType.LAND: self._run_land,
                TaskType.FOLLOW: self._run_follow,
            }[task.task_type]
            runner(task)
            self._emit(task, TaskState.SUCCEEDED)
            logger.info("task_id=%s 执行成功", task.task_id)
        except TaskAbort as exc:
            self._emit(task, TaskState.FAILED, error_code=exc.code, detail=exc.detail)
            logger.warning("task_id=%s 失败：%s %s", task.task_id, exc.code, exc.detail)
            self._hold()
        except Exception as exc:  # 兜底：执行线程异常也必须给地面一个终态
            logger.exception("task_id=%s 执行异常", task.task_id)
            self._emit(task, TaskState.FAILED, error_code=int(ErrorCode.UNKNOWN), detail=str(exc))
            self._hold()
        finally:
            self.link.busy = False
            with self._lock:
                self._task = None
                self._abort = None

    def _step(self, task: MissionTask, step: Callable[[FcState, float, float], bool],
              budget_s: float, fail_code: int, fail_detail: str) -> None:
        """通用控制环：20 Hz 发设定点 / 5 Hz status / 预算与安全门控。"""
        dt = 1.0 / max(1.0, self.cfg.control_hz)
        start = self._clock()
        last_emit = -float("inf")  # 进入即发一条 RUNNING，之后按 status_period_s（5 Hz）
        while True:
            now = self._clock()
            with self._lock:
                abort = self._abort
            if abort:
                raise TaskAbort(int(ErrorCode.UNKNOWN), abort)
            if budget_s and now - start > budget_s:
                raise TaskAbort(fail_code, fail_detail)

            st = self.fc.get_state()
            if not st.connected:
                raise TaskAbort(int(ErrorCode.UNKNOWN), "FC link lost")
            if not st.fresh(self.cfg.fc_timeout_s):
                raise TaskAbort(int(ErrorCode.UNKNOWN), "FC position data stale")
            gate = self._gate.update(st, now)
            if not gate.ok:
                raise TaskAbort(int(ErrorCode.UNKNOWN), gate.reason)

            done = step(st, now - start, dt)
            self._emit(task, TaskState.RUNNING, st=st)
            if done:
                return
            time.sleep(dt)
            # 状态上报名义 5 Hz：每 200 ms 至少一条
            if self._clock() - last_emit >= self.cfg.status_period_s:
                last_emit = self._clock()

    # ---------- TAKEOFF ----------

    def _run_takeoff(self, task: MissionTask) -> None:
        height = float(task.params["height_m"])
        self._anchor = FrameAnchor.from_state(self.fc.get_state())
        target_z = 0.0
        last_log = -float("inf")

        def step(st: FcState, elapsed: float, dt: float) -> bool:
            nonlocal target_z, last_log
            target_z = min(height, target_z + self.cfg.climb_rate_mps * dt)
            cmd = self._to_ned(Command.position(0.0, 0.0, target_z, 0.0))
            self.fc.send_setpoint(cmd)
            x, y, z = self._anchor.pos_from_ned(st.n, st.e, st.d)
            self._distance, self._yaw_error = -1.0, 0.0
            if elapsed - last_log >= 1.0:
                last_log = elapsed
                logger.debug(
                    "TAKEOFF t=%.1fs 命令NED=(%.2f,%.2f,%.2f) 实际z=%.2f vz=%.2f mode=%s armed=%s landed=%s",
                    elapsed, cmd.a, cmd.b, cmd.c, z, st.vd, st.mode.value, st.armed, st.landed,
                )
            if elapsed >= self.cfg.liftoff_check_s and z < 0.1:
                raise TaskAbort(
                    int(ErrorCode.TAKEOFF_FAILED),
                    "no liftoff after %.0fs (armed=%s mode=%s z=%.2f)"
                    % (elapsed, st.armed, st.mode.value, z),
                )
            return abs(z - height) < 0.10 and target_z >= height

        self._step(task, step, self.cfg.takeoff_budget_s,
                   int(ErrorCode.TAKEOFF_FAILED), "takeoff budget exhausted")

    # ---------- TURN ----------

    def _run_turn(self, task: MissionTask) -> None:
        angle = float(task.params["angle_deg"])
        st0 = self.fc.get_state()
        target_ned = wrap_deg(st0.yaw_deg + angle)
        hold = 0.0

        def step(st: FcState, elapsed: float, dt: float) -> bool:
            nonlocal hold
            err = wrap_deg(target_ned - st.yaw_deg)
            rate = clip(2.0 * err, self.cfg.max_yaw_rate_dps)
            if abs(err) < 1.0:
                rate = 0.0
            # 只转向：速度置零 + 偏航角速度（NED 与任务系同向）
            self.fc.send_setpoint(Command.velocity(0.0, 0.0, 0.0, rate))
            self._distance, self._yaw_error = -1.0, 0.0
            if abs(err) < 3.0:
                hold += dt
                return hold >= 0.5
            hold = 0.0
            return False

        self._step(task, step, self.cfg.turn_budget_s,
                   int(ErrorCode.UNKNOWN), "turn budget exhausted")

    # ---------- BACK ----------

    def _run_back(self, task: MissionTask) -> None:
        distance = float(task.params["distance_m"])
        st0 = self.fc.get_state()
        fx, fy = forward_vec(self._anchor.yaw_from_ned(st0.yaw_deg))
        tx, ty, _ = self._anchor.pos_from_ned(st0.n, st0.e, st0.d)
        tgx, tgy = tx - fx * distance, ty - fy * distance
        start_z = self._anchor.pos_from_ned(st0.n, st0.e, st0.d)[2]

        def step(st: FcState, elapsed: float, dt: float) -> bool:
            x, y, _ = self._anchor.pos_from_ned(st.n, st.e, st.d)
            self.fc.send_setpoint(self._to_ned(Command.position(tgx, tgy, start_z, 0.0)))
            self._distance, self._yaw_error = -1.0, 0.0
            # 偏离计划轨迹（起点→目标直线）超限 → 5002
            self._check_deviation(x, y, tx, ty, tgx, tgy)
            return math.hypot(tgx - x, tgy - y) < 0.15

        self._step(task, step, self.cfg.back_budget_s,
                   int(ErrorCode.POSITION_FAILED), "back budget exhausted")

    def _check_deviation(self, x: float, y: float, x0: float, y0: float, x1: float, y1: float) -> None:
        dx, dy = x1 - x0, y1 - y0
        seg = math.hypot(dx, dy)
        if seg < 1e-6:
            return
        cross = abs(dx * (y - y0) - dy * (x - x0)) / seg
        if cross > self.cfg.max_deviation_m:
            raise TaskAbort(int(ErrorCode.POSITION_FAILED), "deviation %.2fm" % cross)

    # ---------- LAND（四相位，契约 §6.2） ----------

    def _run_land(self, task: MissionTask) -> None:
        max_descent = float(task.params.get("max_descent_mps", 0.3))
        hold = 0.0
        lost_since: Optional[float] = None
        blind = self.poses is None or self.cfg.allow_blind_land

        def target() -> Optional[TargetPose]:
            if self.poses is None:
                return None
            return self.poses.get("DOG", self.cfg.marker_max_age_s)

        def step_climb(st: FcState, elapsed: float, dt: float) -> bool:
            x, y, z = self._anchor.pos_from_ned(st.n, st.e, st.d)
            self._phase = LandingPhase.CLIMB
            if z >= self.cfg.safe_height_m - 0.05:
                return True
            self.fc.send_setpoint(self._to_ned(Command.position(x, y, min(
                self.cfg.safe_height_m, z + self.cfg.climb_rate_mps * dt), 0.0)))
            self._distance, self._yaw_error = self._track(st, target())
            return False

        self._step(task, step_climb, self.cfg.climb_budget_s,
                   int(ErrorCode.POSITION_FAILED), "land climb budget exhausted")

        # ALIGN：有目标才对准；无视觉源直接盲降（detail 标注，联调可查）
        def step_align(st: FcState, elapsed: float, dt: float) -> bool:
            nonlocal hold, lost_since
            self._phase = LandingPhase.ALIGN
            tgt = target()
            x, y, z = self._anchor.pos_from_ned(st.n, st.e, st.d)
            self._distance, self._yaw_error = self._track(st, tgt)
            if tgt is None:
                if blind:
                    return True  # 无视觉源（或台架允许盲降）：跳过 ALIGN
                lost_since = lost_since or elapsed
                if elapsed - lost_since > self.cfg.marker_lost_timeout_s:
                    raise TaskAbort(int(ErrorCode.VISUAL_LOST), "marker lost in ALIGN")
                self.fc.send_setpoint(self._to_ned(Command.position(x, y, z, 0.0)))
                return False
            lost_since = None
            dx, dy = tgt.x - x, tgt.y - y
            dist = math.hypot(dx, dy)
            if dist < self.cfg.align_tol_m:
                hold += dt
                self.fc.send_setpoint(self._to_ned(Command.position(x, y, z, 0.0)))
                return hold >= self.cfg.align_hold_s
            hold = 0.0
            vx = clip(dx / max(1e-3, dist) * self.cfg.align_speed_mps, self.cfg.align_speed_mps)
            vy = clip(dy / max(1e-3, dist) * self.cfg.align_speed_mps, self.cfg.align_speed_mps)
            self.fc.send_setpoint(self._to_ned(Command.velocity(vx, vy, 0.0)))
            return False

        self._step(task, step_align, self.cfg.align_budget_s,
                   int(ErrorCode.VISUAL_LOST), "land align budget exhausted")

        # DESCENT：按 max_descent_mps 下降；水平偏差过大暂停下降
        def step_descent(st: FcState, elapsed: float, dt: float) -> bool:
            nonlocal hold, lost_since
            self._phase = LandingPhase.DESCENT
            tgt = target()
            x, y, z = self._anchor.pos_from_ned(st.n, st.e, st.d)
            self._distance, self._yaw_error = self._track(st, tgt)
            height_above_surface = z - self.cfg.landing_surface_z_m
            if height_above_surface <= self.cfg.touch_enter_height_m or (st.landed is True):
                return True
            vz = -max_descent
            if tgt is None and not blind:
                lost_since = lost_since or elapsed
                near_surface = height_above_surface < self.cfg.blind_height_m
                near_target = 0 <= self._distance < self.cfg.blind_range_m
                if elapsed - lost_since > self.cfg.marker_lost_timeout_s:
                    if near_surface and near_target:
                        return True  # 近距离盲降：直接进 TOUCH
                    raise TaskAbort(int(ErrorCode.VISUAL_LOST), "marker lost in DESCENT")
                vz = 0.0
            elif tgt is not None:
                lost_since = None
                if self._distance > self.cfg.descent_gate_m:
                    vz = 0.0  # 水平偏差超限，先对准再降
            self.fc.send_setpoint(self._to_ned(Command.velocity(0.0, 0.0, vz)))
            return False

        self._step(task, step_descent, self.cfg.descent_budget_s,
                   int(ErrorCode.VISUAL_LOST), "land descent budget exhausted")

        # TOUCH：触地确认 → confirmLanded → 停桨
        def step_touch(st: FcState, elapsed: float, dt: float) -> bool:
            nonlocal hold
            self._phase = LandingPhase.TOUCH
            x, y, z = self._anchor.pos_from_ned(st.n, st.e, st.d)
            self._distance, self._yaw_error = self._track(st, target())
            if st.landed is True:
                return True
            height_above_surface = z - self.cfg.landing_surface_z_m
            if height_above_surface <= self.cfg.touch_height_m and abs(st.vd) < self.cfg.touch_vz_mps:
                hold += dt
                if hold >= self.cfg.touch_hold_s:
                    return True
            else:
                hold = 0.0
            self.fc.send_setpoint(self._to_ned(Command.velocity(0.0, 0.0, -self.cfg.touch_descent_mps)))
            return False

        self._step(task, step_touch, self.cfg.touch_budget_s,
                   int(ErrorCode.TOUCH_FAILED), "land touch budget exhausted")
        if self.cfg.auto_disarm:
            self.fc.disarm()

    # ---------- FOLLOW ----------

    def _run_follow(self, task: MissionTask) -> None:
        follow_distance = float(task.params.get("follow_distance_m", 1.5))
        follow_speed = float(task.params.get("follow_speed_mps", 0.5))
        height = float(task.params.get("height_m", 1.0))
        lost_timeout = float(task.params.get("lost_timeout_s", 3.0))
        lost_since: Optional[float] = None

        def step(st: FcState, elapsed: float, dt: float) -> bool:
            nonlocal lost_since
            tgt = self.poses.get("DOG", self.cfg.pose_fresh_s) if self.poses is not None else None
            x, y, z = self._anchor.pos_from_ned(st.n, st.e, st.d)
            if tgt is None:
                lost_since = lost_since or elapsed
                if elapsed - lost_since > lost_timeout:
                    raise TaskAbort(int(ErrorCode.FOLLOW_LOST), "follow target lost")
                self.fc.send_setpoint(self._to_ned(Command.position(x, y, height, 0.0)))
                return False
            lost_since = None
            dx, dy = tgt.x - x, tgt.y - y
            dist = math.hypot(dx, dy)
            self._distance = dist
            bearing = math.degrees(math.atan2(-dy, dx))
            self._yaw_error = wrap_deg(bearing - self._anchor.yaw_from_ned(st.yaw_deg))
            if dist > self.cfg.max_target_range_m:
                raise TaskAbort(int(ErrorCode.FOLLOW_LOST), "target %.1fm out of range" % dist)
            # 保持 follow_distance：远了追，近了退，死区内不动
            err = dist - follow_distance
            if abs(err) < self.cfg.follow_deadband_m:
                vx = vy = 0.0
            else:
                speed = clip(self.cfg.xy_kp * err, follow_speed)
                vx = dx / max(1e-3, dist) * speed
                vy = dy / max(1e-3, dist) * speed
            vz = clip(self.cfg.z_kp * (height - z), self.cfg.climb_rate_mps)
            yaw_rate = clip(self.cfg.yaw_kp * self._yaw_error, self.cfg.max_yaw_rate_dps)
            self.fc.send_setpoint(self._to_ned(Command.velocity(vx, vy, vz, yaw_rate)))
            return False

        self._step(task, step, 0.0, int(ErrorCode.FOLLOW_LOST), "follow aborted")

    # ---------- 工具 ----------

    def _to_ned(self, cmd: Command) -> Command:
        return self._anchor.command_to_ned(cmd)

    def _track(self, st: FcState, tgt: Optional[TargetPose]) -> Tuple[float, float]:
        x, y, _ = self._anchor.pos_from_ned(st.n, st.e, st.d)
        if tgt is None:
            return -1.0, 0.0
        dx, dy = tgt.x - x, tgt.y - y
        dist = math.hypot(dx, dy)
        bearing = math.degrees(math.atan2(-dy, dx))
        return dist, wrap_deg(bearing - self._anchor.yaw_from_ned(st.yaw_deg))

    def _hold(self) -> None:
        """中止后持续发当前位置保持设定点 1.5 s，避免 Offboard 设定点中断造成掉高。"""
        st = self.fc.get_state()
        if not st.connected or not st.fresh(self.cfg.fc_timeout_s):
            return
        x, y, z = self._anchor.pos_from_ned(st.n, st.e, st.d)
        cmd = self._to_ned(Command.position(x, y, z, 0.0))
        deadline = self._clock() + 1.5
        while self._clock() < deadline:
            self.fc.send_setpoint(cmd)
            time.sleep(1.0 / max(1.0, self.cfg.control_hz))

    def _emit(self, task: MissionTask, state: TaskState,
              st: Optional[FcState] = None,
              error_code: int = 0, detail: str = "") -> None:
        st = st or self.fc.get_state()
        x, y, z = self._anchor.pos_from_ned(st.n, st.e, st.d) if self._anchor_ready else (0.0, 0.0, 0.0)
        payload = {
            "state": int(state),
            "pose": {
                "x": round(x, 3),
                "y": round(y, 3),
                "z": round(z, 3),
                "timestamp": now_ms(),
                "distance": round(self._distance, 3),
                "yaw_error": round(self._yaw_error, 2),
            },
            "battery": round(st.battery_pct, 1) if st.battery_pct is not None else 0.0,
            "error_code": int(error_code),
        }
        if state is TaskState.RUNNING and self._phase is not None:
            payload["phase"] = self._phase.value
        if detail:
            payload["detail"] = detail
        self.link.send_status(task.task_id, payload)
