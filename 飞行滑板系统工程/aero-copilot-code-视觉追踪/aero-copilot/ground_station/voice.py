# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：语音适配层：识别器抽象、键盘兜底、macOS 原生识别占位、`say` TTS，
#     以及对外统一的 VoiceManager 门面。
# 依赖/被调用：被 __main__ 装配、被 station.GroundStation 经 VoiceManager 调用；
#     被 tests/test_station.py 的 FakeVoice 替换；仅依赖标准库，无第三方/在线服务。
# 接口契约：不直接承载线上消息；对应 §9-Q1 关于「语音文本在哪端解析」的输入侧约定。
# 对外接口：SpeechRecognizer、KeyboardRecognizer、MacOSSpeechRecognizer、TextToSpeech、
#     VoiceManager、build_default_recognizer()。
# =====================================================================
"""语音适配层：识别抽象 + 键盘兜底 + macOS `say` 播报。

真机语音识别需要 macOS Speech/AVFoundation（PyObjC）或板端离线模型，
这里只留接口与 TODO，不引入任何在线服务或第三方依赖。
"""

from __future__ import annotations

import importlib.util
import logging
import queue
import shutil
import subprocess
import sys
import threading
from abc import ABC, abstractmethod
from typing import Optional

logger = logging.getLogger("ground.voice")

_EOF = object()


class SpeechRecognizer(ABC):
    """语音识别器抽象。

    生命周期：startCapture() → 反复 recognize() → stopCapture()。
    recognize 返回 None 表示本周期没有识别结果（不是错误）。
    """

    @property
    def available(self) -> bool:
        return True

    @abstractmethod
    def startCapture(self) -> None:
        ...

    @abstractmethod
    def recognize(self, timeout: float = 0.2) -> Optional[str]:
        ...

    def stopCapture(self) -> None:
        """默认无操作。"""

    def askYesNo(self, prompt: str, timeout: float = 30.0) -> bool:
        """确认问答；不支持交互的识别器返回 False。"""
        return False

    @property
    def atEof(self) -> bool:
        return False


class KeyboardRecognizer(SpeechRecognizer):
    """键盘兜底：一行文本 = 一次识别结果。单线程泵 stdin，避免多处读 stdin。"""

    def __init__(self, prompt: str = "语音> ") -> None:
        self._queue: "queue.Queue[object]" = queue.Queue()
        self._prompt = prompt
        self._capturing = False
        self._pump_started = False
        self._eof = False
        self._lock = threading.Lock()

    def startCapture(self) -> None:
        self._capturing = True
        with self._lock:
            if self._pump_started:
                return
            self._pump_started = True
        thread = threading.Thread(target=self._pump_stdin, name="kb-stdin", daemon=True)
        thread.start()

    def _pump_stdin(self) -> None:
        try:
            while True:
                line = sys.stdin.readline()
                if line == "":
                    break
                text = line.strip()
                if text:
                    self._queue.put(text)
        finally:
            self._eof = True
            self._queue.put(_EOF)

    def feed(self, text: str) -> None:
        """测试/脚本注入。"""
        self._queue.put(text)

    def recognize(self, timeout: float = 0.2) -> Optional[str]:
        if not self._capturing:
            return None
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is _EOF:
            self._eof = True
            return None
        return str(item)

    def askYesNo(self, prompt: str, timeout: float = 30.0) -> bool:
        if self._prompt:
            print(prompt, end="", flush=True)
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            print("N（超时）")
            return False
        if item is _EOF:
            self._eof = True
            print("N（输入结束）")
            return False
        answer = str(item).strip().lower()
        print(answer)
        return answer in {"y", "yes", "是", "确认", "好", "好的", "执行", "ok"}

    @property
    def atEof(self) -> bool:
        return self._eof and self._queue.empty()

    def stopCapture(self) -> None:
        self._capturing = False


class MacOSSpeechRecognizer(SpeechRecognizer):
    """macOS 原生识别占位实现。

    TODO(真机/系统): 用 PyObjC 桥接 SFSpeechRecognizer + AVAudioEngine：
        pip 安装 pyobjc-framework-Speech（本机约束暂不允许安装）
        或改用板端离线识别（如 sherpa-onnx）并通过 Unix socket 回传文本。
    当前实现只标记 available，避免误以为已经能识别。
    """

    def __init__(self) -> None:
        self._available = importlib.util.find_spec("Speech") is not None
        self._warned = False

    @property
    def available(self) -> bool:
        return self._available

    def startCapture(self) -> None:
        if not self._available and not self._warned:
            self._warned = True
            logger.warning(
                "macOS 原生语音识别不可用（未安装 pyobjc-framework-Speech），"
                "请改用 --keyboard。TODO 见 voice.py"
            )

    def recognize(self, timeout: float = 0.2) -> Optional[str]:
        return None


class TextToSpeech:
    """TTS 封装：优先调用 macOS 自带 `say`，不依赖网络。"""

    def __init__(self, enabled: bool = True, voice: Optional[str] = None, rate: Optional[int] = None) -> None:
        self._say = shutil.which("say")
        self.enabled = bool(enabled and self._say)
        self.voice = voice
        self.rate = rate
        self._lock = threading.Lock()
        if enabled and not self._say:
            logger.warning("未找到 `say`，TTS 退化为仅日志")

    def speak(self, text: str, block: bool = False) -> None:
        text = (text or "").strip()
        if not text:
            return
        logger.info("TTS: %s", text)  # 无音频环境下也能在日志里核对播报内容
        if not self.enabled:
            return
        command = [self._say] if self._say else ["say"]
        if self.voice:
            command += ["-v", self.voice]
        if self.rate:
            command += ["-r", str(self.rate)]
        command.append(text)
        try:
            with self._lock:
                if block:
                    subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                else:
                    subprocess.Popen(
                        command,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
        except OSError as exc:
            logger.warning("TTS 调用失败：%s", exc)


class VoiceManager:
    """对外统一门面：startCapture / recognize / speak / ask_confirmation。"""

    def __init__(self, recognizer: SpeechRecognizer, tts: Optional[TextToSpeech] = None) -> None:
        self.recognizer = recognizer
        self.tts = tts or TextToSpeech()

    def startCapture(self) -> None:
        self.recognizer.startCapture()

    def stopCapture(self) -> None:
        self.recognizer.stopCapture()

    def recognize(self, timeout: float = 0.2) -> Optional[str]:
        return self.recognizer.recognize(timeout)

    def speak(self, text: str, block: bool = False) -> None:
        self.tts.speak(text, block=block)

    def ask_confirmation(self, prompt: str) -> bool:
        return self.recognizer.askYesNo(prompt)

    @property
    def at_eof(self) -> bool:
        return self.recognizer.atEof


def build_default_recognizer(prefer_keyboard: bool = False) -> SpeechRecognizer:
    """命令行默认策略：优先键盘；显式要求原生识别且可用时才用 macOS。"""
    if prefer_keyboard:
        return KeyboardRecognizer()
    native = MacOSSpeechRecognizer()
    if native.available:
        return native
    logger.warning("未检测到 macOS 原生识别，自动降级为键盘输入（--keyboard）")
    return KeyboardRecognizer()
