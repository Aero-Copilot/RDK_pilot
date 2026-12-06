"""遥控模式门控：自主任务只在遥控把飞行模式拨到 OFFBOARD 时才被允许。

机载不会自己切模式，也不会自己解锁，模式切换权完全在遥控手里：
- 遥控在 OFFBOARD：地面任务可被接受并执行；
- 遥控拨出 OFFBOARD（手动 / 定高 / 定点 / 降落…）：立刻放弃控制，运行中任务以 FAILED 收尾；
- 只有 OFFBOARD 稳定 debounce_s 后才放行，避免拨杆抖动或刚拨入时 PX4 还没接管就开始动作。

飞控数据超时也视为不放行：此时无法确认 PX4 当前处于什么模式。
接单线程、执行线程、门控心跳线程都会并发调用 update，内部加锁。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Optional

from .fc_base import FcMode, FcState


@dataclass(frozen=True)
class GateState:
    ok: bool  # 自主任务放行
    offboard: bool  # 飞控数据新鲜且遥控在 OFFBOARD（不含去抖）
    reason: str  # 不放行时的人读原因；ok 时为空


class RcGate:
    def __init__(self, debounce_s: float, fc_timeout_s: float) -> None:
        self.debounce_s = debounce_s
        self.fc_timeout_s = fc_timeout_s
        self._since: Optional[float] = None
        self._lock = threading.Lock()

    def update(self, st: FcState, now: float) -> GateState:
        with self._lock:
            if not st.connected:
                self._since = None
                return GateState(False, False, "FC link lost")
            if not st.fresh(self.fc_timeout_s):
                self._since = None
                return GateState(False, False, "FC position data stale")
            if st.mode is not FcMode.OFFBOARD:
                self._since = None
                return GateState(False, False, "RC mode is %s, need OFFBOARD" % st.mode.value)
            if self._since is None:
                self._since = now
            if now - self._since < self.debounce_s:
                return GateState(False, True, "OFFBOARD debouncing")
            return GateState(True, True, "")
