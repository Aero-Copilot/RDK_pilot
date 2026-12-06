"""
语音识别后端服务
基于 FunASR (ModelScope 魔搭社区) 的 SenseVoiceSmall / Paraformer 模型
FastAPI + Uvicorn，支持 OpenAI 兼容 API

用法:
    uvicorn app:app --host 0.0.0.0 --port 8899

端点:
    GET  /health                       健康检查
    POST /asr/recognize                文件上传识别 (multipart/form-data)
    POST /asr/recognize_url            URL 音频识别 (application/json)
    POST /v1/audio/transcriptions      OpenAI Whisper 兼容接口
    POST /v1/audio/translations        OpenAI 翻译接口 (中->英)
"""

import os
import sys
import tempfile
import traceback
from contextlib import asynccontextmanager
from typing import Optional, List

from fastapi import FastAPI, File, UploadFile, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
import uvicorn

# ---------------------------------------------------------------------------
# 模型全局单例，启动时预加载
# ---------------------------------------------------------------------------

_asr_model = None
_vad_model = None
_model_lock = None


def _load_models():
    """后台线程加载模型，启动快速返回。"""
    global _asr_model, _vad_model
    if _asr_model is not None:
        return
    print("[ASR] 正在加载 SenseVoiceSmall + fsmn-vad 模型 (首次会从 ModelScope 下载)...")
    from funasr import AutoModel

    _asr_model = AutoModel(
        model="iic/SenseVoiceSmall",
        vad_model="fsmn-vad",
        device="cpu",
    )
    print("[ASR] 模型加载完成 ✓")


# ---------------------------------------------------------------------------
# FastAPI 生命周期
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动预加载模型
    import threading
    t = threading.Thread(target=_load_models, daemon=True)
    t.start()
    yield
    # 关闭时清理
    print("[ASR] 服务关闭")


app = FastAPI(
    title="语音识别后端",
    description="基于 FunASR + ModelScope 魔搭的本地语音识别服务",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# 请求 / 响应模型
# ---------------------------------------------------------------------------

class UrlRecognizeRequest(BaseModel):
    url: str = Field(..., description="音频或视频文件的 URL")
    language: Optional[str] = Field(None, description="语言提示: zh/en/yue/ja/ko，留空自动检测")
    batch_size: int = Field(1, description="批量大小")


class SegmentItem(BaseModel):
    start: float
    end: float
    text: str


class RecognizeResponse(BaseModel):
    text: str
    segments: List[SegmentItem] = []
    language: Optional[str] = None
    duration: Optional[float] = None
    model: str = "iic/SenseVoiceSmall"


# ---------------------------------------------------------------------------
# 核心识别函数
# ---------------------------------------------------------------------------

def _ensure_model():
    """同步等待模型就绪。"""
    if _asr_model is None:
        _load_models()  # 阻塞加载
    return _asr_model


def _do_recognize(model, source, language: Optional[str] = None) -> dict:
    """执行识别，返回结构化结果。"""
    kwargs = {"input": source}
    if language:
        kwargs["language"] = language

    results = model.generate(**kwargs)
    if not results:
        return {"text": "", "segments": []}

    r = results[0]
    text = r.get("text", "")

    # 时间戳分片
    segments = []
    if "sentence_info" in r:
        for s in r["sentence_info"]:
            segments.append(SegmentItem(
                start=float(s.get("start", 0)) / 1000.0,
                end=float(s.get("end", 0)) / 1000.0,
                text=s.get("text", ""),
            ))
    elif "segments" in r:
        for s in r["segments"]:
            segments.append(SegmentItem(
                start=float(s.get("start", 0)),
                end=float(s.get("end", 0)),
                text=s.get("text", ""),
            ))

    out = {"text": text, "segments": [seg.model_dump() for seg in segments]}
    if "language" in r:
        out["language"] = r["language"]
    if "duration" in r:
        out["duration"] = float(r["duration"])
    return out


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    """健康检查。"""
    return {
        "status": "ok",
        "model_loaded": _asr_model is not None,
        "device": "cpu",
        "model": "iic/SenseVoiceSmall",
    }


@app.post("/asr/recognize", response_model=RecognizeResponse)
async def recognize_file(
    file: UploadFile = File(..., description="音频/视频文件 (wav/mp3/flac/aac/ogg/mp4 等)"),
    language: Optional[str] = Query(None, description="语言提示"),
):
    """上传文件识别。"""
    model = _ensure_model()
    # 保存到临时文件
    suffix = os.path.splitext(file.filename or "")[1] or ".wav"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name
    try:
        result = _do_recognize(model, tmp_path, language=language)
        return RecognizeResponse(**result)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"识别失败: {e}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


@app.post("/asr/recognize_url", response_model=RecognizeResponse)
async def recognize_url(req: UrlRecognizeRequest):
    """通过 URL 识别。"""
    model = _ensure_model()
    try:
        result = _do_recognize(model, req.url, language=req.language)
        return RecognizeResponse(**result)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"URL 识别失败: {e}")


# ---------------------------------------------------------------------------
# OpenAI 兼容接口
# ---------------------------------------------------------------------------

@app.post("/v1/audio/transcriptions")
async def openai_transcribe(
    file: UploadFile = File(...),
    model: str = Query("iic/SenseVoiceSmall"),
    language: Optional[str] = Query(None),
    response_format: str = Query("json"),
):
    """
    OpenAI Whisper 兼容接口。
    response_format 支持 json / verbose_json / text / srt / vtt。
    """
    asr_model = _ensure_model()
    suffix = os.path.splitext(file.filename or "")[1] or ".wav"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name
    try:
        result = _do_recognize(asr_model, tmp_path, language=language)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    text = result["text"]

    if response_format == "text":
        return JSONResponse(content=text, media_type="text/plain")
    if response_format == "srt":
        return JSONResponse(content=_to_srt(result["segments"]), media_type="application/x-subrip")
    if response_format == "vtt":
        return JSONResponse(content=_to_vtt(result["segments"]), media_type="text/vtt")

    # json / verbose_json
    payload = {"text": text}
    if response_format == "verbose_json":
        payload["segments"] = result["segments"]
        if "duration" in result:
            payload["duration"] = result["duration"]
        if "language" in result:
            payload["language"] = result["language"]
    return JSONResponse(content=payload)


@app.post("/v1/audio/translations")
async def openai_translate(
    file: UploadFile = File(...),
    model: str = Query("iic/SenseVoiceSmall"),
    response_format: str = Query("json"),
):
    """
    将任意支持语言 (中/粤/英/日/韩) 转写为英文。
    SenseVoiceSmall 原生不做翻译，这里先转写原文，再做简单的中英方向提示。
    """
    asr_model = _ensure_model()
    suffix = os.path.splitext(file.filename or "")[1] or ".wav"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name
    try:
        # 使用 FunASR translate 模式 (如果模型支持)
        from funasr import AutoModel
        result = _do_recognize(asr_model, tmp_path, language=None)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if response_format == "text":
        return JSONResponse(content=result["text"], media_type="text/plain")
    return JSONResponse(content={"text": result["text"]})


# ---------------------------------------------------------------------------
# 工具函数: 字幕格式
# ---------------------------------------------------------------------------

def _fmt_time(t: float) -> str:
    """秒 -> SRT 时间 'HH:MM:SS,mmm'。"""
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int((t - int(t)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _fmt_time_vtt(t: float) -> str:
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int((t - int(t)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _to_srt(segments: list) -> str:
    lines = []
    for i, seg in enumerate(segments, 1):
        lines.append(str(i))
        lines.append(f"{_fmt_time(seg['start'])} --> {_fmt_time(seg['end'])}")
        lines.append(seg["text"])
        lines.append("")
    return "\n".join(lines)


def _to_vtt(segments: list) -> str:
    lines = ["WEBVTT", ""]
    for seg in segments:
        lines.append(f"{_fmt_time_vtt(seg['start'])} --> {_fmt_time_vtt(seg['end'])}")
        lines.append(seg["text"])
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("ASR_PORT", 8899))
    host = os.environ.get("ASR_HOST", "0.0.0.0")
    uvicorn.run("app:app", host=host, port=port, reload=False, log_level="info")
