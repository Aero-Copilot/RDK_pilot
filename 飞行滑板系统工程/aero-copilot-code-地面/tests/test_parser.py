# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证中文数字转换、指令关键词/方向符号/默认参数/模糊匹配与二次确认。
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

    def test_fuzzy_and_unknown(self):
        fuzzy = self.parser.parse("起非一米五", 1007)
        self.assertTrue(fuzzy.ok, fuzzy.error)
        self.assertEqual(fuzzy.task.task_type, TaskType.TAKEOFF)

        unknown = self.parser.parse("来一段音乐", 1008)
        self.assertFalse(unknown.ok)
        self.assertIn("关键词", unknown.error)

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
