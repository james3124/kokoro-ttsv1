import os, gc, urllib.request, logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

MODEL_PATH = os.environ.get("MODEL_PATH", "./kokoro-v1.0.int8.onnx")
VOICES_PATH = os.environ.get("VOICES_PATH", "./voices-v1.0.bin")

MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx"
VOICES_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"


def _download(url, path):
    if os.path.exists(path):
        logger.info(f"{path} exists, skipping download")
        return
    logger.info(f"Downloading {url} -> {path}")
    urllib.request.urlretrieve(url, path)
    size = os.path.getsize(path) / (1024 * 1024)
    logger.info(f"Downloaded {path} ({size:.0f} MB)")


_download(MODEL_URL, MODEL_PATH)
_download(VOICES_URL, VOICES_PATH)

import onnxruntime
from kokoro_onnx import Kokoro

logger.info("Loading Kokoro ONNX model...")
sess_options = onnxruntime.SessionOptions()
sess_options.intra_op_num_threads = 1
sess_options.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_EXTENDED
sess_options.enable_cpu_mem_arena = False
sess_options.enable_mem_pattern = False
session = onnxruntime.InferenceSession(
    MODEL_PATH, sess_options=sess_options, providers=["CPUExecutionProvider"]
)
kokoro = Kokoro.from_session(session, VOICES_PATH)

samples, sr = kokoro.create("Warmup.", voice="af_heart", speed=1.0, lang="en-us")
gc.collect()
logger.info(f"Warmup done ({len(samples)} samples)")
