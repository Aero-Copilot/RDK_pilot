# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证协议数据模型与消息信封：参数校验、§4 状态机合法流转、JSON 往返、
#     NDJSON 半包/粘包拆包、单行 4 KB/非 UTF-8 上限、status 必填字段校验、
#     task_id 取值范围、心跳保留 task_id、任务超时与 payload 可选字段。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.models、ground_station.comm.LineBuffer。
# 接口契约：§1 task_id∈[1,2147483647]、§2.3 status 必填、§3 参数范围、
#     §4 七态与合法流转、§5 执行超时、§6.1 FOLLOW 默认值。
# 对外接口：无（测试类 TestMissionTaskValidation / TestTaskStateMachine /
#     TestMessageEnvelope / TestEnvelopeLimits / TestLineBufferLimits /
#     TestStatusValidation / TestMissionTaskPayloadAndTimeout）。
# =====================================================================
"""数据模型与信封测试：参数校验、JSON 往返、NDJSON 拆包。"""

import json
import unittest

from ground_station.comm import LineBuffer
from ground_station.models import (
    MAX_LINE_BYTES,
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
    validate_status,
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


class TestEnvelopeLimits(unittest.TestCase):
    """契约 §1：单行 ≤ 4 KB；缺字段/类型错误/非 UTF-8 一律 ProtocolError。"""

    def test_encode_rejects_overlong_line(self):
        message = Message.build("status", 1001, 1, {"detail": "x" * MAX_LINE_BYTES})
        with self.assertRaises(ProtocolError):
            message.encode()

    def test_decode_rejects_overlong_line(self):
        with self.assertRaises(ProtocolError):
            Message.decode(b"x" * (MAX_LINE_BYTES + 1))

    def test_decode_rejects_non_utf8_and_empty(self):
        with self.assertRaises(ProtocolError):
            Message.decode(b"\xff\xfe\x00\n")
        with self.assertRaises(ProtocolError):
            Message.decode(b"   ")

    def test_decode_rejects_missing_or_invalid_fields(self):
        valid = {
            "protocol_version": "1.0",
            "msg_type": "status",
            "task_id": 1,
            "seq": 1,
            "ts": 1,
            "payload": {},
        }
        for key in valid:
            broken = dict(valid)
            broken.pop(key)
            with self.assertRaises(ProtocolError, msg="missing %s" % key):
                Message.decode(json.dumps(broken))

        for key, bad in (
            ("task_id", 0),
            ("task_id", TASK_ID_MAX + 1),
            ("seq", -1),
            ("payload", []),
            ("ts", "now"),
            ("msg_type", ""),
        ):
            broken = dict(valid)
            broken[key] = bad
            with self.assertRaises(ProtocolError, msg="%s=%r" % (key, bad)):
                Message.decode(json.dumps(broken))


class TestLineBufferLimits(unittest.TestCase):
    def test_unterminated_overlong_line_is_discarded(self):
        buffer = LineBuffer(max_line=16)
        self.assertEqual(buffer.feed(b"x" * 17), [])
        # 超长缓冲被清空后，后续完整行仍能解析，不会被旧数据污染
        self.assertEqual(buffer.feed(b'{"a":1}\n'), [b'{"a":1}'])

    def test_crlf_and_empty_lines_are_ignored(self):
        buffer = LineBuffer()
        self.assertEqual(buffer.feed(b"\r\n\r\n"), [])
        self.assertEqual(buffer.feed(b'{"a":1}\r\n'), [b'{"a":1}'])


class TestStatusValidation(unittest.TestCase):
    """契约 §2.3：status 必填字段校验；非法整条丢弃。"""

    @staticmethod
    def _payload(**overrides):
        payload = {
            "state": 2,
            "pose": {
                "x": 0.0,
                "y": 0.0,
                "z": 1.2,
                "timestamp": 1,
                "distance": -1.0,
                "yaw_error": 0.0,
            },
            "battery": 86.5,
            "error_code": 0,
        }
        payload.update(overrides)
        return payload

    def test_accepts_valid_status_and_boundaries(self):
        self.assertTrue(validate_status(self._payload()))
        self.assertTrue(validate_status(self._payload(battery=0)))
        self.assertTrue(validate_status(self._payload(battery=100)))

    def test_rejects_bad_state(self):
        for bad in (-1, 7, "2", True, None):
            self.assertFalse(validate_status(self._payload(state=bad)), bad)

    def test_rejects_bad_pose(self):
        self.assertFalse(validate_status(self._payload(pose=None)))
        base_pose = self._payload()["pose"]
        for field in ("x", "y", "z", "timestamp", "distance", "yaw_error"):
            missing = dict(base_pose)
            missing.pop(field)
            self.assertFalse(validate_status(self._payload(pose=missing)), "missing %s" % field)

            wrong_type = dict(base_pose)
            wrong_type[field] = "1"
            self.assertFalse(validate_status(self._payload(pose=wrong_type)), "str %s" % field)

        bool_value = dict(base_pose)
        bool_value["x"] = True
        self.assertFalse(validate_status(self._payload(pose=bool_value)))

    def test_rejects_bad_battery_and_error_code(self):
        for bad in (-0.1, 100.1, True, "86", None):
            self.assertFalse(validate_status(self._payload(battery=bad)), repr(bad))
        for bad in (0.5, "0", True, None):
            self.assertFalse(validate_status(self._payload(error_code=bad)), repr(bad))


class TestMissionTaskPayloadAndTimeout(unittest.TestCase):
    def test_validate_missing_required_and_non_numeric(self):
        ok, reason = MissionTask(1001, TaskType.TAKEOFF, {}).validate()
        self.assertFalse(ok)
        self.assertIn("missing", reason)

        ok, reason = MissionTask(1001, TaskType.TAKEOFF, {"height_m": "1.2"}).validate()
        self.assertFalse(ok)
        self.assertIn("number", reason)

        ok, _ = MissionTask(1001, TaskType.TAKEOFF, {"height_m": True}).validate()
        self.assertFalse(ok)

    def test_land_marker_must_be_integer(self):
        ok, reason = MissionTask(1001, TaskType.LAND, {"marker_id": 7.5}).validate()
        self.assertFalse(ok)
        self.assertIn("integer", reason)
        self.assertTrue(MissionTask(1001, TaskType.LAND, {"marker_id": 7.0}).isValid())

        # from_payload 走 with_defaults：非整数 marker 先四舍五入再校验
        task = MissionTask.from_payload(
            1001, {"task_type": "LAND", "params": {"marker_id": 7.4}}
        )
        self.assertAlmostEqual(task.params["marker_id"], 7.0)

    def test_effective_timeout_uses_contract_defaults(self):
        self.assertAlmostEqual(
            make_task(TaskType.TAKEOFF, {"height_m": 1.2}).effective_timeout(), 30.0
        )
        self.assertAlmostEqual(
            make_task(TaskType.LAND, {"marker_id": 7}).effective_timeout(), 90.0
        )
        self.assertEqual(make_task(TaskType.FOLLOW, {}).effective_timeout(), 0.0)

        explicit = MissionTask(1001, TaskType.TURN, {"angle_deg": 90}, timeout_s=2.5)
        self.assertAlmostEqual(explicit.effective_timeout(), 2.5)

    def test_to_payload_contains_optional_fields(self):
        task = MissionTask(
            1001,
            TaskType.TAKEOFF,
            {"height_m": 1.2},
            source_text="起飞一米二",
            timeout_s=5.0,
            confirmed=True,
        )
        payload = task.to_payload()
        self.assertEqual(payload["source_text"], "起飞一米二")
        self.assertAlmostEqual(payload["timeout_s"], 5.0)
        self.assertTrue(payload["confirmed"])

        minimal = MissionTask(1001, TaskType.TURN, {"angle_deg": 90}).to_payload()
        self.assertNotIn("source_text", minimal)
        self.assertNotIn("timeout_s", minimal)
        self.assertNotIn("confirmed", minimal)


if __name__ == "__main__":
    unittest.main()
