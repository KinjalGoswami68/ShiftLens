"""Moved to sdk/shiftlens/engine/incidents.py in phase 28 (L1). This file keeps `import incidents`
working: it is the same module object, so patches and attributes behave as before."""
import sys

import _engine_path  # noqa: F401
from shiftlens.engine import incidents as _module

sys.modules[__name__] = _module
