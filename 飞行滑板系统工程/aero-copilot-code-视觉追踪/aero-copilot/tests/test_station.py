# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：以 FakeComm/FakeVoice 驱动 GroundStation，验证正常流转、ack 超时、机载拒绝、
#     降落相位、FOLLOW 失败/退出、非法/仅地面状态被忽略、status 缺 pose 丢弃、
#     协议不匹配播报、断链回到 IDLE、任务执行中拒绝新指令、执行超时、
#     runEventLoop 主循环与 EOF 退出、终端状态行 stale/TTY 渲染。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.station.GroundStation、comm.TaskDispatchResult、
#     ground_station.models、parser.CommandParser。
# 接口契约：§2.2 ack、§2.3 status、§4 状态机、§5 超时/断链、§6.2 相位、§7 版本播报。
# 对外接口：无（测试类 TestGroundStationFlow / TestGroundStationGuardrails /
#     TestRunEventLoop / TestDisplayStatus）。
# =====================================================================
"""地面站状态机测试：正常流转、ack 超时、拒绝、FOLLOW 失败。"""

import threading
import time
import unittest
from unittest.mock import patch

from ground_station.comm import TaskDispatchResult
from ground_station.models import GroundState, Message, TaskState, TaskType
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

    def test_follow_manual_exit_only_matches_exact_phrase(self):
        station, comm, voice = make_station()
        station.handleText("跟着我")
        task = station.current_task
        station.handleText("不要退出跟随")
        self.assertIs(station.current_task, task)
        station.processStatus(status_message(task.task_id, TaskState.RUNNING))
        station.handleText("退出跟随")
        self.assertIsNone(station.current_task)
        self.assertEqual(task.state, TaskState.CANCELED)
        self.assertEqual(len(comm.sent), 1)
        self.assertIn("机载停止未确认", voice.spoken[-1])
        station.processStatus(status_message(task.task_id, TaskState.RUNNING, seq=2))
        self.assertEqual(task.state, TaskState.CANCELED)

    def test_follow_deadline_is_local_and_does_not_slide(self):
        from unittest.mock import patch
        station, comm, _ = make_station()
        with patch("ground_station.station.time.monotonic", return_value=10):
            station.handleText("跟着我")
        task = station.current_task
        self.assertNotIn("timeout_s", task.to_payload())
        deadline = 10 + station.follow_timeout_s
        with patch("ground_station.station.time.monotonic", return_value=deadline - 1):
            station.processStatus(status_message(task.task_id, TaskState.RUNNING))
            station._check_timeouts()
            self.assertIs(station.current_task, task)
        with patch("ground_station.station.time.monotonic", return_value=deadline):
            station._check_timeouts()
        self.assertEqual(station.last_task.state, TaskState.TIMEOUT)
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertEqual(len(comm.sent), 1)

    def test_terminal_status_without_ack_finishes_task(self):
        result = TaskDispatchResult(1, False, True, None, "", TaskState.SUCCEEDED)
        station, _, _ = make_station(result)
        station.handleText("起飞一米二")
        station.processStatus(status_message(station.current_task.task_id, TaskState.SUCCEEDED))
        self.assertEqual(station.last_task.state, TaskState.SUCCEEDED)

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

        task = station.current_task
        station._enqueue_link(False)
        station._drain_events()
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertIsNone(station.current_task)
        self.assertIs(station.last_task, task)
        self.assertEqual(station.last_task.state, TaskState.TIMEOUT)
        self.assertIn("链路断开", voice.spoken)


class ScriptedVoice(FakeVoice):
    """按脚本返回识别文本；脚本耗尽后置 at_eof，供 runEventLoop 退出。"""

    def __init__(self, texts=()):
        super().__init__()
        self.texts = list(texts)
        self.start_count = 0
        self.stop_count = 0

    def startCapture(self):
        self.start_count += 1

    def stopCapture(self):
        self.stop_count += 1

    def recognize(self, timeout=0.2):
        if self.texts:
            return self.texts.pop(0)
        self.at_eof = True
        return None


class TestGroundStationGuardrails(unittest.TestCase):
    def test_new_command_while_task_running_is_rejected(self):
        station, comm, voice = make_station()
        station.handleText("起飞一米二")
        station.handleText("右转90度")

        self.assertEqual(len(comm.sent), 1)
        self.assertEqual(station.state, GroundState.FLYING)
        self.assertIn("当前任务尚未结束", voice.spoken)

    def test_exit_follow_phrase_while_idle_does_not_start_follow(self):
        # 「退出跟随」包含关键词「跟随」；空闲时必须拦下，不能被解析成新 FOLLOW 任务。
        station, comm, voice = make_station()
        station.handleText("退出跟随")

        self.assertEqual(comm.sent, [])
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertIsNone(station.current_task)
        self.assertIn("当前没有跟随任务", voice.spoken)

    def test_non_follow_task_execution_timeout_sets_task_timeout(self):
        # 契约 §5：执行超时地面置 state=5 并回 IDLE（与 §4 的 2→5 冲突已标 TODO）。
        station, comm, voice = make_station()
        with patch("ground_station.station.time.monotonic", return_value=100.0):
            station.handleText("起飞一米二")
        self.assertEqual(station.state, GroundState.FLYING)

        with patch("ground_station.station.time.monotonic", return_value=130.0):
            station._check_timeouts()

        self.assertEqual(station.last_task.state, TaskState.TIMEOUT)
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertIsNone(station.current_task)
        self.assertIn("执行超时，机载停止未确认", voice.spoken)

    def test_negated_command_is_not_dispatched(self):
        station, comm, voice = make_station()
        station.handleText("不要后退三米")

        self.assertEqual(comm.sent, [])
        self.assertEqual(station.state, GroundState.IDLE)
        self.assertIn("没听懂，请再说一次", voice.spoken)

    def test_status_for_other_task_is_ignored(self):
        station, _, _ = make_station()
        station.handleText("起飞一米二")
        task = station.current_task

        station.processStatus(status_message(task.task_id + 1, TaskState.SUCCEEDED, seq=2))
        self.assertEqual(task.state, TaskState.ACCEPTED)
        self.assertIs(station.current_task, task)

    def test_link_up_event_sets_flag_without_reset(self):
        station, _, voice = make_station()
        station.handleText("起飞一米二")

        station._enqueue_link(True)
        station._drain_events()

        self.assertTrue(station.link_up)
        self.assertIsNotNone(station.current_task)
        self.assertNotIn("链路断开", voice.spoken)


class TestRunEventLoop(unittest.TestCase):
    def _run_loop(self, station, timeout=2.0):
        thread = threading.Thread(target=station.runEventLoop, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            station.stop()
            thread.join(timeout)
        self.assertFalse(thread.is_alive(), "runEventLoop 未按时退出")
        return thread

    def test_event_loop_processes_input_and_status_then_exits_on_eof(self):
        comm = FakeComm(ok_result())
        voice = ScriptedVoice(["右转90度"])
        station = GroundStation(
            comm,
            voice,
            CommandParser(),
            auto_confirm=True,
            exit_on_eof=True,
            status_interval=10.0,
        )
        # handleText 分配的首个 task_id 是 1001；按 §4 合法流转预置 RUNNING→SUCCEEDED。
        station._enqueue_status(status_message(1001, TaskState.RUNNING, seq=2))
        station._enqueue_status(status_message(1001, TaskState.SUCCEEDED, seq=3))

        self._run_loop(station)

        self.assertEqual(len(comm.sent), 1)
        self.assertEqual(station.last_task.task_type, TaskType.TURN)
        self.assertEqual(station.last_task.state, TaskState.SUCCEEDED)
        self.assertEqual(station.state, GroundState.PATROL)
        self.assertEqual(voice.start_count, 1)
        self.assertEqual(voice.stop_count, 1)

    def test_event_loop_exits_immediately_at_eof_with_no_task(self):
        comm = FakeComm(ok_result())
        voice = ScriptedVoice([])
        station = GroundStation(
            comm,
            voice,
            CommandParser(),
            auto_confirm=True,
            exit_on_eof=True,
            status_interval=10.0,
        )

        self._run_loop(station)

        self.assertEqual(comm.sent, [])
        self.assertEqual(station.state, GroundState.IDLE)


class FakeTty:
    def __init__(self):
        self.written = []

    def write(self, text):
        self.written.append(text)

    def flush(self):
        pass

    def isatty(self):
        return True

    def text(self):
        return "".join(self.written)


class TestDisplayStatus(unittest.TestCase):
    def test_non_tty_logs_line_with_stale_and_phase(self):
        station, _, _ = make_station()
        station.handleText("降落到七号码")
        task = station.current_task
        station.processStatus(
            status_message(task.task_id, TaskState.RUNNING, seq=2, phase="ALIGN")
        )
        station._last_status_at = time.monotonic() - 1.0
        station.status_interval = 0.0

        with patch("ground_station.station.sys.stdout.isatty", return_value=False):
            with self.assertLogs("ground.station", level="INFO") as logs:
                station.displayStatus()

        line = "\n".join(logs.output)
        self.assertIn("status=stale", line)
        self.assertIn("phase=ALIGN", line)
        self.assertIn("link=UP", line)
        self.assertIn("dist=", line)

    def test_tty_line_uses_ansi_stale_highlight_and_close_newline(self):
        station, _, _ = make_station()
        station.handleText("起飞一米二")
        task = station.current_task
        station.processStatus(status_message(task.task_id, TaskState.RUNNING, seq=2))
        station._last_status_at = time.monotonic() - 1.0
        station.status_interval = 0.0

        fake = FakeTty()
        with patch("ground_station.station.sys.stdout", fake):
            station.displayStatus()
            station.close()

        output = fake.text()
        self.assertIn("\r\033[K", output)
        self.assertIn("\033[33m", output)
        self.assertIn("status=stale", output)
        self.assertTrue(output.endswith("\n"))


if __name__ == "__main__":
    unittest.main()
