"""Phase 33 L4: local mode's network use after setup.

- Loading the model asks FastEmbed for local files only and leaves the app's own Hugging Face use
  online (it used to set HF_HUB_OFFLINE=1 for the whole process, so the app's own downloads failed
  after ShiftLens loaded its model). Runs everywhere: FastEmbed and onnxruntime are faked.
- scripts/local_network_probe.py with the real model, every connection but the alert receiver on
  127.0.0.1 blocked: plain, and with huggingface_hub and fastembed imported first. Runs where the
  model files are on this machine (SHIFTLENS_MODELS, the server's .fastembed_cache, or
  ~/.shiftlens/models); skipped otherwise. CI runs it in .github/workflows/local-network.yml, from
  a fresh `pip install "shiftlens[local]"`, in a network namespace with only loopback, under strace.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))


class FakeTextEmbedding:
    calls = []

    def __init__(self, name, **kw):
        FakeTextEmbedding.calls.append((name, kw))

    def embed(self, texts):
        return [[0.0] * 384 for _ in texts]


def fake_modules():
    fe = types.ModuleType("fastembed"); fe.TextEmbedding = FakeTextEmbedding
    ort = types.ModuleType("onnxruntime"); ort.disable_telemetry_events = lambda: None
    return {"fastembed": fe, "onnxruntime": ort}


class LoadingTheModel(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        (Path(self.home) / "models").mkdir()
        keep = {k: v for k, v in os.environ.items()
                if k not in ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY", "DO_NOT_TRACK", "HF_HUB_DISABLE_IMPLICIT_TOKEN")}
        self.env = mock.patch.dict(os.environ, {**keep, "SHIFTLENS_HOME": self.home}, clear=True)
        self.env.start()
        # only these two names: patch.dict(sys.modules) would also drop numpy, imported during the test
        self.saved = {k: sys.modules.get(k) for k in ("fastembed", "onnxruntime")}
        sys.modules.update(fake_modules())
        FakeTextEmbedding.calls.clear()
        from shiftlens.engine import embed_local
        self.embed_local = embed_local

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        self.env.stop()

    def test_local_files_only_and_the_app_stays_online(self):
        self.embed_local.Embedder()(["hello"])
        name, kw = FakeTextEmbedding.calls[-1]
        self.assertTrue(kw.get("local_files_only"))
        self.assertEqual(kw.get("cache_dir"), str(Path(self.home) / "models"))
        # one value only: assertNotIn(..., os.environ) would print the whole environment on failure
        self.assertIsNone(os.environ.get("HF_HUB_OFFLINE"))     # was "1" before L4
        self.assertEqual(os.environ.get("HF_HUB_DISABLE_TELEMETRY"), "1")

    def test_the_apps_own_telemetry_choice_is_kept(self):
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "0"
        self.embed_local.Embedder()(["hello"])
        self.assertEqual(os.environ["HF_HUB_DISABLE_TELEMETRY"], "0")

    def test_no_model_says_run_setup_and_does_not_download(self):
        (Path(self.home) / "models").rmdir()
        with self.assertRaises(self.embed_local.ModelMissing) as cm:
            self.embed_local.Embedder()(["hello"])
        self.assertIn("shiftlens local setup", str(cm.exception))
        self.assertEqual(FakeTextEmbedding.calls, [])


def model_files():
    for p in (os.environ.get("SHIFTLENS_MODELS"), ROOT / ".fastembed_cache",
              Path(os.environ.get("SHIFTLENS_HOME") or Path.home() / ".shiftlens") / "models"):
        if p and any(Path(p).glob("models--*bge-small-en-v1.5*")):
            return str(p)
    return None


@unittest.skipUnless(model_files() and importlib.util.find_spec("fastembed") and sys.version_info >= (3, 10),
                     "needs the model files on this machine and shiftlens[local]")
class ProbeWithTheRealModel(unittest.TestCase):
    def probe(self, *args):
        env = {**os.environ, "SHIFTLENS_MODELS": model_files(), "PYTHONPATH": str(ROOT / "sdk")}
        env.pop("HF_HUB_OFFLINE", None)
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "local_network_probe.py"), *args],
                           capture_output=True, text=True, env=env, timeout=600)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS", r.stdout)
        self.assertIn("receiver got: connected, incident.opened", r.stdout)
        return r.stdout

    def test_only_the_alert_receiver_is_contacted(self):
        self.probe()

    def test_same_when_the_app_imported_hugging_face_first(self):
        self.probe("--preimport")


if __name__ == "__main__":
    unittest.main()
