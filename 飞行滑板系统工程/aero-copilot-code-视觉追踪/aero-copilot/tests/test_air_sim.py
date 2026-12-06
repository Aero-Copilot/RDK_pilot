"""Air 端无飞控演示闭环：SimFc（模拟 PX4 + 遥控拨杆）↔ 真实地面 CommLink。

覆盖"遥控切换模型"的三条主线：
1. 遥控不在 OFFBOARD → 任务被拒（4003）；
2. 拨到 OFFBOARD + 解锁 → 任务接单并执行到 SUCCEEDED；
3. 执行中拨回 POSCTL → 机载放弃控制，任务以 FAILED 收尾。
"""

from __future__ import annotations

import socket
import time
import unittest

from Air.config import OnboardConfig
from Air.executor import MissionExecutor
from Air.fc_base import FcMode
from Air.link import OnboardLink
from Air.pose_store import PoseStore
from Air.sim_fc import SimFc
from ground_station.comm import CommLink
from ground_station.models import MissionTask, TaskState, TaskType


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_until(predicate, timeout=8.0, interval=0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class AirSimRig:
    def __init__(self, blind_land: bool = False) -> None:
        self.port = free_port()
        self.cfg = OnboardConfig()
        self.cfg.host = "127.0.0.1"
        self.cfg.port = self.port
        self.cfg.allow_blind_land = blind_land
        self.fc = SimFc()
        self.poses = PoseStore()
        self.link = OnboardLink("127.0.0.1", self.port, heartbeat_interval=0.2, link_timeout=3.0)
        self.executor = MissionExecutor(self.fc, self.link, self.cfg, pose_store=self.poses)
        self.link.on_task = self.executor.handle_task
        self.link.on_link_change = self.executor.on_link_change
        self.states = []
        self.ground = CommLink(
            host="127.0.0.1", port=self.port, mode="client",
            heartbeat_interval=0.2, link_timeout=3.0,
        )
        self.ground.on_status = lambda msg: self.states.append(msg.payload["state"])

    def start(self) -> "AirSimRig":
        self.fc.start()
        self.link.start()
        self.executor.start()
        self.ground.start()
        assert wait_until(self.ground.isLinkUp, 5.0), "地面 client 未连上机载 server"
        return self

    def close(self) -> None:
        self.ground.stop()
        self.link.stop()
        self.executor.stop()
        self.fc.stop()


class TestRemoteControllerGate(unittest.TestCase):
    def _rig(self, blind_land: bool = False) -> AirSimRig:
        rig = AirSimRig(blind_land=blind_land).start()
        self.addCleanup(rig.close)
        return rig

    def test_task_rejected_while_not_offboard(self):
        rig = self._rig()
        result = rig.ground.sendTask(
            MissionTask(task_id=3001, task_type=TaskType.TAKEOFF, params={"height_m": 1.0})
        )
        self.assertTrue(result.acked, result.reason)
        self.assertFalse(result.accepted)
        self.assertEqual(result.code, 4003)
        self.assertIn("OFFBOARD", result.reason)

    def test_takeoff_after_pilot_switches_offboard(self):
        rig = self._rig()
        rig.fc.arm()
        rig.fc.set_mode(FcMode.OFFBOARD)
        time.sleep(0.5)  # 去抖窗口

        result = rig.ground.sendTask(
            MissionTask(task_id=3002, task_type=TaskType.TAKEOFF, params={"height_m": 1.0})
        )
        self.assertTrue(result.accepted, result.reason)

        self.assertTrue(
            wait_until(lambda: int(TaskState.SUCCEEDED) in rig.states, 10.0),
            "起飞未在 10 s 内成功：%s" % rig.states,
        )
        self.assertAlmostEqual(rig.fc.get_state().d, -1.0, delta=0.15, msg="未到 1 m 高度")

    def test_rc_takeover_aborts_running_task(self):
        rig = self._rig()
        rig.fc.arm()
        rig.fc.set_mode(FcMode.OFFBOARD)
        time.sleep(0.5)

        takeoff = rig.ground.sendTask(
            MissionTask(task_id=3003, task_type=TaskType.TAKEOFF, params={"height_m": 1.0})
        )
        self.assertTrue(takeoff.accepted, takeoff.reason)
        self.assertTrue(wait_until(lambda: int(TaskState.SUCCEEDED) in rig.states, 10.0))

        rig.states.clear()
        back = rig.ground.sendTask(
            MissionTask(task_id=3004, task_type=TaskType.BACK, params={"distance_m": 3.0})
        )
        self.assertTrue(back.accepted, back.reason)
        self.assertTrue(wait_until(lambda: int(TaskState.RUNNING) in rig.states, 3.0))

        rig.fc.set_mode(FcMode.POSCTL)  # 遥控拨回手动/定点
        self.assertTrue(
            wait_until(lambda: int(TaskState.FAILED) in rig.states, 5.0),
            "遥控接管后任务未以 FAILED 收尾：%s" % rig.states,
        )
        self.assertFalse(
            int(TaskState.SUCCEEDED) in rig.states, "接管后不得假装成功",
        )

    def test_land_without_vision_on_bench(self):
        """台架演示：无视觉源时 allow_blind_land=true，LAND 走完四相位并停桨。"""
        rig = self._rig(blind_land=True)
        rig.fc.arm()
        rig.fc.set_mode(FcMode.OFFBOARD)
        time.sleep(0.5)

        takeoff = rig.ground.sendTask(
            MissionTask(task_id=3010, task_type=TaskType.TAKEOFF, params={"height_m": 1.0})
        )
        self.assertTrue(takeoff.accepted, takeoff.reason)
        self.assertTrue(wait_until(lambda: int(TaskState.SUCCEEDED) in rig.states, 10.0))

        rig.states.clear()
        land = rig.ground.sendTask(
            MissionTask(task_id=3011, task_type=TaskType.LAND,
                        params={"marker_id": 7.0, "max_descent_mps": 0.3})
        )
        self.assertTrue(land.accepted, land.reason)
        self.assertTrue(
            wait_until(lambda: int(TaskState.SUCCEEDED) in rig.states, 15.0),
            "盲降未完成：%s" % rig.states,
        )
        self.assertFalse(rig.fc.get_state().armed, "触地后应已停桨")
        self.assertGreater(rig.fc.get_state().d, -0.1, "应已降到起飞面附近")


if __name__ == "__main__":
    unittest.main()
