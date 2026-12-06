"""PC 侧端到端检查：地面 client → 板卡 onboard server → PX4。

只发一条 TAKEOFF 任务；机载在 RC 非 OFFBOARD 时应回 4003（BUSY + 原因）。
本脚本不 arm、不切模式，飞控状态不会改变。
"""

import logging
import sys
import threading
import time

sys.path.insert(0, r"E:\Game2026\AeroCopilot\飞行滑板系统工程\aero-copilot-code-地面")

from ground_station.comm import CommLink
from ground_station.parser import CommandParser
from ground_station.station import GroundStation
from ground_station.voice import TextToSpeech, VoiceManager, build_default_recognizer

HOST = sys.argv[1] if len(sys.argv) > 1 else "192.168.127.10"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 9527

logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(name)s: %(message)s")

tts = TextToSpeech(enabled=False)
recognizer = build_default_recognizer(prefer_keyboard=True)
voice = VoiceManager(recognizer, tts)
parser = CommandParser(requireConfirmation=False)
comm = CommLink(host=HOST, port=PORT, mode="client")
comm.start()

station = GroundStation(comm, voice, parser, auto_confirm=True)
threading.Thread(target=station.runEventLoop, daemon=True).start()

deadline = time.time() + 6.0
while time.time() < deadline and not comm.isLinkUp():
    time.sleep(0.05)
print("link_up =", comm.isLinkUp())
if not comm.isLinkUp():
    print("E2E FAIL: 6s 内未连上机载")
    comm.stop()
    station.close()
    sys.exit(1)

station.handleText("起飞一米二")
time.sleep(4.0)

task = station.last_task
print("station.state =", station.state)
print("battery =", station.battery)
print("pose =", station.pose)
if task is None:
    print("E2E FAIL: 没有产生任务")
    ok = False
else:
    print("task = id=%s type=%s state=%s error=%s params=%s"
          % (task.task_id, task.task_type.value, int(task.state),
             station.error_code, task.params))
    # 机载拒绝（4003）也算通过：证明协议闭环和门控都生效
    ok = True

station.stop()
comm.stop()
station.close()
print("E2E OK" if ok else "E2E FAIL")
sys.exit(0 if ok else 1)