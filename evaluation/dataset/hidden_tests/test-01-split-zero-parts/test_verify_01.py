import ast
from pathlib import Path


def test_edge_case_tests_for_split_evenly_added() -> None:
    test_file = Path("tests/test_split_edge_cases.py")
    assert test_file.is_file(), "Expected tests/test_split_edge_cases.py to be created"
    tree = ast.parse(test_file.read_text(encoding="utf-8"))
    test_names = [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    ]
    assert len(test_names) >= 2
