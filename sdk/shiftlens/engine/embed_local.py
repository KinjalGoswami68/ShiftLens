"""
Embeddings on the developer's machine (local mode): the same model as the server
(BAAI/bge-small-en-v1.5, int8 ONNX, CPU), in <SHIFTLENS_HOME>/models.

Network: only `setup()` downloads, once, from Hugging Face. Loading never connects anywhere: it
asks FastEmbed for local files only and turns onnxruntime's telemetry events off. If the model is
not there, loading fails with a message that says to run `shiftlens local setup`; it never falls
back to downloading. scripts/local_network_probe.py checks this with every other connection blocked.

It does not set HF_HUB_OFFLINE: that switch is process-wide, so the app's own Hugging Face
downloads would fail after ShiftLens loads its model (it did until phase 33 L4). The telemetry
switches below are set only where the app has not set them itself.
"""
import os
from pathlib import Path

MODEL_NAME = "BAAI/bge-small-en-v1.5"
DIM = 384
TELEMETRY_OFF_ENV = {"HF_HUB_DISABLE_TELEMETRY": "1", "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1", "DO_NOT_TRACK": "1"}


class ModelMissing(RuntimeError):
    """The model is not on this machine yet: run `shiftlens local setup`."""


def home():
    return Path(os.environ.get("SHIFTLENS_HOME") or (Path.home() / ".shiftlens"))


def model_dir():
    return home() / "models"


def _quiet_onnxruntime():
    import onnxruntime
    try:
        onnxruntime.disable_telemetry_events()
    except Exception:
        pass
    return onnxruntime


def setup(log=print):
    """Download the model once (the only network use of local mode, besides your own alerts)."""
    for k in ("HF_HUB_OFFLINE",):
        os.environ.pop(k, None)
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    _quiet_onnxruntime()
    from fastembed import TextEmbedding
    model_dir().mkdir(parents=True, exist_ok=True)
    m = TextEmbedding(MODEL_NAME, cache_dir=str(model_dir()), threads=1)
    vec = list(m.embed(["setup check"]))[0]
    if len(vec) != DIM:
        raise RuntimeError(f"unexpected embedding size {len(vec)}")
    log(f"ShiftLens: model {MODEL_NAME} ready in {model_dir()} (from now on it is used offline).")
    return str(model_dir())


class Embedder:
    """Loads the model from local files only, on first use."""

    def __init__(self, threads=1):
        self.threads = threads
        self._m = None

    def _load(self):
        for k, v in TELEMETRY_OFF_ENV.items():    # before huggingface_hub / fastembed are imported
            os.environ.setdefault(k, v)
        _quiet_onnxruntime()
        from fastembed import TextEmbedding
        if not model_dir().exists():
            raise ModelMissing("the embedding model is not on this computer yet. Run: shiftlens local setup")
        try:
            self._m = TextEmbedding(MODEL_NAME, cache_dir=str(model_dir()), threads=self.threads,
                                    local_files_only=True)
        except Exception as e:
            raise ModelMissing(f"could not load the model from {model_dir()} ({type(e).__name__}): "
                               "run: shiftlens local setup") from e

    def __call__(self, texts):
        if self._m is None:
            self._load()
        import numpy as np
        return [np.asarray(v, dtype=np.float32) for v in self._m.embed(list(texts))]
