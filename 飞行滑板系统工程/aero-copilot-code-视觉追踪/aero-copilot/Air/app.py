"""机载 RDK 侧入口：链路 + 任务执行器 + PX4（pymavlink）装配。

用法（板端）：
    python3 -m Air --fc /dev/ttyS1 --baud 921600
    python3 -m Air --fc udpin:0.0.0.0:14540     # SITL / 本机
    python3 -m Air --no-fc                      # 只联调链路/协议，不接飞控
    python3 -m Air --sim                        # 无飞控演示：内置模拟 PX4
    python3 -m Air --sim-offboard               # 模拟遥控拨到 OFFBOARD（演示用）
    python3 -m Air --set min_battery_pct=30 --set control_hz=20

命令行 > 默认值；`--set key=value` 覆盖 OnboardConfig 字段（见 Air/config.py）。

--sim 模式下控制台可模拟遥控拨杆（仅当 stdin 是终端）：
    offboard / posctl / manual / altctl   切飞行模式
    arm / disarm                          解锁 / 停桨
    status                                打印模拟机状态
    quit                                  退出
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from typing import Optional

from .config import OnboardConfig, apply_overrides
from .executor import MissionExecutor
from .fc_base import FcMode
from .link import OnboardLink
from .mavlink_fc import NullFc, PymavlinkFc
from .pose_store import PoseStore
from .sim_fc import SimFc

logger = logging.getLogger("air.app")

_SIM_MODES = {
    "offboard": FcMode.OFFBOARD,
    "posctl": FcMode.POSCTL,
    "manual": FcMode.MANUAL,
    "altctl": FcMode.ALTCTL,
    "auto": FcMode.AUTO,
}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="Air", description="RDK 机载端：接地面 task，控 PX4")
    parser.add_argument("--host", default=None, help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认 9527）")
    parser.add_argument("--fc", default="udpin:0.0.0.0:14540",
                        help="MAVLink 连接串：udpin:/udpout:/serial 设备，默认 udpin:0.0.0.0:14540")
    parser.add_argument("--baud", type=int, default=921600, help="串口波特率（FC 为串口时）")
    parser.add_argument("--no-fc", action="store_true", help="不连接飞控（只联调协议链路）")
    parser.add_argument("--sim", action="store_true", help="用内置模拟 PX4（无飞控演示）")
    parser.add_argument("--sim-offboard", action="store_true",
                        help="模拟遥控在启动 1.5 s 后拨到 OFFBOARD 并解锁（演示用，隐含 --sim）")
    parser.add_argument("--set", dest="overrides", action="append", default=[],
                        metavar="KEY=VALUE", help="覆盖 OnboardConfig 字段，可多次")
    parser.add_argument("--verbose", action="store_true", help="DEBUG 日志")
    return parser


def _sim_console(fc: SimFc, stop: threading.Event) -> None:
    """模拟遥控拨杆的极简控制台。"""
    print("模拟遥控：offboard / posctl / manual / altctl · arm / disarm · status · quit")
    while not stop.is_set():
        try:
            raw = sys.stdin.readline()
        except (OSError, ValueError):
            return
        if not raw:
            return
        cmd = raw.strip().lower()
        if not cmd:
            continue
        if cmd == "quit":
            stop.set()
            return
        if cmd in _SIM_MODES:
            fc.set_mode(_SIM_MODES[cmd])
        elif cmd == "arm":
            fc.arm()
        elif cmd == "disarm":
            fc.disarm()
        elif cmd == "status":
            pass
        else:
            print("未知命令：%s（offboard/posctl/manual/altctl/arm/disarm/status/quit）" % cmd)
            continue
        print("[模拟遥控] " + fc.print_status())


def main(argv: Optional[list] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    sim_mode = bool(args.sim or args.sim_offboard)
    if sim_mode and args.no_fc:
        logger.error("--sim 与 --no-fc 互斥")
        return 2

    cfg = OnboardConfig()
    try:
        apply_overrides(cfg, args.overrides)
    except ValueError as exc:
        logger.error("配置错误：%s", exc)
        return 2
    if args.host is not None:
        cfg.host = args.host
    if args.port is not None:
        cfg.port = args.port

    if sim_mode:
        fc = SimFc()
        fc_label = "模拟 PX4（--sim）"
    elif args.no_fc:
        fc = NullFc()
        fc_label = "未连接（--no-fc）"
    else:
        fc = PymavlinkFc(args.fc, baud=args.baud)
        fc_label = args.fc

    poses = PoseStore()
    link = OnboardLink(
        host=cfg.host,
        port=cfg.port,
        heartbeat_interval=cfg.heartbeat_s,
        link_timeout=cfg.link_timeout_s,
    )
    executor = MissionExecutor(fc, link, cfg=cfg, pose_store=poses)

    link.on_task = executor.handle_task
    link.on_pose = poses.on_message
    link.on_link_change = lambda up: (poses.reset() if not up else None, executor.on_link_change(up))

    stop_console = threading.Event()

    def _shutdown(signum, frame):  # noqa: ARG001
        logger.info("收到退出信号，正在停止…")
        stop_console.set()
        link.stop()
        fc.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    fc.start()
    link.start()
    executor.start()
    logger.info(
        "机载端就绪：TCP server %s:%d；飞控=%s", cfg.host, cfg.port, fc_label,
    )

    if sim_mode:
        if args.sim_offboard:
            def _pilot_switches_offboard():
                time.sleep(1.5)
                fc.arm()
                fc.set_mode(FcMode.OFFBOARD)
                logger.info("[模拟遥控] 已解锁并拨到 OFFBOARD")

            threading.Thread(target=_pilot_switches_offboard, name="air-sim-rc", daemon=True).start()
        if isinstance(fc, SimFc) and sys.stdin.isatty():
            threading.Thread(target=_sim_console, args=(fc, stop_console), name="air-sim-console", daemon=True).start()

    try:
        while not stop_console.is_set():
            time.sleep(0.5)
    except (KeyboardInterrupt, SystemExit):
        _shutdown(0, None)
    finally:
        link.stop()
        fc.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
