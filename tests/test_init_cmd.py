"""`shiftlens init`: finding the libraries a project uses, the lines it prints, and the rule that no
file changes without the diff shown and a "y" for that file. Temporary project folders only."""
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))

from shiftlens import cli, init_cmd  # noqa: E402

APP = '''"""The support bot."""
from __future__ import annotations

import os
from openai import OpenAI

client = OpenAI()


def answer(q):
    return client.chat.completions.create(model="m", messages=[{"role": "user", "content": q}])
'''


def args(path, **kw):
    base = dict(path=str(path), name=None, file=None, local=False, hosted=False, print_only=False)
    base.update(kw)
    return types.SimpleNamespace(**base)


class Project(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.lines = []

    def write(self, rel, text, raw=False):
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        (p.write_bytes if raw else lambda t: p.write_text(t, encoding="utf-8", newline=""))(text)
        return p

    def run_init(self, answers=(), interactive=True, **kw):
        replies = list(answers)
        asked = []

        def ask(q):
            asked.append(q)
            return replies.pop(0) if replies else ""
        code = init_cmd.run(args(self.dir, **kw), out=lambda t="": self.lines.append(str(t)), ask=ask,
                            interactive=interactive)
        return code, asked, "\n".join(self.lines)


class Scan(Project):
    def test_finds_covered_and_not_covered_libraries(self):
        self.write("app.py", APP)
        self.write("rag/chain.py", "from langchain_core.prompts import ChatPromptTemplate\nimport google.genai as genai\n")
        self.write("agent.py", "from agents import Agent, Runner\n")
        found = init_cmd.scan(self.dir)
        self.assertEqual(sorted(found["covered"]), ["agents", "langchain", "openai"])
        self.assertEqual(found["covered"]["openai"], [("app.py", 5)])
        self.assertEqual(sorted(found["not_covered"]), ["google.genai"])

    def test_a_project_package_named_agents_is_not_the_sdk(self):
        self.write("agents/__init__.py", "")
        self.write("main.py", "from agents import billing_helpers\nimport agents.routes\n")
        self.assertNotIn("agents", init_cmd.scan(self.dir)["covered"])

    def test_dependency_files_count_and_virtualenvs_do_not(self):
        self.write("requirements.txt", "fastapi==0.1\nanthropic>=0.40  # the model\n")
        self.write("pyproject.toml", '[project]\ndependencies = ["groq>=1", "langgraph"]\n')
        self.write(".venv/lib/site.py", "import openai\n")
        self.write("node_modules/x/y.py", "import cohere\n")
        found = init_cmd.scan(self.dir)
        self.assertEqual(sorted(found["covered"]), ["anthropic", "groq", "langgraph"])
        self.assertEqual(found["not_covered"], {})

    def test_the_entry_file(self):
        self.write("tests/test_bot.py", "import openai\nif __name__ == '__main__':\n    pass\n")
        self.write("bot/llm.py", "import openai\n")
        self.write("server.py", "from fastapi import FastAPI\nfrom bot.llm import ask\napp = FastAPI()\n")
        self.assertEqual(init_cmd.entry_file(self.dir, init_cmd.scan(self.dir)), "server.py")


class Edit(Project):
    def test_the_lines_go_after_the_docstring_and_imports(self):
        p = self.write("app.py", APP)
        new, diff, _ = init_cmd.plan_entry(p, init_cmd.snippet("hosted", "x"))
        text = new.decode("utf-8")
        self.assertIn('from openai import OpenAI\nimport shiftlens\nshiftlens.auto(prompt_version="v1")\n\nclient = OpenAI()',
                      text)
        self.assertTrue(text.startswith('"""The support bot."""\nfrom __future__ import annotations\n'))
        compile(text, "app.py", "exec")
        self.assertIn("+import shiftlens", diff)
        self.assertEqual(sum(1 for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")), 2)

    def test_line_endings_and_a_bom_are_kept(self):
        p = self.write("app.py", b"\xef\xbb\xbf" + APP.replace("\n", "\r\n").encode(), raw=True)
        new, _, _ = init_cmd.plan_entry(p, init_cmd.snippet("local", "Support bot"))
        self.assertTrue(new.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\n", new.replace(b"\r\n", b""))
        self.assertIn(b"shiftlens.auto(prompt_version=\"v1\", mode=\"local\", name='Support bot')\r\n", new)

    def test_a_file_that_does_not_parse_or_is_not_utf8_is_not_offered(self):
        with self.assertRaisesRegex(init_cmd.Refused, "parse"):
            init_cmd.plan_entry(self.write("a.py", "def broken(:\n"), ["x"])
        with self.assertRaisesRegex(init_cmd.Refused, "UTF-8"):
            init_cmd.plan_entry(self.write("b.py", b"x = '\xe9'\n", raw=True), ["x"])

    def test_nothing_changes_without_yes(self):
        app = self.write("app.py", APP)
        req = self.write("requirements.txt", "openai\n")
        code, asked, text = self.run_init(answers=["n", "", "no"])       # hosted?, app.py, requirements.txt
        self.assertEqual(code, 0)
        self.assertEqual((app.read_text(encoding="utf-8"), req.read_text(encoding="utf-8")), (APP, "openai\n"))
        self.assertIn("+import shiftlens", text)                         # the diff was shown
        self.assertIn("--- a/app.py\n+++ b/app.py", text)
        self.assertIn("Left app.py as it was.", text)
        self.assertTrue(any("Make this change to app.py?" in q for q in asked))

    def test_yes_changes_that_file_only(self):
        app = self.write("app.py", APP)
        req = self.write("requirements.txt", "openai")                   # no newline at the end
        self.run_init(answers=["n", "y", "y"])
        self.assertIn("shiftlens.auto(prompt_version=\"v1\")", app.read_text(encoding="utf-8"))
        self.assertEqual(req.read_text(encoding="utf-8"), "openai\nshiftlens\n")
        app2 = self.write("app.py", APP)
        self.write("requirements.txt", "openai\n")
        self.lines.clear()
        self.run_init(answers=["n", "n", "y"])
        self.assertEqual(app2.read_text(encoding="utf-8"), APP)

    def test_a_file_changed_while_asking_is_not_overwritten(self):
        app = self.write("app.py", APP)

        def ask(q):
            if "app.py" in q:
                app.write_text(APP + "# edited meanwhile\n", encoding="utf-8")
                return "y"
            return ""
        lines = []
        init_cmd.run(args(self.dir, hosted=True), out=lambda t="": lines.append(t), ask=ask, interactive=True)
        self.assertTrue(app.read_text(encoding="utf-8").endswith("# edited meanwhile\n"))
        self.assertIn("Did not change app.py: it changed since the diff was shown.", lines)


class Command(Project):
    def test_without_a_terminal_it_only_prints(self):
        app = self.write("app.py", APP)
        code, asked, text = self.run_init(interactive=False)
        self.assertEqual((code, asked, app.read_text(encoding="utf-8")), (0, [], APP))
        self.assertIn('    shiftlens.auto(prompt_version="v1")', text)
        self.assertIn("Nothing was changed.", text)

    def test_print_flag_asks_nothing(self):
        self.write("app.py", APP)
        _, asked, _ = self.run_init(print_only=True)
        self.assertEqual(asked, [])

    def test_local_mode_lines_and_no_alerts_or_demo_unless_asked(self):
        self.write("app.py", APP)
        with mock.patch.object(cli, "cmd_alerts") as alerts, mock.patch.object(cli, "cmd_demo") as demo:
            _, asked, text = self.run_init(answers=["n", "", "", ""], local=True, name="Support bot")
        self.assertIn("shiftlens.auto(prompt_version=\"v1\", mode=\"local\", name='Support bot')", text)
        self.assertFalse(alerts.called or demo.called)
        self.assertIn('Later: shiftlens local alerts "Support bot" slack', text)

    def test_local_alerts_and_demo_when_asked(self):
        self.write("app.py", APP)
        with mock.patch.object(cli, "cmd_alerts") as alerts, mock.patch.object(cli, "cmd_demo", return_value=0) as demo, \
                mock.patch.object(cli, "model_ready", return_value=True):
            self.run_init(answers=["n", "slack", "y"], local=True, name="Support bot")
        self.assertEqual((alerts.call_args[0][0].bot, alerts.call_args[0][0].where, alerts.call_args[0][0].url),
                         ("Support bot", "slack", None))                  # the URL is asked hidden, later
        self.assertTrue(demo.called)

    def test_the_model_download_is_asked_first(self):
        self.write("app.py", APP)
        with mock.patch.object(cli, "cmd_setup") as setup, mock.patch.object(cli, "cmd_demo") as demo, \
                mock.patch.object(cli, "model_ready", return_value=False):
            _, asked, _ = self.run_init(answers=["n", "", "y", "n"], local=True)
        self.assertTrue(any("about 70 MB" in q for q in asked))
        self.assertFalse(setup.called or demo.called)

    def test_already_set_up(self):
        self.write("app.py", APP + "import shiftlens\nshiftlens.auto()\n")
        _, asked, text = self.run_init()
        self.assertIn("ShiftLens is already set up here (app.py:13)", text)
        self.assertEqual(asked, [])

    def test_the_cli_entry(self):
        self.write("app.py", APP)
        with mock.patch.object(cli, "out") as out:
            code = cli.main(["init", str(self.dir), "--print"])
        self.assertEqual(code, 0)
        self.assertIn("Looking at", out.call_args_list[0][0][0])


if __name__ == "__main__":
    unittest.main()
