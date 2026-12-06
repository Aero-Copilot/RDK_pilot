# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证假机载端：非法参数/缺必填 4002、未知类型 4001、FOLLOW 默认填充、
#     重复任务只补 ack、正忙 4003、心跳保留 task_id、主版本拒绝/次版本放行。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.mock_onboard.MockOnboard、ground_station.models。
# 接口契约：§2.2 ack 码、§3 参数校验、§5 去重只补 ack、§6.1 FOLLOW。
# 对外接口：无（测试类 TestMockOnboardValidation）。
# =====================================================================
"""假机载端测试：非法任务拒绝、重复任务只补 ack。"""

import unittest

from ground_station.mock_onboard import MockOnboard
from ground_station.models import AckCode, Message, TaskType


def task_message(task_id=1001, seq=1, task_type="TAKEOFF", params=None):
    return Message.build(
        "task",
        task_id,
        seq,
        {"task_type": task_type, "params": params if params is not None else {"height_m": 1.2}},
    )


class _FakeSocket:
    """一次 recv 返回预置字节，随后 EOF；供 _read_loop 单元测试。"""

    def __init__(self, payload):
        self.payload = payload

    def recv(self, size):
        data, self.payload = self.payload, b""
        return data


class TestMockOnboardValidation(unittest.TestCase):
    def test_invalid_params_rejected_4002(self):
        task, code, reason = MockOnboard.validateTask(
            task_message(params={"height_m": 5.0})
        )
        self.assertIsNone(task)
        self.assertEqual(code, int(AckCode.BAD_PARAMS))
        self.assertIn("height_m", reason)

    def test_unsupported_type_rejected_4001(self):
        task, code, _ = MockOnboard.validateTask(task_message(task_type="HOVER"))
        self.assertIsNone(task)
        self.assertEqual(code, int(AckCode.UNSUPPORTED))

    def test_missing_required_param_rejected_4002(self):
        task, code, reason = MockOnboard.validateTask(task_message(params={}))
        self.assertIsNone(task)
        self.assertEqual(code, int(AckCode.BAD_PARAMS))
        self.assertIn("height_m", reason)

    def test_valid_follow_gets_defaults(self):
        task, code, reason = MockOnboard.validateTask(
            task_message(task_type="FOLLOW", params={})
        )
        self.assertIsNotNone(task)
        self.assertEqual(code, int(AckCode.OK))
        self.assertEqual(task.task_type, TaskType.FOLLOW)
        self.assertAlmostEqual(task.params["follow_distance_m"], 1.5)
        self.assertEqual(reason, "")

    def test_duplicate_task_only_acks_again(self):
        mock = MockOnboard(time_scale=0.01)
        sent = []
        mock._send_raw = lambda data: sent.append(Message.decode(data)) or True
        message = task_message()

        mock._handle_task(message)
        mock._handle_task(message)
        mock.stop()

        acks = [item for item in sent if item.msg_type == "ack"]
        self.assertEqual(len(acks), 2)
        self.assertEqual({item.seq for item in acks}, {1})
        self.assertTrue(all(item.payload["accepted"] for item in acks))

    def test_busy_rejects_new_task_4003(self):
        mock = MockOnboard()
        mock._task = object()  # 模拟正在执行
        sent = []
        mock._send_raw = lambda data: sent.append(Message.decode(data)) or True

        mock._handle_task(task_message(task_id=1002, seq=2))
        self.assertEqual(sent[0].payload["code"], int(AckCode.BUSY))
        self.assertFalse(sent[0].payload["accepted"])

    def test_heartbeat_uses_reserved_task_id(self):
        mock = MockOnboard()
        sent = []
        mock._send_raw = lambda data: sent.append(Message.decode(data)) or True

        mock._send_heartbeat()
        self.assertEqual(sent[0].msg_type, "heartbeat")
        self.assertEqual(sent[0].task_id, 1)

    def test_major_version_mismatch_is_rejected(self):
        # 契约 §7：接收方主版本不一致必须拒绝连接。mock 代表机载端，也须一致。
        mock = MockOnboard()
        handled = []
        mock._handle_message = handled.append
        message = Message.build("heartbeat", 1, 1, {"state": 0}, protocol_version="2.0")

        with self.assertLogs("ground.mock", level="ERROR") as logs:
            mock._read_loop(_FakeSocket(message.encode()))

        self.assertEqual(handled, [])
        self.assertIn("主版本", "\n".join(logs.output))

    def test_minor_version_mismatch_is_accepted(self):
        # 契约 §7：次版本不一致正常通信。
        mock = MockOnboard()
        handled = []
        mock._handle_message = handled.append
        message = Message.build("heartbeat", 1, 1, {"state": 0}, protocol_version="1.9")

        mock._read_loop(_FakeSocket(message.encode()))

        self.assertEqual(len(handled), 1)
        self.assertEqual(handled[0].protocol_version, "1.9")


if __name__ == "__main__":
    unittest.main()
