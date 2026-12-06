# =====================================================================
# 文件标注（新增文件）
# 职责：验证语音适配层：键盘识别的注入/确认/EOF、TTS 不可用时退化为日志、
#     默认识别器在原生不可用时降级为键盘、VoiceManager 门面转发。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.voice 全部公开类，仅标准库（不依赖 say / PyObjC）。
# 接口契约：§9-Q1 输入侧（语音文本在本地转成文本后交给地面站解析）。
# 对外接口：无（测试类 TestKeyboardRecognizer / TestTextToSpeech /
#     TestRecognizerSelection / TestVoiceManager）。
# =====================================================================
"""语音适配层测试：键盘兜底、TTS 降级、识别器选择。"""

import io
import logging
import threading
import time
import unittest
from unittest.mock import PropertyMock, patch

from ground_station.voice import (
    KeyboardRecognizer,
    MacOSSpeechRecognizer,
    SpeechRecognizer,
    TextToSpeech,
    VoiceManager,
    build_default_recognizer,
)


def wait_until(predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class TestKeyboardRecognizer(unittest.TestCase):
    def test_feed_and_recognize(self):
        recognizer = KeyboardRecognizer(prompt="")
        recognizer._capturing = True
        recognizer.feed("起飞一米二")

        self.assertEqual(recognizer.recognize(timeout=0.1), "起飞一米二")
        self.assertIsNone(recognizer.recognize(timeout=0.01))

    def test_recognize_requires_capture_started(self):
        recognizer = KeyboardRecognizer()
        recognizer.feed("起飞一米二")
        self.assertIsNone(recognizer.recognize(timeout=0.01))

    def test_ask_yes_no_accepts_truthy_words(self):
        recognizer = KeyboardRecognizer(prompt="")
        with patch("builtins.print"):
            recognizer.feed("是")
            self.assertTrue(recognizer.askYesNo("确认？", timeout=0.1))
            recognizer.feed("n")
            self.assertFalse(recognizer.askYesNo("确认？", timeout=0.1))
            self.assertFalse(recognizer.askYesNo("确认？", timeout=0.01))

    def test_stdin_eof_marks_at_eof(self):
        recognizer = KeyboardRecognizer(prompt="")
        with patch("sys.stdin", io.StringIO("")):
            recognizer.startCapture()
            self.assertTrue(wait_until(lambda: recognizer._eof, timeout=1.0), "未读到 EOF")
            # 队列里先有 _EOF 标记，recognize 消费后 atEof 才为真
            self.assertIsNone(recognizer.recognize(timeout=0.1))
            self.assertTrue(recognizer.atEof)


class TestTextToSpeech(unittest.TestCase):
    def test_disabled_tts_only_logs_text(self):
        tts = TextToSpeech(enabled=False)
        with self.assertLogs("ground.voice", level="INFO") as logs:
            tts.speak("起飞")
        self.assertIn("TTS: 起飞", "\n".join(logs.output))

    def test_missing_say_degrades_to_log(self):
        with patch("ground_station.voice.shutil.which", return_value=None):
            tts = TextToSpeech(enabled=True)
        self.assertFalse(tts.enabled)
        with self.assertLogs("ground.voice", level="INFO") as logs:
            tts.speak("降落完成")
        self.assertIn("TTS: 降落完成", "\n".join(logs.output))

    def test_blank_text_is_ignored(self):
        tts = TextToSpeech(enabled=False)
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        logger = logging.getLogger("ground.voice")
        logger.addHandler(handler)
        try:
            tts.speak("   ")
        finally:
            logger.removeHandler(handler)
        self.assertEqual(records, [])


class _FakeRecognizer(SpeechRecognizer):
    def __init__(self):
        self.capturing = False
        self.text = "右转90度"

    def startCapture(self):
        self.capturing = True

    def stopCapture(self):
        self.capturing = False

    def recognize(self, timeout=0.2):
        return self.text

    def askYesNo(self, prompt, timeout=30.0):
        return True


class TestRecognizerSelection(unittest.TestCase):
    def test_keyboard_preference(self):
        self.assertIsInstance(build_default_recognizer(prefer_keyboard=True), KeyboardRecognizer)

    def test_falls_back_to_keyboard_when_native_unavailable(self):
        with patch(
            "ground_station.voice.MacOSSpeechRecognizer.available",
            new_callable=PropertyMock,
            return_value=False,
        ):
            self.assertIsInstance(build_default_recognizer(), KeyboardRecognizer)

    def test_uses_native_when_available(self):
        with patch(
            "ground_station.voice.MacOSSpeechRecognizer.available",
            new_callable=PropertyMock,
            return_value=True,
        ):
            self.assertIsInstance(build_default_recognizer(), MacOSSpeechRecognizer)


class TestVoiceManager(unittest.TestCase):
    def test_delegates_to_recognizer_and_tts(self):
        recognizer = _FakeRecognizer()
        tts = TextToSpeech(enabled=False)
        voice = VoiceManager(recognizer, tts)

        voice.startCapture()
        self.assertTrue(recognizer.capturing)
        self.assertEqual(voice.recognize(), "右转90度")
        self.assertTrue(voice.ask_confirmation("确认？"))
        self.assertFalse(voice.at_eof)

        with self.assertLogs("ground.voice", level="INFO") as logs:
            voice.speak("已接单")
        self.assertIn("TTS: 已接单", "\n".join(logs.output))

        voice.stopCapture()
        self.assertFalse(recognizer.capturing)


if __name__ == "__main__":
    unittest.main()
