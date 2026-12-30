"""Test package setup: no test ever prints the environment (phase 33, after an incident on 28 Dec 2026).

unittest builds failure messages with safe_repr(): assertNotIn("X", os.environ) failing printed every
environment variable of the process, secrets included (a GitHub token on the owner's laptop; locally
database.py also loads .env into the environment). Any mapping that is the environment, or a copy of
most of it, is now shown as "<environment: N variables, not shown>" in every failure message.
tests/test_no_env_printing.py checks this and scans the code for other ways to print it.
"""
import os
import unittest.case
import unittest.util
from collections.abc import Mapping

_safe_repr = unittest.util.safe_repr


def looks_like_environment(obj):
    if obj is os.environ:
        return True
    if not isinstance(obj, Mapping) or len(obj) < 8:
        return False
    try:
        same = sum(1 for k, v in obj.items() if isinstance(k, str) and os.environ.get(k) == v)
    except Exception:
        return False
    return same >= 8 and same >= len(obj) // 2


def safe_repr(obj, short=False):
    if looks_like_environment(obj):
        return f"<environment: {len(obj)} variables, not shown>"
    return _safe_repr(obj, short)


unittest.util.safe_repr = safe_repr
unittest.case.safe_repr = safe_repr       # case.py imported it by name

_assert_dict_equal = unittest.case.TestCase.assertDictEqual


def assertDictEqual(self, d1, d2, msg=None):
    """Its diff uses pprint, not safe_repr: never diff the environment."""
    if looks_like_environment(d1) or looks_like_environment(d2):
        if d1 != d2:
            self.fail(self._formatMessage(msg, "environment mappings differ (not shown)"))
        return
    return _assert_dict_equal(self, d1, d2, msg)


unittest.case.TestCase.assertDictEqual = assertDictEqual
