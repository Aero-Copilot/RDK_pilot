# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：地面侧 TCP 通信链路：NDJSON 拆包收发、task 发送与 ack 超时同 seq 重发、
#     1 Hz 心跳、3 s 断链判定、client 模式 1/2/5 s 退避重连、主版本校验。
# 依赖/被调用：被 station.GroundStation 与 __main__ 装配；被 tests/test_comm.py、
#     tests/test_models.py（LineBuffer）测试；依赖 models（Message/MissionTask/MsgType/
#     HEARTBEAT_TASK_ID/MAX_LINE_BYTES/PROTOCOL_VERSION/ProtocolError）。
# 接口契约：§1（NDJSON、单行 ≤4 KB、地面 server）、§2.4 心跳、
#     §5（ack 300 ms / 重发 3 次 / 去重 / 重连退避 / 断链判定）、§7 版本兼容。
# 对外接口：CommLink（start/stop/sendTask/sendHeartbeat/isLinkUp；
#     回调 on_status/on_link_change/on_protocol_mismatch）、LineBuffer、
#     TaskDispatchResult、dumps_for_log()。
# =====================================================================
"""TCP 通信链路：NDJSON 收发、ack 超时重发、1 Hz 心跳、3 s 断链判定。

契约要点（§1、§5、§7）：
- 命令行默认 ``mode="client"``：机载 RDK 开热点做 server（10.42.0.1:9527），
  地面作为 client 主动连接；CommLink 自身仍默认 ``mode="server"``，保留给 mock / 本地自测。
- 一行一条 JSON，按 \\n 切分并保留半包缓冲
- ack 超时 300 ms，同 task_id / 同 seq 重发，最多 3 次（1 次原发 + 3 次重发 ≈ 1.2 s）
- 任一方向 3 s 无消息 → 地面置 IDLE 并播报断链
- 断链不退出进程：client 模式按 1 s / 2 s / 5 s 退避自动重连，并记录第几次
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .models import (
    HEARTBEAT_TASK_ID,
    MAX_LINE_BYTES,
    PROTOCOL_VERSION,
    Message,
    MissionTask,
    MsgType,
    ProtocolError,
    TaskState,
    validate_status,
)

logger = logging.getLogger("ground.comm")

DEFAULT_RECONNECT_BACKOFF: Tuple[float, ...] = (1.0, 2.0, 5.0)  # 契约 §5：1/2/5 s，上限 5 s


class LineBuffer:
    """NDJSON 拆包：处理粘包/半包，保留最后一段不完整数据。"""

    def __init__(self, max_line: int = MAX_LINE_BYTES) -> None:
        self._buffer = bytearray()
        self.max_line = max_line

    def feed(self, chunk: bytes) -> List[bytes]:
        self._buffer.extend(chunk)
        lines: List[bytes] = []
        while True:
            index = self._buffer.find(b"\n")
            if index < 0:
                if len(self._buffer) > self.max_line:
                    logger.warning("单行超过 %d 字节，丢弃缓冲", self.max_line)
                    self._buffer.clear()
                break
            line = bytes(self._buffer[:index]).strip(b"\r")
            del self._buffer[: index + 1]
            if line:
                lines.append(line)
        return lines


@dataclass
class TaskDispatchResult:
    seq: int
    acked: bool
    accepted: bool
    code: Optional[int]
    reason: str

    observed_state: Optional[TaskState] = None

    @property
    def ok(self) -> bool:
        return self.accepted and (self.observed_state is not None or (self.acked and self.code in (0, None)))


class _PendingAck:
    __slots__ = ("event", "accepted", "code", "reason", "observed_state")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.accepted = False
        self.code: Optional[int] = None
        self.reason = ""
        self.observed_state: Optional[TaskState] = None


class CommLink:
    """地面侧通信链路。回调都在后台线程触发，业务侧应只做入队。"""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 9527,
        ack_timeout: float = 0.3,
        max_retries: int = 3,
        heartbeat_interval: float = 1.0,
        link_timeout: float = 3.0,
        protocol_version: str = PROTOCOL_VERSION,
        mode: str = "server",
        reconnect_backoff: Sequence[float] = DEFAULT_RECONNECT_BACKOFF,
        connect_timeout: float = 3.0,
    ) -> None:
        if mode not in ("server", "client"):
            raise ValueError("mode must be 'server' or 'client'")
        self.host = host
        self.port = port
        self.ack_timeout = ack_timeout
        self.max_retries = max_retries
        self.heartbeat_interval = heartbeat_interval
        self.link_timeout = link_timeout
        self.protocol_version = protocol_version
        self.mode = mode
        self.reconnect_backoff = tuple(reconnect_backoff) or (5.0,)
        self.connect_timeout = connect_timeout

        # 业务回调
        self.on_status: Optional[Callable[[Message], None]] = None
        self.on_heartbeat: Optional[Callable[[Message], None]] = None
        self.on_link_change: Optional[Callable[[bool], None]] = None
        self.on_protocol_mismatch: Optional[Callable[[str], None]] = None

        self.local_state = "IDLE"

        self._server: Optional[socket.socket] = None
        self._client: Optional[socket.socket] = None
        self._client_addr: Optional[Tuple[str, int]] = None
        self._client_lock = threading.Lock()
        self._send_lock = threading.Lock()

        self._started = False
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []

        self._pending: Dict[Tuple[int, int], _PendingAck] = {}
        self._pending_lock = threading.Lock()

        self._seq = 0
        self._seq_lock = threading.Lock()

        self._last_rx = 0.0
        self._link_up = False
        self._status_seq: Dict[int, int] = {}
        self._connection_count = 0

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._started:
            return
        if self.mode == "client":
            self._started = True
            self._spawn(self._connect_loop, "comm-connect")
        else:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                server.bind((self.host, self.port))
            except OSError:
                server.close()
                raise
            server.listen(1)
            server.settimeout(0.5)
            self._server = server
            self._started = True
            self._spawn(self._accept_loop, "comm-accept")
            logger.info(
                "TCP server 监听 %s:%d（NDJSON，协议 %s）", self.host, self.port, self.protocol_version
            )
        self._spawn(self._heartbeat_loop, "comm-heartbeat")
        self._spawn(self._watchdog_loop, "comm-watchdog")

    def stop(self) -> None:
        self._stop.set()
        server = self._server
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        self._close_client()
        for thread in self._threads:
            thread.join(timeout=1.0)
        self._threads.clear()
        self._started = False
        logger.info("CommLink 已停止")

    def _spawn(self, target: Callable[[], None], name: str) -> None:
        thread = threading.Thread(target=target, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)

    # ---------- 连接管理 ----------

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            server = self._server
            if server is None:
                break
            try:
                conn, addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(0.5)
            with self._client_lock:
                old = self._client
                self._client = conn
                self._client_addr = addr
            if old is not None:
                try:
                    old.close()
                except OSError:
                    pass
                logger.info("新连接替换旧连接：%s", addr)
            self._connection_count += 1
            if self._connection_count > 1:
                logger.info("机载端重连成功（第 %d 次）：%s", self._connection_count - 1, addr)
            else:
                logger.info("机载端已连接：%s", addr)
            # 新连接的方向 seq 从头开始，清掉旧连接的去重游标，否则重连后的 status 会被误判为重复。
            self._status_seq.clear()
            self._last_rx = time.monotonic()
            self._set_link_up(True)
            self._spawn(lambda c=conn: self._reader_loop(c), "comm-rx")

    def _connect_loop(self) -> None:
        """client 模式（机载热点 / 现场路由）下的自动重连，退避 1/2/5 s 且不退出进程。"""
        attempt = 0
        while not self._stop.is_set():
            if attempt:
                delay = self.reconnect_backoff[
                    min(attempt - 1, len(self.reconnect_backoff) - 1)
                ]
                logger.warning(
                    "正在重连 %s:%d（第 %d 次，%.0f s 后）", self.host, self.port, attempt, delay
                )
                if self._stop.wait(delay):
                    break
            try:
                conn = socket.create_connection(
                    (self.host, self.port), timeout=self.connect_timeout
                )
            except OSError as exc:
                attempt += 1
                logger.warning(
                    "连接 %s:%d 失败（第 %d 次）：%s", self.host, self.port, attempt, exc
                )
                continue

            conn.settimeout(0.5)
            with self._client_lock:
                self._client = conn
                self._client_addr = (self.host, self.port)
            self._status_seq.clear()
            self._last_rx = time.monotonic()
            self._set_link_up(True)
            logger.info("已连接 %s:%d", self.host, self.port)
            self.sendHeartbeat()  # 契约 §5：每次重连先发 heartbeat 握手
            attempt = 0
            self._reader_loop(conn)
            # 断线：reader 退出后从第 1 次重连开始退避
            attempt = 1

    def _reader_loop(self, conn: socket.socket) -> None:
        buffer = LineBuffer()
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                for line in buffer.feed(chunk):
                    self._handle_line(line)
        finally:
            self._drop_client(conn)

    def _drop_client(self, conn: socket.socket) -> None:
        with self._client_lock:
            if self._client is not conn:
                return
            self._client = None
            self._client_addr = None
        try:
            conn.close()
        except OSError:
            pass
        logger.warning("机载端连接已断开")
        self._set_link_up(False)

    def _close_client(self) -> None:
        with self._client_lock:
            conn = self._client
            self._client = None
            self._client_addr = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        self._set_link_up(False)

    def _set_link_up(self, up: bool) -> None:
        if self._link_up == up:
            return
        self._link_up = up
        callback = self.on_link_change
        if callback is not None:
            try:
                callback(up)
            except Exception:  # 回调异常不能打断通信线程
                logger.exception("on_link_change 回调异常")

    def isLinkUp(self) -> bool:
        return self._client is not None and self._link_up

    # ---------- 收包 ----------

    def _handle_line(self, line: bytes) -> None:
        try:
            message = Message.decode(line)
        except ProtocolError as exc:
            logger.warning("丢弃非法消息：%s", exc)
            return

        if message.protocol_version.split(".")[0] != self.protocol_version.split(".")[0]:
            logger.error(
                "协议主版本不匹配：收到 %s，本地 %s，拒绝连接",
                message.protocol_version,
                self.protocol_version,
            )
            callback = self.on_protocol_mismatch
            if callback is not None:
                try:
                    callback(message.protocol_version)
                except Exception:
                    logger.exception("on_protocol_mismatch 回调异常")
            with self._client_lock:
                conn = self._client
            if conn is not None:
                self._drop_client(conn)
            return

        self._last_rx = time.monotonic()
        self._set_link_up(True)

        if message.msg_type == MsgType.ACK.value:
            self._handle_ack(message)
        elif message.msg_type == MsgType.STATUS.value:
            self._handle_status(message)
        elif message.msg_type == MsgType.HEARTBEAT.value:
            if self.on_heartbeat is not None:
                try:
                    self.on_heartbeat(message)
                except Exception:
                    logger.exception("on_heartbeat 回调异常")
        else:
            # 契约 §7：未知 msg_type 记日志，不报错
            logger.debug("忽略未知 msg_type=%s", message.msg_type)

    def _handle_ack(self, message: Message) -> None:
        key = (message.task_id, message.seq)
        with self._pending_lock:
            pending = self._pending.get(key)
        if pending is None or pending.event.is_set():
            logger.debug("收到无主 ack：task_id=%s seq=%s", message.task_id, message.seq)
            return
        payload = message.payload
        accepted = payload.get("accepted")
        code = payload.get("code")
        # 契约 §2.2：accepted 必填 bool、code 必填 int；非法 ack 不能当成接单。
        if not isinstance(accepted, bool) or isinstance(code, bool) or not isinstance(code, int):
            logger.warning(
                "非法 ack（accepted=%r, code=%r），丢弃并按超时处理：task_id=%s seq=%s",
                accepted,
                code,
                message.task_id,
                message.seq,
            )
            return
        pending.accepted = accepted
        pending.code = code
        pending.reason = str(payload.get("reason") or "")
        pending.event.set()

    def _handle_status(self, message: Message) -> None:
        if not validate_status(message.payload):
            return
        last = self._status_seq.get(message.task_id)
        if last is not None and message.seq <= last:
            logger.debug("忽略重复 status：task_id=%s seq=%s", message.task_id, message.seq)
            return
        self._status_seq[message.task_id] = message.seq
        state = TaskState(message.payload["state"])
        if state in (TaskState.ACCEPTED, TaskState.RUNNING, TaskState.SUCCEEDED, TaskState.FAILED):
            # status.seq 属于机载上报序列；用 task_id 关联当前等待项，不复用历史 status。
            with self._pending_lock:
                for (task_id, _), pending in self._pending.items():
                    if task_id == message.task_id and not pending.event.is_set():
                        pending.observed_state = state
                        pending.accepted = True
                        pending.event.set()
        if self.on_status is not None:
            try:
                self.on_status(message)
            except Exception:
                logger.exception("on_status 回调异常")

    # ---------- 发送 ----------

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def _send_raw(self, data: bytes) -> bool:
        with self._client_lock:
            conn = self._client
        if conn is None:
            return False
        try:
            with self._send_lock:
                conn.sendall(data)
            return True
        except OSError as exc:
            logger.warning("发送失败：%s", exc)
            self._drop_client(conn)
            return False

    def sendTask(self, task: MissionTask) -> TaskDispatchResult:
        """发送 task 并等待 ack；超时按契约原样重发（同 task_id / 同 seq）。

        契约 §5：300 ms 超时，最多重发 3 次 = 1 次原发 + 3 次重发（约 1.2 s）。
        有效机载 status 也可证明已接单并停止重发，但不冒充 ack。
        """
        if not self.isLinkUp():
            return TaskDispatchResult(seq=0, acked=False, accepted=False, code=None, reason="link down")

        seq = self._next_seq()
        message = Message.build(
            MsgType.TASK, task.task_id, seq, task.to_payload(), protocol_version=self.protocol_version
        )
        data = message.encode()
        key = (task.task_id, seq)
        pending = _PendingAck()
        with self._pending_lock:
            self._pending[key] = pending
        try:
            for attempt in range(self.max_retries + 1):
                if pending.event.is_set():
                    break
                if not self._send_raw(data):
                    return TaskDispatchResult(seq, False, False, None, "send failed")
                if pending.event.wait(self.ack_timeout):
                    break
                logger.warning(
                    "ack 超时：task_id=%s seq=%s（第 %d/%d 次发送，重发上限 %d 次）",
                    task.task_id,
                    seq,
                    attempt + 1,
                    self.max_retries + 1,
                    self.max_retries,
                )
            if pending.event.is_set():
                return TaskDispatchResult(seq, pending.observed_state is None, pending.accepted,
                                          pending.code, pending.reason, pending.observed_state)
            return TaskDispatchResult(seq, False, False, None, "ack timeout")
        finally:
            with self._pending_lock:
                self._pending.pop(key, None)

    def sendHeartbeat(self, state: Optional[str] = None) -> bool:
        if not self.isLinkUp():
            return False
        payload = {
            "state": state if state is not None else self.local_state,
            "protocol_version": self.protocol_version,
        }
        # 契约 §2.4 的心跳没有任务语义；task_id 取保留值 1（见 models.HEARTBEAT_TASK_ID）。
        message = Message.build(
            MsgType.HEARTBEAT,
            HEARTBEAT_TASK_ID,
            self._next_seq(),
            payload,
            protocol_version=self.protocol_version,
        )
        return self._send_raw(message.encode())

    # ---------- 后台线程 ----------

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            if self.isLinkUp():
                self.sendHeartbeat()
            self._stop.wait(self.heartbeat_interval)

    def _watchdog_loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(0.5)
            if self._client is None or not self._link_up:
                continue
            silent = time.monotonic() - self._last_rx
            if silent > self.link_timeout:
                logger.warning("链路断开：%.1f s 无任何消息", silent)
                if self.mode == "client":
                    # client 模式必须断掉旧 socket，让 _connect_loop 走退避重连。
                    with self._client_lock:
                        conn = self._client
                    if conn is not None:
                        self._drop_client(conn)
                else:
                    self._set_link_up(False)


def dumps_for_log(message: Message) -> str:
    """日志用：不换行。"""
    return json.dumps(message.to_dict(), ensure_ascii=False, separators=(",", ":"))
