import os, gc, time, re, io, uuid, logging, asyncio
from contextlib import asynccontextmanager
from typing import Optional

import numpy as np
import soundfile as sf
import onnxruntime
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from supabase import create_client
from kokoro_onnx import Kokoro

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Config ─────────────────────────────────────────────────────────────────────
SUPABASE_BUCKET = os.environ.get("SUPABASE_BUCKET", "audio")
DEFAULT_VOICE   = os.environ.get("DEFAULT_VOICE", "af_heart")
DEFAULT_LANG    = os.environ.get("LANG_CODE", "a")
MODEL_PATH      = os.environ.get("MODEL_PATH", "./kokoro-v1.0.int8.onnx")
VOICES_PATH     = os.environ.get("VOICES_PATH", "./voices-v1.0.bin")
SAMPLE_RATE     = 24000
UNLOAD_AFTER    = int(os.environ.get("UNLOAD_AFTER_SECONDS", "60"))

LANG_MAP = {
    "a": "en-us", "b": "en-gb",
    "e": "es",    "f": "fr-fr",
    "h": "hi",    "i": "it",
    "j": "ja",    "p": "pt-br",
    "z": "zh",
}

LANG_DISPLAY = {
    "a": "American English", "b": "British English",
    "e": "Spanish",          "f": "French",
    "h": "Hindi",            "i": "Italian",
    "j": "Japanese",         "p": "Brazilian Portuguese",
    "z": "Mandarin",
}

VOICES = {
    "american_female": ["af_alloy", "af_aoede", "af_bella", "af_heart", "af_jessica", "af_kore", "af_nicole", "af_nova", "af_river", "af_sarah", "af_sky"],
    "american_male":   ["am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam", "am_michael", "am_onyx", "am_puck"],
    "british_female":  ["bf_alice", "bf_emma", "bf_isabella", "bf_lily"],
    "british_male":    ["bm_daniel", "bm_fable", "bm_george", "bm_lewis"],
}
ALL_VOICES = [v for group in VOICES.values() for v in group]

# ── State ──────────────────────────────────────────────────────────────────────
_kokoro       = None
_last_request = 0.0
_supabase     = None


# ── Model helpers ──────────────────────────────────────────────────────────────
def get_kokoro():
    global _kokoro
    if _kokoro is not None:
        return _kokoro
    logger.info(f"Loading Kokoro ONNX model ({MODEL_PATH})...")
    sess_options = onnxruntime.SessionOptions()
    sess_options.intra_op_num_threads = int(os.environ.get("OMP_NUM_THREADS", "1"))
    sess_options.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_EXTENDED
    sess_options.enable_cpu_mem_arena = False
    sess_options.enable_mem_pattern = False
    session = onnxruntime.InferenceSession(
        MODEL_PATH, sess_options=sess_options, providers=["CPUExecutionProvider"]
    )
    _kokoro = Kokoro.from_session(session, VOICES_PATH)
    gc.collect()
    logger.info("Kokoro ONNX ready")
    return _kokoro


def unload_model():
    global _kokoro
    if _kokoro is not None:
        _kokoro = None
        gc.collect()
        logger.info("Model unloaded — RAM freed")


async def unload_watcher():
    while True:
        await asyncio.sleep(30)
        if _kokoro is not None and time.time() - _last_request > UNLOAD_AFTER:
            unload_model()


# ── Lifespan ───────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    global _supabase
    logger.info("Connecting to Supabase...")
    _supabase = create_client(
        os.environ["SUPABASE_URL"],
        os.environ["SUPABASE_KEY"],
    )
    logger.info(f"Ready — model loads on first request, unloads after {UNLOAD_AFTER}s idle")
    task = asyncio.create_task(unload_watcher())
    yield
    task.cancel()
    unload_model()


app = FastAPI(title="Kokoro TTS", version="3.0.0", lifespan=lifespan)


# ── Schemas ────────────────────────────────────────────────────────────────────
class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=10000)
    voice: Optional[str] = Field(default=None)
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    lang_code: Optional[str] = Field(default=None)
    split_pattern: Optional[str] = Field(default=r"\n+")


class TTSResponse(BaseModel):
    url: str
    filename: str
    duration_seconds: float
    voice: str
    lang_code: str


# ── Core ───────────────────────────────────────────────────────────────────────
def _synthesize(text, voice, speed, lang_code, split_pattern):
    k = get_kokoro()
    lang = LANG_MAP.get(lang_code, "en-us")

    if split_pattern:
        parts = re.split(split_pattern, text)
        parts = [p.strip() for p in parts if p.strip()]
    else:
        parts = [text]

    chunks = []
    for part in parts:
        samples, _ = k.create(part, voice=voice, speed=speed, lang=lang)
        chunks.append(samples)

    if not chunks:
        raise RuntimeError("No audio chunks returned")
    return np.concatenate(chunks)


def _to_wav(audio: np.ndarray) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, audio, SAMPLE_RATE, format="WAV")
    return buf.getvalue()


def _upload(filename: str, wav: bytes) -> str:
    _supabase.storage.from_(SUPABASE_BUCKET).upload(
        path=filename, file=wav,
        file_options={"content-type": "audio/wav"},
    )
    return _supabase.storage.from_(SUPABASE_BUCKET).get_public_url(filename)


# ── Routes ─────────────────────────────────────────────────────────────────────
@app.post("/tts", response_model=TTSResponse)
async def tts(req: TTSRequest):
    global _last_request
    _last_request = time.time()

    voice     = req.voice     or DEFAULT_VOICE
    lang_code = req.lang_code or DEFAULT_LANG

    if voice not in ALL_VOICES:
        raise HTTPException(400, f"Unknown voice '{voice}'")
    if lang_code not in LANG_MAP:
        raise HTTPException(400, f"Unknown lang_code '{lang_code}'")

    loop = asyncio.get_event_loop()

    try:
        audio = await loop.run_in_executor(
            None, lambda: _synthesize(req.text, voice, req.speed, lang_code, req.split_pattern)
        )
    except Exception as e:
        logger.exception("Synthesis failed")
        raise HTTPException(500, f"TTS error: {e}")

    wav      = _to_wav(audio)
    filename = f"tts_{uuid.uuid4()}.wav"

    try:
        url = await loop.run_in_executor(None, lambda: _upload(filename, wav))
    except Exception as e:
        logger.exception("Upload failed")
        raise HTTPException(500, f"Storage error: {e}")

    _last_request = time.time()
    duration = round(len(audio) / SAMPLE_RATE, 2)
    logger.info(f"{filename} | {duration}s | {voice}")

    return TTSResponse(
        url=url, filename=filename,
        duration_seconds=duration, voice=voice, lang_code=lang_code,
    )


@app.get("/health")
async def health():
    idle = round(time.time() - _last_request) if _last_request else None
    return {
        "ok": True,
        "model_loaded": _kokoro is not None,
        "loaded_langs": list(LANG_MAP.keys()) if _kokoro is not None else [],
        "idle_seconds": idle,
        "unloads_after_seconds": UNLOAD_AFTER,
        "default_voice": DEFAULT_VOICE,
        "default_lang": DEFAULT_LANG,
    }


@app.get("/voices")
async def voices():
    return {"default": DEFAULT_VOICE, "all": ALL_VOICES, "grouped": VOICES}


@app.get("/languages")
async def languages():
    return {"default": DEFAULT_LANG, "available": LANG_DISPLAY}
