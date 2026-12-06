# =====================================================================
# 文件标注（新增文件）
# 职责：系统集成测试：真实 TCP 链路上把 parser + CommLink + GroundStation +
#     MockOnboard 装配成整机闭环，覆盖 server 模式（mock 机载）、client 模式
#     （地面连机载 server）、断链、4003、协议版本不匹配与 CLI 子进程端到端。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；使用本机回环
#     127.0.0.1 临时端口，不依赖外部网络或硬件；仅标准库。
# 接口契约：§1（NDJSON）、§2.2 ack、§2.3 status、§4 状态机、§5 超时/断链/去重、
#     §6.2 LAND 相位、§7 主版本兼容、§9-Q2（机载 server / 地面 client）。
# 对外接口：无（测试类 TestGroundStationMockOnboardEndToEnd / TestBusyOverTcp /
#     TestProtocolVersionOverTcp / TestClientModeEndToEnd / TestCliEndToEnd）。
# =====================================================================
"""系统集成测试：真实 TCP 链路下的端到端闭环。"""

import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

from ground_station.comm import CommLink, LineBuffer
from ground_station.mock_onboard import MockOnboard
from ground_station.models import (
    GroundState,
    Message,
    MissionTask,
    MsgType,
    ProtocolError,
    TaskState,
    TaskType,
)
from ground_station.parser import CommandParser
from ground_station.station import GroundStation

REPO_ROOT = Path(__file__).resolve().parents[1]


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_until(predicate, timeout=5.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class RecordingVoice:
    """线程安全记录播报文本；不读 stdin、不落音频。"""

    def __init__(self):
        self.spoken = []
        self._lock = threading.Lock()
        self.at_eof = False

    def speak(self, text, block=False):
        with self._lock:
            self.spoken.append(text)

    def ask_confirmation(self, prompt):
        return True

    def startCapture(self):
        pass

    def stopCapture(self):
        pass

    def recognize(self, timeout=0.2):
        time.sleep(min(timeout, 0.02))
        return None

    def has(self, needle):
        with self._lock:
            return any(needle in text for text in self.spoken)


def status_payload(state, z=1.0):
    return {
        "state": int(state),
        "pose": {
            "x": 0.0,
            "y": 0.0,
            "z": z,
            "timestamp": 1,
            "distance": -1.0,
            "yaw_error": 0.0,
        },
        "battery": 80.0,
        "error_code": 0,
    }


class StationRig:
    """本机闭环装配：CommLink(server) + MockOnboard(client) + GroundStation 事件循环。"""

    def __init__(self, time_scale=0.02):
        self.port = free_port()
        self.comm = CommLink(
            host="127.0.0.1",
            port=self.port,
            heartbeat_interval=0.2,
            link_timeout=3.0,
            ack_timeout=0.3,
        )
        self.comm.start()
        self.mock = MockOnboard(host="127.0.0.1", port=self.port, time_scale=time_scale)
        self.mock.start()
        self.voice = RecordingVoice()
        self.station = GroundStation(
            self.comm,
            self.voice,
            CommandParser(),
            auto_confirm=True,
            status_interval=10.0,
        )
        self.loop = None

    def start(self, timeout=3.0):
        if not wait_until(self.comm.isLinkUp, timeout):
            raise AssertionError("mock 机载端未在 %.1f s 内连上" % timeout)
        self.loop = threading.Thread(
            target=self.station.runEventLoop, name="station-loop", daemon=True
        )
        self.loop.start()
        return self

    def close(self):
        self.station.stop()
        if self.loop is not None:
            self.loop.join(timeout=2.0)
        self.mock.stop()
        self.comm.stop()


class TestGroundStationMockOnboardEndToEnd(unittest.TestCase):
    def _rig(self, time_scale=0.02):
        rig = StationRig(time_scale=time_scale)
        self.addCleanup(rig.close)
        rig.start()
        return rig

    def test_takeoff_full_flow(self):
        rig = self._rig()
        station = rig.station

        station.handleText("起飞一米二")
        self.assertIsNotNone(station.current_task)
        self.assertEqual(station.state, GroundState.FLYING)

        self.assertTrue(
            wait_until(
                lambda: station.current_task is None and station.state is GroundState.PATROL,
                5.0,
            ),
            "起飞任务未在 5 s 内结束",
        )
        self.assertEqual(station.last_task.state, TaskState.SUCCEEDED)
        self.assertIsNotNone(station.pose)
        self.assertAlmostEqual(station.pose.z, 1.2, places=2)
        self.assertGreater(station.battery, 0.0)
        self.assertTrue(rig.voice.has("已接单"))
        self.assertTrue(rig.voice.has("起飞已执行"))

    def test_land_full_flow_sees_phases(self):
        rig = self._rig()
        station = rig.station
        phases = set()

        original = rig.comm.on_status

        def spy(message):
            phase = message.payload.get("phase")
            if phase:
                phases.add(phase)
            original(message)

        rig.comm.on_status = spy

        station.handleText("降落到七号码")
        self.assertEqual(station.state, GroundState.LANDING)

        self.assertTrue(
            wait_until(
                lambda: station.current_task is None and station.state is GroundState.IDLE,
                6.0,
            ),
            "降落任务未在 6 s 内结束",
        )
        self.assertEqual(station.last_task.state, TaskState.SUCCEEDED)
        self.assertTrue(rig.voice.has("降落完成"))
        self.assertTrue(phases & {"ALIGN", "DESCENT", "TOUCH"}, "未观测到降落相位：%s" % phases)

    def test_turn_then_back_sequential(self):
        rig = self._rig()
        station = rig.station

        station.handleText("右转90度")
        self.assertTrue(
            wait_until(
                lambda: station.current_task is None and station.state is GroundState.PATROL,
                5.0,
            )
        )
        self.assertEqual(station.last_task.state, TaskState.SUCCEEDED)

        station.handleText("后退三米")
        self.assertTrue(
            wait_until(
                lambda: station.current_task is None and station.state is GroundState.PATROL,
                5.0,
            )
        )
        self.assertEqual(station.last_task.task_type, TaskType.BACK)
        self.assertEqual(station.last_task.state, TaskState.SUCCEEDED)
        self.assertAlmostEqual(station.pose.x, -3.0, places=2)

    def test_follow_lost_target_flow(self):
        rig = self._rig()
        station = rig.station

        station.handleText("跟着我")
        self.assertEqual(station.state, GroundState.FOLLOWING)

        self.assertTrue(
            wait_until(
                lambda: station.current_task is None and station.state is GroundState.IDLE,
                5.0,
            ),
            "跟随任务未在 5 s 内结束",
        )
        self.assertEqual(station.last_task.state, TaskState.FAILED)
        self.assertEqual(station.error_code, 5101)
        self.assertTrue(rig.voice.has("跟随目标丢失"))

    def test_link_loss_mid_task_returns_idle(self):
        rig = self._rig(time_scale=1.0)  # TAKEOFF 8 s，确保断链发生在执行中
        station = rig.station

        station.submitTask(
            MissionTask(
                task_id=4242,
                task_type=TaskType.TAKEOFF,
                params={"height_m": 1.2},
                confirmed=True,
            )
        )
        self.assertIsNotNone(station.current_task)
        self.assertEqual(station.state, GroundState.FLYING)

        rig.mock.stop()

        self.assertTrue(
            wait_until(
                lambda: station.current_task is None and station.state is GroundState.IDLE,
                5.0,
            ),
            "断链后地面站未回到 IDLE",
        )
        self.assertEqual(station.last_task.state, TaskState.TIMEOUT)
        self.assertTrue(rig.voice.has("链路断开"))


class TestBusyOverTcp(unittest.TestCase):
    def test_second_task_rejected_4003(self):
        port = free_port()
        comm = CommLink(host="127.0.0.1", port=port, heartbeat_interval=10.0, ack_timeout=0.5)
        comm.start()
        self.addCleanup(comm.stop)

        mock = MockOnboard(host="127.0.0.1", port=port, time_scale=1.0)
        mock.start()
        self.addCleanup(mock.stop)

        self.assertTrue(wait_until(comm.isLinkUp, 3.0), "mock 未在 3 s 内连上")

        first = comm.sendTask(
            MissionTask(
                task_id=2001,
                task_type=TaskType.TAKEOFF,
                params={"height_m": 1.2},
                confirmed=True,
            )
        )
        self.assertTrue(first.accepted, first.reason)

        second = comm.sendTask(
            MissionTask(
                task_id=2002,
                task_type=TaskType.TURN,
                params={"angle_deg": 90.0},
                confirmed=True,
            )
        )
        self.assertTrue(second.acked)
        self.assertFalse(second.accepted)
        self.assertEqual(second.code, 4003)
        self.assertFalse(second.ok)


class TestProtocolVersionOverTcp(unittest.TestCase):
    def test_major_mismatch_speaks_and_drops_link(self):
        port = free_port()
        comm = CommLink(host="127.0.0.1", port=port, heartbeat_interval=10.0)
        comm.start()
        self.addCleanup(comm.stop)

        voice = RecordingVoice()
        station = GroundStation(
            comm, voice, CommandParser(), auto_confirm=True, status_interval=10.0
        )
        loop = threading.Thread(target=station.runEventLoop, daemon=True)
        loop.start()

        def close_station():
            station.stop()
            loop.join(timeout=2.0)

        self.addCleanup(close_station)

        raw = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        try:
            self.assertTrue(wait_until(comm.isLinkUp, 2.0), "raw 连接未建立")
            mismatch = Message.build(
                "heartbeat", 1, 1, {"state": "IDLE"}, protocol_version="2.0"
            )
            raw.sendall(mismatch.encode())

            self.assertTrue(wait_until(lambda: not comm.isLinkUp(), 2.0), "主版本不一致未断链")
            self.assertTrue(
                wait_until(lambda: voice.has("协议版本不匹配"), 2.0), "未播报协议版本不匹配"
            )
        finally:
            raw.close()


class _FakeRdkServer(threading.Thread):
    """模拟机载 RDK：TCP server；收到 task 回 ack，并发 ACCEPTED→RUNNING→SUCCEEDED。"""

    def __init__(self):
        super().__init__(daemon=True, name="fake-rdk")
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.listener.settimeout(0.5)
        self.port = self.listener.getsockname()[1]
        self.task_ids = []
        self._stop_event = threading.Event()
        self._conn = None

    def run(self):
        try:
            conn, _ = self.listener.accept()
        except OSError:
            return
        self._conn = conn
        conn.settimeout(0.2)
        buffer = LineBuffer()
        seq = 0
        try:
            while not self._stop_event.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                for line in buffer.feed(chunk):
                    try:
                        message = Message.decode(line)
                    except ProtocolError:
                        continue
                    if message.msg_type != MsgType.TASK.value:
                        continue
                    self.task_ids.append(message.task_id)
                    ack = Message.build(
                        MsgType.ACK,
                        message.task_id,
                        message.seq,
                        {"accepted": True, "code": 0},
                    )
                    conn.sendall(ack.encode())
                    for state in (TaskState.ACCEPTED, TaskState.RUNNING, TaskState.SUCCEEDED):
                        seq += 1
                        status = Message.build(
                            "status", message.task_id, seq, status_payload(state)
                        )
                        conn.sendall(status.encode())
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def stop(self):
        self._stop_event.set()
        for sock in (self.listener, self._conn):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self.join(timeout=2.0)


class TestClientModeEndToEnd(unittest.TestCase):
    """契约 §9-Q2 已定口径：机载 RDK 做 server，地面作 client 主动连入。"""

    def test_ground_as_client_against_onboard_server(self):
        server = _FakeRdkServer()
        server.start()
        self.addCleanup(server.stop)

        comm = CommLink(
            host="127.0.0.1",
            port=server.port,
            mode="client",
            reconnect_backoff=(0.05, 0.1, 0.2),
            heartbeat_interval=10.0,
        )
        comm.start()
        self.addCleanup(comm.stop)

        voice = RecordingVoice()
        station = GroundStation(
            comm, voice, CommandParser(), auto_confirm=True, status_interval=10.0
        )
        loop = threading.Thread(target=station.runEventLoop, daemon=True)
        loop.start()

        def close_station():
            station.stop()
            loop.join(timeout=2.0)

        self.addCleanup(close_station)

        self.assertTrue(wait_until(comm.isLinkUp, 3.0), "地面 client 未连上机载 server")

        station.handleText("右转90度")
        self.assertEqual(station.state, GroundState.FLYING)
        self.assertTrue(
            wait_until(
                lambda: station.current_task is None and station.state is GroundState.PATROL,
                5.0,
            ),
            "client 模式任务未在 5 s 内结束",
        )
        self.assertEqual(station.last_task.state, TaskState.SUCCEEDED)
        self.assertTrue(voice.has("转向已执行"))
        self.assertEqual(server.task_ids, [1001])


class TestCliEndToEnd(unittest.TestCase):
    def test_mock_cli_executes_one_command_and_exits(self):
        # 真实进程装配：python -m ground_station --mock --keyboard --exit-on-eof
        port = free_port()
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        command = [
            sys.executable,
            "-m",
            "ground_station",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--mock",
            "--keyboard",
            "--auto-confirm",
            "--no-tts",
            "--exit-on-eof",
            "--scale",
            "0.01",
        ]
        completed = subprocess.run(
            command,
            input="起飞一米二\n",
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            cwd=str(REPO_ROOT),
            env=env,
            timeout=30,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        self.assertIn("地面子系统 GroundStation", completed.stdout)
        self.assertIn("mock=ON", completed.stdout)
        self.assertIn("最后任务", completed.stdout)
        self.assertIn("state=3", completed.stdout)


if __name__ == "__main__":
    unittest.main()
