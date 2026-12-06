# Air：机载 RDK 控飞端

按 [11-地面与机载接口契约-20261204.md](../11-地面与机载接口契约-20261204.md) v1.1 实现的机载端：
**接地面 task → 校验/ack → 驱动 PX4（MAVLink）→ 5 Hz 上报 status**。

与 `ground_station/` 共用同一份协议模型（`ground_station.models` / `comm.LineBuffer`），
不复制协议定义；部署时两个目录必须放在同一父目录下。

**当前状态**：本机模拟闭环（SimFc）与协议链路已测（tests/test_air_*.py），
**真机载 RDK + 真 PX4 尚未联调**；`vision`（ArUco）只留了参数，尚未接线。

---

## 1. 遥控切换模型（安全前提）

机载**不切模式、不解锁**，模式切换权完全在遥控：

| 遥控状态（PX4 HEARTBEAT 为准） | 机载行为 |
|---|---|
| OFFBOARD（且稳定 0.3 s）且**已解锁** | 接受并执行地面任务；OFFBOARD 但未解锁 → `4003 vehicle not armed` |
| 手动/定高/定点/降落… | **拒绝地面任务**（ack `4003` + reason `RC mode is POSCTL, need OFFBOARD`） |
| 执行中拨出 OFFBOARD | 立刻放弃控制：当前任务 `FAILED`（error_code `5999`，detail 注明 RC 接管），随后悬停 |
| 飞控数据超时（>1 s） | 同上，按失权处理 |
| 地面链路断开（>3 s） | 中止当前任务（`FAILED`，发不出去则只记日志），悬停等待重连 |

- 判定只看 PX4 自己上报的模式（遥控拨杆的真实结果），不看 RC 通道值。
- **空闲时 Air 仍以 20 Hz 发送零速度保持设定点**（任务执行期间由任务线程发）。PX4 只有先收到持续
  ≥2 Hz 的 offboard 设定点流，才允许切入 OFFBOARD；否则 QGC 会报
  `Switch to mode "Offboard" is currently not possible: No offboard signal`。
- `4003` 在本场景语义是“当前状态不允许接单”；契约没有专用 ack 码，待评审（见 §8）。
- 契约 §9-Q3（断链后悬停/降落/返航）未定，当前实现为**悬停**，不下发降落。

---

## 2. 模块

| 文件 | 职责 |
|---|---|
| `frames.py` | 任务系（相对起飞点，x 前/y 左/z 上，右偏为正）↔ PX4 本地 NED |
| `fc_base.py` | `FlightController` 抽象、`FcState`、`Command` |
| `px4_modes.py` | PX4 `custom_mode` 解码、`SET_POSITION_TARGET_LOCAL_NED` type_mask |
| `mavlink_fc.py` | `PymavlinkFc`（pymavlink → PX4）、`NullFc`（联调用） |
| `sim_fc.py` | `SimFc`：无飞控演示的模拟 PX4（可模拟遥控拨杆） |
| `rc_gate.py` | 遥控 OFFBOARD 门控（去抖、失权判定，线程安全） |
| `pose_store.py` | 地面转发位姿缓存（`msg_type="pose"`，IF-02），按本地时钟判新鲜度 |
| `executor.py` | 任务准入/去重/执行/status；TAKEOFF/TURN/BACK/LAND 四相位/FOLLOW |
| `link.py` | 机载 TCP server：NDJSON、1 Hz 心跳、3 s 断链、主版本校验 |
| `app.py` / `__main__.py` | 装配与 CLI（`python3 -m Air`） |

## 3. 运行

### 3.1 本机模拟（无飞控、无 RDK）

```bash
# 终端 1：机载端（模拟 PX4；1.5 s 后自动“解锁 + 拨 OFFBOARD”）
python3 -m Air --sim-offboard --host 127.0.0.1 --port 9527 --set allow_blind_land=true

# 终端 2：地面站（client 连机载）
python3 -m ground_station --mode client --host 127.0.0.1 --keyboard
```

输入 `起飞一米二` / `右转90度` / `后退三米` / `降落到七号码`（起飞/降落/跟随需二次确认输入 `y`）。
`allow_blind_land=true` 仅用于无视觉演示，**真机必须保持 False**。

不加 `--sim-offboard` 时，Air 启动后处于 POSCTL：

```
python3 -m Air --sim
# 控制台输入（模拟遥控）：
offboard     # 拨到 OFFBOARD
arm          # 解锁
posctl       # 拨回定点 → 运行中的任务应立即 FAILED
status
```

### 3.2 接真飞控（台架）

```bash
python3 -m Air --fc /dev/ttyUSB0 --baud 921600 --verbose      # USB-TTL 接 PX4 TELEM
python3 -m Air --fc udpin:0.0.0.0:14540                      # PX4 SITL
python3 -m Air --no-fc                                       # 只联调协议链路
```

常用覆盖：`--set` 任意 `Air/config.py` 字段，如
`--set min_battery_pct=30 --set climb_rate_mps=0.3 --set landing_surface_z_m=0.4`。

## 4. 上传到 RDK（`ssh root@192.168.127.10`）

Air 依赖 `ground_station/` 的协议模型，两个目录一起传：

```bash
# 在本机仓库根目录执行
rsync -av --exclude '__pycache__' Air ground_station \
      root@192.168.127.10:/opt/aero-copilot/

# 或者只用 scp
scp -r Air ground_station root@192.168.127.10:/opt/aero-copilot/
```

登录并运行：

```bash
ssh root@192.168.127.10
cd /opt/aero-copilot
python3 -m pip install pymavlink          # 首次；RDK 离线时用 apt 或预装 whl
python3 -m Air --fc /dev/ttyUSB0 --baud 921600 --verbose
```

> 现场拓扑按契约 v1.1：**机载 RDK 开热点做 TCP server**，地面电脑是 client。
> Air 默认 `--host 0.0.0.0 --port 9527`；地面执行
> `python3 -m ground_station --mode client --host 10.42.0.1`。
> `192.168.127.10` 是局域网地址，调试时也可让地面 `--host 192.168.127.10` 连入。

做成开机自启（可选）：

```ini
# /etc/systemd/system/air.service
[Unit]
Description=Aero Copilot Air (onboard)
After=network.target

[Service]
WorkingDirectory=/opt/aero-copilot
ExecStart=/usr/bin/python3 -m Air --fc /dev/ttyUSB0 --baud 921600
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now air
journalctl -u air -f
```

### 4.1 接线（RDK X5 ↔ PX4）

- **现用方案：USB-TTL 转接**。PX4 任一 TELEM 口 → USB 串口模块 → RDK USB 口，识别为 `/dev/ttyUSB0`
  （2026-12-06 实测：该口上有 MAVLink v2 数据流，`--fc /dev/ttyUSB0 --baud 921600` 可用）。
- 备选：RDK X5 40PIN **UART1 = 物理管脚 8/10，3.3 V 电平**，设备 `/dev/ttyS1`
  （[官方串口文档](https://developer.d-robotics.cc/rdk_x_doc/Basic_Application/01_40pin_user_sample/uart)），接线后把 `--fc` 换成 `/dev/ttyS1`。
- 与 PX4 任一 TELEM 口 **TX↔RX 交叉**、共地；不要接 5 V。
- 串口权限：以 `root` 运行无需处理；普通用户需加入 `dialout` 组。
- 台架无电池/电源模块时：飞控不给 `battery_remaining`，任务会被 `4004 battery unknown` 拒绝，
  调试可加 `--set require_battery=false`（真机飞行必须保持默认 `true`）。
- 若 PX4 当前模式不是 OFFBOARD（如 `AUTO`/`POSCTL`），任务会被 `4003 RC mode is …, need OFFBOARD` 拒绝，
  需先用遥控（或地面站）把模式拨到 OFFBOARD。
- 机载**不解锁**：正确顺序是遥控先在 POSCTL/ALTCTL **解锁**，再拨 OFFBOARD，然后下发任务；
  OFFBOARD 但未解锁时会被 `4003 vehicle not armed (arm on RC first)` 拒绝（旧版会等 5 s 后报 5001）。

### 4.2 PX4 侧参数（**以所用固件参数表为准**）

| 参数 | 建议值 | 说明 |
|---|---|---|
| `MAV_1_CONFIG` | 实际接线的 TELEM 口 | 启用 MAVLink 实例 |
| `MAV_1_MODE` | `Onboard` | 面向机载计算机的流配置 |
| `SER_TELx_BAUD` | `921600` | 与 `--baud` 一致 |
| 遥控模式开关 | 一档设为 **Offboard** | QGC → 飞行模式；拨到该档即授权机载 |
| `COM_OF_LOSS_T` / `COM_OBL_RC_ACT` | 按队内策略 | Offboard 设定点流中断后的保护；**核对固件版本** |
| `COM_RC_OVERRIDE` | 可选 | 允许打杆夺回控制（拨出 OFFBOARD 即失权） |

Air 会以 20 Hz 持续发送设定点、1 Hz 发送机载心跳（`MAV_TYPE_ONBOARD_CONTROLLER`），
满足 PX4 进入/保持 Offboard 的流要求。

## 5. 演示测试

### A. 本机（推荐先跑）

1. 按 §3.1 开两个终端。
2. 依次输入 `起飞一米二` → 地面状态行应出现 `[FLYING]`、`z→1.20m`，随后 `[PATROL]`。
3. 输入 `右转90度`、`后退三米`，应依次 `已执行`。
4. 验证遥控接管：Air 控制台输入 `posctl`（或在 `--sim-offboard` 下直接 Ctrl-C 停 Air），
   运行中的任务应立即 `FAILED`，地面播报失败原因。

### B. RDK 台架（不接飞控）

```bash
ssh root@192.168.127.10
cd /opt/aero-copilot
python3 -m Air --sim-offboard --host 0.0.0.0 --set allow_blind_land=true
```

地面电脑：`python3 -m ground_station --mode client --host 10.42.0.1`，按 A 的步骤操作。
验证网络方向、NDJSON 粘包、心跳与 5 Hz 状态。

### C. RDK + PX4 真机（**拆桨/防护网后再做**）

1. 按 §4.1 接线，QGC 设 §4.2 参数，确认 QGC 能同时看到 PX4。
2. RDK 启动 `python3 -m Air --fc /dev/ttyUSB0 --baud 921600 --verbose`。
3. 地面启动 client 模式；Air 日志应出现 `地面端已连接`、`接单`。
4. 遥控在 POSCTL 解锁——此时地面发指令应被 **4003 拒绝**，日志 reason 含 `need OFFBOARD`。
5. 遥控拨到 OFFBOARD（保持已解锁）——再发 `起飞一米二`，应接单、爬升、`state=3`；
   若 OFFBOARD 但未解锁，应收到 `4003 vehicle not armed`，而不是等 5 s 报 `5001`。
6. 悬停中把遥控拨回 POSCTL——机载应立即 `FAILED` 并停止下发设定点，控制权回到遥控。
7. 失联保护：直接 Ctrl-C 杀 Air，观察 PX4 在 `COM_OF_LOSS_T` 后按 `COM_OBL_RC_ACT` 行动。

### D. 已实测记录（2026-12-06，RDK X5 · 192.168.127.10）

- 上传：`/opt/aero-copilot/{Air,ground_station}`（tar 解包；`python3 -m Air` 直接可跑）。
- 模拟演示：地面 client 依次发 `起飞一米二 / 右转90度 / 后退三米 / 降落到七号码`，机载全部执行到 `state=3`。
- 遥控门控（模拟）：Air 以 POSCTL 启动时，起飞被 `4003 RC mode is POSCTL, need OFFBOARD` 拒绝。
- 真飞控：`/dev/ttyUSB0 @921600`（USB-TTL）收到 MAVLink v2 心跳并成功请求 20 Hz 数据流；
  当时 PX4 处于 `AUTO`，任务被 `4003 RC mode is AUTO, need OFFBOARD` 拒绝；未接电池时默认 `4004 battery unknown`。
- RDK 系统时钟未同步（日志显示 2000-01-01），`status.ts` 与日志时间会偏；联调前建议开 NTP 或手动校时。

---

## 6. 协议实现要点（与地面端对齐）

- `ack` 复用收到 task 的 `seq`；重复 `(task_id, seq)` 只补 ack，不重复执行（契约 §5）。
- `status` 5 Hz（RUNNING），终态只发一次；`phase` 仅 LAND；`battery` 未知时填 `0.0`（地面只显示）。
- 位姿用任务系（相对起飞点、x 前/y 左/z 上、度、机载毫秒），由 `FrameAnchor` 从 NED 换算。
- 心跳 `task_id=1`、`state` 为整数（空闲 0 / 执行中 2），与地面 `HEARTBEAT_TASK_ID` 一致。
- 主版本不一致断开连接；未知 `msg_type`（如 `pose`）按契约 §7 忽略或处理。
- 任务准入顺序：去重 → 忙 → 参数（4001/4002）→ 电量（4004；仅 TAKEOFF/FOLLOW）→
  遥控门控（4003）→ 接单。

## 7. 测试

```bash
cd <repo>            # 与 ground_station/ 同级
python -m unittest discover -s tests -p 'test_*.py'
# 当前基线：146 tests OK
```

机载相关：`tests/test_air_executor.py`（准入/去重/状态机/五类任务，FakeFc）、
`tests/test_air_link.py`（NDJSON、心跳、版本不匹配、地面 CommLink 真实 TCP）、
`tests/test_air_sim.py`（模拟遥控：拒单 → OFFBOARD 接单 → 接管中止 → 盲降停桨）。

## 8. 已知缺口 / 待队内裁决

1. **ArUco 视觉未接线**：`LAND` 目前依赖地面经 `msg_type="pose"`（IF-02，协议 1.1）转发的狗位姿；
   无位姿时按契约 `5003` 失败（台架可 `allow_blind_land=true`）。相机参数已预留。
2. **地面站尚未实现 pose 转发**（VICON→`CommLink`），联调前需补齐，否则 FOLLOW/LAND 无目标源。
3. **CANCELED 未定义**：地面超时/断链只本地置 5，不发包；机载按“链路断开”自行中止并悬停（§9-Q3）。
4. **“遥控不在 OFFBOARD”用 ack 4003**、**“遥控接管”用 error_code 5999 + detail**：
   契约无专用码，建议 v1.2 增补（如 4005 / 5102）。
5. **FOLLOW 无终态出口**：地面“退出跟随”只改本地状态；机载按遥控拨出 OFFBOARD 取消。
   `preempt_follow=true` 可改为“新任务即取消”，默认关闭。
6. **触地判定**以起飞面为零、`landing_surface_z_m` 现场标定；PX4 `landed` 信号优先。
7. **未鉴权/明文 TCP**，仅赛场内网；真机联调前必须做桨叶防护。
