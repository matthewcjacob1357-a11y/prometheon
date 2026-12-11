"""Image embeddings with the int8-quantized CLIP ViT-B/32 vision encoder (ONNX Runtime, CPU, ~200 MB RAM)."""
import io, os, threading
import numpy as np
from PIL import Image

MODEL = os.environ.get("CLIP_MODEL", os.path.join(os.path.dirname(__file__), "models", "vision_model_quantized.onnx"))
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
_lock = threading.Lock()
_sess = None


def available():
    return os.path.exists(MODEL)


def _load():
    global _sess
    if _sess is None:
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        so.enable_cpu_mem_arena = False
        _sess = ort.InferenceSession(MODEL, so, providers=["CPUExecutionProvider"])
    return _sess


def _prep(img):
    img = img.convert("RGB")
    w, h = img.size
    s = 224 / min(w, h)
    img = img.resize((max(224, round(w * s)), max(224, round(h * s))), Image.BICUBIC)
    w, h = img.size
    l, t = (w - 224) // 2, (h - 224) // 2
    img = img.crop((l, t, l + 224, t + 224))
    a = (np.asarray(img, dtype=np.float32) / 255.0 - MEAN) / STD
    return a.transpose(2, 0, 1)


def embed(img):
    """PIL image or bytes -> 512-d unit vector (float32)."""
    if isinstance(img, (bytes, bytearray)):
        img = Image.open(io.BytesIO(img))
    arr = _prep(img)[None].astype(np.float32)
    with _lock:
        out = _load().run(None, {"pixel_values": arr})[0][0]
    out = out / (np.linalg.norm(out) + 1e-8)
    return out.astype(np.float32)


def to_bytes(v):
    return np.asarray(v, dtype=np.float32).tobytes()


def from_bytes(b):
    return np.frombuffer(b, dtype=np.float32) if b else None
