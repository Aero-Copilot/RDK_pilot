"""机载控飞参数。量纲统一：m / s / deg / %；坐标系见 frames.py。

默认值取自契约 v1.1 与 README 的现场口径；改动请走 --set key=value，不要散落在代码里。
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Iterable


@dataclass
class OnboardConfig:
    # ---- 网络（契约 v1.1：机载 RDK 为 server，热点网关 10.42.0.1:9527） ----
    # 绑 0.0.0.0 而不是 10.42.0.1：开机时热点可能还没起，绑具体地址会直接失败。
    host: str = "0.0.0.0"
    port: int = 9527
    link_timeout_s: float = 3.0  # 契约 §5：任一方向 3 s 无消息 → 判链路断开
    heartbeat_s: float = 1.0
    status_period_s: float = 0.2  # RUNNING 5 Hz

    # ---- 控制环 / 遥控门控 ----
    control_hz: float = 20.0  # PX4 Offboard 要求设定点流 ≥ 2 Hz
    fc_timeout_s: float = 1.0  # 飞控位置数据超过该时长未更新 → 判飞控失联
    offboard_debounce_s: float = 0.3  # 拨到 OFFBOARD 后稳定多久才放行自主任务

    # ---- 任务准入 ----
    min_battery_pct: float = 25.0  # README：电量 > 25% 才放飞
    require_battery: bool = True  # 电量未知时拒飞（ack 4004）；台架调试可关
    ground_z_m: float = 0.25  # 无 landed 标志时，z 低于该值视为在地面
    max_height_m: float = 3.5  # 任何设定点高度上限（契约 TAKEOFF 上限 3.0）
    deadline_margin_s: float = 1.0  # 机载任务期限 = 地面超时 - 该余量，保证机载先于地面收尾
    # FOLLOW 没有终态出口：地面 CANCELED 未定义，地面 60 s 看门狗只改本地状态。
    # False = 契约原样（FOLLOW 期间新任务回 4003，靠遥控拨出 OFFBOARD 再拨回来取消）；
    # True  = 新任务到达即视为取消 FOLLOW（旧任务以 FAILED/5999 收尾）。待队内裁决，默认不自作主张。
    preempt_follow: bool = False

    # ---- 运动限幅 ----
    climb_rate_mps: float = 0.5
    max_xy_speed_mps: float = 1.0  # 契约 FOLLOW follow_speed_mps 上限
    align_speed_mps: float = 0.5
    back_speed_mps: float = 0.5
    max_yaw_rate_dps: float = 45.0
    xy_kp: float = 1.0  # 水平位置误差 → 速度（1/s）
    z_kp: float = 1.0
    yaw_kp: float = 2.0

    # ---- TAKEOFF / TURN / BACK 预算（超出 → FAILED） ----
    takeoff_budget_s: float = 20.0
    liftoff_check_s: float = 5.0  # 该时长后 z 仍 < 0.1 m → 5001 未离地
    turn_budget_s: float = 12.0
    back_budget_s: float = 25.0
    max_deviation_m: float = 0.8  # 偏离计划轨迹超限 → 5002

    # ---- LAND 四相位预算（契约 §6.2） ----
    climb_budget_s: float = 10.0
    align_budget_s: float = 20.0
    descent_budget_s: float = 30.0
    touch_budget_s: float = 10.0
    safe_height_m: float = 1.0
    align_tol_m: float = 0.10
    align_hold_s: float = 1.0
    descent_gate_m: float = 0.25  # 水平偏差超过该值暂停下降
    marker_lost_timeout_s: float = 2.0
    marker_max_age_s: float = 0.2  # 视觉偏移是相对量，过期后无人机已移动，误差 ≈ 速度 × 年龄
    blind_range_m: float = 0.5  # 水平距离小于该值时丢标记（贴近后出视野）按盲降继续
    blind_height_m: float = 0.6  # 且高于降落面不超过该值
    # 降落面（狗背）相对起飞面的高度，须现场量。z 一律以起飞点为零，不量会让触地判定整体偏移。
    landing_surface_z_m: float = 0.0
    touch_enter_height_m: float = 0.30  # 高于降落面该值时 DESCENT → TOUCH
    touch_descent_mps: float = 0.15
    touch_height_m: float = 0.08  # 触地判定：高于降落面不超过该值
    touch_hold_s: float = 1.0  # 契约 §6.2：持续 1 s
    touch_vz_mps: float = 0.1
    touch_dist_m: float = 0.15
    auto_disarm: bool = True  # 契约 §6.2：触地确认后停桨
    disarm_wait_s: float = 3.0
    # 无视觉/狗位姿时是否仍允许盲降。台架演示可开；真机应保持 False，
    # 否则会在目标未知时直接下降（契约语义是丢目标超时 → 5003）。
    allow_blind_land: bool = False

    # ---- FOLLOW ----
    pose_fresh_s: float = 0.25  # 狗位姿新鲜度（按本地接收时钟）
    follow_deadband_m: float = 0.10
    max_target_range_m: float = 8.0  # 超出视为坐标系不一致，按丢目标处理

    # ---- 视觉（ArUco，下视相机） ----
    camera: str = ""  # 空 = 不启用视觉
    marker_size_m: float = 0.15
    aruco_dict: str = "DICT_4X4_100"  # marker_id 1–99 需要 ≥100 个码的字典
    camera_hfov_deg: float = 80.0  # 未标定时按针孔模型近似内参
    camera_width: int = 640
    camera_height: int = 480
    camera_offset_fwd_m: float = 0.0  # 相机相对机体中心的安装偏移（前为正）
    camera_offset_left_m: float = 0.0


def apply_overrides(cfg: OnboardConfig, items: Iterable[str]) -> OnboardConfig:
    """应用 ``key=value`` 覆盖；未知键或类型错误抛 ValueError。"""
    types = {f.name: type(getattr(cfg, f.name)) for f in fields(cfg)}
    for item in items:
        key, sep, raw = item.partition("=")
        key = key.strip()
        if not sep or key not in types:
            raise ValueError("未知配置项：%r" % item)
        kind = types[key]
        if kind is bool:
            if raw.strip().lower() not in ("1", "0", "true", "false", "yes", "no"):
                raise ValueError("%s 需要布尔值：%r" % (key, raw))
            value = raw.strip().lower() in ("1", "true", "yes")
        else:
            try:
                value = kind(raw.strip())
            except ValueError:
                raise ValueError("%s 需要 %s：%r" % (key, kind.__name__, raw))
        setattr(cfg, key, value)
    return cfg
