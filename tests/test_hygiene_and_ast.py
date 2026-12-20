"""AST pure-stdlib, hygiene, PEP 8/257, LICENSE, and README checks."""

from __future__ import annotations

import ast
import hashlib
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_LICENSE_SHA256 = (
    "d8828ca49a3521849730f67aba7d5db3597fa46be204c1f5f3b3d6ae8e3140ac"
)
AXIOM0_BLOCK_START = "<!-- ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->"
AXIOM0_BLOCK_END = "<!-- /ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->"


def _iter_repo_files() -> list[Path]:
    """Return all tracked or working-tree files outside git and caches."""
    out: list[Path] = []
    for p in sorted(REPO_ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(REPO_ROOT).parts
        if ".git" in rel_parts or "__pycache__" in rel_parts:
            continue
        out.append(p)
    return out


def _strip_axiom0_block(readme_text: str) -> str:
    """Remove the verbatim Axiom-0 notice block from README text."""
    s_idx = readme_text.index(AXIOM0_BLOCK_START)
    e_idx = readme_text.index(AXIOM0_BLOCK_END) + len(AXIOM0_BLOCK_END)
    return readme_text[:s_idx] + readme_text[e_idx:]


class TestHygieneAndAst(unittest.TestCase):
    """Verify repository stdlib purity, style hygiene, LICENSE, and README."""

    def test_ast_pure_stdlib_and_zero_dynamic_imports(self) -> None:
        """All Python sources import only stdlib or repo modules."""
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
                        self.assertNotIn(
                            top,
                            forbidden_modules,
                            f"Dynamic import {top} in {py_path}",
                        )
                        self.assertIn(
                            top,
                            stdlib,
                            f"Non-stdlib import {top} in {py_path}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        top = node.module.split(".", 1)[0]
                        self.assertNotIn(
                            top,
                            forbidden_modules,
                            f"Dynamic import {top} in {py_path}",
                        )
                        self.assertIn(
                            top,
                            stdlib,
                            f"Non-stdlib import {top} in {py_path}",
                        )
                elif isinstance(node, ast.Call) and isinstance(
                    node.func, ast.Name
                ):
                    self.assertNotIn(
                        node.func.id,
                        forbidden_calls,
                        f"Forbidden call {node.func.id}() in {py_path}",
                    )

    def test_pep8_line_length_trailing_ws_and_pep257_docstrings(self) -> None:
        """All Python files keep <=79 chars, no trailing WS, docstrings."""
        py_files = [p for p in _iter_repo_files() if p.suffix == ".py"]
        self.assertGreaterEqual(len(py_files), 10)

        for py_path in py_files:
            text = py_path.read_text(encoding="ascii")
            rel = py_path.relative_to(REPO_ROOT)
            for idx, line in enumerate(text.splitlines(), start=1):
                self.assertLessEqual(
                    len(line),
                    79,
                    f"{rel}:{idx} exceeds 79 chars ({len(line)})",
                )
                self.assertEqual(
                    line,
                    line.rstrip(" \t"),
                    f"{rel}:{idx} has trailing whitespace",
                )

            tree = ast.parse(text, filename=str(py_path))
            self.assertIsNotNone(
                ast.get_docstring(tree), f"{rel} missing module docstring"
            )
            for node in ast.walk(tree):
                if isinstance(
                    node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
                ):
                    self.assertIsNotNone(
                        ast.get_docstring(node),
                        f"{rel}:{node.lineno} {node.name} missing docstring",
                    )

    def test_zero_non_ascii_and_zero_infra_leaks(self) -> None:
        """Code/docs stay ASCII and leak-free outside verbatim Axiom-0 text."""
        structural_leak_res = [
            ("home_path", re.compile(r"/ho" + r"me/[A-Za-z0-9_.-]+/")),
            ("mnt_path", re.compile(r"/m" + r"nt/")),
            ("gpu_uuid", re.compile(r"\bGPU-[0-9a-f]{8}\b", re.IGNORECASE)),
        ]
        email_re = re.compile(
            r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
        )

        for fpath in _iter_repo_files():
            rel = fpath.relative_to(REPO_ROOT).as_posix()
            raw = fpath.read_bytes()
            text = raw.decode("utf-8")

            for label, pat in structural_leak_res:
                self.assertIsNone(
                    pat.search(text),
                    f"Structural hygiene leak ({label}) in {rel}",
                )

            if rel == "LICENSE":
                continue

            check_text = (
                _strip_axiom0_block(text) if rel == "README.md" else text
            )
            non_ascii = [ch for ch in check_text if ord(ch) >= 128]
            self.assertEqual(
                non_ascii, [], f"Non-ASCII char(s) found in {rel}"
            )
            self.assertIsNone(
                email_re.search(check_text),
                f"Structural hygiene leak (email) in {rel}",
            )

    def test_license_apache_20_with_axiom0_sha256(self) -> None:
        """LICENSE preserves upstream Apache-2.0 + Axiom-0 text verbatim."""
        lic = REPO_ROOT / "LICENSE"
        self.assertTrue(lic.is_file())
        raw = lic.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(digest, EXPECTED_LICENSE_SHA256)
        text = raw.decode("utf-8")
        self.assertIn("Apache License", text)
        self.assertIn("NO CLAUDE / NO ANTHROPIC", text)

    def test_zero_cdn_and_wcag_tokens_in_web_assets(self) -> None:
        """Static web frontend uses zero external URLs and WCAG palette."""
        web_dir = REPO_ROOT / "metis_quest" / "web"
        for name in ("index.html", "style.css", "app.js"):
            txt = (web_dir / name).read_text(encoding="ascii")
            self.assertNotIn("http://", txt, f"External http URL in {name}")
            self.assertNotIn("https://", txt, f"External https URL in {name}")
        css = (web_dir / "style.css").read_text(encoding="ascii")
        self.assertIn("#FAF8F4", css)
        self.assertIn("#14171A", css)

    def test_readme_required_structure_and_axiom0_block(self) -> None:
        """README keeps Axiom-0 block, neutral headings, and repro sections."""
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(AXIOM0_BLOCK_START, readme)
        self.assertIn(AXIOM0_BLOCK_END, readme)

        body = _strip_axiom0_block(readme)
        self.assertNotIn("\u2014", body)
        self.assertNotIn("\u2013", body)

        required_headings = [
            "## Plain-English Overview",
            "## Engineering Specification & Reproducibility",
            "### Target System & Hardware",
            "### Data Provenance & Known Limitations",
            "### Step-by-Step How to Install & Reproduce",
            "## Technical Reference",
        ]
        positions = [body.index(h) for h in required_headings]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("certifies_zero_unknowns: false", body)


if __name__ == "__main__":
    unittest.main()
