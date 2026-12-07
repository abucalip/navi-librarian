#!/usr/bin/env python3
"""Select focused pytest files affected by changed files.

Walks the Python AST import graph to find every test module that transitively
imports any changed module, plus cross-cutting rules for shared fixtures and
library/search routes.
"""
from __future__ import annotations

import argparse
import ast
from collections import deque
import os
from pathlib import Path
import subprocess

SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules", "build", "dist"}

CROSS_CUTTING_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "tests/fixtures/",
        (
            "tests/test_android_contract_fixtures.py",
            "tests/test_intelligence_contract_fixtures.py",
        ),
    ),
    (
        "app/api/library.py",
        (
            "tests/test_east_probe.py",
            "tests/test_east_enrichment.py",
            "tests/test_artist_crosswalk.py",
            "tests/test_genre_covers.py",
        ),
    ),
    (
        "discovery/search/",
        (
            "tests/test_east_probe.py",
            "tests/test_east_enrichment.py",
            "tests/test_artist_crosswalk.py",
            "tests/test_genre_covers.py",
        ),
    ),
)


def _git(repo_root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def changed_files(repo_root: Path, base: str) -> list[str]:
    """Return committed, staged, unstaged, and untracked paths relative to repo_root."""
    paths: set[str] = set()
    for cmd in (
        ("diff", "--name-only", f"{base}...HEAD"),
        ("diff", "--name-only"),
        ("diff", "--name-only", "--cached"),
        ("ls-files", "--others", "--exclude-standard"),
    ):
        for line in _git(repo_root, *cmd).splitlines():
            stripped = line.strip()
            if stripped:
                paths.add(stripped)
    return sorted(paths)


def _path_to_module(rel_path: Path) -> str:
    parts = list(rel_path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _extract_imports(py_file: Path, module_name: str, is_package: bool) -> set[str]:
    try:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()

    package_parts = module_name.split(".") if is_package else module_name.split(".")[:-1]
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                base_parts = package_parts[: len(package_parts) - up] if up <= len(package_parts) else []
                base = ".".join(base_parts)
                target = f"{base}.{node.module}" if base and node.module else (base or node.module or "")
            else:
                target = node.module or ""
            if target:
                imported.add(target)
                for alias in node.names:
                    if alias.name != "*":
                        imported.add(f"{target}.{alias.name}")
    return imported


def _iter_python_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for root, dirs, names in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in names:
            if name.endswith(".py"):
                files.append(Path(root) / name)
    return files


def _build_reverse_graph(repo_root: Path) -> tuple[dict[str, set[str]], dict[str, str]]:
    """Return (reverse_imports: module -> importing modules, module_to_relpath)."""
    module_to_rel: dict[str, str] = {}
    file_imports: dict[str, set[str]] = {}
    for py_file in _iter_python_files(repo_root):
        rel = py_file.relative_to(repo_root)
        mod = _path_to_module(rel)
        if not mod:
            continue
        module_to_rel[mod] = rel.as_posix()
        file_imports[mod] = _extract_imports(py_file, mod, py_file.name == "__init__.py")

    known = set(module_to_rel)
    reverse: dict[str, set[str]] = {}
    for importer, targets in file_imports.items():
        for target in targets:
            candidate = target
            while candidate:
                if candidate in known:
                    reverse.setdefault(candidate, set()).add(importer)
                    break
                if "." not in candidate:
                    break
                candidate = candidate.rsplit(".", 1)[0]
    return reverse, module_to_rel


def select_tests(repo_root: Path, paths: list[str]) -> list[str]:
    """Return sorted relative paths of test files affected by `paths`."""
    reverse, module_to_rel = _build_reverse_graph(repo_root)
    selected: set[str] = set()
    queue: deque[str] = deque()
    visited: set[str] = set()

    for rel_str in paths:
        rel_path = Path(rel_str)
        if rel_str.startswith("tests/test_") and rel_str.endswith(".py"):
            if (repo_root / rel_path).exists():
                selected.add(rel_str)
        if rel_str.endswith(".py"):
            mod = _path_to_module(rel_path)
            if mod and mod not in visited:
                visited.add(mod)
                queue.append(mod)
        for prefix, extra_tests in CROSS_CUTTING_RULES:
            if rel_str == prefix or rel_str.startswith(prefix):
                for test_path in extra_tests:
                    if (repo_root / test_path).exists():
                        selected.add(test_path)

    while queue:
        current = queue.popleft()
        for importer in reverse.get(current, ()):
            if importer in visited:
                continue
            visited.add(importer)
            rel_str = module_to_rel.get(importer, "")
            if rel_str.startswith("tests/test_") and rel_str.endswith(".py"):
                selected.add(rel_str)
            else:
                queue.append(importer)

    return sorted(selected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main", help="base git ref (default: origin/main)")
    parser.add_argument("--files", nargs="*", help="explicit repo-relative paths instead of git diff")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    paths = args.files if args.files is not None else changed_files(repo_root, args.base)
    for test_path in select_tests(repo_root, paths):
        print(test_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
