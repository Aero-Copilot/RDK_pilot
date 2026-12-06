# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：地面子系统命令行入口，解析 --host/--port/--mode 等参数，装配
#     CommLink/语音/指令解析器/GroundStation，并可在 --mock 时同时拉起假机载端。
# 依赖/被调用：由 `python3 -m ground_station` 调用；依赖 comm.CommLink、
#     station.GroundStation、parser.CommandParser、voice.*、mock_onboard.MockOnboard；
#     被 tests/test_cli.py 直接导入 build_arg_parser / resolve_network_config。
# 接口契约：§1（NDJSON / 端口 9527）、§9-Q2（机载热点：机载 server、地面 client）。
# 对外接口：build_arg_parser()、resolve_network_config()、wait_for_link()、main()。
# =====================================================================
"""命令行入口：python3 -m ground_station [--mock] [--keyboard]

网络参数优先取命令行，其次取环境变量，最后取默认值：
- GROUND_STATION_HOST / --host：client 模式为机载地址（默认 10.42.0.1），
  server 模式为监听地址（默认 0.0.0.0）
- GROUND_STATION_PORT / --port：TCP 端口（默认 9527）
- GROUND_STATION_MODE / --mode：client（默认，连机载热点）或 server（mock / 本地自测）；
  --mock 未显式指定 mode 时自动用 server，保证本机闭环有监听端
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from typing import Mapping, Optional, Sequence, Tuple

from .comm import CommLink
from .mock_onboard import MockOnboard
from .parser import CommandParser
from .station import GroundStation
from .voice import TextToSpeech, VoiceManager, build_default_recognizer

DEFAULT_CLIENT_HOST = "10.42.0.1"  # 机载 RDK 热点地址，地面作为 client 主动连接
DEFAULT_SERVER_HOST = "0.0.0.0"  # server 模式（mock / 本地自测）监听全部网卡
DEFAULT_PORT = 9527
DEFAULT_MODE = "client"
ENV_HOST = "GROUND_STATION_HOST"
ENV_PORT = "GROUND_STATION_PORT"
ENV_MODE = "GROUND_STATION_MODE"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ground_station",
        description="无人机地面子系统骨架（协议 1.0，无第三方依赖）",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="client 模式机载地址 / server 模式监听地址；默认取 %s，"
        "否则 client=%s、server=%s"
        % (ENV_HOST, DEFAULT_CLIENT_HOST, DEFAULT_SERVER_HOST),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP 端口，默认取 %s，否则 %d" % (ENV_PORT, DEFAULT_PORT),
    )
    parser.add_argument(
        "--mode",
        choices=("server", "client"),
        default=None,
        help="client=地面主动连机载热点（默认）；server=地面监听（mock / 自测）；"
        "默认取 %s" % ENV_MODE,
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="同时启动假机载端（未显式指定 mode 时自动用 server）",
    )
    parser.add_argument(
        "--keyboard",
        action="store_true",
        help="用键盘输入模拟语音识别（无 macOS 原生识别时自动降级）",
    )
    parser.add_argument("--scale", type=float, default=0.15, help="mock 任务时长缩放，默认 0.15")
    parser.add_argument("--no-tts", action="store_true", help="关闭 say 播报（只打日志）")
    parser.add_argument("--auto-confirm", action="store_true", help="跳过二次确认（演示用）")
    parser.add_argument(
        "--exit-on-eof",
        action="store_true",
        help="stdin 结束且无任务时退出（脚本化自测用）",
    )
    parser.add_argument("--verbose", action="store_true", help="DEBUG 日志")
    return parser


def resolve_network_config(
    args: argparse.Namespace, env: Optional[Mapping[str, str]] = None
) -> Tuple[str, int, str]:
    """命令行 > 环境变量 > 默认值。返回值 (host, port, mode)，非法配置抛 ValueError。"""
    env = os.environ if env is None else env
    env_mode = env.get(ENV_MODE)
    mode_explicit = args.mode is not None or bool(env_mode)
    mode = (args.mode or env_mode or DEFAULT_MODE).strip().lower()
    if mode not in ("server", "client"):
        raise ValueError("mode 只能是 server 或 client：%r" % (mode,))

    if getattr(args, "mock", False) and mode == "client" and not mode_explicit:
        # 本机闭环必须有监听端：未显式指定 mode 时 --mock 自动切 server，
        # 保持 `python -m ground_station --mock --keyboard` 这类老命令可用。
        mode = "server"

    explicit_host = args.host or env.get(ENV_HOST)
    if explicit_host:
        host = explicit_host
    else:
        host = DEFAULT_CLIENT_HOST if mode == "client" else DEFAULT_SERVER_HOST

    raw_port = args.port if args.port is not None else env.get(ENV_PORT)
    if raw_port is None or raw_port == "":
        port = DEFAULT_PORT
    else:
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            raise ValueError("端口必须是整数：%r" % (raw_port,))
    if not 0 < port <= 65535:
        raise ValueError("端口超出范围：%d" % port)
    return host, port, mode


def wait_for_link(comm: CommLink, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if comm.isLinkUp():
            return True
        time.sleep(0.02)
    return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    try:
        host, port, mode = resolve_network_config(args)
    except ValueError as exc:
        logging.error("网络参数非法：%s", exc)
        return 2

    if args.mock and mode == "client":
        logging.error("--mock 只能在 server 模式下使用（client 模式没有监听端）")
        return 2

    tts = TextToSpeech(enabled=not args.no_tts)
    recognizer = build_default_recognizer(prefer_keyboard=args.keyboard)
    voice = VoiceManager(recognizer, tts)
    command_parser = CommandParser(requireConfirmation=not args.auto_confirm)

    comm = CommLink(host=host, port=port, mode=mode)
    try:
        comm.start()
    except OSError as exc:
        action = "监听" if mode == "server" else "连接"
        logging.error("%s %s:%d 失败：%s（端口被占用或 Wi-Fi 未连？）", action, host, port, exc)
        return 1

    mock: Optional[MockOnboard] = None
    if args.mock:
        connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        mock = MockOnboard(host=connect_host, port=port, time_scale=args.scale)
        mock.start()

    station = GroundStation(
        comm,
        voice,
        command_parser,
        auto_confirm=args.auto_confirm,
        exit_on_eof=args.exit_on_eof,
    )

    print("=" * 66)
    print(" 地面子系统 GroundStation v0.1 · 协议 1.0 · 仅标准库")
    print(
        " %s %s:%d（mode=%s）| mock=%s | 输入=%s | TTS=%s"
        % (
            "监听" if mode == "server" else "连接",
            host,
            port,
            mode,
            "ON" if args.mock else "OFF",
            type(recognizer).__name__,
            "ON" if tts.enabled else "OFF",
        )
    )
    print(" 示例：起飞一米二 / 右转90度 / 后退三米 / 跟着我 / 降落到七号码")
    print(" Ctrl-C 退出")
    print("=" * 66)
    sys.stdout.flush()

    if mock is not None and not wait_for_link(comm, timeout=3.0):
        logging.warning("mock 机载端 3 s 内未连上，继续运行（首条指令可能失败）")

    exit_code = 0
    try:
        station.runEventLoop()
    except KeyboardInterrupt:
        print("\n收到 Ctrl-C，退出")
    except Exception:
        logging.exception("事件循环异常退出")
        exit_code = 1
    finally:
        station.stop()
        if mock is not None:
            mock.stop()
        comm.stop()
        station.close()

    task = station.last_task
    if task is not None:
        print(
            "最后任务：task_id=%s %s state=%s params=%s"
            % (task.task_id, task.task_type.value, int(task.state), task.params)
        )
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
