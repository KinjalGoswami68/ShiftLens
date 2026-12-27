"""Moved to sdk/shiftlens/engine/detector.py in phase 28 (L1). This file keeps `import detector`
working: it is the same module object, so patches and attributes behave as before."""
import sys

import _engine_path  # noqa: F401
from shiftlens.engine import detector as _module

sys.modules[__name__] = _module
