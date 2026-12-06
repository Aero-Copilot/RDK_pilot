"""地面经 TCP 转发的目标位姿缓存（接口设计 IF-02：msg_type="pose"，协议 1.1 追加类型）。

新鲜度只用本地接收时钟判断：契约 §9-Q5 指出两端无 NTP，时间戳可能差数秒，
消息里的 timestamp 只用于日志。seq 回退或重复的帧丢弃；新连接要 reset()，
否则地面重启后 seq 从头计数，会被误判成回退而永久丢帧。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from ground_station.models import Message

logger = logging.getLogger("air.pose")

SUBJECTS = ("DOG", "DRONE")


@dataclass(frozen=True)
class TargetPose:
    x: float
    y: float
    z: float
    yaw_deg: float
    valid: bool
    rx_t: float  # 本地接收时刻（单调时钟）
    ts: int  # 发送端时间戳，仅日志


class PoseStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._poses: Dict[str, TargetPose] = {}
        self._seq: Dict[str, int] = {}

    def reset(self) -> None:
        with self._lock:
            self._poses.clear()
            self._seq.clear()

    def update(
        self,
        subject: str,
        x: float,
        y: float,
        z: float,
        yaw_deg: float,
        valid: bool = True,
        seq: Optional[int] = None,
        ts: int = 0,
    ) -> bool:
        with self._lock:
            if seq is not None:
                last = self._seq.get(subject)
                if last is not None and seq <= last:
                    logger.debug("丢弃回退/重复 pose：%s seq=%s last=%s", subject, seq, last)
                    return False
                self._seq[subject] = seq
            self._poses[subject] = TargetPose(x, y, z, yaw_deg, valid, self._clock(), ts)
        return True

    def on_message(self, message: Message) -> bool:
        p = message.payload
        subject = p.get("subject")
        if subject not in SUBJECTS:
            logger.warning("pose 缺少合法 subject：%r", subject)
            return False
        values = []
        for key in ("x", "y", "z", "yaw_deg"):
            v = p.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                logger.warning("pose.%s 非法：%r，丢弃", key, v)
                return False
            values.append(float(v))
        valid = p.get("valid")
        if not isinstance(valid, bool):
            logger.warning("pose.valid 非法：%r，丢弃", valid)
            return False
        ts = p.get("timestamp")
        return self.update(
            subject, values[0], values[1], values[2], values[3], valid,
            seq=message.seq, ts=int(ts) if isinstance(ts, int) and not isinstance(ts, bool) else 0,
        )

    def get(self, subject: str, max_age_s: float) -> Optional[TargetPose]:
        """返回新鲜且 valid 的位姿；过期或遮挡返回 None。"""
        with self._lock:
            pose = self._poses.get(subject)
        if pose is None or not pose.valid:
            return None
        if self._clock() - pose.rx_t > max_age_s:
            return None
        return pose
