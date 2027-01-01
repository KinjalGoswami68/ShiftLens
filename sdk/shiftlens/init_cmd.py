"""`shiftlens init [PATH]`: finds the AI libraries a project uses, prints the exact lines to add,
and offers to add them, to connect alerts and to run the demo.

It never changes a file without showing the diff first and getting a "y" for that file. Without a
terminal (CI, a pipe) or with --print it only prints. It reads the project's Python files and
dependency files and nothing else; it sends nothing anywhere.
"""
import ast
import difflib
import os
import re
import sys
from pathlib import Path

SKIP_DIRS = {".git", ".hg", ".svn", ".venv", "venv", "env", ".env", "node_modules", "__pycache__", "site-packages",
             "build", "dist", ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".vscode"}
MAX_FILES = 3000
MAX_BYTES = 1_000_000
DEP_FILES = ("requirements.txt", "requirements-prod.txt", "requirements/base.txt", "requirements/prod.txt",
             "pyproject.toml", "Pipfile", "setup.cfg", "setup.py")

# import name -> (what auto() covers, dependency names that mean the same library)
COVERED = {
    "openai": ("OpenAI: chat completions and the Responses API, with parse() and stream()", ("openai",)),
    "groq": ("Groq: chat completions", ("groq",)),
    "anthropic": ("Anthropic: messages, with parse() and stream()", ("anthropic",)),
    "agents": ("OpenAI Agents SDK: each Runner call is a run, tools and handoffs its steps", ("openai-agents",)),
    "langchain": ("LangChain: each chain call is a run, tools and retrievers its steps",
                  ("langchain", "langchain-core", "langchain-openai", "langchain-anthropic", "langchain-community")),
    "langgraph": ("LangGraph: each graph call is a run, tools its steps", ("langgraph",)),
}
NOT_COVERED = {
    "google.genai": "Google Gemini (google-genai)", "google.generativeai": "Google Gemini (google-generativeai)",
    "vertexai": "Vertex AI", "mistralai": "Mistral", "cohere": "Cohere", "ollama": "Ollama", "litellm": "LiteLLM",
    "llama_index": "LlamaIndex", "together": "Together",
}
IMPORT = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import\s+(.+)|import\s+([\w.]+))", re.M)
ENTRY_HINTS = (re.compile(r"\bFastAPI\s*\("), re.compile(r"\bFlask\s*\(\s*__name__"), re.compile(r"\bStarlette\s*\("),
               re.compile(r"\bgr\.(Blocks|Interface|ChatInterface)\s*\("), re.compile(r"\bimport\s+streamlit\b"))
ENTRY_NAMES = ("main.py", "app.py", "bot.py", "server.py", "api.py", "asgi.py", "wsgi.py", "run.py")


class Refused(Exception):
    """An edit that is not safe to make (the file changed, cannot be read as text, does not parse)."""


# ---- scanning ----------------------------------------------------------------------------------------

def _files(root):
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info"))
        for f in sorted(filenames):
            if f.endswith(".py"):
                n += 1
                if n > MAX_FILES:
                    return
                yield Path(dirpath) / f


def _read(path):
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def _lib_of(module, names=""):
    """The library an import line is about, or None."""
    top = module.split(".")[0]
    if top == "agents":
        # `agents` is a common name for a project's own package: only the SDK's names count
        return "agents" if re.search(r"\b(Agent|Runner|function_tool|trace|handoff)\b", names or "") else None
    if top.startswith("langchain"):
        return "langchain"
    if top.startswith("langgraph"):
        return "langgraph"
    if top in COVERED:
        return top
    for other in NOT_COVERED:
        if module == other or module.startswith(other + "."):
            return other
    return None


def _deps(root):
    """Dependency names written in the project's dependency files: {name: file}."""
    found = {}
    for rel in DEP_FILES:
        text = _read(root / rel)
        if not text:
            continue
        patterns = (r"(?im)^[\s\"'\[,]*([A-Za-z][A-Za-z0-9_.\-]*)\s*(?:\[[^\]]*\])?\s*(?:[<>=!~;\"',]|$)",
                    r"[\"']([A-Za-z][A-Za-z0-9_.\-]*)\s*(?:\[[^\]]*\])?\s*(?:[<>=!~;][^\"']*)?[\"']")
        for pattern in patterns:                  # one per line (requirements), or quoted (pyproject)
            for m in re.finditer(pattern, text):
                found.setdefault(m.group(1).lower().replace("_", "-"), rel)
    return found


def scan(root):
    """What the project uses: {"covered": {lib: [(file, line)]}, "not_covered": {...}, "deps": {...},
    "already": [(file, line)], "files": {file: text of files that use a library}}."""
    root = Path(root)
    covered, not_covered, already, texts = {}, {}, [], {}
    for path in _files(root):
        text = _read(path)
        if not text:
            continue
        rel = path.relative_to(root).as_posix()
        for m in IMPORT.finditer(text):
            module, names = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), "")
            line = text.count("\n", 0, m.start()) + 1
            if module.split(".")[0] == "shiftlens":
                continue
            lib = _lib_of(module, names)
            if lib in COVERED:
                covered.setdefault(lib, []).append((rel, line))
                texts[rel] = text
            elif lib:
                not_covered.setdefault(lib, []).append((rel, line))
                texts[rel] = text
        for m in re.finditer(r"shiftlens\.(auto|track)\s*\(", text):
            already.append((rel, text.count("\n", 0, m.start()) + 1))
    deps = _deps(root)
    for lib, (_, names) in COVERED.items():
        if lib not in covered and any(n in deps for n in names):
            covered[lib] = [(deps[next(n for n in names if n in deps)], None)]
    return {"covered": covered, "not_covered": not_covered, "deps": deps, "already": already, "files": texts}


def entry_file(root, found):
    """The file most likely to start the app, where the two lines go."""
    root = Path(root)
    best, best_score = None, -1
    candidates = set(found["files"])
    for name in ENTRY_NAMES:
        for path in [root / name, root / "src" / name, root / "app" / name]:
            if path.exists():
                candidates.add(path.relative_to(root).as_posix())
    for rel in sorted(candidates, key=lambda r: (r.count("/"), r)):
        text = found["files"].get(rel) or _read(root / rel) or ""
        score = 0
        if any(h.search(text) for h in ENTRY_HINTS):
            score += 3
        if re.search(r"if\s+__name__\s*==\s*[\"']__main__[\"']", text):
            score += 2
        if rel in found["files"]:
            score += 2
        if Path(rel).name in ENTRY_NAMES:
            score += 1
        if rel.startswith(("tests/", "test/")) or Path(rel).name.startswith("test_"):
            score -= 5
        if score > best_score:
            best, best_score = rel, score
    return best


# ---- what to add -----------------------------------------------------------------------------------------

def snippet(mode, name):
    if mode == "local":
        return ["import shiftlens", f'shiftlens.auto(prompt_version="v1", mode="local", name={name!r})']
    return ["import shiftlens", 'shiftlens.auto(prompt_version="v1")']


def _newline(raw):
    return "\r\n" if b"\r\n" in raw else "\n"


def plan_entry(path, lines, label=None):
    """(new bytes, diff text, original bytes) adding `lines` after the file's docstring and leading
    imports; keeps its line endings and a BOM if it has one. Raises Refused when that is not safe."""
    raw = Path(path).read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw[3:].decode("utf-8") if bom else raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("it is not UTF-8 text")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        raise Refused("it does not parse as Python")
    nl = _newline(raw)
    src = text.splitlines(keepends=True)
    after = 0                                      # line number after which the lines go
    for i, node in enumerate(tree.body):
        is_doc = i == 0 and isinstance(node, ast.Expr) and isinstance(getattr(node, "value", None), ast.Constant) \
            and isinstance(node.value.value, str)
        if is_doc or isinstance(node, (ast.Import, ast.ImportFrom)):
            after = node.end_lineno
        else:
            break
    if after and after <= len(src) and not src[after - 1].endswith(("\n", "\r")):
        src[after - 1] += nl
    insert = [ln + nl for ln in lines]
    if after and after < len(src) and src[after].strip():
        insert = insert + [nl]                     # keep the code after it apart
    if after == 0 and src and src[0].strip():
        insert = insert + [nl]
    new = src[:after] + insert + src[after:]
    diff = "".join(difflib.unified_diff([s.replace("\r\n", "\n") for s in src], [s.replace("\r\n", "\n") for s in new],
                                        fromfile=f"a/{label or path}", tofile=f"b/{label or path}", n=2))
    body = "".join(new).encode("utf-8")
    return (b"\xef\xbb\xbf" + body if bom else body), diff, raw


def plan_requirements(path, package, label=None):
    """(new bytes, diff text, original bytes) adding one line to requirements.txt."""
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise Refused("it is not UTF-8 text")
    nl = _newline(raw)
    old = text.splitlines(keepends=True)
    new = list(old)
    if new and not new[-1].endswith(("\n", "\r")):
        new[-1] += nl
    new.append(package + nl)
    diff = "".join(difflib.unified_diff([s.replace("\r\n", "\n") for s in old], [s.replace("\r\n", "\n") for s in new],
                                        fromfile=f"a/{label or path}", tofile=f"b/{label or path}", n=2))
    body = "".join(new).encode("utf-8")
    return (raw[:3] + body if raw.startswith(b"\xef\xbb\xbf") else body), diff, raw


def write_if_unchanged(path, new, original):
    """Write `new` only if the file still holds `original` (it may have changed while we asked)."""
    if Path(path).read_bytes() != original:
        raise Refused("it changed since the diff was shown")
    tmp = Path(str(path) + ".shiftlens-tmp")
    tmp.write_bytes(new)
    os.replace(tmp, path)


# ---- the command -------------------------------------------------------------------------------------

def _yes(ask, question):
    try:
        return ask(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def run(args, out, ask=input, interactive=None):
    root = Path(args.path or ".").resolve()
    if not root.is_dir():
        raise Refused(f"{root} is not a folder")
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    interactive = interactive and not args.print_only
    found = scan(root)
    out(f"Looking at {root}")
    out()

    if found["covered"]:
        out("Found, and shiftlens.auto() covers it:")
        for lib, where in sorted(found["covered"].items()):
            f, line = where[0]
            out(f"  {COVERED[lib][0]}   ({f}{':' + str(line) if line else ''})")
    if found["not_covered"]:
        out("Found, not covered by auto(): record these by hand after each answer with")
        out("  shiftlens.track(question, answer)")
        for lib, where in sorted(found["not_covered"].items()):
            f, line = where[0]
            out(f"  {NOT_COVERED[lib]}   ({f}:{line})")
    if not found["covered"] and not found["not_covered"]:
        out("No AI library found in the Python files or dependency files here. auto() covers openai, groq,")
        out("anthropic, openai-agents, langchain and langgraph; for anything else use shiftlens.track(question, answer).")
    out()
    if found["already"]:
        f, line = found["already"][0]
        out(f"ShiftLens is already set up here ({f}:{line}). Nothing to add.")
        return 0

    mode = "local" if args.local else "hosted"
    if interactive and not args.local and not args.hosted:
        mode = "local" if _yes(ask, "Keep everything on this computer (local mode)? Without it, answers go to "
                                    "ShiftLens's servers.") else "hosted"
    name = args.name or root.name or "My bot"
    lines = snippet(mode, name)
    entry = args.file or entry_file(root, found)
    out("Add these two lines where your app starts" + (f" (looks like {entry})" if entry else "") + ":")
    out()
    for ln in lines:
        out(f"    {ln}")
    out()
    if mode == "hosted":
        out("Hosted mode: on first use the bot registers itself and the key is kept in ~/.shiftlens. On a server,")
        out("set SHIFTLENS_API_KEY in its environment instead (never in the code).")
    else:
        out('Local mode: everything stays on this computer; it needs: pip install "shiftlens[local]"')
    package = 'shiftlens[local]' if mode == "local" else "shiftlens"
    req = root / "requirements.txt"
    need_req = req.exists() and not any(n == "shiftlens" for n in found["deps"])
    if not req.exists() and (root / "pyproject.toml").exists() and "shiftlens" not in found["deps"]:
        out(f'Add "{package}" to the dependencies in pyproject.toml.')
    out()
    if not interactive:
        if need_req:
            out(f"Add this line to requirements.txt:  {package}")
        out("(Nothing was changed. Run shiftlens init in a terminal to have the lines added for you.)")
        return 0

    edits = []
    if entry:
        try:
            edits.append((root / entry, *plan_entry(root / entry, lines, label=entry)))
        except Refused as e:
            out(f"Not offering to edit {entry}: {e}. Add the lines by hand.")
    if need_req:
        try:
            edits.append((req, *plan_requirements(req, package, label="requirements.txt")))
        except Refused as e:
            out(f"Not offering to edit requirements.txt: {e}.")
    for path, new, diff, original in edits:
        out(diff.rstrip("\n"))
        rel = path.relative_to(root).as_posix()
        if _yes(ask, f"Make this change to {rel}?"):
            try:
                write_if_unchanged(path, new, original)
                out(f"Changed {rel}.")
            except Refused as e:
                out(f"Did not change {rel}: {e}.")
        else:
            out(f"Left {rel} as it was.")
        out()

    if mode == "local":
        where = ask("Send this bot's alerts to Slack, Discord or a webhook now? [slack/discord/webhook/N] ").strip().lower()
        if where in ("slack", "discord", "webhook"):
            from . import cli
            cli.cmd_alerts(type("A", (), {"bot": name, "where": where, "url": None, "all_bots": False})())
        else:
            out(f'Later: shiftlens local alerts "{name}" slack   (or discord, webhook)')
        out()
        if _yes(ask, "See an alert in about a minute with a throwaway demo bot (your files are not touched)?"):
            from . import cli
            if not cli.model_ready():
                if not _yes(ask, "The demo needs the model ShiftLens uses (about 70 MB, downloaded once). Download it?"):
                    out("Later: shiftlens local setup, then shiftlens local demo")
                    return 0
                cli.cmd_setup(None)
            return cli.cmd_demo(type("A", (), {"print_only": False})()) or 0
        out("Later: shiftlens local demo")
    else:
        out("Alerts: open your bot in the app (https://shiftlens.pages.dev/app/) and use \"Where alerts go\".")
        out("Demo: the public Volt demo bot, no sign-in: https://shiftlens.pages.dev/app/demo/")
    return 0
