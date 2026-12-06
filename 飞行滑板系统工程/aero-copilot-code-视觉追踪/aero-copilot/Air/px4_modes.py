"""PX4 飞行模式解码与 MAVLink 设定点掩码（纯函数，不依赖 pymavlink，便于单测）。

HEARTBEAT.custom_mode 的位布局来自 PX4 的 px4_custom_mode.h：
bit16–23 = main_mode，bit24–31 = sub_mode。main_mode 是枚举而不是位标志，
必须用 == 比较（AUTO=4 与 OFFBOARD=6 做按位与会误判）。
"""

from __future__ import annotations

from .fc_base import FcMode

MAV_AUTOPILOT_PX4 = 12
MAV_MODE_FLAG_CUSTOM_MODE_ENABLED = 1
MAV_MODE_FLAG_SAFETY_ARMED = 128

PX4_MAIN_MODE_OFFBOARD = 6
_MAIN_MODES = {
    1: FcMode.MANUAL,
    2: FcMode.ALTCTL,
    3: FcMode.POSCTL,
    4: FcMode.AUTO,
    5: FcMode.ACRO,
    6: FcMode.OFFBOARD,
    7: FcMode.STABILIZED,
}

# SET_POSITION_TARGET_LOCAL_NED.type_mask：置 1 表示忽略该字段。
# bit0-2 位置 / bit3-5 速度 / bit6-8 加速度 / bit9 force / bit10 偏航 / bit11 偏航角速度
MASK_POS_YAW = 0x09F8  # 用 位置 + 偏航
MASK_VEL_YAWRATE = 0x05C7  # 用 速度 + 偏航角速度
MAV_FRAME_LOCAL_NED = 1


def decode_px4_mode(autopilot: int, base_mode: int, custom_mode: int) -> FcMode:
    if autopilot != MAV_AUTOPILOT_PX4 or not base_mode & MAV_MODE_FLAG_CUSTOM_MODE_ENABLED:
        return FcMode.UNKNOWN
    main_mode = (int(custom_mode) >> 16) & 0xFF
    return _MAIN_MODES.get(main_mode, FcMode.OTHER)


def is_armed(base_mode: int) -> bool:
    return bool(base_mode & MAV_MODE_FLAG_SAFETY_ARMED)
