# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：把一句中文/语音识别文本解析成 MissionTask（关键词表 + 正则 + 模糊匹配），
#     并对高危动作（起飞/降落/跟随）做二次确认。
# 依赖/被调用：被 station.GroundStation.handleText 调用、被 tests/test_parser.py 测试；
#     依赖 models.MissionTask/TaskType/InvalidParams；可 `python3 -m ground_station.parser` 自测。
# 接口契约：§3 TaskType 与固定参数键名（height_m/angle_deg/distance_m/marker_id…）；
#     §6.1 FOLLOW 默认参数；§9-Q1（语音文本在哪端解析——本实现选择地面侧解析）。
# 对外接口：CommandParser（parse/requestConfirmation）、cn_to_number()、
#     parse_or_none()、KEYWORD_TABLE。
# =====================================================================
"""语音/文本指令解析：keywordTable + 正则 + 模糊匹配 + 二次确认。"""

from __future__ import annotations

import difflib
import logging
import re
import sys
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Sequence, Tuple

from .models import InvalidParams, MissionTask, TaskType

logger = logging.getLogger("ground.parser")

# 关键词表：一个 TaskType 可挂多个口语说法（含单字/常见误听写法）。
KEYWORD_TABLE: Dict[TaskType, Tuple[str, ...]] = {
    TaskType.TAKEOFF: ("起飞", "升空", "飞起来", "升起来", "起航"),
    TaskType.TURN: ("左转", "右转", "向左转", "向右转", "转向", "调头", "转"),
    TaskType.BACK: ("向后退", "后退", "退后", "倒退", "退"),
    TaskType.LAND: ("降落", "着陆", "落下", "下降", "降"),
    TaskType.FOLLOW: ("跟着我", "跟随", "跟着", "跟踪", "跟上", "跟"),
}

_TASK_NAMES = {
    TaskType.TAKEOFF: "起飞",
    TaskType.TURN: "转向",
    TaskType.BACK: "后退",
    TaskType.LAND: "降落",
    TaskType.FOLLOW: "跟随",
}

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_NUM_CHARS = "零〇一二两三四五六七八九十百"
_NUM_PATTERN = r"(?:\d+(?:\.\d+)?|[%s]+(?:点[零〇一二三四五六七八九]+)?)" % _NUM_CHARS

_TRUE_WORDS = {"y", "yes", "是", "确认", "好", "好的", "执行", "ok", "okay"}


def _cn_integer(text: str) -> Optional[int]:
    if not text:
        return None
    total = 0
    section = 0
    number = 0
    for ch in text:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if number == 0:
                number = 1
            section += number * unit
            number = 0
        else:
            return None
    return section + number


def _cn_decimal(text: str) -> Optional[str]:
    digits = ""
    for ch in text:
        if ch not in _CN_DIGITS:
            return None
        digits += str(_CN_DIGITS[ch])
    return digits or None


def cn_to_number(text: str) -> Optional[float]:
    """中文/阿拉伯数字 → float。支持 十二、一百零五、一点二、半。"""
    if not text:
        return None
    value = text.strip()
    if value == "半":
        return 0.5
    if re.fullmatch(r"-?\d+(?:\.\d+)?", value):
        return float(value)
    if "点" in value:
        integer_part, decimal_part = value.split("点", 1)
        integer = _cn_integer(integer_part) if integer_part else 0
        decimal = _cn_decimal(decimal_part)
        if integer is None or decimal is None:
            return None
        return float("%d.%s" % (integer, decimal))
    integer = _cn_integer(value)
    return None if integer is None else float(integer)


def _normalize(text: str) -> str:
    """去掉空白与中文标点，保留小数点，便于关键词/数字匹配。"""
    return re.sub(r"[\s，,。！!？?、；;：:、“”\"'（）()]+", "", text or "")


def _extract_meters(text: str) -> Optional[float]:
    """抽取“X 米 / X m”，兼容“一米二”“1米2”这类口语小数。"""
    match = re.search(
        r"(%s)\s*(?:米|m|M)\s*([0-9%s])?" % (_NUM_PATTERN, _NUM_CHARS), text
    )
    if match:
        base = cn_to_number(match.group(1))
        tail = match.group(2)
        if base is not None:
            if tail and "." not in match.group(1) and "点" not in match.group(1):
                extra = cn_to_number(tail)
                if extra is not None:
                    base += extra / 10.0
            return float(base)
    # 没有单位时退回裸数字（如「起飞1.2」）
    match = re.search(_NUM_PATTERN, text)
    if match:
        return cn_to_number(match.group(0))
    return None


def _extract_angle(text: str) -> Tuple[Optional[float], str]:
    match = re.search(
        r"(向左|向右|左|右)?\s*(?:转|拐|转向)\s*(%s)\s*度?" % _NUM_PATTERN, text
    )
    if not match:
        return None, ""
    direction = match.group(1) or ""
    value = cn_to_number(match.group(2))
    if value is None:
        return None, direction
    return abs(float(value)), direction


@dataclass
class ParseResult:
    task: Optional[MissionTask] = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.task is not None


class CommandParser:
    """把一句中文指令解析成 MissionTask。

    keywordTable 是契约里的关键词表；匹配顺序：
    1) 直接子串命中（取最长关键词，避免「转」抢占「右转」）
    2) difflib 模糊匹配（滑窗相似度阈值 0.5，容忍「起非」这类同音误识别）
    """

    keywordTable = KEYWORD_TABLE

    def __init__(
        self,
        requireConfirmation: bool = True,
        confirmationRequired: Optional[Sequence[TaskType]] = None,
    ) -> None:
        self.requireConfirmation = requireConfirmation
        self.confirmationRequired = set(
            confirmationRequired
            if confirmationRequired is not None
            else (TaskType.TAKEOFF, TaskType.LAND, TaskType.FOLLOW)
        )

    # ---------- 关键词 ----------

    def _match_task_type(self, norm: str) -> Optional[TaskType]:
        best: Optional[Tuple[TaskType, str]] = None
        for task_type, keywords in self.keywordTable.items():
            for keyword in keywords:
                if keyword in norm and (best is None or len(keyword) > len(best[1])):
                    best = (task_type, keyword)
        if best is not None:
            return best[0]

        candidates = [
            (task_type, keyword)
            for task_type, keywords in self.keywordTable.items()
            for keyword in keywords
        ]

        def best_ratio(keyword: str) -> float:
            """整句里滑窗比对，避免「起非一米五」这种带前缀的误识别被整句拉低。"""
            size = len(keyword)
            if len(norm) <= size:
                return difflib.SequenceMatcher(None, norm, keyword).ratio()
            return max(
                difflib.SequenceMatcher(None, norm[i : i + size], keyword).ratio()
                for i in range(len(norm) - size + 1)
            )

        scored = sorted(
            ((best_ratio(keyword), task_type) for task_type, keyword in candidates),
            key=lambda item: item[0],
            reverse=True,
        )
        if scored and scored[0][0] >= 0.5:
            logger.debug("模糊匹配 %r -> %s (%.2f)", norm, scored[0][1], scored[0][0])
            return scored[0][1]
        return None

    # ---------- 解析 ----------

    def parse(self, text: str, task_id: int) -> ParseResult:
        if not text or not text.strip():
            return ParseResult(error="空指令")

        norm = _normalize(text)
        task_type = self._match_task_type(norm)
        if task_type is None:
            return ParseResult(error="未识别到任务关键词")

        params: Dict[str, float] = {}
        if task_type is TaskType.TAKEOFF:
            height = _extract_meters(norm)
            if height is None:
                return ParseResult(error="起飞缺少高度，例如「起飞一米二」")
            params["height_m"] = height

        elif task_type is TaskType.TURN:
            angle, direction = _extract_angle(norm)
            if angle is None:
                return ParseResult(error="转向缺少角度，例如「右转90度」")
            params["angle_deg"] = -angle if ("左" in direction or "逆" in norm) else angle

        elif task_type is TaskType.BACK:
            distance = _extract_meters(norm)
            if distance is None:
                return ParseResult(error="后退缺少距离，例如「后退三米」")
            params["distance_m"] = abs(distance)

        elif task_type is TaskType.LAND:
            marker = self._extract_marker(norm)
            if marker is None:
                return ParseResult(error="降落缺少标记编号，例如「降落到七号码」")
            params["marker_id"] = float(marker)
            params["max_descent_mps"] = 0.3

        elif task_type is TaskType.FOLLOW:
            distance = _extract_meters(norm)
            params["follow_distance_m"] = abs(distance) if distance is not None else 1.5
            params["follow_speed_mps"] = 0.5
            params["height_m"] = 1.0
            params["lost_timeout_s"] = 3.0

        task = MissionTask(
            task_id=task_id,
            task_type=task_type,
            params=params,
            source_text=text.strip(),
        ).with_defaults()

        ok, reason = task.validate()
        if not ok:
            return ParseResult(error=reason)
        return ParseResult(task=task)

    @staticmethod
    def _extract_marker(norm: str) -> Optional[int]:
        match = re.search(
            r"(?:降落到?|着陆到?|落至?|降)\s*(?:第)?(%s)\s*(?:号|号码|号标记)?" % _NUM_PATTERN,
            norm,
        )
        if not match:
            return None
        value = cn_to_number(match.group(1))
        return None if value is None else int(round(value))

    # ---------- 二次确认 ----------

    def requestConfirmation(
        self, task: MissionTask, confirm: Optional[Callable[[str], bool]] = None
    ) -> bool:
        """高危动作二次确认；通过后写 task.confirmed = True。

        confirm 回调由调用方注入（终端输入 / 键盘队列 / 测试桩），
        返回 True 或 "y"/"是"/"确认" 等字符串都算通过。
        """
        if not self.requireConfirmation or task.task_type not in self.confirmationRequired:
            task.confirmed = True
            return True

        action = _TASK_NAMES.get(task.task_type, task.task_type.value)
        params = "、".join("%s=%g" % (k, v) for k, v in sorted(task.params.items()))
        prompt = "确认执行「%s」（%s）？(y/N) " % (action, params)

        if confirm is None:
            try:
                answer = input(prompt)
            except (EOFError, KeyboardInterrupt):
                answer = ""
        else:
            try:
                answer = confirm(prompt)
            except (EOFError, KeyboardInterrupt):
                answer = False

        if isinstance(answer, str):
            accepted = answer.strip().lower() in _TRUE_WORDS
        else:
            accepted = bool(answer)
        task.confirmed = accepted
        logger.info("二次确认 %s：%s", task.task_type.value, "通过" if accepted else "取消")
        return accepted


def parse_or_none(text: str, task_id: int) -> Optional[MissionTask]:
    """脚本/测试用快捷函数。"""
    return CommandParser().parse(text, task_id).task


def _main(argv: Sequence[str]) -> int:
    """手动试解析：python3 -m ground_station.parser "起飞一米二" """
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = CommandParser()
    text = " ".join(argv) or "起飞一米二"
    result = parser.parse(text, 1001)
    if result.task is None:
        print("解析失败：%s" % result.error)
        return 1
    print(result.task.to_payload())
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
