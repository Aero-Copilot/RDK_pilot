# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：假机载端（TCP client）：收 task、按契约校验并回 ack、5 Hz 上报 status、
#     1 Hz 心跳；用于无真机演示与联调前自测，不含任何飞控逻辑。
# 依赖/被调用：由 __main__ 在 --mock 时启动；被 tests/test_mock_onboard.py 测试；
#     依赖 comm.LineBuffer、models.*。
# 接口契约：§2.1 task、§2.2 ack（4001/4002/4003）、§2.3 status、§2.4 心跳、
#     §5 去重只补 ack、§6.1 FOLLOW 丢目标 5101、§6.2 降落四相位、§8 Mock 并行开发。
# 对外接口：MockOnboard（start/stop、静态 validateTask）。
# =====================================================================
"""假机载端：TCP client，收 task / 回 ack / 5 Hz 发 status / 1 Hz 心跳。

只为演示与联调前自测，不含任何飞控逻辑。
"""

from __future__ import annotations

import logging
import math
import socket
import threading
import time
from typing import Dict, Optional, Tuple

from .comm import LineBuffer
from .models import (
    HEARTBEAT_TASK_ID,
    PROTOCOL_VERSION,
    AckCode,
    ErrorCode,
    InvalidParams,
    LandingPhase,
    Message,
    MissionTask,
    MsgType,
    ProtocolError,
    TaskState,
    TaskType,
    UnsupportedTaskType,
)

logger = logging.getLogger("ground.mock")


class MockOnboard:
    """模拟机载：状态机简化为 1(ACCEPTED) → 2(RUNNING) → 3/4。"""

    # 真实任务时长（秒），再乘 time_scale 供演示加速。
    DURATIONS = {
        TaskType.TAKEOFF: 8.0,
        TaskType.TURN: 6.0,
        TaskType.BACK: 6.0,
        TaskType.LAND: 70.0,  # 10 + 20 + 30 + 10（契约 §6.2）
        TaskType.FOLLOW: 12.0,
    }

    LAND_PHASE_BUDGET = (
        (LandingPhase.CLIMB, 10.0),
        (LandingPhase.ALIGN, 20.0),
        (LandingPhase.DESCENT, 30.0),
        (LandingPhase.TOUCH, 10.0),
    )

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9527,
        time_scale: float = 0.15,
        follow_lost: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.time_scale = max(0.01, float(time_scale))
        self.follow_lost = follow_lost

        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._sock_lock = threading.Lock()
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._task: Optional[MissionTask] = None
        self._task_lock = threading.Lock()
        self._seen_acks: Dict[Tuple[int, int], bytes] = {}
        self._battery = 86.5
        self._x = 0.0
        self._y = 0.0
        self._z = 0.0
        self._distance = -1.0
        self._yaw_error = 0.0
        self._threads = []
        self._started = False

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        thread = threading.Thread(target=self._connect_loop, name="mock-link", daemon=True)
        thread.start()
        self._threads.append(thread)
        heartbeat = threading.Thread(target=self._heartbeat_loop, name="mock-heartbeat", daemon=True)
        heartbeat.start()
        self._threads.append(heartbeat)
        logger.info("MockOnboard 启动，目标 %s:%d（time_scale=%.2f）", self.host, self.port, self.time_scale)

    def stop(self) -> None:
        self._stop.set()
        with self._sock_lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        for thread in self._threads:
            thread.join(timeout=1.0)
        logger.info("MockOnboard 已停止")

    # ---------- 连接 ----------

    def _connect_loop(self) -> None:
        backoff = [1.0, 2.0, 5.0]
        attempt = 0
        while not self._stop.is_set():
            try:
                sock = socket.create_connection((self.host, self.port), timeout=3.0)
            except OSError as exc:
                delay = backoff[min(attempt, len(backoff) - 1)]
                attempt += 1
                logger.info("连接地面失败（第 %d 次：%s），%0.0f s 后重试", attempt, exc, delay)
                self._stop.wait(delay)
                continue

            sock.settimeout(0.5)
            with self._sock_lock:
                self._sock = sock
            attempt = 0
            logger.info("已连接地面 %s:%d", self.host, self.port)
            self._send_heartbeat()  # 契约 §5：重连先发 heartbeat 握手
            try:
                self._read_loop(sock)
            finally:
                with self._sock_lock:
                    if self._sock is sock:
                        self._sock = None
                try:
                    sock.close()
                except OSError:
                    pass
                logger.warning("与地面连接断开")
            if not self._stop.is_set():
                self._stop.wait(1.0)

    def _read_loop(self, sock: socket.socket) -> None:
        buffer = LineBuffer()
        while not self._stop.is_set():
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            for line in buffer.feed(chunk):
                try:
                    message = Message.decode(line)
                except ProtocolError as exc:
                    logger.warning("机载丢弃非法消息：%s", exc)
                    continue
                if message.protocol_version.split(".")[0] != PROTOCOL_VERSION.split(".")[0]:
                    # 契约 §7：主版本不一致拒绝连接；退出读循环后由 _connect_loop 关闭并重连。
                    logger.error(
                        "协议主版本不匹配：收到 %s，本地 %s，断开连接",
                        message.protocol_version,
                        PROTOCOL_VERSION,
                    )
                    return
                self._handle_message(message)

    def _handle_message(self, message: Message) -> None:
        if message.msg_type == MsgType.TASK.value:
            self._handle_task(message)
        elif message.msg_type == MsgType.HEARTBEAT.value:
            logger.debug("收到地面心跳：state=%s", message.payload.get("state"))
        else:
            logger.debug("机载忽略 msg_type=%s", message.msg_type)

    # ---------- 任务处理 ----------

    @staticmethod
    def validateTask(message: Message) -> Tuple[Optional[MissionTask], int, str]:
        """返回 (task, ack_code, reason)。ack_code=0 表示通过。"""
        try:
            task = MissionTask.from_payload(message.task_id, message.payload)
        except UnsupportedTaskType as exc:
            return None, int(AckCode.UNSUPPORTED), str(exc)
        except InvalidParams as exc:
            return None, int(AckCode.BAD_PARAMS), str(exc)
        ok, reason = task.validate()
        if not ok:
            return None, int(AckCode.BAD_PARAMS), reason
        return task, int(AckCode.OK), ""

    def _handle_task(self, message: Message) -> None:
        key = (message.task_id, message.seq)
        cached = self._seen_acks.get(key)
        if cached is not None:
            # 契约 §5：重复 (task_id, seq) 只补发 ack，不重复执行
            logger.info("重复任务 task_id=%s seq=%s，仅补发 ack", message.task_id, message.seq)
            self._send_raw(cached)
            return

        with self._task_lock:
            busy = self._task is not None
        if busy:
            ack = Message.build(
                MsgType.ACK,
                message.task_id,
                message.seq,
                {"accepted": False, "code": int(AckCode.BUSY), "reason": "busy"},
            ).encode()
            self._seen_acks[key] = ack
            self._send_raw(ack)
            logger.warning("正忙，拒绝 task_id=%s", message.task_id)
            return

        task, code, reason = self.validateTask(message)
        accepted = code == 0
        payload = {"accepted": accepted, "code": code}
        if reason:
            payload["reason"] = reason
        ack = Message.build(MsgType.ACK, message.task_id, message.seq, payload).encode()
        self._seen_acks[key] = ack
        if len(self._seen_acks) > 200:
            self._seen_acks.pop(next(iter(self._seen_acks)))
        self._send_raw(ack)

        if not accepted or task is None:
            logger.warning("拒绝 task_id=%s：code=%s %s", message.task_id, code, reason)
            return

        logger.info(
            "接单 task_id=%s type=%s params=%s",
            task.task_id,
            task.task_type.value,
            task.params,
        )
        with self._task_lock:
            self._task = task
        thread = threading.Thread(target=self._execute, args=(task,), name="mock-exec", daemon=True)
        thread.start()
        self._threads.append(thread)

    # ---------- 执行模拟 ----------

    def _execute(self, task: MissionTask) -> None:
        try:
            duration = max(0.4, self.DURATIONS[task.task_type] * self.time_scale)
            self._send_status(task, TaskState.ACCEPTED)
            start = time.monotonic()
            last_emit = 0.0
            while not self._stop.is_set():
                elapsed = time.monotonic() - start
                if elapsed >= duration:
                    break
                if elapsed - last_emit >= 0.2:  # 5 Hz
                    last_emit = elapsed
                    progress = max(0.0, min(1.0, elapsed / duration))
                    phase = self._landing_phase(task, progress) if task.task_type is TaskType.LAND else None
                    self._update_pose(task, progress)
                    self._send_status(task, TaskState.RUNNING, phase=phase)
                self._stop.wait(0.02)

            if self._stop.is_set():
                return

            if task.task_type is TaskType.FOLLOW and self.follow_lost:
                logger.warning("FOLLOW 目标丢失 → state=4 / 5101")
                self._send_status(
                    task,
                    TaskState.FAILED,
                    error_code=int(ErrorCode.FOLLOW_LOST),
                    detail="mock target lost",
                )
            else:
                self._update_pose(task, 1.0)
                self._send_status(task, TaskState.SUCCEEDED)
                logger.info("task_id=%s 执行完成", task.task_id)
        finally:
            with self._task_lock:
                self._task = None

    def _update_pose(self, task: MissionTask, progress: float) -> None:
        if task.task_type is TaskType.TAKEOFF:
            self._z = float(task.params["height_m"]) * progress
            self._distance = -1.0
            self._yaw_error = 0.0
        elif task.task_type is TaskType.BACK:
            self._x = -float(task.params["distance_m"]) * progress
        elif task.task_type is TaskType.TURN:
            # 相对当前机头转向，绝对位姿不变
            self._yaw_error = 0.0
        elif task.task_type is TaskType.LAND:
            phase, local = self._landing_phase_progress(progress)
            if phase is LandingPhase.CLIMB:
                self._z = max(self._z, 1.0) if self._z >= 1.0 else 1.0 * local
                self._distance = 3.0
            elif phase is LandingPhase.ALIGN:
                self._z = 1.0
                self._distance = 3.0 - 2.85 * local
            elif phase is LandingPhase.DESCENT:
                self._z = 1.0 - 0.92 * local
                self._distance = 0.15
            else:
                self._z = 0.1 * (1.0 - local)
                self._distance = 0.0
            self._x = 0.0
            self._y = 0.0
            self._yaw_error = 0.0
        elif task.task_type is TaskType.FOLLOW:
            base = float(task.params.get("follow_distance_m", 1.5))
            self._distance = base + 0.15 * math.sin(progress * math.pi * 6)
            self._yaw_error = 8.0 * math.sin(progress * math.pi * 4)
            self._z = float(task.params.get("height_m", 1.0))
        self._battery = max(0.0, self._battery - 0.02)

    def _landing_phase_progress(self, progress: float) -> Tuple[LandingPhase, float]:
        total = sum(budget for _, budget in self.LAND_PHASE_BUDGET)
        cursor = 0.0
        for phase, budget in self.LAND_PHASE_BUDGET:
            span = budget / total
            if progress <= cursor + span:
                local = (progress - cursor) / span if span else 1.0
                return phase, max(0.0, min(1.0, local))
            cursor += span
        return LandingPhase.TOUCH, 1.0

    def _landing_phase(self, task: MissionTask, progress: float) -> LandingPhase:
        return self._landing_phase_progress(progress)[0]

    # ---------- 发送 ----------

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def _send_raw(self, data: bytes) -> bool:
        with self._sock_lock:
            sock = self._sock
        if sock is None:
            return False
        try:
            sock.sendall(data)
            return True
        except OSError:
            return False

    def _send_status(
        self,
        task: MissionTask,
        state: TaskState,
        phase: Optional[LandingPhase] = None,
        error_code: int = 0,
        detail: str = "",
    ) -> None:
        payload = {
            "state": int(state),
            "pose": {
                "x": round(self._x, 3),
                "y": round(self._y, 3),
                "z": round(self._z, 3),
                "timestamp": int(time.time() * 1000),
                "distance": round(self._distance, 3),
                "yaw_error": round(self._yaw_error, 2),
            },
            "battery": round(self._battery, 1),
            "error_code": int(error_code),
        }
        if phase is not None:
            payload["phase"] = phase.value
        if detail:
            payload["detail"] = detail
        message = Message.build(MsgType.STATUS, task.task_id, self._next_seq(), payload)
        self._send_raw(message.encode())

    def _send_heartbeat(self) -> None:
        with self._task_lock:
            busy = self._task is not None
        payload = {"state": int(TaskState.RUNNING if busy else TaskState.PENDING), "protocol_version": PROTOCOL_VERSION}
        # 契约 §2.4：心跳没有任务语义，task_id 取保留值 1（与地面侧 HEARTBEAT_TASK_ID 一致）。
        message = Message.build(MsgType.HEARTBEAT, HEARTBEAT_TASK_ID, self._next_seq(), payload)
        self._send_raw(message.encode())

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            self._send_heartbeat()
            self._stop.wait(1.0)
