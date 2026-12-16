"""Static repository integrity checks: assets, HTML IDs, routes, Py3.9 syntax, SharedWindow hygiene."""
from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

from app import main

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_ROOT = REPO_ROOT / "server" / "static"
HTML_FILES = (
    STATIC_ROOT / "blog" / "index.html",
    STATIC_ROOT / "blog" / "gate.html",
    STATIC_ROOT / "admin" / "index.html",
)


def test_html_local_assets_exist():
    attr_re = re.compile(r"""(?:src|href)=["'](/[^"'#?]+)["']""")
    missing: list[str] = []
    for html_path in HTML_FILES:
        text = html_path.read_text(encoding="utf-8")
        for ref in attr_re.findall(text):
            if ref.startswith("/static/"):
                target = STATIC_ROOT / ref[len("/static/"):]
            elif ref in ("/", "/admin", "/favicon.ico", "/robots.txt"):
                continue
            elif ref.startswith("/api/"):
                continue
            else:
                target = html_path.parent / ref.lstrip("/")
            if not target.is_file():
                missing.append(f"{html_path.relative_to(REPO_ROOT)} -> {ref}")
    assert missing == []


def test_html_has_no_duplicate_ids():
    id_re = re.compile(r"""\bid=["']([^"']+)["']""")
    for html_path in HTML_FILES:
        # Strip inline <script> blocks so JS template strings aren't miscounted as DOM IDs.
        text = re.sub(r"<script\b[^>]*>.*?</script>", "", html_path.read_text(encoding="utf-8"), flags=re.S | re.I)
        counts = Counter(id_re.findall(text))
        dups = {k: v for k, v in counts.items() if v > 1}
        assert dups == {}, f"Duplicate IDs in {html_path.name}: {dups}"


def test_python_39_compatibility():
    py_files = [
        p for folder in (REPO_ROOT / "server" / "app", REPO_ROOT / "scripts")
        for p in sorted(folder.rglob("*.py"))
        if p.is_file()
    ]
    assert py_files
    issues: list[str] = []
    for path in py_files:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        has_future_annotations = any(
            isinstance(n, ast.ImportFrom) and n.module == "__future__"
            and any(a.name == "annotations" for a in n.names)
            for n in tree.body
        )
        for node in ast.walk(tree):
            if hasattr(ast, "Match") and isinstance(node, ast.Match):
                issues.append(f"{path.name}:{node.lineno} uses match/case (Py3.10+)")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "zip":
                if any(kw.arg == "strict" for kw in node.keywords):
                    issues.append(f"{path.name}:{node.lineno} uses zip(strict=) (Py3.10+)")
            if not has_future_annotations and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                anns = [a.annotation for a in node.args.args + node.args.kwonlyargs if a.annotation is not None]
                if node.returns is not None:
                    anns.append(node.returns)
                for ann in anns:
                    if any(isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr) for sub in ast.walk(ann)):
                        issues.append(f"{path.name}:{node.lineno} uses X | Y annotation without future annotations")
    assert issues == []


def test_no_duplicate_api_routes():
    def walk(routes, prefix=""):
        for r in routes:
            if hasattr(r, "original_router"):
                p = prefix + (getattr(getattr(r, "include_context", None), "prefix", "") or "")
                yield from walk(r.original_router.routes, p)
            elif hasattr(r, "methods") and hasattr(r, "path"):
                for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                    yield (m, prefix + r.path)

    seen = Counter(walk(main.app.routes))
    dups = {k: v for k, v in seen.items() if v > 1}
    assert dups == {}, f"Duplicate routes: {dups}"
    assert sum(seen.values()) >= 130


def test_shared_window_callers_use_unique_namespaces():
    callers: list[tuple[str, str]] = []
    for path in sorted((REPO_ROOT / "server" / "app").glob("*.py")):
        if path.name == "shared_limits.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "SharedWindow":
                ns = ""
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    ns = node.args[0].value
                for kw in node.keywords:
                    if kw.arg == "namespace" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        ns = kw.value.value
                assert ns, f"{path.name}:{node.lineno} calls SharedWindow() without a namespace"
                callers.append((path.name, ns))
    namespaces = [ns for _, ns in callers]
    assert len(namespaces) == len(set(namespaces)), f"Duplicate SharedWindow namespaces: {callers}"
