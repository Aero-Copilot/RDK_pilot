# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：地面站门面与事件循环：识别文本→确认→下发、处理机载 status、维护展示态与
#     协议任务态、执行超时/断链处理、终端状态行刷新。
# 依赖/被调用：被 __main__ 创建并 runEventLoop；被 tests/test_station.py 用
#     FakeComm/FakeVoice 测试；依赖 comm.CommLink/TaskDispatchResult、models.*、
#     parser.CommandParser、voice.VoiceManager。
# 接口契约：§2.2 ack、§2.3 status（pose/battery/error_code/phase）、§4 合法流转与终态、
#     §5 执行超时与断链、§6.2 LAND 相位、§7 主版本不一致播报。
# 对外接口：GroundStation（handleText/submitTask/processStatus/runEventLoop/
#     displayStatus/stop/close/nextTaskId）。
# =====================================================================
"""地面站状态机与事件循环。

展示态流转：IDLE → ARMED → TARGET → FLYING / FOLLOWING / LANDING → PATROL → …
（展示态只用于终端/UI；协议任务态严格按契约 §4 的 7 态流转）
- ARMED：指令已通过二次确认
- TARGET：已下发、等待 ack
- FLYING / FOLLOWING / LANDING：ack 通过、执行中
- PATROL：空中待命（TAKEOFF/TURN/BACK/FOLLOW 正常结束）
- 降落完成 / 失败 / 超时 / 断链 → IDLE
"""

from __future__ import annotations

import logging
import math
import queue
import sys
import threading
import time
from typing import Any, Optional, Tuple

from .comm import CommLink, TaskDispatchResult
from .models import (
    ErrorCode,
    GroundState,
    LandingPhase,
    Message,
    MissionTask,
    Pose,
    TaskState,
    TaskType,
    validate_status,
)
from .parser import CommandParser
from .voice import VoiceManager

logger = logging.getLogger("ground.station")

_TASK_LABELS = {
    TaskType.TAKEOFF: "起飞",
    TaskType.TURN: "转向",
    TaskType.BACK: "后退",
    TaskType.LAND: "降落",
    TaskType.FOLLOW: "跟随",
}

_ERROR_LABELS = {
    ErrorCode.TAKEOFF_FAILED: "起飞失败",
    ErrorCode.POSITION_FAILED: "位置控制失败",
    ErrorCode.VISUAL_LOST: "视觉丢失标记",
    ErrorCode.TOUCH_FAILED: "触地确认失败",
    ErrorCode.FOLLOW_LOST: "跟随目标丢失",
    ErrorCode.UNKNOWN: "未知异常",
}


class GroundStation:
    """地面站门面。comm 可替换为 FakeCommLink 做无网络测试。"""

    def __init__(
        self,
        comm: CommLink,
        voice: VoiceManager,
        parser: CommandParser,
        auto_confirm: bool = False,
        exit_on_eof: bool = False,
        status_interval: float = 0.2,
        follow_timeout_s: float = 60.0,
    ) -> None:
        self.comm = comm
        self.voice = voice
        self.parser = parser
        self.auto_confirm = auto_confirm
        self.exit_on_eof = exit_on_eof
        self.status_interval = status_interval
        if not math.isfinite(follow_timeout_s) or follow_timeout_s <= 0:
            raise ValueError("follow_timeout_s must be finite and positive")
        self.follow_timeout_s = follow_timeout_s

        if self.auto_confirm:
            self.parser.requireConfirmation = False

        self.state = GroundState.IDLE
        self.link_up = False
        self.current_task: Optional[MissionTask] = None
        self.last_task: Optional[MissionTask] = None
        self.last_status: Optional[Message] = None
        self.pose: Optional[Pose] = None
        self.battery: Optional[float] = None
        self.error_code = 0
        self.landing_phase: Optional[LandingPhase] = None

        self._events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._next_task_id = 1000
        self._deadline: Optional[float] = None
        self._last_status_at = 0.0
        self._last_display = 0.0
        self._stop = threading.Event()

        self.comm.on_status = self._enqueue_status
        self.comm.on_link_change = self._enqueue_link
        self.comm.on_protocol_mismatch = self._enqueue_protocol_mismatch
        try:
            self.comm.local_state = self.state.value
        except AttributeError:
            pass

    # ---------- 对外入口 ----------

    def nextTaskId(self) -> int:
        self._next_task_id += 1
        return self._next_task_id

    def handleText(self, text: str) -> None:
        """一句识别文本 → 解析 → 二次确认 → 下发。"""
        text = (text or "").strip()
        if not text:
            return
        logger.info("识别文本：%s", text)

        if self.current_task is not None:
            if text == "退出跟随" and self.exitFollow():
                return
            self.voice.speak("当前任务尚未结束")
            logger.warning("拒绝新指令：任务 %s 仍在执行", self.current_task.task_id)
            return

        if text == "退出跟随":
            # 「退出跟随」含关键词「跟随」；空闲时若不拦下，会被解析成新的 FOLLOW 任务下发。
            self.voice.speak("当前没有跟随任务")
            logger.info("忽略「退出跟随」：当前没有跟随任务")
            return

        result = self.parser.parse(text, self.nextTaskId())
        if not result.ok:
            self.voice.speak("没听懂，请再说一次")
            logger.warning("解析失败：%s", result.error)
            return

        task = result.task
        assert task is not None
        if not self.parser.requestConfirmation(task, confirm=self.voice.ask_confirmation):
            self.voice.speak("已取消")
            logger.info("用户取消 %s", task.task_type.value)
            return
        self.submitTask(task)

    def submitTask(self, task: MissionTask) -> None:
        """已确认的任务：ARMED → TARGET → 等待 ack。"""
        self.current_task = task
        self.last_status = None
        self.error_code = 0
        self.landing_phase = None
        self._set_state(GroundState.ARMED)
        self._set_state(GroundState.TARGET)

        dispatch: TaskDispatchResult = self.comm.sendTask(task)
        if not dispatch.acked and dispatch.observed_state is None:
            task.state = TaskState.TIMEOUT
            self._finish_task(task)
            self._set_state(GroundState.IDLE)
            self.voice.speak("指令未送达")
            logger.warning("task %s 未收到 ack（%s）", task.task_id, dispatch.reason)
            return
        if not dispatch.accepted:
            # TODO(契约缺口): §4 没有定义「ack 明确拒绝」对应的终态：
            # 0→5 是 ack 超时，而 4 约定为机载产生。当前本地记 FAILED 仅用于展示，
            # 等契约负责人裁定（候选：5 / 新增拒绝态）。不自造线上消息。
            task.state = TaskState.FAILED
            self._finish_task(task)
            self._set_state(GroundState.IDLE)
            self.voice.speak("机载拒绝，错误码 %s" % (dispatch.code,))
            logger.warning(
                "task %s 被拒绝：code=%s reason=%s",
                task.task_id,
                dispatch.code,
                dispatch.reason,
            )
            return

        # ACK 丢失且首条证据已是终态时，随后入队的终态须能按 RUNNING→3/4 收尾。
        task.state = (TaskState.RUNNING if dispatch.observed_state in
                      (TaskState.SUCCEEDED, TaskState.FAILED) else TaskState.ACCEPTED)
        if task.task_type is TaskType.LAND:
            self._set_state(GroundState.LANDING)
        elif task.task_type is TaskType.FOLLOW:
            self._set_state(GroundState.FOLLOWING)
        else:
            self._set_state(GroundState.FLYING)
        timeout = task.effective_timeout()
        if task.task_type is TaskType.FOLLOW:
            # 本地看门狗，不修改 FOLLOW 的契约默认值或线上 payload。
            timeout = min(timeout, self.follow_timeout_s) if timeout > 0 else self.follow_timeout_s
        self._deadline = time.monotonic() + timeout if timeout > 0 else None
        self.voice.speak("已接单")
        logger.info("task %s 已接单（seq=%s）", task.task_id, dispatch.seq)

    def exitFollow(self) -> bool:
        """仅退出地面跟随任务；不把本地取消当作机载停止确认。"""
        task = self.current_task
        if (task is None or task.task_type is not TaskType.FOLLOW
                or not TaskState.can_transition(task.state, TaskState.CANCELED)):
            return False
        task.state = TaskState.CANCELED
        self._finish_task(task)
        self._set_state(GroundState.IDLE)
        self._request_canceled(task.task_id)
        self.voice.speak("地面已退出跟随，机载停止未确认")
        return True

    def _request_canceled(self, task_id: int) -> None:
        # TODO(契约缺口)：CANCELED 消息格式确认后接入发送；当前绝不发包。
        logger.warning("task %s 未发送 CANCELED：机载停止未确认", task_id)

    def processStatus(self, message: Message) -> None:
        """处理一条 status（已从事件队列取出）。"""
        payload = message.payload
        task = self.current_task
        if task is None or message.task_id != task.task_id:
            logger.debug("忽略非当前任务的 status：task_id=%s", message.task_id)
            return

        if not validate_status(payload):
            return

        task_state = TaskState(int(payload["state"]))
        if task_state in (TaskState.PENDING, TaskState.TIMEOUT, TaskState.CANCELED):
            # 契约 §4：0/5/6 由地面产生，机载只应上报 1/2/3/4。
            logger.warning(
                "机载上报了地面侧状态 state=%s，忽略（task_id=%s）",
                int(task_state),
                message.task_id,
            )
            return
        if not TaskState.can_transition(task.state, task_state):
            # 契约 §4：3/4/5/6 为终态；只允许 0→1→2→3、0→5、1→5、2→4、2→6、1→6。
            logger.warning(
                "非法状态流转 %s -> %s（task_id=%s），忽略该 status",
                task.state.name,
                task_state.name,
                message.task_id,
            )
            return

        self.last_status = message
        self._last_status_at = time.monotonic()
        self.pose = Pose.from_dict(payload["pose"])
        self.battery = float(payload["battery"])
        self.error_code = int(payload["error_code"])

        # 契约 §2.3 / §6.2：phase 只在 LAND 时出现。
        phase = payload.get("phase")
        if task.task_type is TaskType.LAND and phase:
            try:
                self.landing_phase = LandingPhase(phase)
            except ValueError:
                logger.warning("未知 landing phase=%r，忽略", phase)
                self.landing_phase = None
        elif phase:
            logger.warning("非 LAND 任务收到 phase=%r，忽略", phase)

        task.state = task_state

        if task_state is TaskState.ACCEPTED:
            return

        if task_state is TaskState.RUNNING:
            if task.task_type is TaskType.LAND:
                self._set_state(GroundState.LANDING)
            elif task.task_type is TaskType.FOLLOW:
                self._set_state(GroundState.FOLLOWING)
            else:
                self._set_state(GroundState.FLYING)
            return

        if task_state is TaskState.SUCCEEDED:
            label = _TASK_LABELS.get(task.task_type, task.task_type.value)
            self._finish_task(task)
            if task.task_type is TaskType.LAND:
                self._set_state(GroundState.IDLE)
                self.voice.speak("降落完成")
            else:
                self._set_state(GroundState.PATROL)
                self.voice.speak("%s已执行" % label)
            return

        if task_state is TaskState.FAILED:
            code = self.error_code
            error = ErrorCode(code) if code in ErrorCode._value2member_map_ else None
            label = _ERROR_LABELS.get(error, "执行失败")
            detail = payload.get("detail") or ""
            logger.warning("task %s 失败：error_code=%s %s", task.task_id, code, detail)
            self._finish_task(task)
            self._set_state(GroundState.IDLE)
            self.voice.speak("%s，错误码 %s" % (label, code))
            return

    def runEventLoop(self) -> None:
        """轮询识别结果 + 通信事件 + 超时检查 + 状态行刷新。"""
        self.voice.startCapture()
        logger.info("事件循环启动（Ctrl-C 退出）")
        try:
            while not self._stop.is_set():
                if self.current_task is None or self.current_task.task_type is TaskType.FOLLOW:
                    text = self.voice.recognize(timeout=0.2)
                    if text:
                        self.handleText(text)
                else:
                    # 任务执行中不抢输入，避免把下一条指令/确认词吞掉
                    time.sleep(0.05)

                self._drain_events()
                self._check_timeouts()
                self.displayStatus()

                if (
                    self.exit_on_eof
                    and self.voice.at_eof
                    and self.current_task is None
                    and self._events.empty()
                ):
                    logger.info("输入结束且无进行中任务，退出事件循环")
                    break
        finally:
            self.voice.stopCapture()

    def stop(self) -> None:
        self._stop.set()

    # ---------- 内部 ----------

    def _enqueue_status(self, message: Message) -> None:
        self._events.put(("status", message))

    def _enqueue_link(self, up: bool) -> None:
        self._events.put(("link", up))

    def _enqueue_protocol_mismatch(self, version: str) -> None:
        self._events.put(("protocol", version))

    def _drain_events(self) -> None:
        while True:
            try:
                kind, payload = self._events.get_nowait()
            except queue.Empty:
                return
            if kind == "status":
                self.processStatus(payload)
            elif kind == "link":
                self._handle_link_change(bool(payload))
            elif kind == "protocol":
                # 契约 §7：主版本不一致拒绝连接并播报「协议版本不匹配」。
                logger.error("协议主版本不匹配（机载 %s），已断开", payload)
                self.voice.speak("协议版本不匹配")

    def _handle_link_change(self, up: bool) -> None:
        self.link_up = up
        if up:
            logger.info("链路已连接")
            return
        logger.warning("链路断开，任务作废并回到 IDLE")
        # TODO(契约缺口): §4 定义了 CANCELED(6) / §5 提到「机载收到 CANCELED 后 stop() 悬停」，
        # 但没有定义 CANCELED 的消息体与 msg_type；此处暂不发送、不自造格式（待 §9-Q3 决策）。
        if self.current_task is not None:
            task = self.current_task
            task.state = TaskState.TIMEOUT
            self._finish_task(task)  # 记入 last_task，避免断链任务从记录里消失
        self._deadline = None
        self._set_state(GroundState.IDLE)
        self.voice.speak("链路断开")

    def _check_timeouts(self) -> None:
        if self.current_task is None or self._deadline is None:
            return
        if time.monotonic() >= self._deadline:
            task = self.current_task
            # TODO(契约冲突): §5 要求执行超时地面置 state=5，但 §4 的合法流转只列了
            # 0→5 / 1→5，没有 2→5（RUNNING 超时）。当前按 §5 执行，待契约负责人裁决。
            # TODO(契约缺口): §5 还要求机载收到 CANCELED 后 stop()，但 CANCELED 消息体未定义，
            # 故此处只置 TIMEOUT，不发送、不自造格式。
            task.state = TaskState.TIMEOUT
            logger.warning("task %s 执行超时（地面判定 state=5）", task.task_id)
            self._finish_task(task)
            self._set_state(GroundState.IDLE)
            self._request_canceled(task.task_id)
            self.voice.speak("执行超时，机载停止未确认")

    def _finish_task(self, task: MissionTask) -> None:
        self.last_task = task
        self.current_task = None
        self._deadline = None

    def _set_state(self, new_state: GroundState) -> None:
        if new_state == self.state:
            return
        logger.info("GroundState %s -> %s", self.state.value, new_state.value)
        self.state = new_state
        try:
            self.comm.local_state = new_state.value
        except AttributeError:
            pass

    # ---------- 终端显示 ----------

    def displayStatus(self) -> None:
        now = time.monotonic()
        if now - self._last_display < self.status_interval:
            return
        self._last_display = now

        task = self.current_task or self.last_task
        if task is None:
            task_text = "-"
        else:
            task_text = "%d:%s(%d)" % (task.task_id, task.task_type.value, int(task.state))

        if self.pose is not None:
            z_text = "%.2fm" % self.pose.z
            distance = self.pose.distance
            yaw = self.pose.yaw_error
        else:
            z_text = "--"
            distance = -1.0
            yaw = 0.0
        battery = "--" if self.battery is None else "%.1f%%" % self.battery
        stale = ""
        if self.current_task is not None and self._last_status_at:
            age = now - self._last_status_at
            if age > 0.5:
                # 契约 §5：周期上报低于 2 Hz（>500 ms）视为异常，地面标黄。
                stale = " status=stale(%.1fs)" % age
                if sys.stdout.isatty():
                    stale = "\033[33m%s\033[0m" % stale

        line = "[%s] link=%s task=%s z=%s dist=%.2fm yaw=%.1f° batt=%s err=%d%s" % (
            self.state.value,
            "UP" if self.link_up or self.comm.isLinkUp() else "DOWN",
            task_text,
            z_text,
            distance,
            yaw,
            battery,
            self.error_code,
            stale,
        )
        if self.landing_phase is not None:
            line += " phase=%s" % self.landing_phase.value

        if sys.stdout.isatty():
            sys.stdout.write("\r\033[K" + line)
            sys.stdout.flush()
        else:
            logger.info(line)

    def close(self) -> None:
        """关闭时把终端状态行收尾。"""
        if sys.stdout.isatty():
            sys.stdout.write("\n")
            sys.stdout.flush()
