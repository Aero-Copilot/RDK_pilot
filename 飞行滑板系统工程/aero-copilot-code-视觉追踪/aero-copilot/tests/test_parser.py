# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证中文数字转换、指令关键词/方向符号/默认参数、否定/取消语境拒发与二次确认。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.parser.CommandParser、cn_to_number、ground_station.models.TaskType。
# 接口契约：§3 参数键名与范围、§6.1 FOLLOW 默认参数、§9-Q1（地面侧解析语音文本）。
# 对外接口：无（测试类 TestCnNumber / TestCommandParser）。
# =====================================================================
"""指令解析测试：中文数字、方向、默认参数、模糊匹配、二次确认。"""

import unittest

from ground_station.models import TaskType
from ground_station.parser import CommandParser, cn_to_number


class TestCnNumber(unittest.TestCase):
    def test_chinese_numbers(self):
        self.assertEqual(cn_to_number("十二"), 12.0)
        self.assertEqual(cn_to_number("一百零五"), 105.0)
        self.assertAlmostEqual(cn_to_number("一点二"), 1.2)
        self.assertAlmostEqual(cn_to_number("一点零五"), 1.05)
        self.assertEqual(cn_to_number("7"), 7.0)


class TestCommandParser(unittest.TestCase):
    def setUp(self):
        self.parser = CommandParser()

    def test_takeoff_colloquial_decimal(self):
        result = self.parser.parse("起飞一米二", 1001)
        self.assertTrue(result.ok, result.error)
        task = result.task
        self.assertEqual(task.task_type, TaskType.TAKEOFF)
        self.assertAlmostEqual(task.params["height_m"], 1.2)
        self.assertEqual(task.source_text, "起飞一米二")

    def test_turn_direction_sign(self):
        right = self.parser.parse("右转90度", 1002).task
        left = self.parser.parse("向左转45度", 1003).task
        self.assertIsNotNone(right)
        self.assertIsNotNone(left)
        self.assertAlmostEqual(right.params["angle_deg"], 90.0)
        self.assertAlmostEqual(left.params["angle_deg"], -45.0)

    def test_back_distance(self):
        task = self.parser.parse("后退三点五米", 1004).task
        self.assertIsNotNone(task)
        self.assertEqual(task.task_type, TaskType.BACK)
        self.assertAlmostEqual(task.params["distance_m"], 3.5)

    def test_land_marker_and_default_speed(self):
        task = self.parser.parse("降落到七号码", 1005).task
        self.assertIsNotNone(task)
        self.assertEqual(task.task_type, TaskType.LAND)
        self.assertAlmostEqual(task.params["marker_id"], 7.0)
        self.assertAlmostEqual(task.params["max_descent_mps"], 0.3)

    def test_follow_defaults(self):
        task = self.parser.parse("跟着我", 1006).task
        self.assertIsNotNone(task)
        self.assertEqual(task.task_type, TaskType.FOLLOW)
        self.assertAlmostEqual(task.params["follow_distance_m"], 1.5)
        self.assertAlmostEqual(task.params["follow_speed_mps"], 0.5)

    def test_strict_keywords_do_not_trigger_on_single_char(self):
        # 「跟」「转」「降」「退」这类单字不再作为关键词，避免语音误触发。
        for text in ("跟", "转", "降", "退", "起"):
            with self.subTest(text=text):
                result = self.parser.parse(text, 1007)
                self.assertFalse(result.ok, text)
                self.assertIn("关键词", result.error)

    def test_fuzzy_match_removed(self):
        # 旧版靠 difflib 阈值 0.5 把「起非」当「起飞」，现在宁可漏识别也不误下发。
        fuzzy = self.parser.parse("起非一米五", 1008)
        self.assertFalse(fuzzy.ok)

        unknown = self.parser.parse("来一段音乐", 1009)
        self.assertFalse(unknown.ok)
        self.assertIn("关键词", unknown.error)

    def test_distance_requires_unit(self):
        # 长度类数值必须带单位（米/公分），裸数字不再猜测。
        self.assertFalse(self.parser.parse("后退三", 1010).ok)
        self.assertFalse(self.parser.parse("起飞1.2", 1011).ok)

    def test_centimeter_unit(self):
        back = self.parser.parse("后退三十公分", 1012).task
        self.assertIsNotNone(back)
        self.assertAlmostEqual(back.params["distance_m"], 0.3)

        takeoff = self.parser.parse("起飞一百二十厘米", 1013).task
        self.assertIsNotNone(takeoff)
        self.assertAlmostEqual(takeoff.params["height_m"], 1.2)

    def test_movement_commands_recognized_but_not_dispatched(self):
        # 功能设计有这些指令，但协议 §3 未定义 TaskType：应明确提示而不是误判/乱下发。
        cases = {
            "前进 3.5 米": "前进",
            "前进3.5米": "前进",
            "左移两米": "左移",
            "右移 1 米": "右移",
            "上升一米": "上升",
            "下降三十公分": "下降",
            "自动降落": "自动降落",
            "返航": "返航",
            "取消": "取消",
        }
        for text, label in cases.items():
            with self.subTest(text=text):
                result = self.parser.parse(text, 1014)
                self.assertFalse(result.ok)
                self.assertIn(label, result.error)
                self.assertIn("未定义", result.error)

    def test_forward_with_distance_reports_parsed_distance(self):
        # 「前进 3.5 米」不能再被当成起飞；要识别为位移指令并报出距离。
        result = self.parser.parse("前进 3.5 米", 1015)
        self.assertFalse(result.ok)
        self.assertIn("前进", result.error)
        self.assertIn("3.50 米", result.error)

    def test_autoland_is_not_marker_landing(self):
        result = self.parser.parse("自动降落七号码", 1016)
        self.assertFalse(result.ok)
        self.assertIn("自动降落", result.error)

    def test_negated_commands_are_not_dispatched(self):
        # 句子含否定/取消语境时，不能因为包含任务关键词就下发，尤其是无需二次确认的 TURN/BACK。
        cases = [
            "不要后退三米",
            "别起飞一米二",
            "不要跟着我",
            "不要转向90度",
            "停止跟随",
            "不要降落七号码",
            "取消降落七号码",
            "请勿后退三米",
        ]
        for text in cases:
            with self.subTest(text=text):
                result = self.parser.parse(text, 1017)
                self.assertFalse(result.ok, text)
                self.assertIsNone(result.task, text)
                self.assertIn("否定", result.error, text)
                self.assertIn("未下发", result.error, text)

    def test_standalone_cancel_still_reports_undefined_task_type(self):
        # 单独「取消」是协议未定义的 CANCEL 指令，保留原有提示，不被否定守卫改成通用错误。
        result = self.parser.parse("取消", 1018)
        self.assertFalse(result.ok)
        self.assertIn("取消", result.error)
        self.assertIn("未定义", result.error)

    def test_single_char_negation_requires_proximity(self):
        # 「特别提示」里的「别」不是否定词，不能阻断正常指令。
        result = self.parser.parse("特别提示起飞一米二", 1019)
        self.assertTrue(result.ok, result.error)
        self.assertAlmostEqual(result.task.params["height_m"], 1.2)

    def test_confirmation_callback(self):
        task = self.parser.parse("起飞一米二", 1009).task
        self.assertTrue(self.parser.requestConfirmation(task, confirm=lambda prompt: "y"))
        self.assertTrue(task.confirmed)

        task2 = self.parser.parse("降落到七号码", 1010).task
        self.assertFalse(self.parser.requestConfirmation(task2, confirm=lambda prompt: False))
        self.assertFalse(task2.confirmed)

    def test_non_high_risk_task_skips_confirmation(self):
        parser = CommandParser()
        task = parser.parse("右转90度", 1011).task
        self.assertTrue(parser.requestConfirmation(task, confirm=lambda prompt: False))
        self.assertTrue(task.confirmed)


if __name__ == "__main__":
    unittest.main()
