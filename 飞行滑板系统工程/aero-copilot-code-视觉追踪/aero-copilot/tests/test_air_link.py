"""机载链路测试：NDJSON 粘包、ack/status 方向、心跳、版本不匹配断连，
以及与地面端 CommLink(client) 的真实 TCP 闭环。"""

from __future__ import annotations

import json
import socket
import time
import unittest

from ground_station.comm import CommLink
from ground_station.models import MissionTask, TaskState, TaskType

from Air.config import OnboardConfig
from Air.executor import MissionExecutor
from Air.link import OnboardLink
from Air.pose_store import PoseStore
from tests.test_air_executor import FakeFc, make_cfg


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class RawClient:
    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        self.sock.settimeout(2.0)
        self.buf = b""

    def send_line(self, obj: dict) -> None:
        self.sock.sendall((json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode())

    def read_msg(self, timeout: float = 3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            index = self.buf.find(b"\n")
            if index >= 0:
                line, self.buf = self.buf[:index], self.buf[index + 1:]
                return json.loads(line.decode("utf-8"))
            try:
                self.sock.settimeout(max(0.05, deadline - time.time()))
                chunk = self.sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                return None
            self.buf += chunk
        return None

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def envelope(msg_type: str, task_id: int, seq: int, payload: dict, version="1.0") -> dict:
    return {
        "protocol_version": version,
        "msg_type": msg_type,
        "task_id": task_id,
        "seq": seq,
        "ts": int(time.time() * 1000),
        "payload": payload,
    }


class OnboardLinkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.port = free_port()
        self.cfg = make_cfg()
        self.fc = FakeFc()
        self.poses = PoseStore()
        self.link = OnboardLink("127.0.0.1", self.port, heartbeat_interval=0.2, link_timeout=3.0)
        self.ex = MissionExecutor(self.fc, self.link, self.cfg, pose_store=self.poses)
        self.link.on_task = self.ex.handle_task
        self.link.on_pose = self.poses.on_message
        self.link.on_link_change = self.ex.on_link_change
        self.link.start()
        self.ex.start()

    def tearDown(self) -> None:
        self.link.stop()
        self.ex.stop()

    def test_task_ack_status_and_heartbeat(self):
        client = RawClient(self.port)
        try:
            line = (json.dumps(envelope(
                "task", 1001, 1, {"task_type": "TAKEOFF", "params": {"height_m": 1.0}}
            ), separators=(",", ":")) + "\n").encode()
            # 半包 + 粘包：分两段发送
            client.sock.sendall(line[:10])
            time.sleep(0.05)
            client.sock.sendall(line[10:])

            ack = statuses = None
            got_ack = False
            final = None
            deadline = time.time() + 6.0
            while time.time() < deadline:
                msg = client.read_msg(1.0)
                if msg is None:
                    continue
                if msg["msg_type"] == "ack":
                    ack = msg
                    got_ack = True
                elif msg["msg_type"] == "status":
                    final = msg
                    if final["payload"]["state"] in (3, 4):
                        break
                elif msg["msg_type"] == "heartbeat":
                    self.assertEqual(msg["task_id"], 1)
                    self.assertIn(msg["payload"]["state"], (0, 2))
            self.assertTrue(got_ack)
            self.assertEqual(ack["seq"], 1, "ack 必须复用 task 的 seq")
            self.assertTrue(ack["payload"]["accepted"])
            self.assertIsNotNone(final)
            self.assertEqual(final["payload"]["state"], int(TaskState.SUCCEEDED))
        finally:
            client.close()

    def test_pose_message_feeds_pose_store(self):
        client = RawClient(self.port)
        try:
            client.send_line(envelope(
                "pose", 1, 7, {"subject": "DOG", "x": 1.0, "y": 0.5, "z": 0.0, "yaw_deg": 0.0, "valid": True}
            ))
            time.sleep(0.3)
            pose = self.poses.get("DOG", 2.0)
            self.assertIsNotNone(pose)
            self.assertAlmostEqual(pose.x, 1.0)
        finally:
            client.close()

    def test_major_version_mismatch_disconnects(self):
        client = RawClient(self.port)
        try:
            client.send_line(envelope("task", 1001, 1, {"task_type": "TAKEOFF", "params": {"height_m": 1.0}}, version="2.0"))
            closed = False
            deadline = time.time() + 3.0
            while time.time() < deadline:
                try:
                    client.sock.settimeout(0.5)
                    if not client.sock.recv(4096):
                        closed = True
                        break
                except socket.timeout:
                    continue
                except OSError:
                    closed = True
                    break
            self.assertTrue(closed, "主版本不一致必须断开连接")
        finally:
            client.close()


class GroundCommLinkIntegrationTest(unittest.TestCase):
    """地面端 CommLink(client) ↔ 机载 OnboardLink(server) 真实 TCP 闭环。"""

    def setUp(self) -> None:
        self.port = free_port()
        self.fc = FakeFc()
        self.poses = PoseStore()
        self.link = OnboardLink("127.0.0.1", self.port)
        self.ex = MissionExecutor(self.fc, self.link, make_cfg(), pose_store=self.poses)
        self.link.on_task = self.ex.handle_task
        self.link.on_link_change = self.ex.on_link_change
        self.link.start()
        self.ex.start()

    def tearDown(self) -> None:
        self.link.stop()
        self.ex.stop()

    def test_dispatch_takeoff_from_ground_client(self):
        ground = CommLink(host="127.0.0.1", port=self.port, mode="client",
                          heartbeat_interval=0.5, link_timeout=3.0)
        states = []
        ground.on_status = lambda msg: states.append(msg.payload["state"])
        ground.start()
        try:
            deadline = time.time() + 3.0
            while not ground.isLinkUp() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(ground.isLinkUp(), "地面 client 未连上机载 server")

            task = MissionTask(task_id=2001, task_type=TaskType.TAKEOFF, params={"height_m": 1.2})
            result = ground.sendTask(task)
            self.assertTrue(result.accepted, "机载应接单")
            self.assertEqual(result.code, 0)

            deadline = time.time() + 8.0
            while time.time() < deadline and int(TaskState.SUCCEEDED) not in states:
                time.sleep(0.05)
            self.assertIn(int(TaskState.SUCCEEDED), states)
        finally:
            ground.stop()


if __name__ == "__main__":
    unittest.main()