# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证 TCP 通信链路：ack 成功/拒绝/非法 ack 丢弃、ack 超时同 seq 重发、无连接快速失败、
#     心跳内容与保留 task_id、主版本不一致断链、3 s 静默断链、
#     client 模式退避重连后先发心跳握手、重复 status seq 去重、非法行丢弃、
#     server 模式新连接替换旧连接与重连次数日志。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.comm.CommLink/LineBuffer、ground_station.models。
# 接口契约：§1（NDJSON）、§2.4 心跳、§5（ack 超时/重发/去重/断链/重连退避）、§7 版本兼容。
# 对外接口：无（测试类 TestCommLink / TestClientModeReconnect）。
# =====================================================================
"""通信链路测试：ack 成功、超时重发复用 seq、3 s 断链判定思路。"""

import socket
import threading
import time
import unittest

from ground_station.comm import CommLink, LineBuffer
from ground_station.models import MAX_LINE_BYTES, Message, MissionTask, TaskType


def valid_status_payload(state=2, z=1.2):
    return {
        "state": state,
        "pose": {
            "x": 0.0,
            "y": 0.0,
            "z": z,
            "timestamp": 1,
            "distance": -1.0,
            "yaw_error": 0.0,
        },
        "battery": 88.0,
        "error_code": 0,
    }


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_until(predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def make_takeoff():
    return MissionTask(
        task_id=1001,
        task_type=TaskType.TAKEOFF,
        params={"height_m": 1.2},
        confirmed=True,
    )


class TestCommLink(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.comm = CommLink(
            host="127.0.0.1",
            port=self.port,
            ack_timeout=0.05,
            max_retries=3,
            heartbeat_interval=10.0,
            link_timeout=3.0,
        )
        self.comm.start()
        self.received = []
        self.threads = []

    def tearDown(self):
        self.comm.stop()
        for thread in self.threads:
            thread.join(timeout=2.0)

    def _start_client(self, on_message):
        def run():
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            sock.settimeout(1.0)
            buffer = LineBuffer()
            try:
                while len(self.received) < 10:
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    for line in buffer.feed(chunk):
                        message = Message.decode(line)
                        self.received.append(message)
                        on_message(sock, message)
            finally:
                sock.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)
        self.assertTrue(wait_until(self.comm.isLinkUp), "机载端未在超时内连接")

    def test_ack_success(self):
        def reply(sock, message):
            if message.msg_type == "task":
                ack = Message.build("ack", message.task_id, message.seq, {"accepted": True, "code": 0})
                sock.sendall(ack.encode())

        self._start_client(reply)
        result = self.comm.sendTask(make_takeoff())
        self.assertTrue(result.acked)
        self.assertTrue(result.accepted)
        self.assertEqual(result.code, 0)
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0].payload["params"]["height_m"], 1.2)

    def test_ack_timeout_retransmits_same_seq(self):
        self._start_client(lambda sock, message: None)
        started = time.time()
        result = self.comm.sendTask(make_takeoff())
        elapsed = time.time() - started

        self.assertFalse(result.acked)
        self.assertEqual(result.reason, "ack timeout")
        self.assertGreaterEqual(elapsed, 0.05 * 4 - 0.02)
        # 原始 1 次 + 重发 3 次，seq 必须完全相同
        self.assertTrue(wait_until(lambda: len(self.received) >= 4, timeout=1.0))
        self.assertEqual(len(self.received), 4)
        self.assertEqual({message.seq for message in self.received}, {1})
        self.assertEqual({message.task_id for message in self.received}, {1001})

    def test_only_valid_current_status_stops_retry_without_ack(self):
        payload = {"state": 2, "battery": 86, "error_code": 0,
                   "pose": dict.fromkeys(("x", "y", "z", "timestamp", "distance", "yaw_error"), 0)}
        sends = []

        def reply(sock, message):
            if message.msg_type != "task":
                return
            sends.append(message.seq)
            if len(sends) == 1:
                messages = [Message.build("status", message.task_id + 1, 10, payload),
                            Message.build("status", message.task_id, 99, {"state": 2}),
                            Message.build("status", message.task_id, 11, dict(payload, state=0))]
            else:
                messages = [Message.build("status", message.task_id, 12, payload)]
            sock.sendall(b"".join(item.encode() for item in messages))

        self._start_client(reply)
        result = self.comm.sendTask(make_takeoff())
        self.assertEqual(sends, [result.seq, result.seq])
        self.assertFalse(result.acked)
        self.assertTrue(result.ok)
        self.assertEqual(result.observed_state, 2)

    def test_send_without_client_fails_fast(self):
        result = self.comm.sendTask(make_takeoff())
        self.assertFalse(result.acked)
        self.assertEqual(result.reason, "link down")

    def test_heartbeat_contains_ground_state_name(self):
        heartbeats = []

        def collect(sock, message):
            if message.msg_type == "heartbeat":
                heartbeats.append(message)

        self.comm.local_state = "ARMED"
        self._start_client(collect)
        self.comm.sendHeartbeat()
        self.assertTrue(wait_until(lambda: bool(heartbeats), timeout=1.0))
        self.assertEqual(heartbeats[0].payload["state"], "ARMED")
        self.assertEqual(heartbeats[0].protocol_version, "1.0")

    def test_heartbeat_task_id_is_reserved_value(self):
        # 契约 §1 要求 task_id ∈ [1, 2147483647]，心跳用保留值 1。
        heartbeats = []

        def collect(sock, message):
            if message.msg_type == "heartbeat":
                heartbeats.append(message)

        self._start_client(collect)
        self.comm.sendHeartbeat()
        self.assertTrue(wait_until(lambda: bool(heartbeats), timeout=1.0))
        self.assertEqual(heartbeats[0].task_id, 1)

    def test_major_version_mismatch_notifies_and_drops_link(self):
        # 契约 §7：主版本不一致 → 拒绝连接，通知上层。
        events = []
        self.comm.on_protocol_mismatch = events.append

        def run():
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            try:
                message = Message.build(
                    "heartbeat", 1, 1, {"state": "IDLE"}, protocol_version="2.0"
                )
                sock.sendall(message.encode())
                time.sleep(0.2)
            finally:
                sock.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)

        self.assertTrue(wait_until(lambda: events == ["2.0"], timeout=1.0))
        self.assertTrue(wait_until(lambda: not self.comm.isLinkUp(), timeout=1.0))


    def test_link_timeout_marks_down_after_silence(self):
        port = free_port()
        comm = CommLink(
            host="127.0.0.1",
            port=port,
            heartbeat_interval=10.0,
            link_timeout=0.2,
        )
        events = []
        comm.on_link_change = events.append
        comm.start()
        sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        self.assertTrue(wait_until(lambda: comm.isLinkUp(), timeout=1.0))
        self.assertTrue(wait_until(lambda: False in events, timeout=2.0))
        self.assertFalse(comm.isLinkUp())
        sock.close()
        comm.stop()


    def test_ack_rejection_carries_code_and_reason(self):
        def reply(sock, message):
            if message.msg_type == "task":
                ack = Message.build(
                    "ack",
                    message.task_id,
                    message.seq,
                    {"accepted": False, "code": 4003, "reason": "busy"},
                )
                sock.sendall(ack.encode())

        self._start_client(reply)
        result = self.comm.sendTask(make_takeoff())
        self.assertTrue(result.acked)
        self.assertFalse(result.accepted)
        self.assertEqual(result.code, 4003)
        self.assertEqual(result.reason, "busy")
        self.assertFalse(result.ok)

    def test_malformed_ack_missing_code_is_ignored(self):
        # 契约 §2.2：accepted/code 必填；非法 ack 不能当成接单，应按 ack 超时继续重发。
        def reply(sock, message):
            if message.msg_type == "task":
                ack = Message.build(
                    "ack", message.task_id, message.seq, {"accepted": True}
                )
                sock.sendall(ack.encode())

        self._start_client(reply)
        result = self.comm.sendTask(make_takeoff())

        self.assertFalse(result.acked)
        self.assertEqual(result.reason, "ack timeout")
        self.assertTrue(wait_until(lambda: len(self.received) >= 4, timeout=1.0))
        self.assertEqual(len(self.received), 4)

    def test_malformed_ack_wrong_field_types_is_ignored(self):
        def reply(sock, message):
            if message.msg_type == "task":
                ack = Message.build(
                    "ack",
                    message.task_id,
                    message.seq,
                    {"accepted": "yes", "code": "0"},
                )
                sock.sendall(ack.encode())

        self._start_client(reply)
        result = self.comm.sendTask(make_takeoff())

        self.assertFalse(result.acked)
        self.assertEqual(result.reason, "ack timeout")

    def test_duplicate_status_seq_is_ignored(self):
        # 契约 §5：同一 task_id 的 status.seq 只处理一次。
        statuses = []
        self.comm.on_status = statuses.append

        def run():
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            try:
                for z in (1.0, 2.0):
                    message = Message.build("status", 1001, 7, valid_status_payload(z=z))
                    sock.sendall(message.encode())
                time.sleep(0.3)
            finally:
                sock.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)

        self.assertTrue(wait_until(lambda: bool(statuses), timeout=1.0))
        time.sleep(0.1)
        self.assertEqual(len(statuses), 1)
        self.assertAlmostEqual(statuses[0].payload["pose"]["z"], 1.0)

    def test_invalid_status_is_not_forwarded(self):
        # 契约 §2.3：缺 pose 的 status 整条丢弃，不能回调给上层。
        statuses = []
        self.comm.on_status = statuses.append

        def run():
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            try:
                missing_pose = Message.build(
                    "status", 1001, 1, {"state": 2, "battery": 90.0, "error_code": 0}
                )
                valid = Message.build("status", 1001, 2, valid_status_payload())
                sock.sendall(missing_pose.encode() + valid.encode())
                time.sleep(0.2)
            finally:
                sock.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)

        self.assertTrue(wait_until(lambda: bool(statuses), timeout=1.0))
        time.sleep(0.1)
        self.assertEqual([message.seq for message in statuses], [2])

    def test_garbage_and_overlong_lines_do_not_break_stream(self):
        # 契约 §1：非 UTF-8 / 超 4 KB 行丢弃，后续合法消息照常处理。
        heartbeats = []
        self.comm.on_heartbeat = heartbeats.append

        def run():
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            try:
                sock.sendall(b"\xff\xfe\n")
                sock.sendall(b"x" * (MAX_LINE_BYTES + 10) + b"\n")
                sock.sendall(Message.build("heartbeat", 1, 1, {"state": "IDLE"}).encode())
                time.sleep(0.3)
            finally:
                sock.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)

        self.assertTrue(wait_until(lambda: bool(heartbeats), timeout=1.0))
        self.assertEqual(len(heartbeats), 1)
        self.assertTrue(self.comm.isLinkUp())

    def test_new_connection_replaces_old_one(self):
        # server 模式：新连接顶掉旧连接，链路保持，旧 socket 被关闭。
        first = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
        self.assertTrue(wait_until(self.comm.isLinkUp, timeout=1.0))
        with self.assertLogs("ground.comm", level="INFO") as logs:
            second = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
            self.assertTrue(
                wait_until(lambda: self.comm._connection_count >= 2, timeout=1.0),
                "第二个连接未被接受",
            )
        self.assertTrue(any("重连成功" in line for line in logs.output), "未记录重连次数")
        try:
            self.assertTrue(
                wait_until(
                    lambda: self.comm._client_addr is not None
                    and self.comm._client_addr[1] == second.getsockname()[1],
                    timeout=1.0,
                ),
                "新连接未替换旧连接",
            )

            first.settimeout(1.0)
            try:
                data = first.recv(1024)
            except OSError:
                data = b""
            self.assertEqual(data, b"", "旧连接应已被关闭")
            self.assertTrue(self.comm.isLinkUp())

            # 新连接可用：能收到心跳
            second.settimeout(1.0)
            buffer = LineBuffer()
            heartbeats = []
            self.comm.sendHeartbeat()
            while not heartbeats:
                chunk = second.recv(4096)
                self.assertTrue(chunk, "新连接应能收到心跳")
                for line in buffer.feed(chunk):
                    message = Message.decode(line)
                    if message.msg_type == "heartbeat":
                        heartbeats.append(message)
            self.assertEqual(heartbeats[0].task_id, 1)
        finally:
            first.close()
            second.close()


class TestClientModeReconnect(unittest.TestCase):
    """契约 §5：断链后按 1 s / 2 s / 5 s 退避重连，且不能让进程退出。"""

    def test_reconnects_after_disconnect_and_sends_heartbeat_handshake(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(2.0)
        port = listener.getsockname()[1]

        events = []
        comm = CommLink(
            host="127.0.0.1",
            port=port,
            mode="client",
            reconnect_backoff=(0.02, 0.04, 0.05),
            heartbeat_interval=10.0,
            link_timeout=3.0,
        )
        comm.on_link_change = events.append
        conn = None
        conn2 = None
        try:
            comm.start()
            conn, _ = listener.accept()
            self.assertTrue(wait_until(comm.isLinkUp, timeout=1.0))

            conn.close()
            self.assertTrue(wait_until(lambda: not comm.isLinkUp(), timeout=1.0))

            # 自动重连成功，不需要重启 CommLink，进程也不会退出
            conn2, _ = listener.accept()
            self.assertTrue(wait_until(comm.isLinkUp, timeout=1.0))
            self.assertIn(True, events)
            self.assertIn(False, events)

            # 契约 §5：每次重连先发 heartbeat 握手
            buffer = LineBuffer()
            messages = []
            conn2.settimeout(1.0)
            while not messages:
                chunk = conn2.recv(4096)
                self.assertTrue(chunk, "重连后应收到 heartbeat 握手")
                for line in buffer.feed(chunk):
                    messages.append(Message.decode(line))
            self.assertEqual(messages[0].msg_type, "heartbeat")
        finally:
            comm.stop()
            for sock in (conn, conn2, listener):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        self.assertFalse(comm.isLinkUp())


if __name__ == "__main__":
    unittest.main()
