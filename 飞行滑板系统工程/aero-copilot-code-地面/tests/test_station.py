# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：以 FakeComm/FakeVoice 驱动 GroundStation，验证正常流转、ack 超时、机载拒绝、
#     降落相位、FOLLOW 失败、非法/仅地面状态被忽略、status 缺 pose 丢弃、
#     协议不匹配播报、断链回到 IDLE。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.station.GroundStation、comm.TaskDispatchResult、
#     ground_station.models、parser.CommandParser。
# 接口契约：§2.2 ack、§2.3 status、§4 状态机、§5 超时/断链、§6.2 相位、§7 版本播报。
# 对外接口：无（测试类 TestGroundStationFlow）。
# =====================================================================
"""地面站状态机测试：正常流转、ack 超时、拒绝、FOLLOW 失败。"""

import unittest

from ground_station.comm import TaskDispatchResult
from ground_station.models import GroundState, Message, TaskState
from ground_station.parser import CommandParser
from ground_station.station import GroundStation


class FakeComm:
    def __init__(self, result):
        self.result = result
        self.sent = []
        self.on_status = None
        self.on_heartbeat = None
        self.on_link_change = None
        self.local_state = "IDLE"

    def sendTask(self, task):
        self.sent.append(task)
        return self.result

    def isLinkUp(self):
        return True


class FakeVoice:
    def __init__(self, answers=None):
        self.spoken = []
        self.answers = list(answers or [])
        self.at_eof = False

    def speak(self, text, block=False):
        self.spoken.append(text)

    def ask_confirmation(self, prompt):
        return self.answers.pop(0) if self.answers else True

    def startCapture(self):
        pass

    def stopCapture(self):
        pass

    def recognize(self, timeout=0.2):
        return None


def ok_result():
    return TaskDispatchResult(seq=1, acked=True, accepted=True, code=0, reason="")


def status_message(task_id, state, seq=1, phase=None, error_code=0):
    payload = {
        "state": state,
        "pose": {
            "x": 0.0,
            "y": 0.0,
            "z": 1.2,
            "timestamp": 1764835201200,
            "distance": -1.0,
            "yaw_error": 0.0,
        },
        "battery": 86.5,
        "error_code": error_code,
    }
    if phase:
        payload["phase"] = phase
    return Message.build("status", task_id, seq, payload)


def make_station(result=None, answers=None):
    comm = FakeComm(result or ok_result())
    voice = FakeVoice(answers)
    parser = CommandParser()
    station = GroundStation(comm, voice, parser, auto_confirm=True)
    return station, comm, voice


class TestGroundStationFlow(unittest.TestCase):
    def test_takeoff_flow_idle_to_patrol(self):
        station, comm, voice = make_station()
        station.handleText("起飞一米二")

        self.assertEqual(len(comm.sent), 1)
        self.assertEqual(station.state, GroundState.FLYING)
        task = station.current_task
        self.assertIsNotNone(task)
        self.assertEqual(task.state, TaskState.ACCEPTED)

        station.processStatus(status_message(task.task_id, TaskState.RUNNING, seq=2))
        self.assertEqual(station.state, GroundState.FLYING)
        self.assertAlmostEqual(station.pose.z, 1.2)

        station.processStatus(status_message(task.task_id, TaskState.SUCCEEDED, seq=3))
        self.assertEqual(station.state, GroundState.PATROL)
        self.assertIsNone(station.current_task)
        self.assertEqual(station.last_task.state, TaskState.SUCCEEDED)
        self.assertIn("起飞已执行", voice.spoken)

    def test_ack_timeout_returns_idle(self):
        timeout = TaskDispatchResult(seq=1, acked=False, accepted=False, code=None, reason="ack timeout")
        station, comm, voice = make_station(timeout)
        station.handleText("起飞一米二")

        self.assertEqual(station.state, GroundState.IDLE)
        self.assertIsNone(station.current_task)
        self.assertEqual(comm.sent[0].state, TaskState.TIMEOUT)
        self.assertIn("指令未送达", voice.spoken)

    def test_rejected_task_returns_idle(self):
        rejected = TaskDispatchResult(seq=1, acked=True, accepted=False, code=4002, reason="bad height")
        station, comm, voice = make_station(rejected)
        station.handleText("起飞一米二")

        self.assertEqual(station.state, GroundState.IDLE)
        self.assertEqual(comm.sent[0].state, TaskState.FAILED)
        self.assertTrue(any("拒绝" in text for text in voice.spoken))

    def test_landing_flow_and_phase(self):
        station, comm, voice = make_station()
        station.handleText("降落到七号码")
        self.assertEqual(station.state, GroundState.LANDING)

        task = station.current_task
        station.processStatus(
            status_message(task.task_id, TaskState.RUNNING, seq=2, phase="ALIGN")
        )
        self.assertEqual(station.state, GroundState.LANDING)
        self.assertEqual(station.landing_phase.value, "ALIGN")

        station.processStatus(status_message(task.task_id, TaskState.SUCCEEDED, seq=3))
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertIn("降落完成", voice.spoken)

    def test_follow_flow_and_lost_target(self):
        station, comm, voice = make_station()
        station.handleText("跟着我")
        self.assertEqual(station.state, GroundState.FOLLOWING)

        task = station.current_task
        station.processStatus(status_message(task.task_id, TaskState.RUNNING, seq=2))
        station.processStatus(
            status_message(task.task_id, TaskState.FAILED, seq=3, error_code=5101)
        )
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertTrue(any("跟随目标丢失" in text for text in voice.spoken))

    def test_unknown_command_does_not_send(self):
        station, comm, voice = make_station()
        station.handleText("来一段音乐")
        self.assertEqual(comm.sent, [])
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertIn("没听懂，请再说一次", voice.spoken)

    def test_onboard_ground_only_states_are_ignored(self):
        # 契约 §4：0/5/6 由地面产生，机载上报必须忽略，不能回退任务态。
        for bad_state in (TaskState.PENDING, TaskState.TIMEOUT, TaskState.CANCELED):
            station, _, _ = make_station()
            station.handleText("起飞一米二")
            task = station.current_task
            station.processStatus(status_message(task.task_id, bad_state, seq=2))
            self.assertEqual(task.state, TaskState.ACCEPTED, "state=%s" % bad_state)

    def test_illegal_transition_running_back_to_accepted_ignored(self):
        station, _, _ = make_station()
        station.handleText("起飞一米二")
        task = station.current_task

        station.processStatus(status_message(task.task_id, TaskState.RUNNING, seq=2))
        self.assertEqual(task.state, TaskState.RUNNING)

        station.processStatus(status_message(task.task_id, TaskState.ACCEPTED, seq=3))
        self.assertEqual(task.state, TaskState.RUNNING)

    def test_status_missing_pose_is_dropped(self):
        # 契约 §2.3：pose 必填；缺失时不能拿默认 0 位姿污染显示。
        station, _, _ = make_station()
        station.handleText("起飞一米二")
        task = station.current_task

        message = Message.build(
            "status",
            task.task_id,
            2,
            {"state": int(TaskState.RUNNING), "battery": 80.0, "error_code": 0},
        )
        station.processStatus(message)
        self.assertEqual(task.state, TaskState.ACCEPTED)
        self.assertIsNone(station.pose)
        self.assertIsNone(station.battery)

    def test_phase_only_meaningful_for_land(self):
        # 契约 §2.3 / §6.2：phase 仅 LAND 时出现。
        station, _, _ = make_station()
        station.handleText("起飞一米二")
        task = station.current_task

        station.processStatus(
            status_message(task.task_id, TaskState.RUNNING, seq=2, phase="ALIGN")
        )
        self.assertIsNone(station.landing_phase)

    def test_protocol_mismatch_speaks(self):
        # 契约 §7：主版本不一致 → 拒绝连接 + TTS「协议版本不匹配」。
        station, _, voice = make_station()
        station._enqueue_protocol_mismatch("2.0")
        station._drain_events()
        self.assertIn("协议版本不匹配", voice.spoken)

    def test_link_loss_resets_to_idle_without_exiting(self):
        station, _, voice = make_station()
        station.handleText("起飞一米二")
        self.assertIsNotNone(station.current_task)

        station._enqueue_link(False)
        station._drain_events()
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertIsNone(station.current_task)
        self.assertIn("链路断开", voice.spoken)


if __name__ == "__main__":
    unittest.main()
