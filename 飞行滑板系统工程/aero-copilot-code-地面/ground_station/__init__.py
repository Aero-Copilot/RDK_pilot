# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：地面子系统包的对外导出层，统一暴露协议数据模型类型。
# 依赖/被调用：依赖 models.py；被 ground_station 各模块与 tests 经
#     `from ground_station import ...` / `from ground_station.models import ...` 使用。
# 接口契约：11-地面与机载接口契约-20261204.md
#     §1 公共信封类型、§3 TaskType 与参数、§4 TaskState/GroundState、
#     §6.1 FOLLOW、§6.2 LandingPhase。
# 对外接口：PROTOCOL_VERSION、Message、MissionTask、Pose、TaskType、TaskState、
#     GroundState、LandingPhase、AckCode、ErrorCode。
# =====================================================================
"""地面子系统（Ground Station）。

对齐「11-地面与机载接口契约-20261204.md」v1.0。
仅使用 Python 标准库，无板子、无机载端时可用 mock 演示。
"""

from .models import (
    PROTOCOL_VERSION,
    AckCode,
    ErrorCode,
    GroundState,
    LandingPhase,
    Message,
    MissionTask,
    Pose,
    TaskState,
    TaskType,
)

__version__ = "0.1.0"

__all__ = [
    "PROTOCOL_VERSION",
    "AckCode",
    "ErrorCode",
    "GroundState",
    "LandingPhase",
    "Message",
    "MissionTask",
    "Pose",
    "TaskState",
    "TaskType",
]
