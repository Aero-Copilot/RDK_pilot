"""机载执行器单测：接单校验/去重/状态机/任务闭环（用 FakeFc，不依赖 pymavlink）。"""

from __future__ import annotations

import time
import unittest

from ground_station.models import (
    AckCode,
    ErrorCode,
    Message,
    MsgType,
    TaskState,
    validate_status,
)

from Air.config import OnboardConfig
from Air.executor import MissionExecutor
from Air.fc_base import Command, FcMode, FcState, FlightController
from Air.frames import wrap_deg
from Air.pose_store import PoseStore


class FakeFc(FlightController):
    """简单运动学假飞控：位置设定点瞬移到目标；速度设定点按固定步长积分。"""

    def __init__(self, mode: FcMode = FcMode.OFFBOARD, battery=90.0) -> None:
        self.st = FcState(
            connected=True, mode=mode, armed=True,
            n=0.0, e=0.0, d=0.0, yaw_deg=0.0,
            battery_pct=battery, landed=None, pos_age_s=0.0,
        )
        self.setpoints = []
        self.disarmed = False
        self.respond = True  # False = 忽略设定点（模拟未离地/飞控不响应）

    def get_state(self) -> FcState:
        return FcState(**self.st.__dict__)

    def send_setpoint(self, cmd: Command) -> None:
        self.setpoints.append(cmd)
        if not self.respond:
            return
        if cmd.kind == "pos":
            self.st.n, self.st.e, self.st.d = cmd.a, cmd.b, cmd.c
        else:
            dt = 0.05
            self.st.n += cmd.a * dt
            self.st.e += cmd.b * dt
            self.st.d += cmd.c * dt
            self.st.yaw_deg = wrap_deg(self.st.yaw_deg + cmd.yaw_rate_dps * dt)
        z = -self.st.d
        if z <= 0.05:
            self.st.landed = True

    def disarm(self) -> bool:
        self.disarmed = True
        return True


class FakeLink:
    def __init__(self) -> None:
        self.busy = False
        self.acks = []
        self.statuses = []

    def send_ack(self, task_id, task_seq, accepted, code, reason="") -> bool:
        self.acks.append((task_id, task_seq, bool(accepted), int(code), reason))
        return True

    def send_status(self, task_id, payload) -> bool:
        self.statuses.append((task_id, payload))
        return True


def make_cfg(**kw) -> OnboardConfig:
    cfg = OnboardConfig()
    cfg.control_hz = 100.0
    cfg.status_period_s = 0.05
    cfg.offboard_debounce_s = 0.0
    cfg.liftoff_check_s = 0.1
    cfg.takeoff_budget_s = 5.0
    cfg.turn_budget_s = 5.0
    cfg.back_budget_s = 5.0
    cfg.climb_budget_s = 5.0
    cfg.align_budget_s = 3.0
    cfg.descent_budget_s = 8.0
    cfg.touch_budget_s = 5.0
    cfg.climb_rate_mps = 3.0
    cfg.max_xy_speed_mps = 2.0
    cfg.max_yaw_rate_dps = 90.0
    cfg.touch_descent_mps = 0.5
    cfg.align_hold_s = 0.2
    cfg.marker_max_age_s = 10.0
    cfg.marker_lost_timeout_s = 10.0
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


class ExecutorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fc = FakeFc()
        self.link = FakeLink()
        self.poses = PoseStore()
        self.cfg = make_cfg()
        self.ex = MissionExecutor(self.fc, self.link, self.cfg, pose_store=self.poses)
        self.ex.start()

    def tearDown(self) -> None:
        self.ex.stop()

    def task_msg(self, task_type: str, params: dict, task_id=1001, seq=1) -> Message:
        return Message.build(
            MsgType.TASK, task_id, seq, {"task_type": task_type, "params": params}
        )

    def wait_done(self, timeout=5.0) -> None:
        self.assertIsNotNone(self.ex._thread)
        self.ex._thread.join(timeout)
        self.assertFalse(self.ex._thread.is_alive(), "任务未在时限内结束")

    def final_state(self):
        states = [p["state"] for _, p in self.link.statuses]
        return states[-1] if states else None

    # ---------- 接单校验 ----------

    def test_unsupported_task_type_4001(self):
        self.ex.handle_task(self.task_msg("GO", {}))
        self.assertEqual(self.link.acks[-1][3], int(AckCode.UNSUPPORTED))
        self.assertFalse(self.link.acks[-1][2])

    def test_bad_params_4002(self):
        self.ex.handle_task(self.task_msg("TAKEOFF", {"height_m": 5.0}))
        self.assertEqual(self.link.acks[-1][3], int(AckCode.BAD_PARAMS))
        self.assertFalse(self.link.acks[-1][2])

    def test_low_battery_4004(self):
        self.fc.st.battery_pct = 10.0
        self.ex.handle_task(self.task_msg("TAKEOFF", {"height_m": 1.0}))
        self.assertEqual(self.link.acks[-1][3], int(AckCode.LOW_BATTERY))

    def test_battery_unknown_4004(self):
        self.fc.st.battery_pct = None
        self.ex.handle_task(self.task_msg("TAKEOFF", {"height_m": 1.0}))
        self.assertEqual(self.link.acks[-1][3], int(AckCode.LOW_BATTERY))

    def test_not_offboard_rejected(self):
        self.fc.st.mode = FcMode.POSCTL
        self.ex.handle_task(self.task_msg("TAKEOFF", {"height_m": 1.0}))
        accepted, code, reason = self.link.acks[-1][2], self.link.acks[-1][3], self.link.acks[-1][4]
        self.assertFalse(accepted)
        self.assertEqual(code, int(AckCode.BUSY))
        self.assertIn("OFFBOARD", reason)

    def test_not_armed_rejected(self):
        self.fc.st.armed = False  # OFFBOARD 但未解锁：机载不解锁，必须提前拒单
        self.ex.handle_task(self.task_msg("TAKEOFF", {"height_m": 1.0}))
        accepted, code, reason = self.link.acks[-1][2], self.link.acks[-1][3], self.link.acks[-1][4]
        self.assertFalse(accepted)
        self.assertEqual(code, int(AckCode.BUSY))
        self.assertIn("not armed", reason)

    def test_idle_stream_keeps_offboard_signal(self):
        """PX4 只有在持续收到设定点流时才允许切入 OFFBOARD；空闲时必须保持发流。"""
        time.sleep(0.15)
        first = len(self.fc.setpoints)
        self.assertGreater(first, 3, "空闲时应在发设定点流（否则 QGC 报 No offboard signal）")
        time.sleep(0.1)
        self.assertGreater(len(self.fc.setpoints), first)

    # ---------- 任务闭环 ----------

    def test_takeoff_success_status_flow(self):
        self.ex.handle_task(self.task_msg("TAKEOFF", {"height_m": 1.2}))
        self.assertTrue(self.link.acks[-1][2])
        self.assertEqual(self.link.acks[-1][3], int(AckCode.OK))
        self.wait_done()

        states = [p["state"] for _, p in self.link.statuses]
        self.assertEqual(states[0], int(TaskState.ACCEPTED))
        self.assertIn(int(TaskState.RUNNING), states)
        self.assertEqual(states[-1], int(TaskState.SUCCEEDED))
        self.assertEqual(states.count(int(TaskState.SUCCEEDED)), 1, "终态只能发一次")
        for _, payload in self.link.statuses:
            self.assertTrue(validate_status(payload), "status 必填字段必须合法")

        last = self.link.statuses[-1][1]
        self.assertAlmostEqual(last["pose"]["z"], 1.2, places=1)
        self.assertEqual(last["pose"]["distance"], -1.0)
        self.assertEqual(last["battery"], 90.0)

    def test_takeoff_no_liftoff_5001(self):
        self.fc.respond = False
        self.ex.handle_task(self.task_msg("TAKEOFF", {"height_m": 1.0}))
        self.wait_done()
        last = self.link.statuses[-1][1]
        self.assertEqual(last["state"], int(TaskState.FAILED))
        self.assertEqual(last["error_code"], int(ErrorCode.TAKEOFF_FAILED))

    def test_duplicate_task_only_acks(self):
        msg = self.task_msg("TAKEOFF", {"height_m": 1.0}, task_id=1001, seq=1)
        self.ex.handle_task(msg)
        self.wait_done()
        status_count = len(self.link.statuses)
        self.ex.handle_task(msg)  # 同 (task_id, seq) 原样重发
        self.assertEqual(len(self.link.acks), 2)
        self.assertTrue(self.link.acks[-1][2])
        self.assertEqual(len(self.link.statuses), status_count, "重复任务不得再次执行")

    def test_turn_90(self):
        self.ex.handle_task(self.task_msg("TURN", {"angle_deg": 90.0}))
        self.wait_done()
        self.assertEqual(self.final_state(), int(TaskState.SUCCEEDED))
        self.assertAlmostEqual(self.fc.st.yaw_deg, 90.0, delta=5.0)

    def test_back_moves_negative_x(self):
        self.fc.st.d = -1.0  # 已在 1 m 高
        self.ex.handle_task(self.task_msg("BACK", {"distance_m": 1.0}))
        self.wait_done()
        self.assertEqual(self.final_state(), int(TaskState.SUCCEEDED))
        anchor = self.ex._anchor
        x, _, _ = anchor.pos_from_ned(self.fc.st.n, self.fc.st.e, self.fc.st.d)
        self.assertAlmostEqual(x, -1.0, delta=0.2)

    def test_land_four_phases_and_disarm(self):
        self.fc.st.d = -1.0
        self.fc.st.landed = False
        # ALIGN 需要目标：喂一帧与当前水平位置重合的 DOG 位姿（对齐距离 0）
        self.poses.on_message(Message.build(
            "pose", 1, 1,
            {"subject": "DOG", "x": 0.0, "y": 0.0, "z": 0.0, "yaw_deg": 0.0, "valid": True},
        ))
        self.ex.handle_task(self.task_msg("LAND", {"marker_id": 7.0, "max_descent_mps": 0.3}))
        self.wait_done()
        self.assertEqual(self.final_state(), int(TaskState.SUCCEEDED))
        phases = {p.get("phase") for _, p in self.link.statuses if "phase" in p}
        self.assertIn("DESCENT", phases)
        self.assertTrue(self.fc.disarmed, "触地确认后应发 disarm")

    def test_follow_lost_target_5101(self):
        self.cfg.follow_deadband_m = 0.1
        self.ex.handle_task(self.task_msg("FOLLOW", {"lost_timeout_s": 1.0}))
        self.wait_done()
        last = self.link.statuses[-1][1]
        self.assertEqual(last["state"], int(TaskState.FAILED))
        self.assertEqual(last["error_code"], int(ErrorCode.FOLLOW_LOST))


if __name__ == "__main__":
    unittest.main()