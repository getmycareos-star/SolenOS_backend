"""Guard the canonical CareAssertion write boundary against new bypasses."""
import ast
from pathlib import Path
import re


BACKEND_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = BACKEND_ROOT / "app"
ALLOWED_ASSERTION_WRITER = Path("services/care_continuity.py")
RAW_INSERT = re.compile(r"\binsert\s+into\s+care_assertions\b", re.IGNORECASE)


def _is_care_assertion_constructor(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "CareAssertion"
    )


def _is_core_table_insert(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "insert"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "__table__"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "CareAssertion"
    )


def test_production_assertion_writes_use_the_canonical_service():
    violations = []
    for path in APP_ROOT.rglob("*.py"):
        relative = path.relative_to(APP_ROOT)
        if relative == ALLOWED_ASSERTION_WRITER or relative == Path("models/care_continuity.py"):
            continue
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            violations.append(f"{relative}: cannot parse for writer audit: {exc}")
            continue
        for node in ast.walk(tree):
            if _is_care_assertion_constructor(node) or _is_core_table_insert(node):
                violations.append(f"{relative}:{getattr(node, 'lineno', '?')}")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and RAW_INSERT.search(node.value):
                violations.append(f"{relative}:{getattr(node, 'lineno', '?')} raw SQL INSERT")
    assert not violations, (
        "CareAssertion production writes must use care_continuity.create_assertion; "
        "review and explicitly update this guard before adding another writer. "
        f"Found: {violations}"
    )
