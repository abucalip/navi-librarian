"""Focused tests for scripts/select_tests.py."""

from pathlib import Path

from scripts.select_tests import select_tests


def _write(root: Path, rel: str, content: str = "") -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_selects_transitive_importers_and_direct_tests(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/leaf.py", "VALUE = 1\n")
    _write(tmp_path, "pkg/mid.py", "from pkg.leaf import VALUE\n")
    _write(tmp_path, "tests/test_mid.py", "import pkg.mid\n")
    _write(tmp_path, "tests/test_other.py", "assert True\n")

    assert select_tests(tmp_path, ["pkg/leaf.py"]) == ["tests/test_mid.py"]
    assert select_tests(tmp_path, ["tests/test_other.py"]) == ["tests/test_other.py"]


def test_applies_fixture_and_cross_cutting_route_rules(tmp_path):
    _write(tmp_path, "tests/test_android_contract_fixtures.py", "")
    _write(tmp_path, "tests/test_intelligence_contract_fixtures.py", "")
    _write(tmp_path, "tests/test_east_probe.py", "")
    _write(tmp_path, "tests/test_genre_covers.py", "")

    assert select_tests(tmp_path, ["tests/fixtures/library_genres.json"]) == [
        "tests/test_android_contract_fixtures.py",
        "tests/test_intelligence_contract_fixtures.py",
    ]
    assert select_tests(tmp_path, ["app/api/library.py"]) == [
        "tests/test_east_probe.py",
        "tests/test_genre_covers.py",
    ]


def test_docs_only_change_selects_no_tests(tmp_path):
    _write(tmp_path, "tests/test_something.py", "assert True\n")
    assert select_tests(tmp_path, ["docs/ARCHITECTURE.md"]) == []
