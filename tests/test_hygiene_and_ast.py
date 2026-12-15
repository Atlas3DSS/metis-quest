"""AST pure-stdlib, zero-non-ASCII, zero-leak, LICENSE, and README budget tests."""

from __future__ import annotations

import ast
import hashlib
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_APACHE_20_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"


def _iter_repo_files() -> list[Path]:
    out: list[Path] = []
    for p in sorted(REPO_ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(REPO_ROOT).parts
        if ".git" in rel_parts or "__pycache__" in rel_parts:
            continue
        out.append(p)
    return out


class TestHygieneAndAst(unittest.TestCase):
    def test_ast_pure_stdlib_and_zero_dynamic_imports(self) -> None:
        stdlib = set(sys.stdlib_module_names) | {"metis_quest", "tests"}
        forbidden_modules = {"importlib"}
        forbidden_calls = {"__import__", "eval", "exec", "compile"}

        py_files = [p for p in _iter_repo_files() if p.suffix == ".py"]
        self.assertGreaterEqual(len(py_files), 10)

        for py_path in py_files:
            source = py_path.read_text(encoding="ascii")
            tree = ast.parse(source, filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertNotIn(top, forbidden_modules, f"Dynamic import {top} in {py_path}")
                        self.assertIn(top, stdlib, f"Non-stdlib import {top} in {py_path}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        top = node.module.split(".", 1)[0]
                        self.assertNotIn(top, forbidden_modules, f"Dynamic import {top} in {py_path}")
                        self.assertIn(top, stdlib, f"Non-stdlib import {top} in {py_path}")
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotIn(
                        node.func.id,
                        forbidden_calls,
                        f"Forbidden dynamic call {node.func.id}() in {py_path}",
                    )

    def test_zero_non_ascii_and_zero_infra_leaks(self) -> None:
        # Generic structural hygiene patterns only (zero private hostnames or usernames).
        structural_leak_res = [
            ("home_path", re.compile(r"/ho" + r"me/[A-Za-z0-9_.-]+/")),
            ("mnt_path", re.compile(r"/m" + r"nt/")),
            ("gpu_uuid", re.compile(r"\bGPU-[0-9a-f]{8}\b", re.IGNORECASE)),
            ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
        ]

        for fpath in _iter_repo_files():
            raw = fpath.read_bytes()
            non_ascii = [b for b in raw if b >= 128]
            self.assertEqual(non_ascii, [], f"Non-ASCII byte(s) found in {fpath.relative_to(REPO_ROOT)}")
            text = raw.decode("ascii")
            for label, pat in structural_leak_res:
                self.assertIsNone(
                    pat.search(text),
                    f"Structural hygiene leak ({label}) in {fpath.relative_to(REPO_ROOT)}",
                )

    def test_license_exact_apache_20_sha256(self) -> None:
        lic = REPO_ROOT / "LICENSE"
        self.assertTrue(lic.is_file())
        digest = hashlib.sha256(lic.read_bytes()).hexdigest()
        self.assertEqual(digest, EXPECTED_APACHE_20_SHA256)

    def test_zero_cdn_and_wcag_tokens_in_web_assets(self) -> None:
        web_dir = REPO_ROOT / "metis_quest" / "web"
        for name in ("index.html", "style.css", "app.js"):
            txt = (web_dir / name).read_text(encoding="ascii")
            self.assertNotIn("http://", txt, f"External http URL in {name}")
            self.assertNotIn("https://", txt, f"External https URL in {name}")
        css = (web_dir / "style.css").read_text(encoding="ascii")
        self.assertIn("#FAF8F4", css)
        self.assertIn("#14171A", css)

    def test_readme_word_budget_and_required_structure(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="ascii")
        wc_raw = len(readme.split())
        wc_regex = len(re.findall(r"\b\w+\b", readme))
        self.assertLessEqual(wc_raw, 400)
        self.assertLessEqual(wc_regex, 400)

        idx_credits = readme.index("## Primary Credits and Prior Art")
        idx_why = readme.index("## Why It Might Matter")
        idx_exec = readme.index("## Executive Summary")
        idx_wwcs = readme.index("## What We Cannot Say")
        idx_cond = readme.index("## Conditional-Maybe Value")
        self.assertLess(idx_credits, idx_why)
        self.assertLess(idx_why, idx_exec)
        self.assertLess(idx_exec, idx_wwcs)
        self.assertLess(idx_wwcs, idx_cond)
        self.assertIn("certifies_zero_unknowns: false", readme)

        why_body = readme[idx_why + len("## Why It Might Matter") : idx_exec].strip()
        why_wc = len(why_body.split())
        self.assertGreaterEqual(why_wc, 50)
        self.assertLessEqual(why_wc, 150)


if __name__ == "__main__":
    unittest.main()
