"""机载侧 TCP 链路（server 端）。

已定口径（2026-12-05，README §3.3）：机载 RDK 开 Wi-Fi 热点并做 TCP server，
地面电脑 CommLink 作 client 连入。本模块只做链路，不做业务：
- NDJSON 收发（复用 ground_station.comm.LineBuffer，处理粘包/半包，单行 ≤ 4 KB）
- 1 Hz 心跳（task_id=HEARTBEAT_TASK_ID，payload.state 机载填整数）
- 3 s 无任何消息 → 判链路断开并掉线（accept 循环继续等待重连）
- 新连接替换旧连接；协议主版本不一致 → 回调 on_protocol_mismatch 并断开（契约 §7）
- ack 复用收到 task 的 seq（契约 §5）；status 用本方向自增 seq

业务（task 校验/执行/status）由 MissionExecutor 通过 send_ack / send_status 完成。
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Callable, List, Optional, Tuple

from ground_station.comm import LineBuffer
from ground_station.models import (
    HEARTBEAT_TASK_ID,
    PROTOCOL_VERSION,
    Message,
    MsgType,
    ProtocolError,
    TaskState,
)

logger = logging.getLogger("air.link")


class OnboardLink:
    """机载侧链路（TCP server）。回调都在后台线程触发，业务侧只做入队。"""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 9527,
        heartbeat_interval: float = 1.0,
        link_timeout: float = 3.0,
        protocol_version: str = PROTOCOL_VERSION,
        accept_timeout: float = 0.5,
    ) -> None:
        self.host = host
        self.port = port
        self.heartbeat_interval = heartbeat_interval
        self.link_timeout = link_timeout
        self.protocol_version = protocol_version
        self.accept_timeout = accept_timeout

        # 业务回调
        self.on_task: Optional[Callable[[Message], None]] = None
        self.on_heartbeat: Optional[Callable[[Message], None]] = None
        self.on_pose: Optional[Callable[[Message], None]] = None
        self.on_link_change: Optional[Callable[[bool], None]] = None
        self.on_protocol_mismatch: Optional[Callable[[str], None]] = None

        # 心跳里的 state：空闲 0（PENDING）、执行中 2（RUNNING），由业务侧通过 busy 标志设置
        self.busy = False

        self._server: Optional[socket.socket] = None
        self._client: Optional[socket.socket] = None
        self._client_addr: Optional[Tuple[str, int]] = None
        self._client_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._started = False

        self._seq = 0
        self._seq_lock = threading.Lock()
        self._last_rx = 0.0
        self._link_up = False

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._started:
            return
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind((self.host, self.port))
        except OSError:
            server.close()
            raise
        server.listen(1)
        server.settimeout(self.accept_timeout)
        self._server = server
        self._started = True
        self._spawn(self._accept_loop, "air-accept")
        self._spawn(self._heartbeat_loop, "air-heartbeat")
        self._spawn(self._watchdog_loop, "air-watchdog")
        logger.info(
            "机载 TCP server 监听 %s:%d（NDJSON，协议 %s；等待地面 client 连入）",
            self.host,
            self.port,
            self.protocol_version,
        )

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
        logger.info("OnboardLink 已停止")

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
            logger.info("地面端已连接：%s", addr)
            self._last_rx = time.monotonic()
            self._set_link_up(True)
            self._spawn(lambda c=conn: self._reader_loop(c), "air-rx")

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
        logger.warning("地面端连接已断开，继续监听等待重连")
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
            except Exception:
                logger.exception("on_link_change 回调异常")

    def isLinkUp(self) -> bool:
        return self._client is not None and self._link_up

    # ---------- 收包 ----------

    def _handle_line(self, line: bytes) -> None:
        try:
            message = Message.decode(line)
        except ProtocolError as exc:
            logger.warning("机载丢弃非法消息：%s", exc)
            return

        if message.protocol_version.split(".")[0] != self.protocol_version.split(".")[0]:
            logger.error(
                "协议主版本不匹配：收到 %s，本地 %s，断开连接",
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

        if message.msg_type == MsgType.TASK.value:
            if self.on_task is not None:
                try:
                    self.on_task(message)
                except Exception:
                    logger.exception("on_task 回调异常")
        elif message.msg_type == MsgType.HEARTBEAT.value:
            if self.on_heartbeat is not None:
                try:
                    self.on_heartbeat(message)
                except Exception:
                    logger.exception("on_heartbeat 回调异常")
        elif message.msg_type == "pose":
            # 接口设计 IF-02（协议 1.1 追加）：地面转发的目标位姿
            if self.on_pose is not None:
                try:
                    self.on_pose(message)
                except Exception:
                    logger.exception("on_pose 回调异常")
        else:
            # 契约 §7：未知 msg_type 记日志，不报错
            logger.debug("机载忽略未知 msg_type=%s", message.msg_type)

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

    def send_ack(self, task_id: int, task_seq: int, accepted: bool, code: int, reason: str = "") -> bool:
        """ack 的 seq 复用收到 task 的 seq（契约 §5，地面按 (task_id, seq) 匹配等待项）。"""
        payload = {"accepted": bool(accepted), "code": int(code)}
        if reason:
            payload["reason"] = reason
        message = Message.build(MsgType.ACK, task_id, task_seq, payload)
        return self._send_raw(message.encode())

    def send_status(self, task_id: int, payload: dict) -> bool:
        message = Message.build(MsgType.STATUS, task_id, self._next_seq(), payload)
        return self._send_raw(message.encode())

    def send_heartbeat(self) -> bool:
        if not self.isLinkUp():
            return False
        state = int(TaskState.RUNNING) if self.busy else int(TaskState.PENDING)
        payload = {"state": state, "protocol_version": self.protocol_version}
        message = Message.build(MsgType.HEARTBEAT, HEARTBEAT_TASK_ID, self._next_seq(), payload)
        return self._send_raw(message.encode())

    # ---------- 后台线程 ----------

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            self.send_heartbeat()
            self._stop.wait(self.heartbeat_interval)

    def _watchdog_loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(0.5)
            if self._client is None or not self._link_up:
                continue
            silent = time.monotonic() - self._last_rx
            if silent > self.link_timeout:
                logger.warning("链路断开：%.1f s 无任何消息，关闭连接等待重连", silent)
                with self._client_lock:
                    conn = self._client
                if conn is not None:
                    self._drop_client(conn)
