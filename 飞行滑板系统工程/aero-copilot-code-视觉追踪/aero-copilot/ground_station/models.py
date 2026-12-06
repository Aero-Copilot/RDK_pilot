# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：定义协议数据模型与消息信封（Pose/MissionTask/Message）及常量枚举，提供参数校验
#     MissionTask.isValid() 与 NDJSON 单行编解码 Message.encode/decode。
# 依赖/被调用：仅依赖标准库；被 comm、parser、station、mock_onboard 及全部测试依赖。
# 接口契约：§1 公共信封；§2.1–§2.4 payload；§3 TaskType 与 params 键名/范围；
#     §4 七态与合法流转、§4.1 error_code；§6.1 FOLLOW；§6.2 LandingPhase；§7 版本兼容。
# 对外接口：Message、MissionTask、Pose、TaskType、TaskState、GroundState、LandingPhase、
#     MsgType、AckCode、ErrorCode、ParamSpec、TASK_PARAMS、DEFAULT_TIMEOUT_S、
#     PROTOCOL_VERSION、HEARTBEAT_TASK_ID、now_ms()。
# =====================================================================
"""协议数据模型与消息信封。

严格对齐契约 §1–§4、§6：
- 公共信封：protocol_version / msg_type / task_id / seq / ts / payload
- TaskType 含 FOLLOW（契约 §6.1 建议新增）
- MissionTask.isValid() 等价于机载侧的参数校验
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any, Dict, Optional, Tuple

PROTOCOL_VERSION = "1.0"
MAX_LINE_BYTES = 4096  # 契约：单行 ≤ 4 KB

# 契约 §1：task_id 取值 1–2147483647。
TASK_ID_MIN = 1
TASK_ID_MAX = 2147483647

# 契约 §1 要求所有消息都带 1–2147483647 的 task_id，但 §2.4 的心跳没有任务语义。
# 地面任务 id 从 1001 起分配，故保留 1 作为「无任务心跳」的 task_id。
# TODO(契约缺口): §2.4 未定义心跳 task_id 的取法，需与机载负责人确认（见契约 §9）。
HEARTBEAT_TASK_ID = 1


def now_ms() -> int:
    """Unix 毫秒（发送端时钟）。"""
    return int(time.time() * 1000)


class ProtocolError(Exception):
    """信封缺字段 / 类型错误 / 超长行。"""


class UnsupportedTaskType(ValueError):
    """机载侧：任务类型不支持 → ack 4001。"""

    code = 4001


class InvalidParams(ValueError):
    """机载侧：参数缺失/越界 → ack 4002。"""

    code = 4002


class TaskType(str, Enum):
    TAKEOFF = "TAKEOFF"
    TURN = "TURN"
    BACK = "BACK"
    LAND = "LAND"
    FOLLOW = "FOLLOW"  # 契约 §6.1 建议新增


class TaskState(IntEnum):
    """契约 §4：任务状态（地面 + 机载共用），共 7 态。"""

    PENDING = 0
    ACCEPTED = 1
    RUNNING = 2
    SUCCEEDED = 3
    FAILED = 4
    TIMEOUT = 5
    CANCELED = 6

    @property
    def is_terminal(self) -> bool:
        """契约 §4：3/4/5/6 为终态，不得回到 2。"""
        return self in _TERMINAL_STATES

    @classmethod
    def can_transition(cls, current: "TaskState", new: "TaskState") -> bool:
        """只允许契约 §4 列出的流转；同态视为幂等重发。"""
        if current == new:
            return True
        return new in _TRANSITIONS.get(current, frozenset())


# 契约 §4「合法流转」：0→1→2→3；0→5；1→5；2→4；2→6；1→6。
_TRANSITIONS: Dict[TaskState, frozenset] = {
    TaskState.PENDING: frozenset({TaskState.ACCEPTED, TaskState.TIMEOUT}),
    TaskState.ACCEPTED: frozenset(
        {TaskState.RUNNING, TaskState.TIMEOUT, TaskState.CANCELED}
    ),
    TaskState.RUNNING: frozenset(
        {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELED}
    ),
    TaskState.SUCCEEDED: frozenset(),
    TaskState.FAILED: frozenset(),
    TaskState.TIMEOUT: frozenset(),
    TaskState.CANCELED: frozenset(),
}

_TERMINAL_STATES = frozenset(
    {
        TaskState.SUCCEEDED,
        TaskState.FAILED,
        TaskState.TIMEOUT,
        TaskState.CANCELED,
    }
)


class GroundState(str, Enum):
    IDLE = "IDLE"
    ARMED = "ARMED"
    TARGET = "TARGET"
    FLYING = "FLYING"
    PATROL = "PATROL"
    FOLLOWING = "FOLLOWING"
    LANDING = "LANDING"


class LandingPhase(str, Enum):
    """契约 §6.2：仅 LAND 时出现在 status.payload.phase。"""

    CLIMB = "CLIMB"
    ALIGN = "ALIGN"
    DESCENT = "DESCENT"
    TOUCH = "TOUCH"


class MsgType(str, Enum):
    TASK = "task"
    ACK = "ack"
    STATUS = "status"
    HEARTBEAT = "heartbeat"


class AckCode(IntEnum):
    OK = 0
    UNSUPPORTED = 4001
    BAD_PARAMS = 4002
    BUSY = 4003
    LOW_BATTERY = 4004


class ErrorCode(IntEnum):
    OK = 0
    TAKEOFF_FAILED = 5001
    POSITION_FAILED = 5002
    VISUAL_LOST = 5003
    TOUCH_FAILED = 5004
    FOLLOW_LOST = 5101
    UNKNOWN = 5999


@dataclass(frozen=True)
class ParamSpec:
    required: bool
    min: Optional[float] = None
    max: Optional[float] = None
    default: Optional[float] = None


# 契约 §3 + §6.1，键名固定，不得自造。
TASK_PARAMS: Dict[TaskType, Dict[str, ParamSpec]] = {
    TaskType.TAKEOFF: {
        "height_m": ParamSpec(True, 0.3, 3.0),
    },
    TaskType.TURN: {
        "angle_deg": ParamSpec(True, -180.0, 180.0),
    },
    TaskType.BACK: {
        "distance_m": ParamSpec(True, 0.2, 5.0),
    },
    TaskType.LAND: {
        "marker_id": ParamSpec(True, 1.0, 99.0),
        "max_descent_mps": ParamSpec(False, 0.1, 1.0, 0.3),
    },
    TaskType.FOLLOW: {
        # TODO(契约冲突): §6.1 表格把 follow_distance_m 标为「必填 是」，同时又给默认 1.5。
        # 当前按“有默认值”实现为可选、缺省填 1.5，待契约负责人裁决（见 README 待确认项）。
        "follow_distance_m": ParamSpec(False, 0.8, 3.0, 1.5),
        "follow_speed_mps": ParamSpec(False, 0.2, 1.0, 0.5),
        "height_m": ParamSpec(False, 0.5, 2.0, 1.0),
        "lost_timeout_s": ParamSpec(False, 1.0, 10.0, 3.0),
    },
}

# 契约 §5：执行超时。FOLLOW 持续执行，无固定超时（0 表示不设）。
DEFAULT_TIMEOUT_S: Dict[TaskType, float] = {
    TaskType.TAKEOFF: 30.0,
    TaskType.TURN: 15.0,
    TaskType.BACK: 30.0,
    TaskType.LAND: 90.0,
    TaskType.FOLLOW: 0.0,
}


logger = logging.getLogger(__name__)

# 契约 §2.3：status.pose 的必填字段。
_POSE_FIELDS = ("x", "y", "z", "timestamp", "distance", "yaw_error")

def validate_status(payload: Dict[str, Any]) -> bool:
    """按契约 §2.3 校验 status 必填字段；非法整条丢弃，避免用默认值污染位姿。"""
    raw_state = payload.get("state")
    if isinstance(raw_state, bool) or not isinstance(raw_state, int) or raw_state not in range(7):
        logger.warning("非法 status.state=%r，丢弃整条 status", raw_state)
        return False

    pose = payload.get("pose")
    if not isinstance(pose, dict):
        logger.warning("status 缺少 pose 对象，丢弃")
        return False
    for key in _POSE_FIELDS:
        value = pose.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            logger.warning("status.pose.%s 非法（%r），丢弃", key, value)
            return False

    battery = payload.get("battery")
    if (
        isinstance(battery, bool)
        or not isinstance(battery, (int, float))
        or not 0.0 <= float(battery) <= 100.0
    ):
        logger.warning("status.battery 非法（%r），丢弃", battery)
        return False

    error_code = payload.get("error_code")
    if isinstance(error_code, bool) or not isinstance(error_code, int):
        logger.warning("status.error_code 非法（%r），丢弃", error_code)
        return False
    return True

@dataclass
class Pose:
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    timestamp: int = field(default_factory=now_ms)
    distance: float = -1.0  # 无目标填 -1
    yaw_error: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "z": self.z,
            "timestamp": self.timestamp,
            "distance": self.distance,
            "yaw_error": self.yaw_error,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Pose":
        return cls(
            x=float(data.get("x", 0.0)),
            y=float(data.get("y", 0.0)),
            z=float(data.get("z", 0.0)),
            timestamp=int(data.get("timestamp", 0)),
            distance=float(data.get("distance", -1.0)),
            yaw_error=float(data.get("yaw_error", 0.0)),
        )


@dataclass
class MissionTask:
    task_id: int
    task_type: TaskType
    params: Dict[str, float] = field(default_factory=dict)
    source_text: str = ""
    timeout_s: float = 0.0
    confirmed: bool = False
    state: TaskState = TaskState.PENDING

    # ---------- 校验 ----------

    def validate(self) -> Tuple[bool, str]:
        """返回 (是否合法, 原因)。不合法时原因可直接写进 ack.reason。"""
        if isinstance(self.task_id, bool) or not isinstance(self.task_id, int):
            return False, "task_id must be int"
        if not (TASK_ID_MIN <= self.task_id <= TASK_ID_MAX):
            return False, "task_id out of range"

        if not isinstance(self.task_type, TaskType):
            return False, "unsupported task_type"

        specs = TASK_PARAMS.get(self.task_type, {})
        params = self.params or {}
        for name, spec in specs.items():
            if name not in params:
                if spec.required:
                    return False, "missing params.%s" % name
                continue
            value = params[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False, "params.%s must be number" % name
            if spec.min is not None and value < spec.min:
                return False, "params.%s < %s" % (name, spec.min)
            if spec.max is not None and value > spec.max:
                return False, "params.%s > %s" % (name, spec.max)

        if self.task_type is TaskType.LAND and "marker_id" in params:
            marker = float(params["marker_id"])
            if abs(marker - round(marker)) > 1e-6:
                return False, "params.marker_id must be integer"
        return True, ""

    def isValid(self) -> bool:
        """契约同名方法。"""
        return self.validate()[0]

    # ---------- 便捷方法 ----------

    def with_defaults(self) -> "MissionTask":
        """补齐可选参数默认值；LAND marker_id 按契约取整。"""
        specs = TASK_PARAMS.get(self.task_type, {})
        params = dict(self.params or {})
        for name, spec in specs.items():
            if name not in params and spec.default is not None:
                params[name] = float(spec.default)
        if self.task_type is TaskType.LAND and "marker_id" in params:
            params["marker_id"] = float(round(float(params["marker_id"])))
        return MissionTask(
            task_id=self.task_id,
            task_type=self.task_type,
            params=params,
            source_text=self.source_text,
            timeout_s=self.timeout_s,
            confirmed=self.confirmed,
            state=self.state,
        )

    def effective_timeout(self) -> float:
        """任务超时秒数；0 表示不设超时（FOLLOW）。"""
        if self.timeout_s and self.timeout_s > 0:
            return float(self.timeout_s)
        return float(DEFAULT_TIMEOUT_S.get(self.task_type, 0.0))

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "task_type": self.task_type.value,
            "params": dict(self.params),
        }
        if self.source_text:
            payload["source_text"] = self.source_text
        if self.timeout_s and self.timeout_s > 0:
            payload["timeout_s"] = float(self.timeout_s)
        if self.confirmed:
            payload["confirmed"] = True
        return payload

    @classmethod
    def from_payload(cls, task_id: int, payload: Dict[str, Any]) -> "MissionTask":
        """机载侧解析。类型未知抛 UnsupportedTaskType，参数非数字抛 InvalidParams。"""
        raw_type = payload.get("task_type")
        try:
            task_type = TaskType(raw_type)
        except ValueError:
            raise UnsupportedTaskType("unsupported task_type: %r" % (raw_type,))

        raw_params = payload.get("params") or {}
        if not isinstance(raw_params, dict):
            raise InvalidParams("params must be object")
        params: Dict[str, float] = {}
        for key, value in raw_params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidParams("params.%s must be number" % key)
            params[key] = float(value)

        task = cls(
            task_id=int(task_id),
            task_type=task_type,
            params=params,
            source_text=str(payload.get("source_text") or ""),
            timeout_s=float(payload.get("timeout_s") or 0.0),
            confirmed=bool(payload.get("confirmed", False)),
        )
        task = task.with_defaults()
        ok, reason = task.validate()
        if not ok:
            raise InvalidParams(reason)
        return task


@dataclass
class Message:
    """公共消息信封（契约 §1）。"""

    protocol_version: str
    msg_type: str
    task_id: int
    seq: int
    ts: int
    payload: Dict[str, Any]

    @classmethod
    def build(
        cls,
        msg_type: Any,
        task_id: int,
        seq: int,
        payload: Dict[str, Any],
        protocol_version: str = PROTOCOL_VERSION,
        ts: Optional[int] = None,
    ) -> "Message":
        if isinstance(msg_type, MsgType):
            msg_type = msg_type.value
        return cls(
            protocol_version=protocol_version,
            msg_type=str(msg_type),
            task_id=int(task_id),
            seq=int(seq),
            ts=now_ms() if ts is None else int(ts),
            payload=payload,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "msg_type": self.msg_type,
            "task_id": self.task_id,
            "seq": self.seq,
            "ts": self.ts,
            "payload": self.payload,
        }

    def encode(self) -> bytes:
        data = json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))
        raw = data.encode("utf-8")
        if len(raw) > MAX_LINE_BYTES - 1:
            raise ProtocolError("message too long: %d bytes" % len(raw))
        return raw + b"\n"

    @classmethod
    def decode(cls, data: Any) -> "Message":
        if isinstance(data, bytes):
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ProtocolError("invalid utf-8: %s" % exc)
        else:
            text = str(data)
        text = text.strip()
        if not text:
            raise ProtocolError("empty line")
        if len(text.encode("utf-8")) > MAX_LINE_BYTES:
            raise ProtocolError("line exceeds %d bytes" % MAX_LINE_BYTES)
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise ProtocolError("invalid json: %s" % exc)
        if not isinstance(obj, dict):
            raise ProtocolError("envelope must be object")

        for key in ("protocol_version", "msg_type", "task_id", "seq", "ts", "payload"):
            if key not in obj:
                raise ProtocolError("missing field: %s" % key)
        if not isinstance(obj["protocol_version"], str) or not obj["protocol_version"]:
            raise ProtocolError("protocol_version must be string")
        if not isinstance(obj["msg_type"], str) or not obj["msg_type"]:
            raise ProtocolError("msg_type must be string")
        if isinstance(obj["task_id"], bool) or not isinstance(obj["task_id"], int):
            raise ProtocolError("task_id must be int")
        # 契约 §1：task_id ∈ [1, 2147483647]，心跳也没有例外。
        if not (TASK_ID_MIN <= obj["task_id"] <= TASK_ID_MAX):
            raise ProtocolError("task_id out of range: %s" % (obj["task_id"],))
        if isinstance(obj["seq"], bool) or not isinstance(obj["seq"], int) or obj["seq"] < 0:
            raise ProtocolError("seq must be int >= 0")
        if isinstance(obj["ts"], bool) or not isinstance(obj["ts"], int):
            raise ProtocolError("ts must be int")
        if not isinstance(obj["payload"], dict):
            raise ProtocolError("payload must be object")

        return cls(
            protocol_version=obj["protocol_version"],
            msg_type=obj["msg_type"],
            task_id=obj["task_id"],
            seq=obj["seq"],
            ts=obj["ts"],
            payload=obj["payload"],
        )
