"""Makes the engine in sdk/shiftlens/engine importable from the repo root (server, scripts, tests):
one copy of the detection code for the hosted server and for local mode (phase 28, L1)."""
import sys
from pathlib import Path

_SDK = str(Path(__file__).resolve().parent / "sdk")
if _SDK not in sys.path:
    sys.path.insert(0, _SDK)
