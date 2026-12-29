"""No test, probe or script prints the process environment (phase 33, after 28 Dec 2026: a failing
assertNotIn(..., os.environ) printed every variable, a GitHub token included).

1. Failure messages: the guard in tests/__init__.py shows the environment (or a copy of it) as
   "<environment: N variables, not shown>". A canary variable must not appear in the message.
2. The code: no `os.environ` passed whole to print / repr / str / format / logging / json / pprint,
   an assert* method, or an f-string, anywhere in the repository's Python files.
CI also sets SHIFTLENS_ENV_CANARY and fails if its value appears in the test output (tests.yml).
"""
import ast
import os
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CANARY = "canary-6f1d0c2e-not-a-secret"
PRINTERS = {"print", "repr", "str", "format", "dumps", "pformat", "pprint", "debug", "info", "warning",
            "error", "exception", "critical", "log", "write", "echo", "secho"}


def is_environ(node):
    return (isinstance(node, ast.Attribute) and node.attr == "environ"
            and isinstance(node.value, ast.Name) and node.value.id == "os")


def call_name(call):
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def findings(path):
    """(line, what) for each place that would show the whole environment. A copy passed on as a
    subprocess env= argument, os.environ.get(...), os.environ[...] and mock.patch.dict(os.environ, ...)
    are fine. A line marked "env-print-ok" is a deliberate, guarded demonstration (this file's test)."""
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    parent = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    out = []
    for node in ast.walk(tree):
        if not is_environ(node):
            continue
        # climb through copies and containers (dict(os.environ), {**os.environ}, [os.environ], keyword
        # arguments) to whatever receives the whole environment
        q = parent.get(node)
        while (isinstance(q, (ast.Starred, ast.keyword, ast.Dict, ast.List, ast.Tuple))
               or (isinstance(q, ast.Call) and isinstance(q.func, ast.Name) and q.func.id == "dict")):
            q = parent.get(q)
        if isinstance(q, ast.FormattedValue):
            out.append((node.lineno, "f-string"))
        elif isinstance(q, ast.Call):
            name = call_name(q)
            if name.startswith("assert") or name in ("fail", "skipTest") or name in PRINTERS:
                out.append((node.lineno, f"{name}(...)"))
    return sorted((n, w) for n, w in out if "env-print-ok" not in lines[n - 1])


def python_files():
    skip = {".venv", "external", "node_modules", ".git", "site", "dist", "build"}
    for p in ROOT.rglob("*.py"):
        if not any(part in skip for part in p.relative_to(ROOT).parts):
            yield p


class FailureMessages(unittest.TestCase):
    def test_assert_not_in_environ_does_not_print_it(self):
        with mock.patch.dict(os.environ, {"SL_TEST_SECRET": CANARY}):
            with self.assertRaises(AssertionError) as cm:
                self.assertNotIn("SL_TEST_SECRET", os.environ)    # env-print-ok: the guard under test
        # booleans with fixed messages: if the guard broke, the failure message itself would be the dump
        self.assertFalse(CANARY in str(cm.exception), "the environment was printed in a failure message")
        self.assertTrue("variables, not shown" in str(cm.exception), "the guard's placeholder is missing")

    def test_a_copy_of_the_environment_is_not_printed_either(self):
        with mock.patch.dict(os.environ, {"SL_TEST_SECRET": CANARY}):
            env = dict(os.environ)
            for fail in (lambda: self.assertIn("nope", env), lambda: self.assertEqual(env, {}),
                         lambda: self.assertDictEqual(env, {**env, "X": "1"})):
                with self.assertRaises(AssertionError) as cm:
                    fail()
                self.assertFalse(CANARY in str(cm.exception), "a copy of the environment was printed")

    def test_ordinary_dicts_are_still_shown(self):
        with self.assertRaises(AssertionError) as cm:
            self.assertNotIn("a", {"a": 1})
        self.assertTrue("{'a': 1}" in str(cm.exception), "ordinary dicts should still be shown")


class TheCode(unittest.TestCase):
    def test_the_scanner_catches_the_patterns(self):
        sample = ROOT / "tests" / "_env_scan_sample.tmp"
        sample.write_text("import os\nprint(os.environ)\nx = f'{os.environ}'\n"
                          "self.assertNotIn('K', os.environ)\nlog.info(dict(os.environ))\n"
                          "ok = os.environ.get('K')\nenv = dict(os.environ, A='1')\n"
                          "subprocess.run([], env={**os.environ, 'A': '1'})\nwith mock.patch.dict(os.environ, {}): pass\n",
                          encoding="utf-8")
        try:
            got = findings(sample)
        finally:
            sample.unlink()
        self.assertEqual([line for line, _ in got], [2, 3, 4, 5])

    def test_no_file_prints_the_environment(self):
        bad = [f"{p.relative_to(ROOT)}:{line} {what}" for p in python_files() for line, what in findings(p)]
        self.assertEqual(bad, [], "these would print every environment variable (secrets included)")


if __name__ == "__main__":
    unittest.main()
