# 地面子系统（ground_station）

按 [11-地面与机载接口契约-20261204.md](../11-地面与机载接口契约-20261204.md) 搭的骨架。
Python 3.9+，**只用标准库**；没有板子/机载端也能用 mock 演示。

## 跑起来

```bash
cd ~/Desktop/DDC/skatefly
python3 -m ground_station --mock --keyboard      # 本机演示（键盘当语音；--mock 未指定 mode 时自动 server）
python3 -m ground_station --mock --keyboard --scale 0.3   # 慢一点，看清状态行
python3 -m ground_station --mode server          # 只起 TCP server，等机载连（本机自测）
```

Wi-Fi 现场可用命令行或环境变量指定网络参数（命令行优先）：

```bash
export GROUND_STATION_HOST=0.0.0.0      # server 监听地址；client 模式为机载地址
export GROUND_STATION_PORT=9527
export GROUND_STATION_MODE=client       # client（默认，连 10.42.0.1 机载热点）/ server（mock、本机自测）
python3 -m ground_station --host 192.168.4.2 --port 9527            # client：机载地址
python3 -m ground_station --mode client --host 192.168.4.50         # 地面主动连机载
```

断链不会退出进程：server 模式继续监听并记录“机载端重连成功（第 N 次）”；client 模式按 1 s / 2 s / 5 s 退避自动重连，日志给出“正在重连（第 N 次）”，重连后先发 heartbeat 握手。

可输入：`起飞一米二` / `右转90度` / `后退三米` / `跟着我` / `降落到七号码`。
起飞、降落、跟随会二次确认（`y`）；`--auto-confirm` 可跳过。Ctrl-C 退出。

## 测试

```bash
cd ~/Desktop/DDC/skatefly
python3 -m unittest discover tests -v
```

## 文件

| 文件 | 职责 |
|---|---|
| `models.py` | MissionTask / TaskType(含 FOLLOW) / Pose / GroundState / LandingPhase / 消息信封 / 参数范围 |
| `parser.py` | CommandParser：keywordTable + 正则 + 否定/取消语境拒发 + requestConfirmation（无模糊匹配） |
| `voice.py` | SpeechRecognizer 抽象、KeyboardRecognizer 兜底、macOS `say` TTS、MacOSSpeechRecognizer 占位 |
| `comm.py` | CommLink：默认 client 连机载热点、server 供 mock 自测、NDJSON 拆包、ack 300 ms/非法 ack 丢弃、同 seq 重发 3 次、1 Hz 心跳、3 s 断链 |
| `station.py` | GroundStation：状态机、runEventLoop、displayStatus |
| `mock_onboard.py` | 假机载：接单/ack/5 Hz status/TAKEOFF·TURN·BACK·LAND·FOLLOW 模拟、主版本校验 |
| `__main__.py` | 命令行入口（`--host/--port/--mode` + 同名环境变量；`--mock` 未指定 mode 时自动 server；`--keyboard` / `--scale` / `--no-tts`） |
| `../tests/` | 124 个 unittest：模块测试 + 真实 TCP 系统集成测试（解析、参数拒绝、超时重发、断链重连、状态流转、重复任务、client 模式、CLI 子进程） |

## 协议实现口径

- 状态机严格按契约 §4 的 7 态：0 PENDING / 1 ACCEPTED / 2 RUNNING / 3 SUCCEEDED / 4 FAILED / 5 TIMEOUT / 6 CANCELED；终态不可回退。机载上报 0/5/6 一律忽略。
- `status` 按契约 §2.3 校验必填字段（state / pose 六项 / battery / error_code），非法整条丢弃；`phase` 只在 LAND 时读取。
- 指令解析含否定/取消语境（`不要`/`别`/`停止`/`取消`/`退出` 等）时整句拒发，避免 `不要后退三米` 被执行。
- ack 按契约 §2.2 校验：缺 `accepted`(bool)/`code`(int) 或类型错误的 ack 丢弃，按超时继续重发。
- 发送 seq 单调递增；ack 超时按**原字节**重发，复用同 `task_id` / `seq`。
- ack 超时 300 ms ×（1 次原发 + 3 次重发）≈ 1.2 s，失败置 `TIMEOUT(5)` 并播报「指令未送达」。
- 机载 5 Hz `status`，终态只发一次；重复 `(task_id, seq)` task 只补 ack 不重跑。
- 心跳 1 Hz；3 s 无任何消息判断链，地面回 IDLE 并播报。心跳无任务，`task_id` 固定用保留值 **1**（地面任务 id 从 1001 起）。
- 主版本不一致拒绝连接并播报「协议版本不匹配」；次版本不一致正常通信。
- `landingPhase` 只从 LAND 的 status `phase` 读取；其余任务忽略。

## TODO（必须等真机/机载确认）

1. **macOS 语音识别**：`voice.MacOSSpeechRecognizer` 仅检测 PyObjC `Speech` 是否安装，未实现采集；本机无第三方库，暂用键盘。真机需 AVFoundation/SFSpeechRecognizer 或板端离线 ASR。
2. **真机载联调**：`mock_onboard.py` 的位姿是理想曲线；需替换为真飞控反馈（ENU、米、机载时钟）。
3. **CANCELED 消息体**：契约 §4 有 state=6、§5 又要求「机载收到 CANCELED 后 stop()」，但未定义消息体/msg_type。代码在 `station._check_timeouts` 与 `_handle_link_change` 用 TODO 标出应发位置，未自造格式。
4. **心跳 task_id 语义**：§1 要求 1–2147483647、§2.4 心跳无任务。当前取保留值 1，需与机载约定。
5. **断链后飞控行为**：3 s 断链后悬停/降落/返航由机载决定，地面目前只置 IDLE，不发送 CANCELED。
6. **重连退避**：server 模式由机载按 1/2/5 s 主动重连（地面只记录第几次）；client 模式地面按 1/2/5 s 自动重连。
7. **`FOLLOW.follow_distance_m`**：契约 §6.1 写「必填 是」又给默认 1.5，当前缺省填 1.5，联调时需统一。
8. **契约 §4 与 §5 冲突**：§5 要求执行超时置 state=5，但 §4 合法流转只有 0→5 / 1→5，没有 RUNNING→5。当前按 §5 执行。
9. **ack 明确拒绝的终态**：§4 未定义 ack `accepted=false`（4001–4004）对应哪个终态（0→4 不在合法流转里）；当前本地记 FAILED 仅用于展示。
10. **TTS 并发**：`say` 异步播放，多条播报可能叠音，现场可改串行队列。

