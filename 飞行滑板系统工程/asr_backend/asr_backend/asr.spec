# -*- mode: python ; coding: utf-8 -*-
# ASR 后端 PyInstaller 打包配置 (精简版)
# 打包命令: .\build.ps1

block_cipher = None

# ---- hidden imports: 只保留运行时用到的子模块 ----
hiddenimports = [
    # funasr 运行时核心
    "funasr.auto",
    "funasr.auto.auto_model",
    "funasr.auto.auto_frontend",
    "funasr.register",
    # funasr 模型注册 (SenseVoice / FSMN VAD)
    "funasr.models.sensevoice",
    "funasr.models.sensevoice.sensevoice",
    "funasr.models.sensevoice.fsmn",
    "funasr.models.paraformer",
    "funasr.models.paraformer.paraformer",
    "funasr.models.paraformer.paraformer_plus",
    "funasr.frontends.wav_frontend",
    "funasr.frontends",
    # funasr utils / download
    "funasr.download.file",
    "funasr.download.model",
    "funasr.download.base",
    # modelscope
    "modelscope",
    "modelscope.hub",
    "modelscope.hub.file_download",
    "modelscope.hub.snapshot_download",
    "modelscope_hub",
    # transformers (基础组件)
    "transformers.models.sensevoice",
    "transformers.models.wav2vec2",
    "transformers.models.speech_to_text",
    "transformers.models.bartpho",
    # tokenizer
    "tokenizers",
    # 音频处理
    "librosa",
    "librosa.feature",
    "librosa.effects",
    "soundfile",
    # 中文分词 / 编码
    "jieba",
    "sentencepiece",
    "jaconv",
    "jamo",
    # 推理后端
    "onnxruntime",
]

# ---- data files: 收集 FunASR / transformers 的配置 ----
import os
from PyInstaller.utils.hooks import collect_data_files

datas = []
for pkg in ["funasr", "transformers", "modelscope", "tokenizers"]:
    try:
        datas += collect_data_files(pkg, includes=["*.json", "*.yaml", "*.yml", "*.txt", "*.model", "*.conf"])
    except Exception:
        pass

# ---- 排除训练 / 测试子包，减小体积 ----
excludes = [
    # funasr 训练 / CLI
    "funasr.bin",
    "funasr.datasets",
    "funasr.exporter",
    "funasr.train_utils",
    "funasr.realtime_ws",
    # torch / torchvision 训练工具
    "torch.testing",
    "torch.distributed",
    "torch.nn.parallel",
    "torch._inductor",
    "torch._dynamo",
    "torch._functorch",
    "torchvision",
    # modelscope 训练 / NLP / CV (ASR 不用)
    "modelscope.trainers",
    "modelscope.pipelines.nlp",
    "modelscope.pipelines.cv",
    "modelscope.models.nlp",
    "modelscope.models.cv",
    # transformers 大量无关模型架构
    "transformers.models.llama",
    "transformers.models.gpt2",
    "transformers.models.gptj",
    "transformers.models.bert",
    "transformers.models.roberta",
    "transformers.models.vit",
    "transformers.models.t5",
    "transformers.models.mistral",
    # 其他
    "matplotlib", "pandas", "skimage", "IPython", "notebook",
    "tensorflow", "jax", "flax", "tensorboard",
    "grpc", "zmq", "pyaudio",
    "tkinter", "test", "unittest", "doctest", "pydoc",
]

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='ASRBackend',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='ASRBackend',
)
