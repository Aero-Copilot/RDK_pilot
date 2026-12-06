# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证协议数据模型与消息信封：参数校验、§4 状态机合法流转、JSON 往返、
#     NDJSON 半包/粘包拆包、task_id 取值范围、心跳保留 task_id。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.models、ground_station.comm.LineBuffer。
# 接口契约：§1 task_id∈[1,2147483647]、§3 参数范围、§4 七态与合法流转、
#     §6.1 FOLLOW 默认值。
# 对外接口：无（测试类 TestMissionTaskValidation / TestTaskStateMachine / TestMessageEnvelope）。
# =====================================================================
"""数据模型与信封测试：参数校验、JSON 往返、NDJSON 拆包。"""

import json
import unittest

from ground_station.comm import LineBuffer
from ground_station.models import (
    TASK_ID_MAX,
    TASK_ID_MIN,
    HEARTBEAT_TASK_ID,
    InvalidParams,
    Message,
    MissionTask,
    MsgType,
    ProtocolError,
    TaskState,
    TaskType,
    UnsupportedTaskType,
)


def make_task(task_type, params, task_id=1001):
    return MissionTask(task_id=task_id, task_type=task_type, params=params).with_defaults()


class TestMissionTaskValidation(unittest.TestCase):
    def test_takeoff_height_out_of_range_rejected(self):
        task = make_task(TaskType.TAKEOFF, {"height_m": 3.5})
        ok, reason = task.validate()
        self.assertFalse(ok)
        self.assertIn("height_m", reason)
        self.assertFalse(task.isValid())

    def test_valid_tasks_and_land_defaults(self):
        takeoff = make_task(TaskType.TAKEOFF, {"height_m": 1.2})
        self.assertTrue(takeoff.isValid())

        land = make_task(TaskType.LAND, {"marker_id": 7})
        self.assertTrue(land.isValid())
        self.assertAlmostEqual(land.params["max_descent_mps"], 0.3)

        follow = MissionTask(task_id=1005, task_type=TaskType.FOLLOW, params={}).with_defaults()
        self.assertTrue(follow.isValid())
        self.assertAlmostEqual(follow.params["follow_distance_m"], 1.5)

    def test_turn_and_marker_bounds(self):
        self.assertFalse(make_task(TaskType.TURN, {"angle_deg": 181}).isValid())
        self.assertFalse(make_task(TaskType.LAND, {"marker_id": 0}).isValid())
        self.assertFalse(make_task(TaskType.BACK, {"distance_m": 0.1}).isValid())

    def test_from_payload_rejects_unknown_type_and_bad_params(self):
        with self.assertRaises(UnsupportedTaskType):
            MissionTask.from_payload(1001, {"task_type": "HOVER", "params": {}})
        with self.assertRaises(InvalidParams):
            MissionTask.from_payload(1002, {"task_type": "TAKEOFF", "params": {"height_m": 9}})


class TestTaskStateMachine(unittest.TestCase):
    """契约 §4：7 态 + 合法流转 + 终态不可回退。"""

    def test_state_enum_matches_contract(self):
        self.assertEqual([int(state) for state in TaskState], [0, 1, 2, 3, 4, 5, 6])

    def test_legal_transitions(self):
        legal = [
            (TaskState.PENDING, TaskState.ACCEPTED),
            (TaskState.PENDING, TaskState.TIMEOUT),
            (TaskState.ACCEPTED, TaskState.RUNNING),
            (TaskState.ACCEPTED, TaskState.TIMEOUT),
            (TaskState.ACCEPTED, TaskState.CANCELED),
            (TaskState.RUNNING, TaskState.SUCCEEDED),
            (TaskState.RUNNING, TaskState.FAILED),
            (TaskState.RUNNING, TaskState.CANCELED),
        ]
        for current, new in legal:
            self.assertTrue(TaskState.can_transition(current, new), "%s -> %s" % (current, new))

    def test_illegal_transitions_and_terminal_states(self):
        illegal = [
            (TaskState.PENDING, TaskState.RUNNING),
            (TaskState.PENDING, TaskState.SUCCEEDED),
            # §4 的合法流转表没有 2→5（§5 的执行超时与 §4 冲突，见 README 待确认项）
            (TaskState.RUNNING, TaskState.TIMEOUT),
            (TaskState.ACCEPTED, TaskState.SUCCEEDED),
            (TaskState.SUCCEEDED, TaskState.RUNNING),
            (TaskState.FAILED, TaskState.RUNNING),
            (TaskState.TIMEOUT, TaskState.RUNNING),
            (TaskState.CANCELED, TaskState.RUNNING),
        ]
        for current, new in illegal:
            self.assertFalse(TaskState.can_transition(current, new), "%s -> %s" % (current, new))

        for state in (
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.TIMEOUT,
            TaskState.CANCELED,
        ):
            self.assertTrue(state.is_terminal)
        self.assertFalse(TaskState.RUNNING.is_terminal)
        # 同态重发属于幂等，允许
        self.assertTrue(TaskState.can_transition(TaskState.RUNNING, TaskState.RUNNING))


class TestMessageEnvelope(unittest.TestCase):
    def test_roundtrip(self):
        message = Message.build(
            MsgType.TASK,
            task_id=1001,
            seq=1,
            payload={"task_type": "TAKEOFF", "params": {"height_m": 1.2}},
        )
        decoded = Message.decode(message.encode())
        self.assertEqual(decoded.to_dict(), message.to_dict())
        self.assertEqual(decoded.protocol_version, "1.0")

    def test_task_id_must_stay_in_contract_range(self):
        # 契约 §1：task_id ∈ [1, 2147483647]，心跳也不例外。
        for bad in (0, -1, TASK_ID_MIN - 1, TASK_ID_MAX + 1):
            message = Message.build("heartbeat", bad, 1, {"state": "IDLE"})
            with self.assertRaises(ProtocolError, msg="task_id=%s" % bad):
                Message.decode(message.encode())

        for good in (TASK_ID_MIN, TASK_ID_MAX):
            message = Message.build("heartbeat", good, 1, {"state": "IDLE"})
            self.assertEqual(Message.decode(message.encode()).task_id, good)

    def test_heartbeat_uses_reserved_task_id(self):
        self.assertEqual(HEARTBEAT_TASK_ID, 1)
        message = Message.build("heartbeat", HEARTBEAT_TASK_ID, 3, {"state": "IDLE"})
        self.assertEqual(Message.decode(message.encode()).task_id, 1)

    def test_line_buffer_handles_partial_and_sticky_packets(self):
        first = Message.build("ack", 1001, 1, {"accepted": True, "code": 0}).encode()
        second = Message.build("status", 1001, 2, {"state": 2}).encode()
        stream = first + second

        buffer = LineBuffer()
        self.assertEqual(buffer.feed(stream[:10]), [])
        lines = buffer.feed(stream[10:])
        self.assertEqual(len(lines), 2)
        self.assertEqual(Message.decode(lines[0]).msg_type, "ack")
        self.assertEqual(Message.decode(lines[1]).payload["state"], 2)

        # 单行 JSON 不允许换行美化
        self.assertEqual(json.loads(first.decode("utf-8"))["protocol_version"], "1.0")


if __name__ == "__main__":
    unittest.main()
